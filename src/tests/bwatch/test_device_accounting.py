from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

from bwatch.watch import BWatch
from errors import PanelUnavailableError
from notify import classify
from tests.support.panels import FakePanel, make_inbound
from tests.support.subscriptions import make_subscription

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Mapping

    from core import Subscription
    from custom_types import BandwidthInfo
    from db import Database
    from db.state import UsageBaselineKey, UsageBaselines

__all__: list[str] = []

type Accounting = tuple[Subscription, BWatch, list[FakePanel]]


@pytest_asyncio.fixture
async def accounting(database: Database) -> AsyncIterator[Accounting]:
    panels = [
        FakePanel(name="main", inbounds=[make_inbound(1), make_inbound(2)]),
        FakePanel(name="second", inbounds=[make_inbound(3)]),
        FakePanel(name="whitelist", inbounds=[make_inbound(4)]),
    ]
    sub = await make_subscription(database, panels=panels[:2], whitelist_panel=panels[2])
    await sub.business_svc.add_new_user("alice", "Alice", limit=1)
    await database.update_user("alice", wl_bw_limit=1)
    await sub.device_svc.set_device_limit("alice", 0)
    await sub.device_svc.create_device("alice", "Laptop")
    watch = BWatch(sub.res.cfg, database, sub, scheduled=False)
    await watch.start()
    try:
        yield sub, watch, panels
    finally:
        await watch.close()


async def set_counters(sub: Subscription, panel: FakePanel, totals: Mapping[str, int]) -> None:
    for index, client in enumerate(panel.clients):
        if client.uuid in totals:
            assert client.traffic is not None
            panel.clients[index] = replace(
                client, traffic=replace(client.traffic, up=totals[client.uuid], down=0)
            )
    await sub.panel_svc.invalidate_clients(panel)  # type: ignore[arg-type]


async def usage(database: Database) -> tuple[int, int]:
    user = await database.get_user("alice")
    assert user is not None
    return user["bw_used"], user["wl_used"]


@pytest.mark.asyncio
async def test_multiple_slots_panels_account_totals_and_no_inbound_duplicates(
    accounting: Accounting,
) -> None:
    sub, watch, panels = accounting
    devices = await sub.res.db.list_usage_devices()
    for index, panel in enumerate(panels, 1):
        await set_counters(sub, panel, {d["uuid"]: index * 100 for d in devices})
    await asyncio.gather(watch.bandwidth_check(), watch.bandwidth_check())
    assert await usage(sub.res.db) == (600, 600)
    assert (await sub.bandwidth_svc.bandwidth("alice")).total == 600
    assert (await sub.bandwidth_svc.all_traffic())["alice"].total == 600
    assert (await sub.bandwidth_svc.all_traffic(whitelist=True))["alice"].total == 600
    await sub.telegram_svc.set_telegram_user(42, "alice")
    for info in (
        await sub.business_svc.get_info("alice"),
        await sub.telegram_svc.get_info_telegram(42),
    ):
        assert info.bandwidth.total.total == 600
        assert info.bandwidth.wl_total.total == 600
        assert info.bandwidth.monthly == 600
        assert info.bandwidth.wl_monthly == 600
        assert not hasattr(info, "token")
        assert not hasattr(info, "uuid")
        assert not hasattr(info, "link")
    for device in devices:
        assert (
            await sub.bandwidth_svc.subscription_bandwidth(device["panel_email"], device["uuid"])
        ).total == 600
    _, saved = await sub.res.db.load_usage_baselines()
    assert len(saved) == 6
    assert {key[3] for key in saved} == {d["uuid"] for d in devices}


@pytest.mark.asyncio
async def test_distinct_upload_download_values_sum_all_devices_without_cross_account_leaks(
    accounting: Accounting,
) -> None:
    sub, watch, panels = accounting
    await sub.business_svc.add_new_user("bob", "Bob", limit=1)
    devices = await sub.res.db.list_usage_devices()
    owners = {d["uuid"]: d["username"] for d in devices}
    expected: dict[str, list[int]] = {"alice": [0, 0, 0, 0], "bob": [0, 0, 0, 0]}
    for panel_index, panel in enumerate(panels, 1):
        for slot_index, client in enumerate(tuple(panel.clients), 1):
            assert client.traffic is not None
            up, down = panel_index * 100 + slot_index * 7, panel_index * 11 + slot_index * 3
            panel.clients[slot_index - 1] = replace(
                client, traffic=replace(client.traffic, up=up, down=down)
            )
            offset = 2 if panel_index == 3 else 0
            expected[owners[client.uuid]][offset] += up
            expected[owners[client.uuid]][offset + 1] += down
        await sub.panel_svc.invalidate_clients(panel)  # type: ignore[arg-type]
    await watch.record_daily_snapshot()
    await watch.bandwidth_check()
    for whitelist in (False, True):
        totals = await sub.bandwidth_svc.all_traffic(whitelist=whitelist)
        offset = 2 if whitelist else 0
        for name in ("alice", "bob"):
            up, down = expected[name][offset : offset + 2]
            assert totals[name].upload == up
            assert totals[name].download == down
            assert totals[name].total == up + down
            assert await sub.bandwidth_svc.bandwidth(name, whitelist=whitelist) == totals[name]
    assert await usage(sub.res.db) == (sum(expected["alice"][:2]), sum(expected["alice"][2:]))
    await watch.bandwidth_check()
    assert await usage(sub.res.db) == (sum(expected["alice"][:2]), sum(expected["alice"][2:]))


@pytest.mark.asyncio
async def test_reset_and_missing_samples_are_independent_per_slot(accounting: Accounting) -> None:
    sub, watch, panels = accounting
    first, second = await sub.res.db.list_usage_devices()
    panel = panels[0]
    await set_counters(sub, panel, {first["uuid"]: 100, second["uuid"]: 200})
    await watch.bandwidth_check()
    assert await usage(sub.res.db) == (300, 0)
    await set_counters(sub, panel, {first["uuid"]: 10, second["uuid"]: 220})
    await watch.bandwidth_check()
    assert await usage(sub.res.db) == (320, 0)
    # A missing sample interrupts reset confirmation for only this slot.
    missing = next(c for c in panel.clients if c.uuid == first["uuid"])
    panel.clients.remove(missing)
    await sub.panel_svc.invalidate_clients(panel)  # type: ignore[arg-type]
    await watch.bandwidth_check()
    panel.clients.append(missing)
    await set_counters(sub, panel, {first["uuid"]: 15, second["uuid"]: 230})
    await watch.bandwidth_check()
    assert await usage(sub.res.db) == (330, 0)
    await set_counters(sub, panel, {first["uuid"]: 20, second["uuid"]: 240})
    await watch.bandwidth_check()
    assert await usage(sub.res.db) == (360, 0)
    await watch.bandwidth_check()
    assert await usage(sub.res.db) == (360, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["reset", "delete"])
async def test_retirement_settles_without_erasing_other_slot_or_history(
    accounting: Accounting, action: str
) -> None:
    sub, watch, panels = accounting
    first, second = await sub.res.db.list_usage_devices()
    await watch.record_daily_snapshot()
    for panel in panels:
        await set_counters(sub, panel, {first["uuid"]: 100, second["uuid"]: 200})
    await watch.bandwidth_check()
    for panel in panels:
        await set_counters(sub, panel, {first["uuid"]: 130, second["uuid"]: 220})
    if action == "reset":
        await sub.device_svc.reset_device("alice", first["id"])
    else:
        await sub.device_svc.delete_device("alice", first["id"])
    assert await usage(sub.res.db) == (660, 330)
    await asyncio.gather(watch.bandwidth_check(), watch.record_daily_snapshot())
    assert await usage(sub.res.db) == (700, 350)
    _, saved = await sub.res.db.load_usage_baselines()
    assert all(key[3] != first["uuid"] for key in saved)
    assert sum(value.total for key, value in saved.items() if key[3] == second["uuid"]) == 660
    rows = await sub.res.db.get_bandwidth_snapshots("alice", 0)
    assert sum(row["up"] for row in rows) == 700
    assert sum(row["wl_up"] for row in rows) == 350
    await watch.bandwidth_check()
    await watch.record_daily_snapshot()
    assert await usage(sub.res.db) == (700, 350)
    assert sum(row["up"] for row in await sub.res.db.get_bandwidth_snapshots("alice", 0)) == 700


@pytest.mark.asyncio
async def test_stale_poll_cannot_recharge_retired_generation(
    accounting: Accounting, monkeypatch: pytest.MonkeyPatch
) -> None:
    sub, watch, panels = accounting
    first, second = await sub.res.db.list_usage_devices()
    for panel in panels:
        await set_counters(sub, panel, {first["uuid"]: 100, second["uuid"]: 200})
    original = sub.bandwidth_svc.panel_traffic
    entered, release = asyncio.Event(), asyncio.Event()

    async def paused(
        whitelist: bool = False,
        *,
        work: str = "foreground",
        require_complete: bool = False,
        known: Mapping[str, str] | None = None,
    ) -> dict[str, dict[str, BandwidthInfo]]:
        rows = await original(
            whitelist, work="background", require_complete=require_complete, known=known
        )
        if not whitelist:
            entered.set()
            await release.wait()
        return rows

    monkeypatch.setattr(sub.bandwidth_svc, "panel_traffic", paused)
    task = asyncio.create_task(watch.bandwidth_check())
    await entered.wait()
    await sub.device_svc.reset_device("alice", first["id"])
    release.set()
    await task
    assert await usage(sub.res.db) == (200, 100)
    await watch.bandwidth_check()
    assert await usage(sub.res.db) == (600, 300)
    await watch.bandwidth_check()
    assert await usage(sub.res.db) == (600, 300)


@pytest.mark.asyncio
async def test_repeated_new_slots_and_resets_cannot_bypass_shared_quota(
    accounting: Accounting,
) -> None:
    sub, watch, panels = accounting
    first, second = await sub.res.db.list_usage_devices()
    await set_counters(sub, panels[0], {first["uuid"]: 600_000_000, second["uuid"]: 500_000_000})
    await watch.bandwidth_check()
    await watch.check()
    assert await usage(sub.res.db) == (1_100_000_000, 0)
    assert all(not c.enable for panel in panels[:2] for c in panel.clients)
    await sub.device_svc.reset_device("alice", first["id"])
    await sub.device_svc.delete_device("alice", second["id"])
    await sub.device_svc.create_device("alice", "New")
    await watch.bandwidth_check()
    assert await usage(sub.res.db) == (1_100_000_000, 0)
    assert all(not c.enable for panel in panels[:2] for c in panel.clients)
    assert all(c.enable for c in panels[2].clients)


@pytest.mark.asyncio
async def test_rollover_baselines_every_slot_then_retirement_charges_only_new_period(
    accounting: Accounting,
) -> None:
    sub, watch, panels = accounting
    devices = await sub.res.db.list_usage_devices()
    for panel in panels:
        await set_counters(sub, panel, {d["uuid"]: 100 for d in devices})
    await watch.bandwidth_check()
    await sub.res.db.set_metadata("last_reset_month", "2000-01")
    await sub.res.db.set_metadata("watcher_usage_month", "2000-01")
    await watch.bandwidth_check()
    assert await usage(sub.res.db) == (0, 0)
    for panel in panels:
        await set_counters(sub, panel, {d["uuid"]: 120 for d in devices})
    await sub.device_svc.reset_device("alice", devices[0]["id"])
    await watch.bandwidth_check()
    assert await usage(sub.res.db) == (80, 40)
    assert await sub.res.db.get_metadata("last_reset_month") == datetime.now(UTC).strftime("%Y-%m")


@pytest.mark.asyncio
async def test_unreachable_panel_keeps_baselines_and_catches_up(accounting: Accounting) -> None:
    sub, watch, panels = accounting
    devices = await sub.res.db.list_usage_devices()
    for panel in panels:
        await set_counters(sub, panel, {d["uuid"]: 100 for d in devices})
    await watch.bandwidth_check()
    panels[1]._get_error = OSError("unreachable")
    for panel in panels:
        await set_counters(sub, panel, {d["uuid"]: 120 for d in devices})
    await watch.bandwidth_check()
    assert await usage(sub.res.db) == (440, 240)
    with pytest.raises(PanelUnavailableError):
        await sub.bandwidth_svc.all_traffic()
    panels[1]._get_error = None
    sub.panel_svc._traffic_retry_at.pop(panels[1].name, None)
    await sub.panel_svc.invalidate_clients(panels[1])  # type: ignore[arg-type]
    await watch.bandwidth_check()
    assert await usage(sub.res.db) == (480, 240)


@pytest.mark.asyncio
async def test_snapshot_chunk_merge_preserves_other_account_checkpoint(
    accounting: Accounting,
) -> None:
    sub, _watch, _panels = accounting
    saved = {
        "version": 2,
        "counters": {"main": [["p", "bob", "b", 10, 0, 10]]},
        "sample_times": [["main", "p", "bob", "b", 100]],
    }
    await sub.res.db.set_metadata("watcher_snapshot_baselines", json.dumps(saved))
    stale = {
        "version": 2,
        "counters": {"main": [["p", "bob", "b", 0, 0, 0], ["p", "alice", "a", 20, 0, 20]]},
        "sample_times": [["main", "p", "bob", "b", 0], ["main", "p", "alice", "a", 200]],
    }
    await sub.res.db.add_bandwidth_snapshots(
        [], baselines=json.dumps(stale), baseline_names=["alice"]
    )
    merged = json.loads(await sub.res.db.get_metadata("watcher_snapshot_baselines") or "{}")
    assert merged["counters"]["main"][0] == ["p", "bob", "b", 10, 0, 10]
    assert merged["sample_times"][0] == ["main", "p", "bob", "b", 100]


@pytest.mark.asyncio
async def test_uncertain_commit_and_restart_do_not_recharge(
    accounting: Accounting, monkeypatch: pytest.MonkeyPatch
) -> None:
    sub, watch, panels = accounting
    devices = await sub.res.db.list_usage_devices()
    for panel in panels:
        await set_counters(sub, panel, {d["uuid"]: 100 for d in devices})
    original = sub.res.db.increment_usages

    async def lost_ack(
        updates: Mapping[str, tuple[int, int]],
        *,
        baselines: UsageBaselines | None = None,
        removed_baselines: set[UsageBaselineKey] | None = None,
        clear_baselines: bool = False,
        period: tuple[str, str] | None = None,
    ) -> None:
        await original(
            updates,
            baselines=baselines,
            removed_baselines=removed_baselines,
            clear_baselines=clear_baselines,
            period=period,
        )
        raise OSError("acknowledgement lost")

    monkeypatch.setattr(sub.res.db, "increment_usages", lost_ack)
    with pytest.raises(OSError, match="acknowledgement"):
        await watch.bandwidth_check()
    assert not watch._usage_ready
    monkeypatch.setattr(sub.res.db, "increment_usages", original)
    await watch.bandwidth_check()
    restarted = BWatch(sub.res.cfg, sub.res.db, sub, scheduled=False)
    try:
        await restarted.start()
        await restarted.bandwidth_check()
        assert await usage(sub.res.db) == (400, 200)
    finally:
        await restarted.close()


@pytest.mark.asyncio
async def test_new_and_rotated_slots_record_first_interval_from_zero(
    accounting: Accounting,
) -> None:
    sub, watch, panels = accounting
    await watch.record_daily_snapshot()
    new_id = await sub.device_svc.create_device("alice", "Third")
    new = next(d for d in await sub.res.db.list_usage_devices() if d["id"] == new_id)
    for panel in panels:
        await set_counters(sub, panel, {new["uuid"]: 50})
    await watch.record_daily_snapshot()
    await sub.device_svc.reset_device("alice", new_id)
    rotated = next(d for d in await sub.res.db.list_usage_devices() if d["id"] == new_id)
    for panel in panels:
        await set_counters(sub, panel, {rotated["uuid"]: 30})
    await watch.record_daily_snapshot()
    await watch.bandwidth_check()
    rows = await sub.res.db.get_bandwidth_snapshots("alice", 0)
    assert sum(r["up"] for r in rows) == 160
    assert sum(r["wl_up"] for r in rows) == 80
    assert await usage(sub.res.db) == (160, 80)


@pytest.mark.asyncio
async def test_daily_counter_reset_confirmation_survives_restart(accounting: Accounting) -> None:
    sub, watch, panels = accounting
    first, second = await sub.res.db.list_usage_devices()
    await watch.record_daily_snapshot()
    await set_counters(sub, panels[0], {first["uuid"]: 100, second["uuid"]: 200})
    await watch.record_daily_snapshot()
    await set_counters(sub, panels[0], {first["uuid"]: 10, second["uuid"]: 220})
    await watch.record_daily_snapshot()
    restarted = BWatch(sub.res.cfg, sub.res.db, sub, scheduled=False)
    try:
        await restarted.start()
        await set_counters(sub, panels[0], {first["uuid"]: 20, second["uuid"]: 240})
        await restarted.record_daily_snapshot()
        await restarted.record_daily_snapshot()
        assert sum(r["up"] for r in await sub.res.db.get_bandwidth_snapshots("alice", 0)) == 360
    finally:
        await restarted.close()


@pytest.mark.asyncio
async def test_foreign_nested_identity_is_not_charged(accounting: Accounting) -> None:
    sub, watch, panels = accounting
    device = (await sub.res.db.list_usage_devices())[0]
    await set_counters(sub, panels[0], {device["uuid"]: 100})
    for index, client in enumerate(panels[0].clients):
        if client.uuid == device["uuid"]:
            assert client.traffic is not None
            panels[0].clients[index] = replace(
                client, traffic=replace(client.traffic, uuid="foreign")
            )
    await watch.bandwidth_check()
    assert await usage(sub.res.db) == (0, 0)


@pytest.mark.asyncio
async def test_notification_identity_is_account_not_rotating_slot(accounting: Accounting) -> None:
    sub, watch, _panels = accounting
    device = (await sub.res.db.list_usage_devices())[0]
    await sub.res.db.increment_usage("alice", regular=1_000_000_000)
    state = await sub.res.db.get_user("alice")
    assert state is not None
    notices = classify(state, int(datetime.now(UTC).timestamp()))
    assert notices
    intent = watch._serialize_intent(state, {n.marker: n for n in notices})
    assert json.loads(intent)["account_id"] == state["account_id"]
    assert device["uuid"] not in intent
    await sub.device_svc.reset_device("alice", device["id"])
    after = await sub.res.db.get_user("alice")
    assert after is not None
    assert watch._serialize_intent(after, {n.marker: n for n in notices}) == intent


@pytest.mark.asyncio
async def test_repeated_unsampled_rotations_preserve_account_usage(accounting: Accounting) -> None:
    sub, watch, panels = accounting
    device_id = (await sub.res.db.list_usage_devices())[0]["id"]
    for _ in range(3):
        device = next(d for d in await sub.res.db.list_usage_devices() if d["id"] == device_id)
        for panel in panels:
            await set_counters(sub, panel, {device["uuid"]: 100})
        await sub.device_svc.reset_device("alice", device_id)
    assert await usage(sub.res.db) == (600, 300)
    await watch.bandwidth_check()
    assert await usage(sub.res.db) == (600, 300)


@pytest.mark.asyncio
async def test_retirement_before_first_monthly_poll_drops_unsplittable_old_period(accounting: Accounting) -> None:
    sub, watch, panels = accounting
    devices = await sub.res.db.list_usage_devices()
    for panel in panels:
        await set_counters(sub, panel, {d["uuid"]: 100 for d in devices})
    await watch.bandwidth_check()
    await sub.res.db.set_metadata("last_reset_month", "2000-01")
    await sub.res.db.set_metadata("watcher_usage_month", "2000-01")
    await sub.device_svc.reset_device("alice", devices[0]["id"])
    await watch.bandwidth_check()
    assert await usage(sub.res.db) == (0, 0)
    for panel in panels:
        await set_counters(sub, panel, {devices[1]["uuid"]: 120})
    await watch.bandwidth_check()
    assert await usage(sub.res.db) == (40, 20)


@pytest.mark.asyncio
async def test_identical_duplicate_client_rows_do_not_double_charge(accounting: Accounting) -> None:
    sub, watch, panels = accounting
    device = (await sub.res.db.list_usage_devices())[0]
    await set_counters(sub, panels[0], {device["uuid"]: 100})
    panels[0].clients.append(next(c for c in panels[0].clients if c.uuid == device["uuid"]))
    await watch.bandwidth_check()
    assert await usage(sub.res.db) == (100, 0)
    assert (await sub.bandwidth_svc.all_traffic())["alice"].total == 100


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [True, -1, 2**63])
async def test_invalid_counter_panel_is_unknown_not_a_baseline(accounting: Accounting, invalid: int) -> None:
    sub, watch, panels = accounting
    client = panels[0].clients[0]
    assert client.traffic is not None
    panels[0].clients[0] = replace(client, traffic=replace(client.traffic, up=invalid))
    await watch.bandwidth_check()
    assert await usage(sub.res.db) == (0, 0)
    with pytest.raises(PanelUnavailableError):
        await sub.bandwidth_svc.all_traffic()
