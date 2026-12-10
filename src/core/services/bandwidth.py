from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING

from dacite import Config as DConfig
from dacite import from_dict

from custom_types import BandwidthInfo, BandwidthSnapshot
from errors import PanelUnavailableError
from sysutil import StateSnapshot
from whitelist import whitelist_configured

from ..common import BaseService

if TYPE_CHECKING:
    from collections.abc import Mapping

    from session.client import XUiSession

    from ..common import SharedCoreResources
    from .panel import PanelService, WorkClass
    from .user import CommonUserService

__all__: list[str] = ["BandwidthService"]


class BandwidthService(BaseService):
    def __init__(
        self,
        res: SharedCoreResources,
        *,
        panel_svc: PanelService,
        user_svc: CommonUserService,
    ) -> None:
        super().__init__(res)
        self.panel_svc = panel_svc
        self.user_svc = user_svc

    def _target_panels(self, whitelist: bool) -> list[XUiSession]:
        if whitelist:
            return [self.whitelist_panel] if self.whitelist_panel else []
        return [panel for panel in self.panels if panel != self.whitelist_panel]

    async def show_whitelist(
        self, username: str, *, used: float | None = None, live: BandwidthInfo | None = None,
    ) -> bool:
        """Quotas/status alone are not stats; retained traffic keeps all WL UI visible."""
        if whitelist_configured(self.cfg.snapshot()):
            return True
        if used is None:
            used = (await self.user_svc.user(username))["wl_used"]
        if used > 0:
            return True
        if live is None:
            live = await self.bandwidth(username, whitelist=True)
        return bool(
            live.upload > 0 or live.download > 0
            or await self.db.whitelist_history_users((username,))
        )

    async def bandwidth(
        self,
        username: str,
        whitelist: bool = False,
        *,
        work: WorkClass = "foreground",
    ) -> BandwidthInfo:
        """Sum the account's active slots from a complete panel sample.

        Missing or mismatched client rows are omitted, but an unavailable panel
        fails the read rather than presenting a partial total as authoritative.
        Identity is sampled after panel I/O, without taking a user mutation lock:
        callers may already hold that lock while gathering this read in child tasks.
        """
        self.require_panels()
        await self.user_svc.user(username)
        devices = [d for d in await self.db.list_usage_devices() if d["username"] == username]
        values = await self.panel_traffic(
            whitelist,
            work=work,
            require_complete=True,
            known={d["panel_email"]: d["uuid"] for d in devices},
        )
        current = {
            (d["panel_email"], d["uuid"])
            for d in await self.db.list_usage_devices()
            if d["username"] == username
        }
        accepted = {d["panel_email"] for d in devices if (d["panel_email"], d["uuid"]) in current}
        owned = [
            row for rows in values.values() for email, row in rows.items() if email in accepted
        ]
        up = sum(row.upload for row in owned)
        down = sum(row.download for row in owned)
        return BandwidthInfo(up, down, up + down)

    async def all_traffic(
        self,
        whitelist: bool = False,
        *,
        work: WorkClass = "foreground",
    ) -> dict[str, BandwidthInfo]:
        """Complete-panel, account-owned totals across all published slots."""
        devices = await self.db.list_usage_devices()
        panels = await self.panel_traffic(
            whitelist,
            work=work,
            require_complete=True,
            known={d["panel_email"]: d["uuid"] for d in devices},
        )
        current = {
            (d["account_id"], d["id"], d["generation"]) for d in await self.db.list_usage_devices()
        }
        owners = {
            d["panel_email"]: d["username"]
            for d in devices
            if (d["account_id"], d["id"], d["generation"]) in current
        }
        totals: dict[str, BandwidthInfo] = {}
        for values in panels.values():
            for email, traffic in values.items():
                if email not in owners:
                    continue
                name = owners[email]
                old = totals.get(name, BandwidthInfo(0, 0, 0))
                totals[name] = BandwidthInfo(
                    old.upload + traffic.upload,
                    old.download + traffic.download,
                    old.total + traffic.total,
                )
        return totals

    async def subscription_bandwidth(self, username: str, uuid: str) -> BandwidthInfo:
        """Account totals for an explicitly selected, still-active credential."""
        self.require_panels()
        device = next(
            (
                d
                for d in await self.db.list_usage_devices()
                if d["panel_email"] == username and d["uuid"] == uuid
            ),
            None,
        )
        if device is None:
            return BandwidthInfo(0, 0, 0)
        return await self.bandwidth(device["username"])

    async def panel_traffic(
        self,
        whitelist: bool = False,
        *,
        work: WorkClass = "foreground",
        require_complete: bool = False,
        known: Mapping[str, str] | None = None,
    ) -> dict[str, dict[str, BandwidthInfo]]:
        """Return independent counters, omitting unavailable panels unless completeness is required.

        Omitted panels must keep their previous accounting baselines, not advance
        to zero. Aggregate consumers require a complete sample instead. Stale
        samples cannot be used as accounting baselines across a rollover.
        """
        self.require_panels()
        panels = self._target_panels(whitelist)
        if not panels:
            return {}
        if known is None:
            known = {d["panel_email"]: d["uuid"] for d in await self.db.list_usage_devices()}
        snapshots = await asyncio.gather(
            *(
                self.panel_svc.traffic_snapshot(panel, work=work, allow_stale=False)
                for panel in panels
            ),
            return_exceptions=True,
        )
        result: dict[str, dict[str, BandwidthInfo]] = {}
        for panel, snapshot in zip(panels, snapshots, strict=True):
            if isinstance(snapshot, BaseException):
                if not isinstance(snapshot, Exception):
                    raise snapshot from None
                self.log.error("client traffic listing failed for panel %s", panel.name)
                if require_complete:
                    raise PanelUnavailableError(
                        f"Could not query client traffic for panel {panel.name}",
                    ) from snapshot
                continue
            values = result[panel.name] = {}
            for email, uuid, traffic_email, traffic_uuid, up, down in snapshot.rows:
                if known.get(email) != uuid or email != traffic_email or uuid != traffic_uuid:
                    continue
                value = BandwidthInfo(up, down, up + down)
                if email in values and values[email] != value:
                    raise PanelUnavailableError("Conflicting duplicate client counters") from None
                values[email] = value
        return result

    async def get_bw_history(self, username: str, days: int = 30) -> list[BandwidthSnapshot]:
        """Return end-filtered interval deltas, not exact rolling-period totals.

        Starts may precede the cutoff or be unknown for retained legacy records
        and aggregates whose independent counters have incompatible baselines.
        """
        return [
            BandwidthSnapshot(**row)
            for row in await self.db.get_bandwidth_snapshots(
                username,
                int(time.time()) - days * 86400,
            )
        ]

    async def get_snapshots(self, days: int = 30) -> list[StateSnapshot]:
        return [
            from_dict(StateSnapshot, row, config=DConfig(cast=[tuple]))
            for row in await self.db.get_state_snapshots(int(time.time()) - days * 86400)
        ]
