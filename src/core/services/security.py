"""Owned source-only anti-sharing detector and durable restriction transitions."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from config.security import SecurityPolicy

from ..common import BaseService
from ..coordination import user_mutation
from .security_audit import record_security_event
from .security_source import parse_node_conflicts, source_coverage

if TYPE_CHECKING:
    from collections.abc import Callable

    from custom_types import JsonifyValue
    from db.common import Connection
    from session.client import XUiSession

    from ..common import SharedCoreResources
    from .device import DeviceService
    from .security_audit import SecurityAudit, SecurityEvent

__all__: list[str] = ["SecurityService"]

_MAX_EPISODES: int = 100_000


@dataclass(frozen=True, slots=True)
class _Target:
    username: str
    account_id: str
    device_id: str
    email: str
    generation: int
    revision: tuple[int, int | None]


@dataclass(frozen=True, slots=True)
class _Episode:
    target: _Target
    incident: str
    started: float


class SecurityService(BaseService):
    def __init__(self, res: SharedCoreResources, devices: DeviceService, audit: SecurityAudit) -> None:
        super().__init__(res)
        self.devices: DeviceService = devices
        self.audit: SecurityAudit = audit
        self.monotonic: Callable[[], float] = time.monotonic
        self.wall_time: Callable[[], float] = time.time
        self._lock: asyncio.Lock = asyncio.Lock()
        self._episodes: dict[str, _Episode] = {}
        self._ban_deadlines: dict[str, tuple[str, float]] = {}
        self._signature: str | None = None
        self._last_poll: float | None = None
        self._last_wall: int | None = None
        self._due: float = 0
        self._source_due: float = 0
        self._failures: int = 0
        self._checked_at: int | None = None
        self._health: str = "unknown"

    def clear(self) -> None:
        """Discard transient timers on shutdown, never durable bans/strikes."""
        self._episodes.clear()
        self._ban_deadlines.clear()
        self._signature = None
        self._last_poll = None
        self._health = "unknown"

    def status(self, username: str | None = None) -> dict[str, JsonifyValue]:
        policy = SecurityPolicy.parse(self.cfg.view().get("anti_sharing", {}))
        health = self._health
        if not policy.enabled:
            health = "disabled"
        elif self._last_poll is None or self.monotonic() - self._last_poll > 2 * policy.poll_seconds:
            health = "unknown"
        pending = next((e for e in self._episodes.values() if e.target.username == username), None) if health == "heuristic" else None
        return {"detection_status": health, "detection_checked_at": self._checked_at,
                "conflict_pending": pending is not None,
                "conflict_device_id": pending.target.device_id if pending else None,
                "detection_heuristic": True, "detection_live_verified": False}

    async def _event(self, account_id: str, kind: SecurityEvent, incident: str, device_id: str | None = None) -> None:
        async with self.db.transaction(immediate=True) as conn:
            exists = await conn.row("SELECT 1 FROM users WHERE account_id = ?", (account_id,))
            inserted = exists is not None and await record_security_event(conn, account_id, kind, incident_id=incident, device_id=device_id)
        if inserted:
            await self._audit(kind, incident)

    async def _audit(self, kind: SecurityEvent, incident: str) -> None:
        try:
            await self.audit.transition_committed(kind, incident)
        except Exception:
            # State/outbox is committed. Never replay a strike for a failed audit.
            self.log.error("security transition audit failed")  # ruff: ignore[error-instead-of-exception]

    async def _reset(self) -> None:
        episodes, self._episodes = self._episodes, {}
        for episode in episodes.values():
            await self._event(episode.target.account_id, "conflict_clear", episode.incident)

    async def _read_panel(self, panel: XUiSession) -> tuple[object, object, object]:
        async with asyncio.timeout(10):
            observations = self.devices.panel_svc.response_data(
                panel, await panel.post("panel/api/clients/clientIpsByGuid", max_response_bytes=16 * 1024 * 1024), "security observations")
            nodes = self.devices.panel_svc.response_data(
                panel, await panel.get("panel/api/nodes/list", max_response_bytes=1024 * 1024), "security topology")
            inbounds = self.devices.panel_svc.response_data(
                panel, await panel.get("panel/api/inbounds/list", max_response_bytes=16 * 1024 * 1024), "security inbounds")
        if inbounds.get("success") is not True or not isinstance(inbounds.get("obj"), list):
            raise ValueError("Unknown security topology") from None
        rows = cast(list[dict[str, object]], inbounds["obj"])
        if len(rows) > 10000:
            raise ValueError("Unknown security topology") from None
        inventory = nodes.get("obj")
        if not isinstance(inventory, list):
            raise ValueError("Unknown security topology") from None
        node_rows = cast(list[dict[str, object]], inventory)
        selected = False
        for row in rows:
            if type(row.get("id")) is not int or type(row.get("enable")) is not bool or not isinstance(row.get("protocol"), str):
                raise ValueError("Unknown security topology") from None
            if (row.get("protocol") != "vless" or row.get("enable") is not True
                    or (row.get("id") in panel.inbounds_list) != (panel.mode == "whitelist")):
                continue
            selected = True
            remote_id = row.get("nodeId")
            if remote_id is not None and remote_id != 0:
                matches = [node for node in node_rows if node.get("id") == remote_id and node.get("enable") is True]
                if len(matches) != 1:
                    raise ValueError("Unknown security topology") from None
            origin = row.get("originNodeGuid")
            sources = observations.get("obj")
            if origin and (not isinstance(sources, dict) or origin not in sources):
                raise ValueError("Unknown security topology") from None
        if not selected:
            raise ValueError("Unknown security topology") from None
        topology = sorted(
            json.dumps({key: row.get(key) for key in ("id", "enable", "protocol", "nodeId", "originNodeGuid", "listen", "port", "tag")}, sort_keys=True)
             for row in rows
        )
        return observations, nodes, topology

    async def poll(self, *, force: bool = False) -> None:
        async with self._lock:
            policy = SecurityPolicy.parse(self.cfg.view().get("anti_sharing", {}))
            started = self.monotonic()
            if not force and started < self._due:
                return
            self._due = started + policy.poll_seconds
            # Expiry/retries do not depend on source availability or enablement.
            await self.recover()
            wall = int(self.wall_time())
            changed_clock = (self._last_wall is not None and self._last_poll is not None
                             and abs((wall - self._last_wall) - (started - self._last_poll)) > 2)
            gap = self._last_poll is not None and started - self._last_poll > 1.5 * policy.poll_seconds
            self._last_poll, self._last_wall = started, wall
            if gap or changed_clock:
                await self._reset()
            if not policy.enabled:
                await self._reset()
                self._signature = None
                self._health = "disabled"
                return
            if not force and started < self._source_due:
                return
            self._checked_at = wall
            try:
                panel_config = repr(self.cfg.view().get("3xui"))
                async with self.db.connection() as conn:
                    rows = await conn.rows(
                        "SELECT u.username, u.account_id, d.id, d.panel_email, d.generation, s.strikes, s.last_violation_at "
                        "FROM users u JOIN devices d USING(account_id) JOIN account_security s USING(account_id) "
                        "WHERE d.state = 'active' AND s.active_ban_id IS NULL ORDER BY d.id LIMIT ?", (_MAX_EPISODES + 1,))
                if len(rows) > _MAX_EPISODES or not self.panels or len({p.name for p in self.panels}) != len(self.panels):
                    raise ValueError("Unknown security coverage") from None
                targets = [_Target(str(r["username"]), str(r["account_id"]), str(r["id"]), str(r["panel_email"]),
                                   int(r["generation"]), (int(r["strikes"]), r["last_violation_at"])) for r in rows]
                samples = await self.devices.panel_svc.map_panels(self.panels, self._read_panel, work="background")
                if policy != SecurityPolicy.parse(self.cfg.view().get("anti_sharing", {})) or panel_config != repr(self.cfg.view().get("3xui")):
                    raise ValueError("Security configuration changed during poll") from None
                conflicts, coverage = await self.res.offloads.rendering.run(self._evaluate, samples, {t.email for t in targets}, wall)
                signature = hashlib.sha256(repr((policy, self.cfg.view().get("3xui"),
                    [(p.name, p.base_url, p.mode, p.inbounds_list, p == self.whitelist_panel) for p in self.panels],
                    coverage, [sample[2] for sample in samples])).encode()).hexdigest()
                if self.monotonic() - started > policy.poll_seconds:
                    raise ValueError("Security poll exceeded interval") from None
            except Exception:
                self._health = "degraded"
                await self._reset()
                self._signature = None
                self._failures = min(self._failures + 1, 4)
                self._source_due = started + min(300, policy.poll_seconds * 2**self._failures)
                self.audit.count("degraded_polls")
                return
            self._failures = 0
            self._source_due = 0
            if signature != self._signature:
                await self._reset()
                self._signature = signature
            self._health = "heuristic"
            self.audit.count("valid_polls")
            current = {t.device_id: t for t in targets if conflicts[t.email]}
            for device_id, previous in list(self._episodes.items()):
                if current.get(device_id) != previous.target:
                    del self._episodes[device_id]
                    await self._event(previous.target.account_id, "conflict_clear", previous.incident)
            completed: set[str] = set()
            for target in current.values():
                if target.account_id in completed:
                    continue
                episode = self._episodes.get(target.device_id)
                if episode is None:
                    episode = _Episode(target, uuid.uuid4().hex, started)
                    self._episodes[target.device_id] = episode
                    await self._event(target.account_id, "conflict_start", episode.incident, target.device_id)
                elif started - episode.started >= policy.conflict_seconds:
                    await self._ban(target.username, episode, policy, wall)
                    completed.add(target.account_id)

    @staticmethod
    def _evaluate(samples: list[tuple[object, object, object]], targets: set[str], now: int) -> tuple[dict[str, bool], list[tuple[str, ...]]]:
        conflicts, _ = parse_node_conflicts([sample[0] for sample in samples], targets, now=now)
        coverage = [source_coverage(sample[0], sample[1], now=now) for sample in samples]
        return conflicts, coverage

    @user_mutation
    async def _ban(self, username: str, episode: _Episode, policy: SecurityPolicy, now: int) -> None:
        target = episode.target
        if (policy != SecurityPolicy.parse(self.cfg.view().get("anti_sharing", {}))
                or self._last_poll is None or self.monotonic() - self._last_poll > policy.poll_seconds):
            self._episodes.pop(target.device_id, None)
            return
        async with self.db.transaction(immediate=True) as conn:
            row = await conn.row(
                "SELECT s.* FROM users u JOIN account_security s USING(account_id) JOIN devices d USING(account_id) "
                "WHERE u.username = ? AND u.account_id = ? AND d.id = ? AND d.generation = ? AND d.state = 'active'",
                (username, target.account_id, target.device_id, target.generation))
            if (row is None or row["active_ban_id"] is not None
                    or (row["strikes"], row["last_violation_at"]) != target.revision):
                self._episodes.pop(target.device_id, None)
                return
            strikes = int(row["strikes"])
            if row["last_violation_at"] is None or now - int(row["last_violation_at"]) >= policy.strike_reset_seconds:
                strikes = 0
            strikes = min(strikes + 1, 2**63 - 1)
            await conn.execute(
                "UPDATE account_security SET active_ban_id = ?, ban_started_at = ?, ban_expires_at = ?, "
                "strikes = ?, last_violation_at = ?, reason = 'heuristic_sharing', offending_device_id = ?, incident_id = ? "
                "WHERE account_id = ?", (episode.incident, now, now + policy.ban_seconds(strikes), strikes, now,
                                          target.device_id, episode.incident, target.account_id))
            await self._pending(conn, username)
            inserted = await record_security_event(conn, target.account_id, "ban", incident_id=episode.incident)
        self._episodes = {key: item for key, item in self._episodes.items() if item.target.account_id != target.account_id}
        self._ban_deadlines[target.account_id] = (episode.incident, self.monotonic() + policy.ban_seconds(strikes))
        if inserted:
            await self._audit("ban", episode.incident)
        await self._reconcile(username)

    @staticmethod
    async def _pending(conn: Connection, username: str) -> None:
        await conn.execute("INSERT INTO app_metadata(key, value) VALUES (?, 'enabled') "
                           "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (f"user_sync_pending:{username}",))

    async def _reconcile(self, username: str) -> None:
        try:
            self.require_panels()
            await self.devices.reconcile_user(username)
        except Exception:
            self.log.warning("security access reconciliation pending")

    async def recover(self) -> None:
        policy = SecurityPolicy.parse(self.cfg.view().get("anti_sharing", {}))
        async with self.db.connection() as conn:
            rows = await conn.rows(
                "SELECT u.username, u.account_id FROM users u JOIN account_security s USING(account_id) "
                "WHERE s.active_ban_id IS NOT NULL OR (s.strikes > 0 AND s.last_violation_at <= ?) "
                "OR EXISTS (SELECT 1 FROM app_metadata WHERE key = 'user_sync_pending:' || u.username)",
                (int(self.wall_time()) - policy.strike_reset_seconds,))
        for row in rows:
            await self._recover_user(str(row["username"]), str(row["account_id"]))
        live = {str(row["account_id"]) for row in rows}
        self._ban_deadlines = {key: value for key, value in self._ban_deadlines.items() if key in live}

    @user_mutation
    async def _recover_user(self, username: str, account_id: str) -> None:
        incident: str | None = None
        async with self.db.transaction(immediate=True) as conn:
            row = await conn.row(
                "SELECT s.* FROM account_security s JOIN users u USING(account_id) WHERE s.account_id = ? AND u.username = ?",
                (account_id, username),
            )
            if row is None:
                return
            active = row["active_ban_id"]
            if active is not None:
                previous = self._ban_deadlines.get(account_id)
                if previous is None or previous[0] != active:
                    self._ban_deadlines[account_id] = (str(active), self.monotonic() + max(0, int(row["ban_expires_at"]) - int(self.wall_time())))
            policy = SecurityPolicy.parse(self.cfg.view().get("anti_sharing", {}))
            if (row["last_violation_at"] is not None
                    and int(row["last_violation_at"]) <= int(self.wall_time()) - policy.strike_reset_seconds
                    and (active is None or self.monotonic() >= self._ban_deadlines[account_id][1])):
                await conn.execute("UPDATE account_security SET strikes = 0 WHERE account_id = ?", (account_id,))
            if (active is not None and int(row["ban_expires_at"]) <= int(self.wall_time())
                    and self.monotonic() >= self._ban_deadlines[account_id][1]):
                incident = str(row["incident_id"] or uuid.uuid4().hex)
                await conn.execute(
                    "UPDATE account_security SET active_ban_id = NULL, ban_started_at = NULL, ban_expires_at = NULL, "
                    "reason = NULL, offending_device_id = NULL, incident_id = NULL WHERE account_id = ?", (account_id,))
                await self._pending(conn, username)
                await record_security_event(conn, account_id, "unban", incident_id=incident)
        if incident is not None:
            self._ban_deadlines.pop(account_id, None)
            await self._audit("unban", incident)
        # Also reapply an active ban on startup/newly reachable or reconfigured panels.
        await self._reconcile(username)
