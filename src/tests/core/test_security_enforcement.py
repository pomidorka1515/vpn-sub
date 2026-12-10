from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Unpack, cast
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from config import JsonValue
from config.security import SecurityPolicy
from core.services.security import SecurityService
from core.services.security_source import source_coverage
from errors import ValidationError
from session import FakePanelTransport, PanelResponse, XUiSession
from tests.support.panels import FakePanel, make_inbound
from tests.support.subscriptions import make_subscription

if TYPE_CHECKING:
    from core import Subscription
    from db import Database
    from session.transport import RequestKwargs

__all__: list[str] = []

pytestmark = pytest.mark.asyncio


@dataclass
class Clock:
    wall: int = 1800000000
    mono: float = 0

    def advance(self, seconds: int = 15) -> None:
        self.wall += seconds
        self.mono += seconds


@dataclass
class Harness:
    sub: Subscription
    main: FakePanel
    whitelist: FakePanel
    clock: Clock
    emails: list[str]
    addresses: list[str]
    bad: str = ""

    async def sample(self, panel: XUiSession) -> tuple[object, object, object]:
        if self.bad == "failed":
            raise TimeoutError
        rows: dict[str, object] = {}
        for index, email in enumerate(self.emails):
            # One address on each panel: only their union reveals the conflict.
            ips = self.addresses if panel.name == "main" else ["8.8.4.4"]
            rows[email] = [{"ip": ip, "timestamp": self.clock.wall - (121 if self.bad == "stale" else 0)} for ip in ips] if index == 0 else []
        payload: object = {"success": True, "obj": {"local": rows}}
        if self.bad == "malformed":
            payload = {"success": True, "obj": {"local": {self.emails[0]: ["secret"]}}}
        nodes: object = {"success": True, "obj": []}
        if self.bad == "missing":
            nodes = {"success": True, "obj": [{"guid": "missing", "parentGuid": "local", "enable": True, "status": "online", "lastHeartbeat": self.clock.wall}]}
        return payload, nodes, [1]

    async def poll(self, seconds: int = 15) -> None:
        self.clock.advance(seconds)
        await self.sub.security_svc.poll(force=True)

    async def window(self) -> None:
        for _ in range(12):
            await self.poll()


@pytest_asyncio.fixture
async def detector(database: Database, monkeypatch: pytest.MonkeyPatch) -> Harness:
    main = FakePanel(name="main", inbounds=[make_inbound(1)])
    whitelist = FakePanel(name="whitelist", inbounds=[make_inbound(2)])
    sub = await make_subscription(database, panels=[main], whitelist_panel=whitelist)
    document = sub.res.cfg.view()
    monkeypatch.setattr(sub.res.cfg, "view", lambda: document)
    await sub.business_svc.add_new_user("alice", "Alice", limit=1, wl_limit=1)
    await sub.device_svc.set_device_limit("alice", 0)
    await sub.device_svc.create_device("alice", "Laptop")
    async with database.connection() as conn:
        emails = [str(r[0]) for r in await conn.rows("SELECT panel_email FROM devices ORDER BY id")]
    clock = Clock()
    harness = Harness(sub, main, whitelist, clock, emails, ["8.8.8.8"])
    sub.security_svc.monotonic = lambda: clock.mono
    sub.security_svc.wall_time = lambda: clock.wall
    monkeypatch.setattr(sub.security_svc, "_read_panel", harness.sample)
    return harness


async def events(sub: Subscription) -> list[str]:
    async with sub.res.db.connection() as conn:
        return [str(row[0]) for row in await conn.rows("SELECT kind FROM security_events ORDER BY rowid")]


async def test_cross_panel_window_bans_all_slots_and_expires_once(detector: Harness) -> None:
    h = detector
    await h.poll()
    assert await events(h.sub) == ["conflict_start"]
    await h.window()
    state = await h.sub.device_svc.security_status("alice")
    assert state["banned"] is True
    assert state["strikes"] == 1
    assert state["ban_expires_at"] == h.clock.wall + 3600
    assert state["detection_status"] == "heuristic"
    assert all(not c.enable for p in (h.main, h.whitelist) for c in p.clients)
    async with h.sub.res.db.connection() as conn:
        token = await conn.row("SELECT token FROM devices LIMIT 1")
    assert token is not None
    assert await h.sub.res.db.user_by_token(str(token[0])) is None
    await h.poll()
    assert await events(h.sub) == ["conflict_start", "ban"]
    # Disabling the detector cannot lift early, but does not stop expiry.
    h.sub.res.cfg.view()["anti_sharing"] = {"enabled": False}
    await h.poll(3600)
    assert (await h.sub.device_svc.security_status("alice"))["banned"] is False
    assert all(c.enable for p in (h.main, h.whitelist) for c in p.clients)
    await h.poll()
    assert await events(h.sub) == ["conflict_start", "ban", "unban"]


@pytest.mark.parametrize("bad", ["failed", "stale", "malformed", "missing", "gap", "clock", "config", "restart", "generation"])
async def test_uncertainty_requires_new_full_window(detector: Harness, bad: str, monkeypatch: pytest.MonkeyPatch) -> None:
    h = detector
    await h.poll()
    for _ in range(11):
        await h.poll()
    if bad == "gap":
        await h.poll(31)
    elif bad == "clock":
        h.clock.wall -= 60
        await h.poll()
    elif bad == "config":
        h.sub.res.cfg.view()["anti_sharing"] = {"multiplier": 3}
        await h.poll()
    elif bad == "restart":
        service = SecurityService(h.sub.res, h.sub.device_svc, h.sub.security_audit)
        service.monotonic = lambda: h.clock.mono
        service.wall_time = lambda: h.clock.wall
        monkeypatch.setattr(service, "_read_panel", h.sample)
        h.sub.security_svc = service
        h.sub.device_svc.detection_status = service.status
        await h.poll()
    elif bad == "generation":
        async with h.sub.res.db.transaction(immediate=True) as conn:
            await conn.execute("UPDATE devices SET generation = generation + 1")
        await h.poll()
    else:
        h.bad = bad
        await h.poll()
        assert h.sub.security_svc.status()["detection_status"] == "degraded"
        h.bad = ""
        await h.poll()
    assert not (await h.sub.device_svc.security_status("alice"))["banned"]
    for _ in range(11):
        await h.poll()
    assert not (await h.sub.device_svc.security_status("alice"))["banned"]
    await h.poll()
    assert (await h.sub.device_svc.security_status("alice"))["banned"]


async def test_clear_conflict_and_no_cross_slot_conflation(detector: Harness) -> None:
    h = detector
    # Same address on both panels is one source, even with multiple slots.
    h.addresses = ["::ffff:8.8.4.4"]
    await h.poll()
    await h.window()
    assert await events(h.sub) == []
    h.addresses = ["1.1.1.1"]
    await h.poll()
    h.addresses = ["8.8.4.4"]
    await h.poll()
    assert await events(h.sub) == ["conflict_start", "conflict_clear"]


async def test_ipv6_same_prefix_and_mixed_family_do_not_ban(detector: Harness) -> None:
    h = detector
    h.addresses = ["2001:4860:4860:1::1", "2001:4860:4860:1::2"]
    await h.poll()
    await h.window()
    assert await events(h.sub) == []
    assert not (await h.sub.device_svc.security_status("alice"))["banned"]
    h.addresses.append("2001:4860:4860:2::1")
    await h.poll()
    await h.window()
    assert (await h.sub.device_svc.security_status("alice"))["banned"]


async def test_escalation_overrides_and_new_full_window(detector: Harness) -> None:
    h = detector
    await h.poll()
    await h.window()
    await h.sub.device_svc.lift_ban("alice")
    assert (await h.sub.device_svc.security_status("alice"))["strikes"] == 1
    await h.poll()
    for _ in range(11):
        await h.poll()
    assert not (await h.sub.device_svc.security_status("alice"))["banned"]
    await h.poll()
    status = await h.sub.device_svc.security_status("alice")
    assert status["strikes"] == 2
    assert status["ban_expires_at"] == h.clock.wall + 7200
    await h.sub.device_svc.clear_strikes("alice")
    assert (await h.sub.device_svc.security_status("alice"))["banned"]


@pytest.mark.parametrize("reason", ["admin", "quota", "expiry"])
async def test_expiry_preserves_independent_restrictions(detector: Harness, reason: str) -> None:
    h = detector
    await h.poll()
    await h.window()
    if reason == "admin":
        await h.sub.business_svc.update_user("alice", enable=False, wl_enable=False)
    elif reason == "quota":
        await h.sub.business_svc.edit_user("alice", used=10**9, wl_used=10**9)
    else:
        await h.sub.business_svc.edit_user("alice", timee=1)
    h.bad = "failed"
    await h.poll(3600)
    assert not (await h.sub.device_svc.security_status("alice"))["banned"]
    assert all(not c.enable for c in h.main.clients)
    assert all(c.enable == (reason == "expiry") for c in h.whitelist.clients)


async def test_partial_enforcement_retry_and_audit_failure_do_not_repeat_strike(detector: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    h = detector
    await h.poll()
    h.sub.panels[1].dead = True
    monkeypatch.setattr(h.sub.security_audit, "transition_committed", AsyncMock(side_effect=RuntimeError("private payload")))
    await h.window()
    status = await h.sub.device_svc.security_status("alice")
    assert status["banned"]
    assert status["reconciliation_pending"]
    assert all(not c.enable for c in h.main.clients)
    h.sub.panels[1].dead = False
    await h.poll()
    status = await h.sub.device_svc.security_status("alice")
    assert not status["reconciliation_pending"]
    assert status["strikes"] == 1
    assert await events(h.sub) == ["conflict_start", "ban"]
    async with h.sub.res.db.connection() as conn:
        rows = await conn.rows("SELECT * FROM security_events")
        notices = await conn.rows("SELECT value FROM app_metadata WHERE key LIKE 'security_notice:%'")
    serialized = repr([dict(r) for r in rows]) + repr([json.loads(r[0]) for r in notices])
    assert "8.8." not in serialized
    assert "secret" not in serialized


@pytest.mark.parametrize("policy", [{"enabled": 1}, {"poll_seconds": True}, {"poll_seconds": 0},
    {"conflict_seconds": 30, "poll_seconds": 60}, {"conflict_seconds": 120}, {"initial_ban_seconds": 90000},
    {"strike_reset_seconds": 60}, {"multiplier": 11}, {"unknown": 1}])
async def test_invalid_policy(policy: dict[str, JsonValue]) -> None:
    with pytest.raises(ValidationError):
        SecurityPolicy.parse(policy)


async def test_capped_escalation_is_bounded() -> None:
    assert SecurityPolicy.parse({}).conflict_seconds == 180
    assert SecurityPolicy.parse({"conflict_seconds": 121, "poll_seconds": 60}).conflict_seconds == 121
    assert [SecurityPolicy().ban_seconds(strike) for strike in range(1, 8)] == [
        3600, 7200, 14400, 28800, 57600, 86400, 86400,
    ]
    assert SecurityPolicy().ban_seconds(2**63 - 1) == 86400
    assert SecurityPolicy(multiplier=1).ban_seconds(2**63 - 1) == 3600


async def test_idle_sources_are_unknown_not_empty_success() -> None:
    with pytest.raises(ValueError, match="coverage"):
        source_coverage({"obj": {}}, {"success": True, "obj": []}, now=1000)


async def test_restart_recovers_durable_ban_without_source_or_repeat_strike(detector: Harness) -> None:
    h = detector
    await h.poll()
    await h.window()
    service = SecurityService(h.sub.res, h.sub.device_svc, h.sub.security_audit)
    service.wall_time = lambda: h.clock.wall
    service.monotonic = lambda: h.clock.mono
    await service.recover()
    assert (await h.sub.device_svc.security_status("alice"))["strikes"] == 1
    h.clock.advance(3600)
    await service.recover()
    await service.recover()
    assert await events(h.sub) == ["conflict_start", "ban", "unban"]
    assert all(c.enable for p in (h.main, h.whitelist) for c in p.clients)


async def test_wall_clock_jump_does_not_expire_live_ban_early(detector: Harness) -> None:
    h = detector
    await h.poll()
    await h.window()
    h.clock.wall += 3600
    await h.poll()
    assert (await h.sub.device_svc.security_status("alice"))["banned"]
    h.clock.mono += 3600
    await h.poll()
    assert not (await h.sub.device_svc.security_status("alice"))["banned"]


async def test_idle_strikes_reset_durably_and_next_violation_starts_at_one(detector: Harness) -> None:
    h = detector
    await h.poll()
    await h.window()
    await h.sub.device_svc.lift_ban("alice")
    h.clock.advance(30 * 86400)
    await h.sub.security_svc.recover()
    assert (await h.sub.device_svc.security_status("alice"))["strikes"] == 0
    await h.poll()
    await h.window()
    assert (await h.sub.device_svc.security_status("alice"))["strikes"] == 1


async def test_inflight_rotation_rejects_old_generation_violation(detector: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    h = detector
    await h.poll()
    for _ in range(11):
        await h.poll()

    async def rotated(panel: XUiSession) -> tuple[object, object, object]:
        async with h.sub.res.db.transaction(immediate=True) as conn:
            await conn.execute("UPDATE devices SET generation = generation + 1")
        return await h.sample(panel)

    monkeypatch.setattr(h.sub.security_svc, "_read_panel", rotated)
    await h.poll()
    assert not (await h.sub.device_svc.security_status("alice"))["banned"]
    monkeypatch.setattr(h.sub.security_svc, "_read_panel", h.sample)
    await h.poll()
    await h.window()
    assert (await h.sub.device_svc.security_status("alice"))["banned"]


@pytest.mark.parametrize("change", ["offline", "heartbeat", "future", "duplicate", "parent", "empty"])
async def test_detectable_node_coverage_failures(change: str) -> None:
    now = 1000
    node: dict[str, object] = {"guid": "remote", "enable": True, "status": "online", "lastHeartbeat": now}
    if change == "offline":
        node["status"] = "offline"
    elif change == "heartbeat":
        node["lastHeartbeat"] = now - 121
    elif change == "future":
        node["lastHeartbeat"] = now + 1
    elif change == "parent":
        node["parentGuid"] = "missing-parent"
    sources: dict[str, object] = {"remote": {"email": [{"ip": "8.8.8.8", "timestamp": now}]}}
    if change == "empty":
        sources = {"remote": {}}
    with pytest.raises(ValueError, match="coverage"):
        source_coverage({"obj": sources}, {"success": True, "obj": [node, node] if change == "duplicate" else [node]}, now=now)


async def test_batch_source_reads_use_supported_routes_and_bounded_bodies(detector: Harness) -> None:
    transport = FakePanelTransport(
        PanelResponse.from_json({"success": True, "obj": {"local": {}}}),
        PanelResponse.from_json({"success": True, "obj": []}),
        PanelResponse.from_json({"success": True, "obj": [{"id": 1, "enable": True, "protocol": "vless"}]}),
    )
    panel = XUiSession(name="source", address="127.0.0.1", port=8080, uri="", api_token="test", transport=transport)
    await panel.start()
    try:
        await SecurityService._read_panel(detector.sub.security_svc, panel)
        assert [(method, url.split("/api/")[1]) for method, url, _ in transport.calls] == [
            ("POST", "clients/clientIpsByGuid"), ("GET", "nodes/list"), ("GET", "inbounds/list"),
        ]
        assert all(kwargs.get("max_response_bytes", 0) > 0 for _, _, kwargs in transport.calls)
    finally:
        await panel.close()


async def test_different_slots_using_different_ips_are_not_a_conflict(detector: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    h = detector

    async def separate(_panel: XUiSession) -> tuple[object, object, object]:
        return ({"success": True, "obj": {"local": {
            email: [{"ip": ip, "timestamp": h.clock.wall}]
            for email, ip in zip(h.emails, ["8.8.8.8", "8.8.4.4"], strict=True)
        }}}, {"success": True, "obj": []}, [1])

    monkeypatch.setattr(h.sub.security_svc, "_read_panel", separate)
    await h.poll()
    await h.window()
    assert await events(h.sub) == []


async def test_conflicting_address_pair_can_change_during_window(detector: Harness) -> None:
    h = detector
    await h.poll()
    for index in range(20):
        h.addresses = ["1.1.1.1" if index % 2 else "8.8.8.8"]
        await h.poll()
    assert (await h.sub.device_svc.security_status("alice"))["banned"]
    assert await events(h.sub) == ["conflict_start", "ban"]


async def test_source_backoff_does_not_delay_ban_expiry(detector: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    h = detector
    await h.poll()
    await h.window()
    h.bad = "failed"
    sample = AsyncMock(side_effect=h.sample)
    monkeypatch.setattr(h.sub.security_svc, "_read_panel", sample)
    # First failed read schedules a 30-second source backoff.
    h.clock.advance()
    await h.sub.security_svc.poll()
    calls = sample.await_count
    h.clock.advance()
    await h.sub.security_svc.poll()
    assert sample.await_count == calls
    h.sub.security_svc._source_due = h.clock.mono + 10000
    h.clock.advance(3600)
    await h.sub.security_svc.poll()
    assert not (await h.sub.device_svc.security_status("alice"))["banned"]
    assert sample.await_count == calls


async def test_batch_poll_through_panel_adapter_enforces_and_recovers(detector: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    h = detector
    service = h.sub.security_svc

    def install(panel: XUiSession) -> None:
        original_get, original_post = panel.get, panel.post

        async def get(url: str, **kwargs: Unpack[RequestKwargs]) -> PanelResponse:
            if url == "panel/api/nodes/list":
                return PanelResponse.from_json({"success": True, "obj": []})
            return await original_get(url, **kwargs)

        async def post(url: str, **kwargs: Unpack[RequestKwargs]) -> PanelResponse:
            if url == "panel/api/clients/clientIpsByGuid":
                payload, _, _ = await h.sample(panel)
                return PanelResponse.from_json(cast(JsonValue, payload))
            return await original_post(url, **kwargs)

        monkeypatch.setattr(panel, "get", get)
        monkeypatch.setattr(panel, "post", post)

    async def read(panel: XUiSession) -> tuple[object, object, object]:
        return await SecurityService._read_panel(service, panel)

    for panel in h.sub.panels:
        install(panel)
    monkeypatch.setattr(service, "_read_panel", read)
    for panel in h.sub.panels:
        await read(panel)
    await h.poll()
    assert service.status()["detection_status"] == "heuristic"
    assert await events(h.sub) == ["conflict_start"]
    await h.window()
    assert (await h.sub.device_svc.security_status("alice"))["banned"]
    assert all(not c.enable for p in (h.main, h.whitelist) for c in p.clients)
    await h.poll(3600)
    assert not (await h.sub.device_svc.security_status("alice"))["banned"]
    assert all(c.enable for p in (h.main, h.whitelist) for c in p.clients)
