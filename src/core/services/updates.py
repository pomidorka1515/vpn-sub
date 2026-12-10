from __future__ import annotations

import asyncio
import json
import time
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING

from app_runtime.tasks import TaskRegistry
from custom_types import AccountInfo, UserInfoBandwidth, UserInfoBandwidthTotal
from errors import PanelUnavailableError
from util import compare
from whitelist import whitelist_configured

from ..common import BaseService

if TYPE_CHECKING:
    from custom_types import UpdateUser

    from ..common import SharedCoreResources
    from .panel import PanelService

UPDATE_INTERVAL = 2

__all__ = ["UPDATE_INTERVAL", "UpdateService", "UpdateSnapshot"]


@dataclass(frozen=True, slots=True)
class UpdateSnapshot:
    users: dict[str, UpdateUser]
    frames: dict[str, bytes]
    totals: dict[str, list[int]] = field(default_factory=dict[str, list[int]])
    online: frozenset[str] = frozenset()
    link_prefix: str = ""
    covered: frozenset[str] = frozenset()
    whitelist_available: bool = False
    whitelist_history: frozenset[str] = frozenset()

    def authorized_frame(self, username: str, auth_token: str) -> bytes | None:
        user = self.users.get(username)
        if (
            user is None
            or not compare(user["auth_token"] or "", auth_token)
            or (user["auth_token_expires_at"] or 0) <= time.time()
        ):
            return None
        frame = self.frames.get(username)
        if frame is None:
            up, down, wl_up, wl_down = self.totals.get(username, (0, 0, 0, 0))
            info = AccountInfo(
                displayname=user["displayname"],
                fingerprint=user["fingerprint"],
                enabled=bool(user["enabled"]),
                wl_enabled=bool(user["enabled_wl"]),
                time=user["expires_at"],
                online=username in self.online,
                show_whitelist=(
                    self.whitelist_available or user["wl_used"] > 0
                    or wl_up > 0 or wl_down > 0 or username in self.whitelist_history
                ),
                bandwidth=UserInfoBandwidth(
                    total=UserInfoBandwidthTotal(upload=up, download=down, total=up + down),
                    wl_total=UserInfoBandwidthTotal(
                        upload=wl_up, download=wl_down, total=wl_up + wl_down
                    ),
                    monthly=user["bw_used"],
                    wl_monthly=user["wl_used"],
                    limit=user["bw_limit_gb"],
                    wl_limit=user["wl_limit_gb"],
                ),
            )
            frame = f"data: {json.dumps(asdict(info), separators=(',', ':'))}\n\n".encode()
            self.frames[username] = frame
        return frame


class UpdateService(BaseService):
    """One demand-driven batch per interval, independent of connected browsers.

    Only connected users are loaded; panel traffic and online indexes are shared
    with other consumers. Frames are built only for authorized viewers and
    cached within the batch. Failed batches are shared until the interval expires.
    """

    def __init__(self, res: SharedCoreResources, *, panel_svc: PanelService) -> None:
        super().__init__(res)
        self.panel_svc = panel_svc
        self._tasks = TaskRegistry(report_failures=False)
        self._task: asyncio.Task[UpdateSnapshot] | None = None
        self._stored_at = 0.0
        self._viewers: dict[str, int] = {}

    def add_viewer(self, username: str) -> None:
        self._viewers[username] = self._viewers.get(username, 0) + 1

    def remove_viewer(self, username: str) -> None:
        count = self._viewers[username] - 1
        if count:
            self._viewers[username] = count
        else:
            del self._viewers[username]

    async def snapshot(self, username: str) -> UpdateSnapshot:
        while True:
            if username not in self._viewers:
                raise RuntimeError("update viewer is not registered") from None
            if self._task is None or (
                self._task.done()
                and (
                    time.monotonic() - self._stored_at >= UPDATE_INTERVAL
                    or (
                        not self._task.cancelled()
                        and self._task.exception() is None
                        and username not in self._task.result().covered
                    )
                )
            ):
                self._task = self._tasks.create(self._load, name="core:panel-updates")
            snapshot = await asyncio.shield(self._task)
            if username in snapshot.covered:
                return snapshot

    async def _load(self) -> UpdateSnapshot:
        try:
            return await self._collect()
        finally:
            self._stored_at = time.monotonic()

    async def _collect(self) -> UpdateSnapshot:
        self.require_panels()
        clients, online = await asyncio.gather(
            asyncio.gather(*(self.panel_svc.traffic_snapshot(panel) for panel in self.panels)),
            self.panel_svc.online_snapshot(work="background"),
        )
        # Sample identity after panel I/O; never attach old counters to a reset UUID.
        covered = frozenset(self._viewers)
        users = {user["username"]: user for user in await self.db.list_update_users(covered)}
        totals: dict[str, list[int]] = {}
        devices = await self.db.list_usage_devices()
        for panel, rows in zip(self.panels, clients, strict=True):
            offset = 2 if panel is self.whitelist_panel else 0
            for device in devices:
                username, email = device["username"], device["panel_email"]
                if username not in users:
                    continue
                accepted: set[tuple[int, int]] = set()
                for _, uuid, traffic_email, traffic_uuid, up, down in rows.all_by_email.get(
                    email, ()
                ):
                    if (
                        uuid == device["uuid"]
                        and traffic_uuid == device["uuid"]
                        and traffic_email == email
                    ):
                        accepted.add((up, down))
                if len(accepted) > 1:
                    raise PanelUnavailableError("Conflicting duplicate client counters") from None
                if accepted:
                    up, down = accepted.pop()
                    total = totals.setdefault(username, [0, 0, 0, 0])
                    total[offset] += up
                    total[offset + 1] += down
        available = whitelist_configured(self.cfg.snapshot())
        history: frozenset[str] = (
            frozenset() if available else frozenset(await self.db.whitelist_history_users(covered))
        )
        return UpdateSnapshot(
            users,
            {},
            totals,
            frozenset(
                d["username"]
                for d in devices
                if d["username"] in users and d["panel_email"] in online[0]
            ),
            "",
            covered,
            available,
            history,
        )

    async def close(self) -> None:
        await self._tasks.drain()
