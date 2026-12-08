from __future__ import annotations

import asyncio
import json
import time
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

from errors import ConflictError, PanelUnavailableError
from tests.support.panels import FakePanel, make_inbound
from tests.support.subscriptions import close_subscription, make_subscription

if TYPE_CHECKING:
    from requests import Response

    from core import Subscription
    from db import Database

__all__: list[str] = []


@pytest_asyncio.fixture
async def account(database: Database) -> tuple[Subscription, FakePanel, FakePanel]:
    main = FakePanel(name="main", inbounds=[make_inbound(1)])
    wl = FakePanel(name="whitelist", inbounds=[make_inbound(2)])
    sub = await make_subscription(database, panels=[main], whitelist_panel=wl)
    await sub.business_svc.add_new_user("alice", "Alice", limit=1, wl_limit=1)
    await sub.device_svc.set_device_limit("alice", 0)
    await sub.device_svc.create_device("alice", "Laptop")
    return sub, main, wl


async def ban(sub: Subscription, active: bool) -> None:
    async with sub.res.db.transaction(immediate=True) as conn:
        await conn.execute(
            "UPDATE account_security SET active_ban_id = ?, ban_started_at = ?, ban_expires_at = ?, reason = ?",
            (
                "incident" if active else None,
                1 if active else None,
                2 if active else None,
                "sharing" if active else None,
            ),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["admin", "main_quota", "wl_quota", "expiry", "ban"])
async def test_independent_reasons_apply_to_every_slot(
    account: tuple[Subscription, FakePanel, FakePanel], reason: str
) -> None:
    sub, main, wl = account
    if reason == "admin":
        await sub.business_svc.update_user("alice", enable=False, wl_enable=False)
    elif reason == "main_quota":
        await sub.business_svc.edit_user("alice", used=10**9)
    elif reason == "wl_quota":
        await sub.business_svc.edit_user("alice", wl_used=10**9)
    elif reason == "expiry":
        await sub.business_svc.edit_user("alice", timee=int(time.time()) - 1)
    else:
        await ban(sub, True)
        await sub.business_svc.reconcile_user("alice")
    assert [client.enable for client in main.clients] == [reason == "wl_quota"] * 2
    # Expiry intentionally retains the established whitelist exception.
    assert [client.enable for client in wl.clients] == [reason in {"main_quota", "expiry"}] * 2
    await sub.business_svc.reconcile_user("alice")
    assert [client.enable for client in main.clients] == [reason == "wl_quota"] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["admin", "quota", "expiry"])
async def test_lifting_ban_does_not_clear_other_reasons(
    account: tuple[Subscription, FakePanel, FakePanel], reason: str
) -> None:
    sub, main, wl = account
    if reason == "admin":
        await sub.business_svc.update_user("alice", enable=False, wl_enable=False)
    elif reason == "quota":
        await sub.business_svc.edit_user("alice", used=10**9, wl_used=10**9)
    else:
        await sub.business_svc.edit_user("alice", timee=1)
    await ban(sub, True)
    await sub.business_svc.apply_quota("alice")
    assert all(not client.enable for panel in (main, wl) for client in panel.clients)
    await ban(sub, False)
    await sub.business_svc.reconcile_user("alice")
    assert all(not client.enable for client in main.clients)
    assert all(client.enable == (reason == "expiry") for client in wl.clients)


@pytest.mark.asyncio
async def test_quota_recovery_does_not_override_admin_disable(
    account: tuple[Subscription, FakePanel, FakePanel],
) -> None:
    sub, main, wl = account
    await sub.business_svc.edit_user("alice", used=10**9, wl_used=10**9)
    await sub.business_svc.update_user("alice", enable=False, wl_enable=False)
    await sub.business_svc.edit_user("alice", used=0, wl_used=0)
    assert all(not client.enable for panel in (main, wl) for client in panel.clients)
    await sub.business_svc.update_user("alice", enable=True, wl_enable=True)
    assert all(client.enable for panel in (main, wl) for client in panel.clients)


@pytest.mark.asyncio
async def test_failure_does_not_skip_other_slots_or_panels_and_retries(
    account: tuple[Subscription, FakePanel, FakePanel],
) -> None:
    sub, main, wl = account
    wl._get_error = OSError("unreachable")
    with pytest.raises(PanelUnavailableError):
        await sub.business_svc.update_user("alice", enable=False, wl_enable=False)
    assert all(not client.enable for client in main.clients)
    assert await sub.res.db.get_metadata("user_sync_pending:alice") is not None
    wl._get_error = None
    await sub.business_svc.recover_pending()
    assert all(not client.enable for panel in (main, wl) for client in panel.clients)
    assert await sub.res.db.get_metadata("user_sync_pending:alice") is None


@pytest.mark.asyncio
async def test_foreign_slot_does_not_prevent_other_slots_being_disabled(
    account: tuple[Subscription, FakePanel, FakePanel],
) -> None:
    sub, main, wl = account
    foreign = replace(main.clients[0], uuid="foreign")
    main.clients[0] = foreign
    with pytest.raises(PanelUnavailableError):
        await sub.business_svc.update_user("alice", enable=False, wl_enable=False)
    assert main.clients[0] == foreign
    assert not main.clients[1].enable
    assert all(not client.enable for client in wl.clients)
    assert await sub.res.db.get_metadata("user_sync_pending:alice") is not None


@pytest.mark.asyncio
async def test_disable_during_failed_reset_never_revives_old_generation(
    account: tuple[Subscription, FakePanel, FakePanel],
) -> None:
    sub, main, wl = account
    _, devices = await sub.device_svc.list_devices("alice")
    selected = devices[0]["id"]
    async with sub.res.db.connection() as conn:
        old = await conn.row("SELECT token, uuid FROM devices WHERE id = ?", (selected,))
    assert old is not None
    wl._post_error = OSError("unavailable")
    with pytest.raises(PanelUnavailableError):
        await sub.device_svc.reset_device("alice", selected)
    with pytest.raises(PanelUnavailableError):
        await sub.business_svc.update_user("alice", enable=False, wl_enable=False)
    assert all(not client.enable for client in main.clients)
    assert await sub.res.db.user_by_token(str(old["token"])) is None
    wl._post_error = None
    await sub.business_svc.reconcile_user("alice")
    assert all(not client.enable for panel in (main, wl) for client in panel.clients)
    assert all(client.uuid != old["uuid"] for panel in (main, wl) for client in panel.clients)
    assert not await sub.device_svc.intents.operations()


@pytest.mark.asyncio
async def test_refresh_discovers_new_inbounds_even_with_warm_cache(
    account: tuple[Subscription, FakePanel, FakePanel],
) -> None:
    sub, main, wl = account
    await ban(sub, True)
    main._inbounds.append(make_inbound(3))
    wl._inbounds.append(make_inbound(4))
    result = await sub.refresh_svc.refresh()
    assert result.succeeded == 1
    assert all(set(client.inboundIds) == {1, 3} and not client.enable for client in main.clients)
    assert all(set(client.inboundIds) == {2, 4} and not client.enable for client in wl.clients)


@pytest.mark.asyncio
async def test_new_panel_on_restart_receives_all_slots_with_current_restrictions(
    account: tuple[Subscription, FakePanel, FakePanel],
) -> None:
    sub, main, wl = account
    await ban(sub, True)
    new = FakePanel(name="new", inbounds=[make_inbound(5)])
    fresh = await make_subscription(sub.res.db, panels=[main, new], whitelist_panel=wl)
    try:
        assert await fresh.business_svc.reconcile() == []
        assert len(new.clients) == 2
        assert all(not client.enable and client.inboundIds == [5] for client in new.clients)
    finally:
        await close_subscription(fresh)


@pytest.mark.asyncio
async def test_refresh_and_reset_are_serialized(
    account: tuple[Subscription, FakePanel, FakePanel],
) -> None:
    sub, main, wl = account
    _, devices = await sub.device_svc.list_devices("alice")
    await asyncio.gather(
        sub.device_svc.reset_device("alice", devices[0]["id"]),
        sub.business_svc.update_user("alice", enable=False, wl_enable=False),
        sub.business_svc.reconcile_user("alice"),
    )
    assert all(not client.enable for panel in (main, wl) for client in panel.clients)
    assert {client.uuid for client in main.clients} == {client.uuid for client in wl.clients}


@pytest.mark.asyncio
async def test_missing_original_inbound_blocks_pending_recovery(
    account: tuple[Subscription, FakePanel, FakePanel],
) -> None:
    sub, _main, wl = account
    wl._post_error = OSError("unavailable")
    with pytest.raises(PanelUnavailableError):
        await sub.device_svc.create_device("alice", "Phone")
    wl._post_error = None
    wl._inbounds.clear()
    with pytest.raises(ConflictError, match="original inbounds"):
        await sub.device_svc.recover_user("alice")
    assert await sub.device_svc.intents.operations()


@pytest.mark.asyncio
@pytest.mark.parametrize("whole_account", [False, True])
async def test_deletion_reserves_revocation_with_unreachable_panel(
    account: tuple[Subscription, FakePanel, FakePanel], whole_account: bool
) -> None:
    sub, main, wl = account
    _, devices = await sub.device_svc.list_devices("alice")
    selected = devices[0]["id"]
    wl._get_error = OSError("unreachable")
    if whole_account:
        with pytest.raises(PanelUnavailableError):
            await sub.business_svc.delete_user("alice")
    else:
        with pytest.raises(PanelUnavailableError):
            await sub.device_svc.delete_device("alice", selected)
    operations = await sub.device_svc.intents.operations("alice")
    assert len(operations) == (2 if whole_account else 1)
    for operation in operations:
        assert operation.old is not None
        assert await sub.res.db.user_by_token(operation.old["token"]) is None
        assert all(client.uuid != operation.old["uuid"] for client in main.clients)
        target = next(
            json.loads(value)
            for value in operation.targets
            if json.loads(value)["name"] == "whitelist"
        )
        assert target["inbounds"] is None
    wl._get_error = None
    await sub.device_svc.recover_user("alice")
    assert len(main.clients) == len(wl.clients) == (0 if whole_account else 1)
    assert await sub.res.db.user_exists("alice") is not whole_account


@pytest.mark.asyncio
async def test_committed_limit_change_retries_after_restart(
    account: tuple[Subscription, FakePanel, FakePanel],
) -> None:
    sub, main, wl = account
    await sub.business_svc.edit_user("alice", used=10**9, wl_used=10**9)
    # Simulate a process dying between the parameter transaction and panel I/O.
    await sub.res.db.set_user("alice", bw_used=0, wl_bw_used=0)
    assert await sub.res.db.get_metadata("user_sync_pending:alice") is not None
    fresh = await make_subscription(sub.res.db, panels=[main], whitelist_panel=wl)
    try:
        await fresh.start()
        assert all(client.enable for panel in (main, wl) for client in panel.clients)
        assert await sub.res.db.get_metadata("user_sync_pending:alice") is None
    finally:
        await close_subscription(fresh)


@pytest.mark.asyncio
@pytest.mark.parametrize("remove", [False, True])
async def test_retiring_sample_exhausts_allowance_for_all_slots(
    account: tuple[Subscription, FakePanel, FakePanel], remove: bool
) -> None:
    sub, main, wl = account
    _, devices = await sub.device_svc.list_devices("alice")
    selected = devices[0]["id"]
    async with sub.res.db.connection() as conn:
        device = await conn.row("SELECT panel_email FROM devices WHERE id = ?", (selected,))
    assert device is not None
    for panel in (main, wl):
        panel.clients = [
            replace(client, traffic=replace(client.traffic, up=10**9))
            if client.email == device[0] and client.traffic is not None
            else client
            for client in panel.clients
        ]
    if remove:
        await sub.device_svc.delete_device("alice", selected)
    else:
        await sub.device_svc.reset_device("alice", selected)
    assert all(not client.enable for panel in (main, wl) for client in panel.clients)


@pytest.mark.asyncio
async def test_disable_recognizes_new_uuid_from_partially_applied_reset(
    account: tuple[Subscription, FakePanel, FakePanel], monkeypatch: pytest.MonkeyPatch
) -> None:
    sub, main, wl = account
    _, devices = await sub.device_svc.list_devices("alice")
    original = wl.post
    old_uuids = {client.uuid for client in main.clients}

    def reject_add(url: str, **kwargs: object) -> Response:
        if url.endswith("/clients/add"):
            raise OSError("unreachable") from None
        return original(url, **kwargs)

    monkeypatch.setattr(wl, "post", reject_add)
    with pytest.raises(PanelUnavailableError):
        await sub.device_svc.reset_device("alice", devices[0]["id"])
    assert any(client.uuid not in old_uuids for client in main.clients)
    with pytest.raises(PanelUnavailableError):
        await sub.business_svc.update_user("alice", enable=False, wl_enable=False)
    assert all(not client.enable for client in main.clients)
    monkeypatch.setattr(wl, "post", original)
    await sub.business_svc.reconcile_user("alice")
    assert all(not client.enable for panel in (main, wl) for client in panel.clients)
