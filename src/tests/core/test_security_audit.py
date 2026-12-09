from __future__ import annotations

import asyncio
import traceback
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock

import pytest

import core.services.security_audit as security
import core.services.security_observations as observations
from bwatch.watch import BWatch
from core.services.security_audit import (
    DetectionCount,
    SecurityEvent,
    record_security_event,
    security_notice,
)
from core.services.security_observations import SecurityObservations
from errors import CommittedAuditError, PanelRejectedError, PanelUnavailableError
from session import FakePanelTransport, PanelResponse, XUiSession
from tests.core.test_device_service import seed_devices

if TYPE_CHECKING:
    from core import Subscription
    from db import Database

__all__: list[str] = []

pytestmark = pytest.mark.asyncio


async def test_overrides_record_only_fixed_credential_free_events(
    database: Database, subscription: Subscription,
) -> None:
    await seed_devices(database)
    async with database.transaction(immediate=True) as conn:
        await conn.execute("UPDATE account_security SET active_ban_id='ban', ban_started_at=1, ban_expires_at=2, strikes=3 WHERE account_id='account-alice'")
    await subscription.device_svc.clear_strikes("alice")
    await subscription.device_svc.lift_ban("alice")
    await subscription.device_svc.lift_ban("alice")
    async with database.connection() as conn:
        events = [dict(row) for row in await conn.rows("SELECT * FROM security_events ORDER BY rowid")]
    assert [event["kind"] for event in events] == ["strikes_clear", "ban_lift"]
    assert all(len(str(event["incident_id"])) == 32 for event in events)
    assert "secret" not in str(events)


async def test_device_and_override_audits_exclude_credentials_and_labels(
    database: Database, subscription: Subscription, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await seed_devices(database)
    async with database.transaction(immediate=True) as conn:
        await conn.execute("UPDATE account_security SET active_ban_id='ban', ban_started_at=1, ban_expires_at=2, strikes=3 WHERE account_id='account-alice'")
    audit = AsyncMock()
    monkeypatch.setattr(subscription.audit_svc, "audit", audit)
    await subscription.device_svc.rename_device("alice", "device-alice", "private label")
    await subscription.device_svc.set_device_limit("alice", 2)
    await subscription.device_svc.clear_strikes("alice")
    await subscription.device_svc.lift_ban("alice")
    assert [call.kwargs["name"] for call in audit.await_args_list] == [
        "device_rename", "device_limit_update", "security_strikes_clear", "security_ban_lift",
    ]
    recorded = str(audit.await_args_list)
    for value in ("secret-token", "secret-uuid", "panel-alice", "private label"):
        assert value not in recorded


async def test_events_reject_untrusted_payload_and_roll_back(
    database: Database,
) -> None:
    await seed_devices(database)
    async with database.transaction(immediate=True) as conn:
        with pytest.raises(ValueError, match="Invalid security event kind"):
            await record_security_event(conn, "account-alice", cast(SecurityEvent, "203.0.113.1"))
        with pytest.raises(ValueError, match="Invalid security incident identifier"):
            await record_security_event(conn, "account-alice", "ban", incident_id="secret-token")

    async def rolled_back() -> None:
        async with database.transaction(immediate=True) as conn:
            await record_security_event(conn, "account-alice", "ban")
            raise RuntimeError("rollback")

    with pytest.raises(RuntimeError, match="rollback"):
        await rolled_back()
    async with database.connection() as conn:
        assert not await conn.rows("SELECT * FROM security_events")


async def test_event_retention_boundary_and_restart_prune(
    database: Database, subscription: Subscription, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await seed_devices(database)
    now = 10000000
    monkeypatch.setattr(security, "time", SimpleNamespace(time=lambda: now, monotonic=lambda: 0.0))
    cutoff = now - 90 * 86400 + 3600
    async with database.transaction(immediate=True) as conn:
        for index, timestamp in enumerate((cutoff - 1, cutoff, cutoff + 1)):
            await conn.execute("INSERT INTO security_events VALUES (?, 'account-alice', 'incident', 'ban', ?)", (str(index), timestamp))
    # Startup performs the sweep even with scheduled background work disabled.
    subscription._started = False
    await subscription.start()
    async with database.connection() as conn:
        assert [row[0] for row in await conn.rows("SELECT id FROM security_events")] == ["2"]
    assert (await subscription.device_svc.security_status("alice"))["strikes"] == 0


async def test_override_rolls_back_if_event_write_fails(
    database: Database, subscription: Subscription, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await seed_devices(database)
    async with database.transaction(immediate=True) as conn:
        await conn.execute("UPDATE account_security SET strikes=3 WHERE account_id='account-alice'")
    monkeypatch.setattr("core.services.device.record_security_event", AsyncMock(side_effect=OSError("write failed")))
    with pytest.raises(OSError, match="write failed"):
        await subscription.device_svc.clear_strikes("alice")
    assert (await subscription.device_svc.security_status("alice"))["strikes"] == 3


async def test_summary_retains_concurrent_counts_and_saturates(
    subscription: Subscription, monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = subscription.security_audit
    service._counts["valid_polls"] = 2**31 - 1
    service.count("valid_polls")
    assert service._counts["valid_polls"] == 2**31 - 1
    entered, release = asyncio.Event(), asyncio.Event()

    async def write(**_kwargs: object) -> None:
        entered.set()
        await release.wait()

    monkeypatch.setattr(subscription.audit_svc, "audit", write)
    task = asyncio.create_task(service.flush())
    await entered.wait()
    service.count("bans")
    release.set()
    await task
    assert service._counts["valid_polls"] == 0
    assert service._counts["bans"] == 1


async def test_summary_rate_limit_fixed_storage_and_failed_retry(
    database: Database, subscription: Subscription, monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = subscription.security_audit
    clock = SimpleNamespace(wall=1000, mono=10.0)
    monkeypatch.setattr(security, "time", SimpleNamespace(time=lambda: clock.wall, monotonic=lambda: clock.mono))
    service._started_at = 1000
    audit = AsyncMock(side_effect=[OSError("secret-token 203.0.113.1"), None, None])
    monkeypatch.setattr(subscription.audit_svc, "audit", audit)
    for _ in range(10000):
        service.count("degraded_polls")
    with pytest.raises(ValueError, match="Invalid detection counter"):
        service.count(cast(DetectionCount, "203.0.113.1"))
    with pytest.raises(OSError, match="secret-token"):
        await service.flush()
    await service.flush()
    assert audit.await_count == 1
    service.count("bans")
    clock.mono += 300
    clock.wall += 300
    await asyncio.gather(service.flush(), service.flush())
    assert audit.await_count == 2
    assert audit.await_args is not None
    info = audit.await_args.kwargs["info"]
    assert info["degraded_polls"] == 10000
    assert info["bans"] == 1
    assert "secret" not in str(info)
    assert "203.0.113.1" not in str(info)
    clock.mono += 300
    await service.flush()
    assert audit.await_count == 2


async def test_background_failures_do_not_log_untrusted_errors(
    database: Database, subscription: Subscription, monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    watcher = BWatch(subscription.res.cfg, database, subscription, scheduled=False)
    monkeypatch.setattr(subscription.security_audit, "flush", AsyncMock(side_effect=RuntimeError("token-secret 203.0.113.1")))
    monkeypatch.setattr(subscription.security_audit, "prune", AsyncMock(side_effect=RuntimeError("token-secret 203.0.113.1")))
    await watcher.flush_security_summary()
    await watcher.prune_security_events()
    output = capfd.readouterr().err
    assert "security summary audit failed" in output
    assert "security event pruning failed" in output
    assert "token-secret" not in output
    assert "203.0.113.1" not in output
    await watcher.close()


async def test_committed_audit_failure_hides_store_exception_chain(
    subscription: Subscription, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(subscription.audit_svc, "audit", AsyncMock(side_effect=OSError("token-secret 203.0.113.1")))
    with pytest.raises(CommittedAuditError) as caught:
        await subscription.audit_svc.audit_committed(name="security_ban_lift")
    rendered = "".join(traceback.format_exception(caught.value))
    assert "token-secret" not in rendered
    assert "203.0.113.1" not in rendered


@pytest.mark.parametrize("kind", ["conflict_start", "conflict_clear", "ban", "unban", "delivery_failure"])
async def test_transition_contract_deduplicates_and_audits_without_payloads(
    database: Database, subscription: Subscription, monkeypatch: pytest.MonkeyPatch,
    kind: SecurityEvent,
) -> None:
    await seed_devices(database)
    incident_id = "a" * 32
    audit = AsyncMock()
    monkeypatch.setattr(subscription.audit_svc, "audit", audit)
    for _ in range(3):
        async with database.transaction(immediate=True) as conn:
            inserted = await record_security_event(conn, "account-alice", kind, incident_id=incident_id)
        if inserted:
            await subscription.security_audit.transition_committed(kind, incident_id)
    audit.assert_awaited_once_with(name="security_transition", info={"kind": kind, "incident_id": incident_id})
    notice = security_notice(kind, incident_id)
    assert incident_id in notice
    assert "203.0.113" not in notice
    assert "secret" not in notice
    async with database.connection() as conn:
        assert len(await conn.rows("SELECT * FROM security_events")) == 1


async def test_transition_audit_failure_preserves_event(
    database: Database, subscription: Subscription, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await seed_devices(database)
    incident_id = "b" * 32
    async with database.transaction(immediate=True) as conn:
        assert await record_security_event(conn, "account-alice", "ban", incident_id=incident_id)
    monkeypatch.setattr(subscription.audit_svc, "audit", AsyncMock(side_effect=OSError("secret 203.0.113.1")))
    with pytest.raises(CommittedAuditError):
        await subscription.security_audit.transition_committed("ban", incident_id)
    async with database.transaction(immediate=True) as conn:
        assert not await record_security_event(conn, "account-alice", "ban", incident_id=incident_id)


async def test_observation_bounds_retention_and_safe_repr(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(observations, "time", SimpleNamespace(monotonic=lambda: clock.now, time=lambda: clock.now))
    store = SecurityObservations()
    assert store.put("device", ["203.0.113.1", "2001:db8::1"])
    assert store.get("device") == frozenset({"203.0.113.1", "2001:db8::1"})
    assert "203.0.113.1" not in repr(store)
    clock.now = 23 * 3600 - 1
    assert store.get("device") is not None
    clock.now += 1
    assert store.get("device") is None
    for index in range(1024):
        assert store.put(str(index), ["203.0.113.1"])
    assert not store.put("overflow", ["203.0.113.2"])
    assert not store.put("0", ["203.0.113.1"] * 33)
    assert store.get("0") is None
    assert not store.put("1", ["token-secret"])
    assert store.get("1") is None
    assert store.put("empty", [])
    assert store.get("empty") == frozenset()
    store.clear()
    assert store.get("empty") is None
    assert SecurityObservations().get("device") is None


async def test_observation_scheduled_expiry_and_shutdown(
    database: Database, subscription: Subscription, monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(observations, "time", SimpleNamespace(monotonic=lambda: clock.now, time=lambda: clock.now))
    store = subscription.security_observations
    assert store.put("device", ["203.0.113.1"])
    clock.now = 24 * 3600
    watcher = BWatch(subscription.res.cfg, database, subscription, scheduled=False)
    await watcher.prune_security_events()
    assert not store._snapshots
    assert store.put("device", ["203.0.113.1"])
    await watcher.close()
    await subscription.close()
    assert not store._snapshots


async def test_alert_and_audit_boundaries_reject_untrusted_values(subscription: Subscription) -> None:
    with pytest.raises(ValueError, match="Invalid security incident identifier"):
        security_notice("ban", "203.0.113.1 token-secret")
    with pytest.raises(ValueError, match="Invalid security event kind"):
        security_notice(cast(SecurityEvent, "token-secret"), "a" * 32)
    with pytest.raises(ValueError, match="Invalid security incident identifier"):
        await subscription.security_audit.transition_committed("ban", "203.0.113.1 token-secret")


@pytest.mark.parametrize("suspend", [False, True])
async def test_observation_expiry_handles_suspend_and_clock_changes(
    monkeypatch: pytest.MonkeyPatch, suspend: bool,
) -> None:
    clock = SimpleNamespace(wall=100000.0, mono=100000.0)
    monkeypatch.setattr(observations, "time", SimpleNamespace(monotonic=lambda: clock.mono, time=lambda: clock.wall))
    store = SecurityObservations()
    assert store.put("device", ["203.0.113.1"])
    if suspend:
        clock.wall += 24 * 3600
    else:
        clock.wall -= 86400
        clock.mono += 24 * 3600
    assert store.get("device") is None


async def test_panel_rejection_and_parse_errors_hide_response_payloads(
    subscription: Subscription, monkeypatch: pytest.MonkeyPatch,
) -> None:
    panel = XUiSession(name="test", address="localhost", port=2053, uri="/", api_token="private", transport=FakePanelTransport())
    response = PanelResponse.from_json({"success": False, "msg": "secret-token 203.0.113.1"})
    monkeypatch.setattr(panel, "get", AsyncMock(return_value=response))
    try:
        for operation in (subscription.panel_svc.get_client, subscription.panel_svc.client_traffic):
            with pytest.raises(PanelRejectedError) as caught:
                await operation(panel, "private-identity")
            assert "secret-token" not in "".join(traceback.format_exception(caught.value))
            assert "203.0.113.1" not in str(caught.value)
        for parse in (subscription.panel_svc._parse_clients, subscription.panel_svc._parse_traffic):
            with pytest.raises(PanelRejectedError) as rejected:
                parse(panel, response)
            assert "secret-token" not in str(rejected.value)
            malformed = PanelResponse.from_json({"success": True, "obj": ["secret-token 203.0.113.1"]})
            with pytest.raises(PanelUnavailableError) as invalid:
                parse(panel, malformed)
            assert "secret-token" not in "".join(traceback.format_exception(invalid.value))
            assert "203.0.113.1" not in "".join(traceback.format_exception(invalid.value))
    finally:
        await panel.close()
