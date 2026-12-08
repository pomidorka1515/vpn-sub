from __future__ import annotations

import time
from typing import TYPE_CHECKING, cast
from urllib.parse import quote

from config import JsonValue
from errors import PanelRejectedError

from ...coordination import panel_mutation
from .identity import UserIdentityService

if TYPE_CHECKING:
    from collections.abc import Mapping

    from custom_types import PanelClient, UserFields
    from session.client import XUiSession

    from ..panel import WorkClass

__all__: list[str] = ["UserPanelService"]


class UserPanelService(UserIdentityService):
    @panel_mutation
    async def add_users(
        self,
        username: str,
        _called_internally: bool = False,
        *,
        work: WorkClass = "foreground",
    ) -> None:
        self.require_panels()
        await self.reconcile_user(username, work=work)
        if not _called_internally:
            await self.audit_svc.audit_committed(name="user_refresh", info={"username": username})

    @panel_mutation
    async def rollback_panel_clients(
        self,
        username: str,
        *,
        expected_uuid: str | None = None,
        work: WorkClass = "foreground",
    ) -> None:
        self.require_panels()
        await self.user_svc.require_uuid_recovered(username)

        async def delete(panel: XUiSession) -> None:
            # Live reads make repeated compensation safe; unavailable is never
            # confused with absent, and foreign shared-panel clients survive.
            client = await self.panel_svc.get_client(panel, username)
            if client is None:
                return
            if expected_uuid is not None and client.uuid != expected_uuid:
                raise PanelRejectedError(
                    f"Panel {panel.name} rollback refused a foreign UUID"
                ) from None
            await self._post(
                panel,
                f"panel/api/clients/del/{quote(username, safe='')}",
                {},
                "user delete",
            )

        await self.panel_svc.map_panels(self.panels, delete, work=work)

    async def _set_enabled(
        self,
        panel: XUiSession,
        username: str,
        enabled: bool,
        clients: Mapping[str, PanelClient],
        expected_uuid: str,
    ) -> None:
        client = clients.get(username)
        if client is None:
            return
        if client.uuid != expected_uuid:
            raise PanelRejectedError(
                f"Panel {panel.name} email {username!r} is owned by a different UUID",
            ) from None
        action = "bulkEnable" if enabled else "bulkDisable"
        await self._post(
            panel,
            f"panel/api/clients/{action}",
            {"emails": [username]},
            "user update",
        )

    @panel_mutation
    async def update_user(
        self,
        username: str,
        enable: bool | None = None,
        timee: bool | None = None,
        wl_enable: bool | None = None,
        *,
        quota: bool = False,
        work: WorkClass = "foreground",
        notification_intent: str | None = None,
    ) -> None:
        """Set explicit intent unless this is a quota-derived status change."""
        self.require_panels()
        # Access intent must remain writable while a device operation is stuck.
        # Forward recovery reads these current reasons before publishing a slot.
        await self.user_svc.user(username)
        pending_sync = await self.db.get_metadata(f"user_sync_pending:{username}") is not None
        fields: UserFields = {}
        if enable is not None:
            fields["status"] = enable
            if timee is not None:
                fields["status_time"] = timee
        if wl_enable is not None:
            fields["status_wl"] = wl_enable
        await self.db.set_enabled_pending(
            username,
            enabled=enable,
            enabled_time=timee,
            enabled_wl=wl_enable,
            quota=quota,
            notification_intent=notification_intent,
        )
        if pending_sync:
            # The previous intent may cover other panels or unfinished client
            # creation/attachment. Repair it before clearing the shared marker.
            await self.reconcile_user(username, work=work)
        else:
            await self._sync_enabled(
                username,
                main=enable is not None,
                whitelist=wl_enable is not None,
                work=work,
            )
        await self._drop_cache()
        await self.audit_svc.audit_committed(
            name="user_update",
            info={"username": username, **cast(dict[str, JsonValue], dict(fields))},
        )

    async def _sync_enabled(
        self,
        username: str,
        *,
        main: bool = True,
        whitelist: bool = True,
        work: WorkClass = "foreground",
    ) -> None:
        del main, whitelist
        if await self.device_svc.intents.operations(username):
            await self.device_svc.restrict_user(username, work=work)
            await self.device_svc.recover_user(username)
        if await self.db.get_user(username) is None:
            await self.db.delete_metadata(f"user_sync_pending:{username}")
            return
        await self.require_recovered(username)
        await self.device_svc.reconcile_user(username, work=work)
        await self.db.delete_metadata(f"user_sync_pending:{username}")

    @panel_mutation
    async def apply_quota(self, username: str, *, now: int | None = None) -> None:
        """Watcher decisions use current limits/expiry under shared ownership."""
        self.require_panels()
        user = await self.user_svc.user(username)
        current = int(time.time()) if now is None else now
        time_ok = user["expires_at"] == 0 or user["expires_at"] >= current
        main_ok = user["bw_limit_gb"] == 0 or user["bw_used"] < user["bw_limit_gb"] * 10**9
        wl_ok = user["wl_limit_gb"] == 0 or user["wl_used"] < user["wl_limit_gb"] * 10**9
        await self.update_user(
            username,
            enable=time_ok and main_ok,
            timee=time_ok,
            wl_enable=wl_ok,
            quota=True,
            work="background",
        )

    @panel_mutation
    async def reconcile_user(self, username: str, *, work: WorkClass = "background") -> None:
        self.require_panels()
        await self.db.set_metadata(f"user_sync_pending:{username}", "enabled")
        await self._sync_enabled(username, work=work)
