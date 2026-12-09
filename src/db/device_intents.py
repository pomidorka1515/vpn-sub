from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from errors import ConflictError, NotFoundError
from util import generate_token

from .notification_episodes import clear_notification_episodes
from .state import seed_device_snapshot

if TYPE_CHECKING:
    from .common import Connection
    from .database import Database

__all__: list[str] = ["DeviceIntentStore", "DeviceOperation", "insert_first_device"]


@dataclass(frozen=True, slots=True)
class DeviceOperation:
    id: str
    account_id: str
    device_id: str
    kind: str
    generation: int
    phase: str
    targets: tuple[str, ...]
    old: dict[str, str] | None = field(repr=False)
    new: dict[str, str] | None = field(repr=False)


async def insert_first_device(
    conn: Connection,
    *,
    account_id: str,
    username: str,
    token: str,
    uid: str,
    targets: tuple[str, ...] = (),
) -> None:
    """Use the account transaction for its first slot and provisioning intent."""
    device_id = uuid.uuid4().hex
    email = f"dev-{uuid.uuid4().hex}"
    now = int(time.time())
    for kind, value in (("uuid", uid), ("token", token), ("panel_email", email)):
        if (
            await conn.row(
                "SELECT 1 FROM device_identity_claims WHERE kind = ? AND value = ?", (kind, value)
            )
            is not None
        ):
            raise ConflictError("Device identity is reserved") from None
    await conn.execute(
        "INSERT INTO devices(id, account_id, label, panel_email, token, uuid, state, created_at, updated_at) "
        "VALUES (?, ?, 'Device', ?, ?, ?, ?, ?, ?)",
        (
            device_id,
            account_id,
            email,
            token,
            uid,
            "provisioning" if targets else "active",
            now,
            now,
        ),
    )
    if targets:
        operation_id = uuid.uuid4().hex
        credentials = {"panel_email": email, "token": token, "uuid": uid}
        await conn.execute(
            "INSERT INTO device_operations VALUES (?, ?, ?, 'account_create', 1, 'reserved', ?, NULL, ?, ?, ?)",
            (
                operation_id,
                account_id,
                device_id,
                json.dumps(targets),
                json.dumps(credentials),
                now,
                now,
            ),
        )
        await conn.executemany(
            "INSERT INTO device_identity_claims VALUES (?, ?, ?)",
            [
                (kind, value, operation_id)
                for kind, value in (*credentials.items(), ("username", username))
            ],
        )


class DeviceIntentStore:
    """Reserve device mutations before panel I/O; no panel writes happen here.

    The caller owns the account mutation lock throughout external writes.
    """

    def __init__(self, db: Database) -> None:
        self.db: Database = db

    async def _account(self, conn: Connection, username: str) -> tuple[str, int]:
        row = await conn.row(
            "SELECT account_id, device_limit FROM users WHERE username = ?", (username,)
        )
        if row is None:
            raise NotFoundError("User not found") from None
        account_id = str(row[0])
        if (
            await conn.row(
                "SELECT 1 FROM device_operations WHERE account_id = ? LIMIT 1", (account_id,)
            )
            is not None
        ):
            raise ConflictError("Account requires device operation recovery") from None
        return account_id, int(row[1])

    async def _claim(
        self, conn: Connection, operation_id: str, kind: str, value: str, device_id: str
    ) -> None:
        # Column names are chosen exclusively from this fixed mapping, never input.
        column = {"uuid": "uuid", "token": "token", "panel_email": "panel_email"}[kind]
        if (
            await conn.row(
                f"SELECT 1 FROM devices WHERE {column} = ? AND id != ?", (value, device_id)
            )
            is not None
            or await conn.row(
                "SELECT 1 FROM device_identity_claims WHERE kind = ? AND value = ?", (kind, value)
            )
            is not None
        ):
            raise ConflictError("Device identity is already in use or reserved") from None
        await conn.execute(
            "INSERT INTO device_identity_claims(kind, value, operation_id) VALUES (?, ?, ?)",
            (kind, value, operation_id),
        )

    async def _operation(
        self,
        conn: Connection,
        *,
        account_id: str,
        device_id: str,
        kind: Literal["create", "reset", "delete"],
        generation: int,
        targets: tuple[str, ...],
        old: dict[str, str] | None,
        new: dict[str, str] | None,
        now: int,
    ) -> str:
        if (
            not targets
            or any(not target for target in targets)
            or len(set(targets)) != len(targets)
        ):
            raise ValueError("device operation requires distinct panel targets") from None
        operation_id = uuid.uuid4().hex
        await conn.execute(
            "INSERT INTO device_operations(id, account_id, device_id, kind, generation, phase, "
            "targets, old_credentials, new_credentials, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 'reserved', ?, ?, ?, ?, ?)",
            (
                operation_id,
                account_id,
                device_id,
                kind,
                generation,
                json.dumps(targets),
                json.dumps(old) if old is not None else None,
                json.dumps(new) if new is not None else None,
                now,
                now,
            ),
        )
        identities: set[tuple[str, str]] = set()
        for credentials in (old, new):
            if credentials is not None:
                identities.update(credentials.items())
        for identity_kind, value in sorted(identities):
            await self._claim(conn, operation_id, identity_kind, value, device_id)
        return operation_id

    async def reserve_create(
        self, username: str, label: str, targets: tuple[str, ...]
    ) -> tuple[str, str]:
        """Count and reserve a new slot and all its identities atomically."""
        device_id = uuid.uuid4().hex
        credentials = {
            "panel_email": f"dev-{uuid.uuid4().hex}",
            "token": generate_token("sub"),
            "uuid": str(uuid.uuid4()),
        }
        now = int(time.time())
        async with self.db.transaction(immediate=True) as conn:
            account_id, limit = await self._account(conn, username)
            row = await conn.row("SELECT count(*) FROM devices WHERE account_id = ?", (account_id,))
            if row is None:
                raise RuntimeError("device count unavailable") from None
            if limit and int(row[0]) >= limit:
                raise ConflictError("Device limit reached") from None
            operation_id = await self._operation(
                conn,
                account_id=account_id,
                device_id=device_id,
                kind="create",
                generation=1,
                targets=targets,
                old=None,
                new=credentials,
                now=now,
            )
            await conn.execute(
                "INSERT INTO devices(id, account_id, label, panel_email, token, uuid, state, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, 'provisioning', ?, ?)",
                (
                    device_id,
                    account_id,
                    label,
                    credentials["panel_email"],
                    credentials["token"],
                    credentials["uuid"],
                    now,
                    now,
                ),
            )
        return operation_id, device_id

    async def reserve_retirement(
        self,
        username: str,
        device_id: str,
        kind: Literal["reset", "delete"],
        targets: tuple[str, ...],
    ) -> str:
        """Mark a slot pending and retain its identities until verified cleanup.

        Token resolution accepts only active slots. The lifecycle service also
        invalidates the affected token's response cache immediately afterward.
        """
        if kind not in {"reset", "delete"}:
            raise ValueError("invalid device operation") from None
        now = int(time.time())
        async with self.db.transaction(immediate=True) as conn:
            account_id, _limit = await self._account(conn, username)
            device = await conn.row(
                "SELECT panel_email, token, uuid, generation, state FROM devices "
                "WHERE account_id = ? AND id = ?",
                (account_id, device_id),
            )
            if device is None:
                raise NotFoundError("Device not found") from None
            if device["state"] != "active":
                raise ConflictError("Device requires operation recovery") from None
            if kind == "reset" and int(device["generation"]) >= 2**63 - 1:
                raise ConflictError("Device credential generation is exhausted") from None
            if kind == "delete":
                count = await conn.row(
                    "SELECT count(*) FROM devices WHERE account_id = ?", (account_id,)
                )
                if count is None or int(count[0]) <= 1:
                    raise ConflictError("Cannot delete the final device") from None
            old = {key: str(device[key]) for key in ("panel_email", "token", "uuid")}
            new = (
                {
                    "panel_email": old["panel_email"],
                    "token": generate_token("sub"),
                    "uuid": str(uuid.uuid4()),
                }
                if kind == "reset"
                else None
            )
            operation_id = await self._operation(
                conn,
                account_id=account_id,
                device_id=device_id,
                kind=kind,
                generation=int(device["generation"]),
                targets=targets,
                old=old,
                new=new,
                now=now,
            )
            await conn.execute(
                "UPDATE devices SET state = ?, updated_at = ? WHERE account_id = ? AND id = ?",
                ("resetting" if kind == "reset" else "revoking", now, account_id, device_id),
            )
        return operation_id

    async def operations(self, username: str | None = None) -> list[DeviceOperation]:
        async with self.db.connection() as conn:
            rows = await conn.rows(
                "SELECT o.* FROM device_operations o "
                + (
                    "JOIN users u ON u.account_id = o.account_id WHERE u.username = ? "
                    if username is not None
                    else ""
                )
                + "ORDER BY o.created_at, o.id",
                (username,) if username is not None else (),
            )
        return [
            DeviceOperation(
                id=str(row["id"]),
                account_id=str(row["account_id"]),
                device_id=str(row["device_id"]),
                kind=str(row["kind"]),
                generation=int(row["generation"]),
                phase=str(row["phase"]),
                targets=tuple(json.loads(row["targets"])),
                old=json.loads(row["old_credentials"])
                if row["old_credentials"] is not None
                else None,
                new=json.loads(row["new_credentials"])
                if row["new_credentials"] is not None
                else None,
            )
            for row in rows
        ]

    async def phase(self, operation: DeviceOperation, phase: str) -> None:
        async with self.db.transaction(immediate=True) as conn:
            await conn.execute(
                "UPDATE device_operations SET phase = ?, updated_at = ? WHERE id = ? AND account_id = ?",
                (phase, int(time.time()), operation.id, operation.account_id),
            )

    async def finish(self, operation: DeviceOperation) -> None:
        """Only called after fresh verification on every durable target."""
        async with self.db.transaction(immediate=True) as conn:
            row = await conn.row(
                "SELECT phase FROM device_operations WHERE id = ?", (operation.id,)
            )
            if row is None:
                return
            owner = await conn.row(
                "SELECT username FROM users WHERE account_id = ?", (operation.account_id,)
            )
            if owner is None:
                raise ConflictError("Device operation owner changed") from None
            retiring_ids = (
                [
                    str(entry[0])
                    for entry in await conn.rows(
                        "SELECT id FROM device_operations WHERE account_id = ?",
                        (operation.account_id,),
                    )
                ]
                if operation.kind == "account_delete"
                or row[0] in {"rollback", "rollback_unwritten"}
                else [operation.id]
            )
            for entry_id in retiring_ids:
                prefix = f"device_retired:{entry_id}:"
                await conn.execute(
                    "DELETE FROM app_metadata WHERE substr(key, 1, ?) = ?", (len(prefix), prefix)
                )
            if operation.kind == "delete":
                count = await conn.row(
                    "SELECT count(*) FROM devices WHERE account_id = ?", (operation.account_id,)
                )
                if count is None or count[0] <= 1:
                    raise ConflictError("Cannot delete the final device") from None
                await conn.execute(
                    "DELETE FROM devices WHERE id = ? AND account_id = ?",
                    (operation.device_id, operation.account_id),
                )
            elif operation.kind == "account_delete" or row[0] in {"rollback", "rollback_unwritten"}:
                pending = await conn.row(
                    "SELECT code, permanent FROM pending_registration_sync WHERE username = ?",
                    (owner[0],),
                )
                if pending is not None and not pending[1]:
                    await conn.execute(
                        "UPDATE codes SET uses = uses + 1 WHERE code = ? AND action = 'register' AND permanent = 0",
                        (pending[0],),
                    )
                await clear_notification_episodes(conn, str(owner[0]), sides=set(), identity=True)
                await conn.execute(
                    "DELETE FROM app_metadata WHERE key = ?", (f"user_sync_pending:{owner[0]}",)
                )
                await conn.execute(
                    "DELETE FROM users WHERE account_id = ?", (operation.account_id,)
                )
                await conn.execute(
                    "DELETE FROM device_operations WHERE account_id = ?", (operation.account_id,)
                )
            else:
                if operation.new is None:
                    raise ConflictError("Device operation has no new identity") from None
                updated = await conn.execute(
                    "UPDATE devices SET token = ?, uuid = ?, generation = ?, state = 'active', updated_at = ? "
                    "WHERE id = ? AND account_id = ? AND generation = ? AND uuid = ? AND state = ?",
                    (
                        operation.new["token"],
                        operation.new["uuid"],
                        operation.generation + (operation.kind == "reset"),
                        int(time.time()),
                        operation.device_id,
                        operation.account_id,
                        operation.generation,
                        operation.old["uuid"]
                        if operation.old is not None
                        else operation.new["uuid"],
                        "resetting" if operation.kind == "reset" else "provisioning",
                    ),
                )
                if updated != 1:
                    raise ConflictError("Device operation identity changed") from None
                if operation.kind == "reset":
                    await conn.execute(
                        "DELETE FROM usage_baselines WHERE account_id = ? AND device_id = ? AND generation = ?",
                        (operation.account_id, operation.device_id, operation.generation),
                    )
                for target in operation.targets:
                    panel = json.loads(target)
                    if not panel["inbounds"]:
                        continue
                    await conn.execute(
                        "INSERT OR IGNORE INTO usage_baselines VALUES (?, ?, ?, ?, ?, ?, 0, 0, 0)",
                        (
                            "whitelist" if panel["whitelist"] else "main",
                            panel["name"],
                            operation.account_id,
                            operation.device_id,
                            operation.generation + (operation.kind == "reset"),
                            operation.new["uuid"],
                        ),
                    )
                    await seed_device_snapshot(
                        conn, "whitelist" if panel["whitelist"] else "main",
                        panel["name"], str(owner[0]), operation.new["uuid"],
                    )
                if operation.kind == "account_create":
                    await conn.execute(
                        "DELETE FROM pending_registration_sync WHERE username = ?", (owner[0],)
                    )
                    await conn.execute(
                        "DELETE FROM codes WHERE permanent = 0 AND uses = 0 AND NOT EXISTS (SELECT 1 FROM pending_registration_sync p WHERE p.code = codes.code)"
                    )
            await conn.execute("DELETE FROM device_operations WHERE id = ?", (operation.id,))

    async def reserve_account_delete(self, username: str, targets: tuple[str, ...]) -> None:
        async with self.db.transaction(immediate=True) as conn:
            account_id, _limit = await self._account(conn, username)
            rows = await conn.rows("SELECT * FROM devices WHERE account_id = ?", (account_id,))
            now = int(time.time())
            for row in rows:
                credentials = {key: str(row[key]) for key in ("panel_email", "token", "uuid")}
                operation_id = await self._operation(
                    conn,
                    account_id=account_id,
                    device_id=str(row["id"]),
                    kind="delete",
                    generation=int(row["generation"]),
                    targets=targets,
                    old=credentials,
                    new=None,
                    now=now,
                )
                await conn.execute(
                    "UPDATE device_operations SET kind = 'account_delete' WHERE id = ?",
                    (operation_id,),
                )
            await conn.execute(
                "UPDATE devices SET state = 'revoking', updated_at = ? WHERE account_id = ?",
                (now, account_id),
            )
