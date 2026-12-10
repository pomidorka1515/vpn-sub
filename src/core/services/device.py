from __future__ import annotations

import json
import time
from dataclasses import asdict
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal, TypedDict
from urllib.parse import quote, urlencode

from dacite import from_dict

from custom_types import BandwidthInfo, ClientPayload
from db.device_intents import DeviceIntentStore
from db.state import settle_retiring_snapshot
from errors import (
    ConflictError,
    NotFoundError,
    PanelRejectedError,
    PanelUnavailableError,
    ValidationError,
)

from ..common import BaseService
from ..coordination import panel_mutation, user_mutation
from .client_payload import client_payload_from
from .security_audit import record_security_event

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from config import JsonValue
    from custom_types import JsonifyValue
    from db.device_intents import DeviceOperation
    from session.client import XUiSession

    from ..common import SharedCoreResources
    from .audit import AuditService
    from .panel import PanelService, WorkClass

__all__: list[str] = ["DeviceService", "DeviceSummary"]


class DeviceSummary(TypedDict):
    id: str
    label: str
    state: Literal["provisioning", "active", "resetting", "revoking"]
    created_at: int
    updated_at: int
    client: str | None
    platform: str | None
    last_fetch_at: int | None


class DeviceService(BaseService):
    """Account-owned slots and durable, forward-only panel mutations."""

    def __init__(
        self, res: SharedCoreResources, *, audit_svc: AuditService, panel_svc: PanelService
    ) -> None:
        super().__init__(res)
        self.audit_svc: AuditService = audit_svc
        self.panel_svc: PanelService = panel_svc
        self.intents: DeviceIntentStore = DeviceIntentStore(self.db)
        self.invalidate_tokens: Callable[[set[str]], None] = lambda _tokens: None
        self.detection_status: Callable[[str], dict[str, JsonifyValue]] = lambda _username: {}

    @staticmethod
    def validate_label(label: str) -> None:
        if type(label) is not str or not label.strip() or len(label) > 128:
            raise ValidationError("Device name must be between 1 and 128 characters") from None
        if any(ord(char) < 32 or ord(char) == 127 for char in label):
            raise ValidationError("Device name contains control characters") from None

    async def targets(
        self, *, work: WorkClass = "foreground", retiring: bool = False
    ) -> tuple[str, ...]:
        self.require_panels()
        if len({panel.name for panel in self.panels}) != len(self.panels):
            raise ConflictError("Panel identities are ambiguous") from None

        async def target(panel: XUiSession) -> str:
            ids: list[int] | None
            try:
                ids = sorted(
                    row.id
                    for row in await self.panel_svc.getinbounds(panel)
                    if row.protocol == "vless"
                )
            except Exception:
                if not retiring:
                    raise
                # Deletion can reserve the original panel identity while it is
                # offline. Unknown membership is not proof of absent counters.
                ids = None
            return json.dumps(
                {
                    "name": panel.name,
                    "url": panel.base_url,
                    "inbounds": ids,
                    "whitelist": panel == self.whitelist_panel,
                },
                sort_keys=True,
            )

        return tuple(await self.panel_svc.map_panels(self.panels, target, work=work))

    def _panels(self, operation: DeviceOperation) -> list[tuple[XUiSession, list[int] | None]]:
        result: list[tuple[XUiSession, list[int] | None]] = []
        for value in operation.targets:
            target = json.loads(value)
            matches = [
                panel
                for panel in self.panels
                if panel.name == target["name"] and panel.base_url == target["url"]
            ]
            if len(matches) != 1 or (matches[0] == self.whitelist_panel) != target["whitelist"]:
                raise ConflictError(
                    "Pending device operation requires its original panel configuration"
                ) from None
            result.append((matches[0], target["inbounds"]))
        if not result:
            raise ConflictError("Pending device operation has no panel targets") from None
        if {panel.name for panel, _ in result} != {panel.name for panel in self.panels}:
            raise ConflictError(
                "Pending device operation requires its original panel configuration"
            ) from None
        return result

    async def require_recovered(self, username: str) -> None:
        if await self.intents.operations(username):
            raise ConflictError("Account requires device operation recovery") from None

    @panel_mutation
    async def restrict_user(
        self,
        username: str,
        *,
        work: WorkClass = "background",
        disable_pending: bool = True,
    ) -> None:
        """Apply restrictions even when provisioning/retirement cannot recover.

        Never enable or create here. Pending generations may still exist on a
        reachable panel while another panel blocks forward recovery.
        """
        async with self.db.connection() as conn:
            account = await conn.row("SELECT account_id FROM users WHERE username = ?", (username,))
            if account is None:
                raise NotFoundError("User not found") from None
            devices = await conn.rows("SELECT * FROM devices WHERE account_id = ?", (account[0],))
        operations = await self.intents.operations(username)
        identities: dict[str, set[str]] = {}
        for device in devices:
            if device["state"] == "active":
                identities.setdefault(str(device["panel_email"]), set()).add(str(device["uuid"]))

        async def restrict(panel: XUiSession) -> None:
            enabled = await self._enabled(str(account[0]), panel)
            if enabled and not disable_pending:
                return
            panel_identities = (
                {} if enabled else {email: set(uuids) for email, uuids in identities.items()}
            )
            for operation in operations:
                targets = [json.loads(value) for value in operation.targets]
                if not any(
                    target["name"] == panel.name
                    and target["url"] == panel.base_url
                    and target["whitelist"] == (panel == self.whitelist_panel)
                    for target in targets
                ):
                    continue
                # Reserved creates have not passed foreign-identity preflight.
                for credentials in (
                    operation.old,
                    operation.new
                    if operation.phase == "applying" or operation.kind == "reset"
                    else None,
                ):
                    if credentials is not None:
                        panel_identities.setdefault(credentials["panel_email"], set()).add(
                            credentials["uuid"]
                        )
            failed = False
            for email, uuids in panel_identities.items():
                try:
                    client = await self.panel_svc.get_client(panel, email)
                    if client is None:
                        continue
                    if client.uuid not in uuids:
                        raise ConflictError(
                            "Device panel identity belongs to another client"
                        ) from None
                    if client.enable:
                        await self._post(
                            panel, "panel/api/clients/bulkDisable", {"emails": [email]}
                        )
                    current = await self.panel_svc.get_client(panel, email)
                    if current is not None and (current.uuid not in uuids or current.enable):
                        raise PanelUnavailableError("Device restriction is not verified") from None
                except Exception:
                    failed = True
            if failed:
                raise PanelUnavailableError("Account restriction remains pending") from None

        await self.panel_svc.map_panels(self.panels, restrict, work=work)

    async def _post(self, panel: XUiSession, route: str, body: Mapping[str, JsonValue]) -> None:
        # Never pass panel messages through: they can echo credentials or emails.
        try:
            data = self.panel_svc.response_data(
                panel, await panel.post(route, json=body), "device write"
            )
            if not data.get("success"):
                raise PanelRejectedError(
                    "Device panel write rejected; recovery remains pending"
                ) from None
        finally:
            await self.panel_svc.invalidate_clients(panel)
            await self.panel_svc.invalidate_inbounds(panel)

    async def _enabled(self, account_id: str, panel: XUiSession) -> bool:
        async with self.db.connection() as conn:
            user = await conn.row(
                "SELECT u.*, s.active_ban_id FROM users u JOIN account_security s USING(account_id) WHERE u.account_id = ?",
                (account_id,),
            )
        if user is None:
            raise ConflictError("Device operation owner changed") from None
        if user["active_ban_id"] is not None:
            return False
        if panel == self.whitelist_panel:
            return bool(
                user["enabled_wl"]
                and not user["admin_disabled_wl"]
                and (not user["wl_limit_gb"] or user["wl_used"] < user["wl_limit_gb"] * 10**9)
            )
        return bool(
            user["enabled"]
            and user["enabled_time"]
            and not user["admin_disabled"]
            and (not user["expires_at"] or user["expires_at"] >= int(time.time()))
            and (not user["bw_limit_gb"] or user["bw_used"] < user["bw_limit_gb"] * 10**9)
        )

    async def _sample_retiring(self, operation: DeviceOperation, panel: XUiSession) -> None:
        """Settle positive deltas before an old counter can disappear.

        Two fresh low readings confirm a reset. Missing or foreign traffic is
        unknown, not zero. Each commit is idempotent through its generation key.
        """
        if operation.old is None:
            return
        month = datetime.now(UTC).strftime("%Y-%m")
        reset_month = await self.db.get_metadata("last_reset_month")
        if reset_month is not None and reset_month != month:
            await self.db.reset_monthly(month, datetime.now(UTC).strftime("%Y-%m-%d"))
        old = operation.old
        kind = "whitelist" if panel == self.whitelist_panel else "main"
        key = (panel.name, operation.account_id, operation.device_id, operation.generation)
        pending = False
        for _ in range(2):
            sample = await self.panel_svc.client_traffic(panel, old["panel_email"])
            if (
                sample is None
                or sample.email not in {"", old["panel_email"]}
                or sample.uuid not in {"", old["uuid"]}
            ):
                raise PanelUnavailableError(
                    "Retiring device traffic is unknown; recovery remains pending"
                ) from None
            if (
                type(sample.up) is not int
                or type(sample.down) is not int
                or min(sample.up, sample.down) < 0
                or sample.up + sample.down > 2**63 - 1
            ):
                raise PanelUnavailableError(
                    "Retiring device traffic is invalid; recovery remains pending"
                ) from None
            async with self.db.transaction(immediate=True) as conn:
                baseline = await conn.row(
                    "SELECT total FROM usage_baselines WHERE kind = ? AND panel = ? AND account_id = ? AND device_id = ? AND generation = ?",
                    (kind, *key),
                )
                candidate = await conn.row(
                    "SELECT total FROM usage_baselines WHERE kind = ? AND panel = ? AND account_id = ? AND device_id = ? AND generation = ?",
                    (kind + "_reset", *key),
                )
                total = sample.up + sample.down
                previous = int(baseline[0]) if baseline is not None else total
                usage_month = await conn.row(
                    "SELECT value FROM app_metadata WHERE key = 'watcher_usage_month'"
                )
                if usage_month is not None and usage_month[0] != datetime.now(UTC).strftime("%Y-%m"):
                    # The first observation after rollover establishes a boundary;
                    # cumulative panel counters cannot be split across midnight.
                    previous = total
                    candidate = None
                pending = total < previous and (candidate is None or total < candidate[0])
                delta = 0 if pending else total - previous if total >= previous else total
                column = "wl_used" if kind == "whitelist" else "bw_used"
                await conn.execute(
                    f"UPDATE users SET {column} = min(9223372036854775807 - ?, {column}) + ? WHERE account_id = ?",
                    (delta, delta, operation.account_id),
                )
                await conn.execute(
                    "INSERT INTO usage_dirty SELECT username FROM users WHERE account_id = ? ON CONFLICT DO NOTHING",
                    (operation.account_id,),
                )
                await conn.execute(
                    "INSERT INTO usage_baselines(kind, panel, account_id, device_id, generation, uuid, up, down, total) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(kind, panel, account_id, device_id, generation) "
                    "DO UPDATE SET up = excluded.up, down = excluded.down, total = excluded.total",
                    (
                        kind + "_reset" if pending else kind,
                        *key,
                        old["uuid"],
                        sample.up,
                        sample.down,
                        total,
                    ),
                )
                if not pending:
                    await conn.execute(
                        "DELETE FROM usage_baselines WHERE kind = ? AND panel = ? AND account_id = ? AND device_id = ? AND generation = ?",
                        (kind + "_reset", *key),
                    )
                owner = await conn.row("SELECT username FROM users WHERE account_id = ?", (operation.account_id,))
                if owner is not None:
                    await settle_retiring_snapshot(
                        conn, kind, panel.name, str(owner[0]), old["uuid"],
                        BandwidthInfo(sample.up, sample.down, total),
                    )
        if pending:
            raise PanelUnavailableError(
                "Retiring counter reset is not confirmed; recovery remains pending"
            ) from None

    async def _apply_panel(
        self,
        operation: DeviceOperation,
        panel: XUiSession,
        inbound_ids: list[int] | None,
        *,
        retire_only: bool = False,
    ) -> None:
        credentials = operation.new or operation.old
        if credentials is None:
            raise ConflictError("Pending device identity is invalid") from None
        email = credentials["panel_email"]
        path = quote(email, safe="")
        expected = {value["uuid"] for value in (operation.old, operation.new) if value is not None}
        client = await self.panel_svc.get_client(panel, email)
        if client is not None and client.uuid not in expected:
            raise ConflictError("Device panel identity belongs to another client") from None
        deleting = operation.kind in {"delete", "account_delete"} or operation.phase == "rollback"
        checkpoint = f"device_retired:{operation.id}:{panel.name}"
        if (
            operation.old is not None
            and client is None
            and (inbound_ids is None or inbound_ids)
            and await self.db.get_metadata(checkpoint) is None
        ):
            raise PanelUnavailableError(
                "Old device counters are unavailable; accounting recovery is required"
            ) from None
        if (
            client is not None
            and operation.old is not None
            and client.uuid == operation.old["uuid"]
        ):
            await self._post(panel, "panel/api/clients/bulkDisable", {"emails": [email]})
            await self._sample_retiring(operation, panel)
            # Missing on retry is an acknowledged retirement only after the
            # final obtainable samples committed before the destructive call.
            await self.db.set_metadata(checkpoint, json.dumps(asdict(client_payload_from(client))))
            if operation.kind == "reset":
                # Retire the counter with the credential: UUID-only updates can
                # leave counters attributed to the old identity upstream.
                await self._post(panel, f"panel/api/clients/del/{path}", {})
                if await self.panel_svc.get_client(panel, email) is not None:
                    raise PanelUnavailableError("Old device removal is not verified") from None
                client = None
        if retire_only:
            return
        if deleting:
            if client is not None:
                await self._post(panel, f"panel/api/clients/del/{path}", {})
            if await self.panel_svc.get_client(panel, email) is not None:
                raise PanelUnavailableError(
                    "Device removal is not verified; recovery remains pending"
                ) from None
            return
        if operation.new is None:
            raise ConflictError("Pending device identity is invalid") from None
        if inbound_ids is None:
            raise ConflictError("Device provisioning requires known inbound targets") from None
        enabled = await self._enabled(operation.account_id, panel)
        payload = ClientPayload(
            email=email,
            id=operation.new["uuid"],
            flow="xtls-rprx-vision",
            limitIp=0,
            totalGB=0,
            expiryTime=0,
            enable=enabled,
            tgId=0,
            subId="",
            comment="",
            reset=0,
        )
        if client is not None:
            payload = client_payload_from(client)
        elif operation.kind == "reset":
            saved = await self.db.get_metadata(checkpoint)
            if saved is not None:
                payload = from_dict(ClientPayload, json.loads(saved))
        payload.id = operation.new["uuid"]
        payload.enable = enabled
        if client is None:
            if not inbound_ids:
                return
            await self._post(
                panel,
                "panel/api/clients/add",
                {"client": asdict(payload), "inboundIds": list(inbound_ids)},
            )
        else:
            await self._post(panel, f"panel/api/clients/update/{path}", asdict(payload))
            missing = [value for value in inbound_ids if value not in client.inboundIds]
            if missing:
                await self._post(panel, f"panel/api/clients/{path}/attach", {"inboundIds": missing})
        current = await self.panel_svc.get_client(panel, email)
        if (
            current is None
            or current.uuid != operation.new["uuid"]
            or current.enable != enabled
            or not set(inbound_ids) <= set(current.inboundIds)
        ):
            raise PanelUnavailableError(
                "Device provisioning is not verified; recovery remains pending"
            ) from None

    async def _apply(self, operation: DeviceOperation, *, work: WorkClass = "foreground") -> None:
        try:
            await self._apply_targets(operation, work=work)
        except ConflictError:
            raise
        except Exception:
            raise PanelUnavailableError("Device operation is pending recovery") from None

    async def _apply_targets(
        self, operation: DeviceOperation, *, work: WorkClass = "foreground"
    ) -> None:
        panels = self._panels(operation)

        async def verify_targets(panel: XUiSession) -> None:
            if operation.kind in {"delete", "account_delete"} or operation.phase == "rollback":
                return
            await self.panel_svc.invalidate_inbounds(panel)
            available = {
                row.id for row in await self.panel_svc.getinbounds(panel) if row.protocol == "vless"
            }
            required = next(values for candidate, values in panels if candidate == panel)
            if required is None or not set(required) <= available:
                raise ConflictError(
                    "Pending device operation requires its original inbounds"
                ) from None

        await self.panel_svc.map_panels([panel for panel, _ in panels], verify_targets, work=work)
        if operation.phase == "reserved" and operation.kind in {"create", "account_create"}:
            # The durable preflight phase prevents a collision on a later panel
            # from following writes on an earlier one. Retries after writes are
            # distinguished from a first claim by the committed applying phase.
            async def check(panel: XUiSession) -> None:
                if operation.new is None:
                    raise ConflictError("Pending device identity is invalid") from None
                if await self.panel_svc.get_client(panel, operation.new["panel_email"]) is not None:
                    raise ConflictError("Device panel identity is already in use") from None
                if any(
                    client.uuid == operation.new["uuid"]
                    for client in await self.panel_svc.list_clients(panel)
                ):
                    raise ConflictError("Device panel identity is already in use") from None

            await self.panel_svc.map_panels([panel for panel, _ in panels], check, work=work)
            await self.intents.phase(operation, "applying")
        ids = {panel.name: values for panel, values in panels}
        if operation.kind == "reset":
            # Settle every old panel counter before enabling the new generation
            # anywhere; another panel's final delta may exhaust the account.
            await self.panel_svc.map_panels(
                [panel for panel, _ in panels],
                lambda panel: self._apply_panel(
                    operation, panel, ids[panel.name], retire_only=True
                ),
                work=work,
            )
        await self.panel_svc.map_panels(
            [panel for panel, _ in panels],
            lambda panel: self._apply_panel(operation, panel, ids[panel.name]),
            work=work,
        )

    @panel_mutation
    async def create_device(self, username: str, label: str) -> str:
        self.validate_label(label)
        operation_id, device_id = await self.intents.reserve_create(
            username, label, await self.targets()
        )
        operation = next(
            item for item in await self.intents.operations(username) if item.id == operation_id
        )
        await self._complete(username, operation)
        return device_id

    async def _complete(
        self, username: str, operation: DeviceOperation, *, work: WorkClass = "foreground"
    ) -> None:
        try:
            await self._apply(operation, work=work)
            # Final retiring samples can exhaust the shared allowance. Enforce
            # that restriction on the other slots before publishing completion.
            await self.restrict_user(username, work=work, disable_pending=False)
        except ConflictError:
            raise
        except Exception:
            raise PanelUnavailableError("Device operation is pending recovery") from None
        await self.intents.finish(operation)
        await self.audit_svc.audit_committed(
            name="device_mutation",
            info={"username": username, "device_id": operation.device_id, "kind": operation.kind},
            result={"device_id": operation.device_id},
        )

    @panel_mutation
    async def reset_device(self, username: str, device_id: str) -> None:
        operation_id = await self.intents.reserve_retirement(
            username, device_id, "reset", await self.targets()
        )
        operation = next(
            item for item in await self.intents.operations(username) if item.id == operation_id
        )
        if operation.old is not None:
            self.invalidate_tokens({operation.old["token"]})
        await self._complete(username, operation)

    @panel_mutation
    async def delete_device(self, username: str, device_id: str) -> None:
        operation_id = await self.intents.reserve_retirement(
            username, device_id, "delete", await self.targets(retiring=True)
        )
        operation = next(
            item for item in await self.intents.operations(username) if item.id == operation_id
        )
        if operation.old is not None:
            self.invalidate_tokens({operation.old["token"]})
        await self._complete(username, operation)

    @user_mutation
    async def get_link(self, username: str, device_id: str) -> str:
        async with self.db.connection() as conn:
            device = await conn.row(
                "SELECT token, state FROM devices WHERE id = ? AND account_id = (SELECT account_id FROM users WHERE username = ?)",
                (device_id, username),
            )
        if device is None:
            raise NotFoundError("Device not found") from None
        if device["state"] != "active":
            raise ConflictError("Device is pending recovery") from None
        conf = self.cfg.view()
        return f"{conf['domain'].rstrip('/')}/{conf['uri'].strip('/')}?{urlencode({'token': device['token']})}"

    @panel_mutation
    async def provision_account(self, username: str) -> None:
        operations = await self.intents.operations(username)
        if len(operations) != 1 or operations[0].kind != "account_create":
            raise ConflictError("Account has no first-device provisioning intent") from None
        operation = operations[0]
        try:
            await self._apply(operation)
        except Exception:
            await self._rollback_account(username)
            raise PanelUnavailableError("Account provisioning failed and was rolled back") from None
        # Publication and code consumption commit together; audit is the caller's.
        await self.intents.finish(operation)

    async def _rollback_account(self, username: str) -> None:
        operations = await self.intents.operations(username)
        if not operations:
            return
        operation = operations[0]
        if operation.phase in {"reserved", "rollback_unwritten"}:
            # All-panel collision preflight precedes the applying phase, so no
            # external write is possible yet. Do not touch foreign clients.
            await self.intents.phase(operation, "rollback_unwritten")
        else:
            await self.intents.phase(operation, "rollback")
            operation = (await self.intents.operations(username))[0]
            try:
                await self._apply(operation, work="background")
            except Exception:
                raise PanelUnavailableError(
                    "Account provisioning rollback is pending recovery"
                ) from None
        await self.intents.finish(operation)

    @panel_mutation
    async def delete_account(self, username: str) -> None:
        operations = await self.intents.operations(username)
        if not operations:
            await self.intents.reserve_account_delete(username, await self.targets(retiring=True))
            operations = await self.intents.operations(username)
        if not operations or any(item.kind != "account_delete" for item in operations):
            raise ConflictError("Account requires device operation recovery") from None
        self.invalidate_tokens({item.old["token"] for item in operations if item.old is not None})
        # Revoking slots are disabled on every reachable original target before
        # counter settlement or inbound discovery can block their removal.
        restriction_failed = False
        try:
            await self.restrict_user(username)
        except Exception:
            restriction_failed = True
        failed = False
        for operation in operations:
            try:
                await self._apply(operation)
            except Exception:
                failed = True
        if failed or restriction_failed:
            raise PanelUnavailableError("Account deletion is pending device recovery") from None
        await self.intents.finish(operations[0])
        await self.audit_svc.audit_committed(name="user_delete", info={"username": username})

    @panel_mutation
    async def recover_user(self, username: str) -> None:
        operations = await self.intents.operations(username)
        if not operations:
            return
        if operations[0].kind == "account_create":
            await self._rollback_account(username)
        elif operations[0].kind == "account_delete":
            await self.delete_account(username)
        else:
            for operation in operations:
                await self._complete(username, operation, work="background")

    async def recover_pending(self) -> None:
        if not self.panels:
            return
        async with self.db.connection() as conn:
            rows = await conn.rows(
                "SELECT u.username, o.id FROM users u JOIN device_operations o USING(account_id) ORDER BY u.username, o.id"
            )
        pending: dict[str, set[str]] = {}
        for row in rows:
            pending.setdefault(str(row[0]), set()).add(str(row[1]))
        for username, expected in pending.items():
            async def recover_snapshot(
                username: str = username, expected: set[str] = expected
            ) -> None:
                # The account may have finished or replaced this operation while
                # startup waited for ownership. Never restrict or roll back a
                # newer live mutation based on an obsolete snapshot.
                current = {operation.id for operation in await self.intents.operations(username)}
                if current != expected:
                    return
                await self.db.set_metadata(f"user_sync_pending:{username}", "enabled")
                await self.restrict_user(username)
                await self.recover_user(username)

            try:
                await self.res.coordinator.run(
                    [username], recover_snapshot, name="core:recover-device-snapshot"
                )
            except Exception:
                # Do not log exceptions or durable payloads: upstream failures
                # may echo a credential. The intent remains operator-visible.
                self.log.error("device recovery remains pending for account %s", username)  # ruff: ignore[error-instead-of-exception] - upstream errors can contain credentials

    @panel_mutation
    async def reconcile_user(self, username: str, *, work: WorkClass = "background") -> None:
        # Reconciliation never manufactures an active generation from a pending
        # slot. Recovery has its own durable target/identity checks.
        await self.require_recovered(username)
        async with self.db.connection() as conn:
            account = await conn.row("SELECT account_id FROM users WHERE username = ?", (username,))
            if account is None:
                raise NotFoundError("User not found") from None
            devices = await conn.rows(
                "SELECT * FROM devices WHERE account_id = ? AND state = 'active'", (account[0],)
            )
        from db.device_intents import DeviceOperation

        await self.db.set_metadata(
            f"user_sync_pending:{username}",
            json.dumps({"pending": [panel.name for panel in self.panels], "verified": []}),
        )
        # Restrictions must not depend on inbound discovery succeeding. A failed
        # panel/slot must not prevent enforcement on the other reachable slots.
        restriction_failed = False
        try:
            await self.restrict_user(username, work=work)
        except Exception:
            restriction_failed = True

        async def reconcile(panel: XUiSession) -> None:
            await self.panel_svc.invalidate_inbounds(panel)
            ids = [
                row.id for row in await self.panel_svc.getinbounds(panel) if row.protocol == "vless"
            ]
            failed = False
            for device in devices:
                credentials = {key: str(device[key]) for key in ("panel_email", "token", "uuid")}
                operation = DeviceOperation(
                    id="",
                    account_id=str(account[0]),
                    device_id=str(device["id"]),
                    kind="reconcile",
                    generation=int(device["generation"]),
                    phase="applying",
                    targets=(),
                    old=None,
                    new=credentials,
                )
                try:
                    await self._apply_panel(operation, panel, ids)
                except Exception:
                    failed = True
            if failed:
                raise PanelUnavailableError(
                    "Account panel reconciliation remains pending"
                ) from None

        outcomes = await self.panel_svc.outcomes(self.panels, reconcile, work=work)
        if restriction_failed or any(outcome.error is not None for outcome in outcomes):
            await self.db.set_metadata(
                f"user_sync_pending:{username}",
                json.dumps(
                    {
                        "pending": [
                            outcome.panel
                            for outcome in outcomes
                            if restriction_failed or outcome.error is not None
                        ],
                        "verified": [
                            outcome.panel
                            for outcome in outcomes
                            if not restriction_failed and outcome.error is None
                        ],
                    }
                ),
            )
            raise PanelUnavailableError(
                "Account reconciliation is partial; retry remains pending"
            ) from None
        await self.db.delete_metadata(f"user_sync_pending:{username}")

    async def list_devices(self, username: str) -> tuple[int, list[DeviceSummary]]:
        # One read transaction keeps the limit and device list in the same snapshot.
        async with self.db.connection() as conn:
            await conn.execute("BEGIN")
            account = await conn.row(
                "SELECT account_id, device_limit FROM users WHERE username = ?", (username,)
            )
            if account is None:
                raise NotFoundError("User not found") from None
            rows = await conn.rows(
                "SELECT id, label, state, created_at, updated_at, client, platform, last_fetch_at "
                "FROM devices WHERE account_id = ? ORDER BY created_at, id",
                (account[0],),
            )
        devices: list[DeviceSummary] = [
            DeviceSummary(
                id=row["id"],
                label=row["label"],
                state=row["state"],
                created_at=row["created_at"],
                updated_at=row["updated_at"],
                client=row["client"],
                platform=row["platform"],
                last_fetch_at=row["last_fetch_at"],
            )
            for row in rows
        ]
        return int(account[1]), devices

    async def security_status(self, username: str) -> dict[str, JsonifyValue]:
        async with self.db.connection() as conn:
            row = await conn.row(
                "SELECT s.active_ban_id, s.ban_started_at, s.ban_expires_at, s.strikes, "
                "s.last_violation_at, s.reason, s.offending_device_id, "
                "EXISTS(SELECT 1 FROM app_metadata WHERE key = ?) AS pending "
                "FROM users u JOIN account_security s USING(account_id) WHERE u.username = ?",
                (f"user_sync_pending:{username}", username),
            )
        if row is None:
            raise NotFoundError("User not found") from None
        return {
            "banned": row["active_ban_id"] is not None,
            **self.detection_status(username),
            "ban_started_at": row["ban_started_at"],
            "ban_expires_at": row["ban_expires_at"],
            "strikes": row["strikes"],
            "last_violation_at": row["last_violation_at"],
            "reason": row["reason"],
            "offending_device_id": row["offending_device_id"],
            "reconciliation_pending": bool(row["pending"]),
        }

    @user_mutation
    async def lift_ban(self, username: str) -> bool:
        async with self.db.transaction(immediate=True) as conn:
            account = await conn.row("SELECT account_id FROM users WHERE username = ?", (username,))
            if account is None:
                raise NotFoundError("User not found") from None
            changed = await conn.execute(
                "UPDATE account_security SET active_ban_id = NULL, ban_started_at = NULL, "
                "ban_expires_at = NULL, reason = NULL, offending_device_id = NULL, incident_id = NULL "
                "WHERE account_id = ? AND active_ban_id IS NOT NULL",
                (account[0],),
            )
            if changed:
                await record_security_event(conn, str(account[0]), "ban_lift")
                await conn.execute(
                    "INSERT INTO app_metadata(key, value) VALUES (?, 'enabled') "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (f"user_sync_pending:{username}",),
                )
        if changed:
            await self.audit_svc.audit_committed(
                name="security_ban_lift", info={"username": username}
            )
        if await self.db.get_metadata(f"user_sync_pending:{username}") is not None:
            try:
                self.require_panels()
                await self.reconcile_user(username)
            except Exception:
                return False
        return await self.db.get_metadata(f"user_sync_pending:{username}") is None

    @user_mutation
    async def clear_strikes(self, username: str) -> None:
        async with self.db.transaction(immediate=True) as conn:
            account = await conn.row("SELECT account_id FROM users WHERE username = ?", (username,))
            if account is None:
                raise NotFoundError("User not found") from None
            changed = await conn.execute(
                "UPDATE account_security SET strikes = 0, last_violation_at = NULL "
                "WHERE account_id = ?",
                (account[0],),
            )
            if not changed:
                raise NotFoundError("User not found") from None
            await record_security_event(conn, str(account[0]), "strikes_clear")
        await self.audit_svc.audit_committed(
            name="security_strikes_clear", info={"username": username}
        )

    @user_mutation
    async def rename_device(self, username: str, device_id: str, label: str) -> None:
        self.validate_label(label)
        async with self.db.transaction(immediate=True) as conn:
            count = await conn.execute(
                "UPDATE devices SET label = ?, updated_at = ? WHERE id = ? AND account_id = "
                "(SELECT account_id FROM users WHERE username = ?)",
                (label, int(time.time()), device_id, username),
            )
            if count != 1:
                raise NotFoundError("Device not found") from None
        await self.audit_svc.audit_committed(
            name="device_rename", info={"username": username, "device_id": device_id}
        )

    @user_mutation
    async def set_device_limit(self, username: str, limit: int) -> None:
        if type(limit) is not int or not 0 <= limit <= 2**63 - 1:
            raise ValidationError(
                "Device limit must be an integer from 0 to 9223372036854775807"
            ) from None
        async with self.db.transaction(immediate=True) as conn:
            count = await conn.execute(
                "UPDATE users SET device_limit = ? WHERE username = ?", (limit, username)
            )
            if count != 1:
                raise NotFoundError("User not found") from None
        await self.audit_svc.audit_committed(
            name="device_limit_update", info={"username": username, "limit": limit}
        )
