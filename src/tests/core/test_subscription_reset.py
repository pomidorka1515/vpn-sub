from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

from db.database import Database
from errors import ConflictError, PanelUnavailableError
from tests.support.panels import FakePanel, make_inbound, make_panel_client
from tests.support.subscriptions import close_subscription, make_subscription
from tests.support.users import USER_UUID

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from pathlib import Path


__all__: list[str] = []


@pytest.mark.asyncio
async def test_reset_finalization_and_startup_recovery(
    async_db: Database,
    tmp_path: Path,
) -> None:
    panel = FakePanel(inbounds=[make_inbound(1)])
    sub = await make_subscription(async_db, tmp_path, [panel])
    try:
        await create_alice(async_db)
        devices = await async_db.list_usage_devices()
        assert len(devices) == 1
        device = devices[0]
        panel.clients.append(make_panel_client(device["panel_email"], [1], uuid=device["uuid"]))
        await async_db.set_auth_token("alice", "x" * 100)
        old_link = await sub.device_svc.get_link("alice", device["id"])
        await sub.device_svc.intents.reserve_retirement(
            "alice", device["id"], "reset", await sub.device_svc.targets()
        )
        operations = await sub.device_svc.intents.operations("alice")
        assert len(operations) == 1
        assert operations[0].new is not None
        new_uuid = operations[0].new["uuid"]
        await sub.start()
        user = await async_db.get_user("alice")
        assert user is not None
        assert user["auth_token"] == "x" * 100
        assert not await sub.device_svc.intents.operations("alice")
        assert panel.clients[0].uuid == new_uuid
        assert await sub.device_svc.get_link("alice", device["id"]) != old_link
    finally:
        await close_subscription(sub)


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [False, True])
async def test_reset_recovery_replays_partial_panel_updates(
    async_db: Database,
    tmp_path: Path,
    partial: bool,
) -> None:
    updated = FakePanel(name="updated", inbounds=[make_inbound(1)])
    stale = FakePanel(name="stale", inbounds=[make_inbound(1)])
    sub = await make_subscription(async_db, tmp_path, [updated, stale])
    try:
        await create_alice(async_db)
        devices = await async_db.list_usage_devices()
        assert len(devices) == 1
        device = devices[0]
        for panel in (updated, stale):
            panel.clients.append(make_panel_client(device["panel_email"], [1], uuid=device["uuid"]))
        await async_db.set_auth_token("alice", "x" * 100)
        await sub.device_svc.intents.reserve_retirement(
            "alice", device["id"], "reset", await sub.device_svc.targets()
        )
        operations = await sub.device_svc.intents.operations("alice")
        assert len(operations) == 1
        assert operations[0].new is not None
        new_uuid = operations[0].new["uuid"]
        if partial:
            await sub.device_svc._apply_panel(operations[0], sub.panels[0], [1])
        await sub.start()
        user = await async_db.get_user("alice")
        assert user is not None
        assert user["auth_token"] == "x" * 100
        assert updated.clients[0].uuid == stale.clients[0].uuid == new_uuid
        assert not await sub.device_svc.intents.operations("alice")
        await sub.business_svc.reconcile_user("alice")
    finally:
        await close_subscription(sub)


@pytest.mark.asyncio
async def test_reset_recovery_retains_intent_until_panel_retry_succeeds(
    async_db: Database,
    tmp_path: Path,
) -> None:
    accepted = FakePanel(name="accepted", inbounds=[make_inbound(1)])
    rejected = FakePanel(
        name="rejected",
        inbounds=[make_inbound(1)],
        post_payload={"success": False, "msg": "rejected", "obj": None},
    )
    sub = await make_subscription(async_db, tmp_path, [accepted, rejected])
    try:
        await create_alice(async_db)
        devices = await async_db.list_usage_devices()
        assert len(devices) == 1
        device = devices[0]
        for panel in (accepted, rejected):
            panel.clients.append(make_panel_client(device["panel_email"], [1], uuid=device["uuid"]))
        await sub.device_svc.intents.reserve_retirement(
            "alice", device["id"], "reset", await sub.device_svc.targets()
        )
        operations = await sub.device_svc.intents.operations("alice")
        assert len(operations) == 1
        assert operations[0].new is not None
        new_uuid = operations[0].new["uuid"]
        await sub.start()
        assert await sub.device_svc.intents.operations("alice")
        with pytest.raises(PanelUnavailableError):
            await sub.device_svc.recover_user("alice")
        assert await sub.device_svc.intents.operations("alice")
        rejected._post_payload = None
        await sub.device_svc.recover_user("alice")
        assert accepted.clients[0].uuid == rejected.clients[0].uuid == new_uuid
        assert not await sub.device_svc.intents.operations("alice")
    finally:
        await close_subscription(sub)


@pytest.mark.asyncio
async def test_reset_request_waits_for_previous_reset_before_starting_another(
    async_db: Database,
    tmp_path: Path,
) -> None:
    panel = FakePanel(inbounds=[make_inbound(1)])
    sub = await make_subscription(async_db, tmp_path, [panel])
    try:
        await create_alice(async_db)
        devices = await async_db.list_usage_devices()
        assert len(devices) == 1
        device = devices[0]
        panel.clients.append(make_panel_client(device["panel_email"], [1], uuid=device["uuid"]))
        await sub.device_svc.intents.reserve_retirement(
            "alice", device["id"], "reset", await sub.device_svc.targets()
        )
        with pytest.raises(ConflictError, match="requires device operation recovery"):
            await sub.device_svc.reset_device("alice", device["id"])
        await sub.device_svc.recover_user("alice")
        first = await async_db.list_usage_devices()
        assert len(first) == 1
        await sub.device_svc.reset_device("alice", device["id"])
        second = await async_db.list_usage_devices()
        assert len(second) == 1
        assert second[0]["uuid"] != first[0]["uuid"] != device["uuid"]
        assert panel.clients[0].uuid == second[0]["uuid"]
        assert not await sub.device_svc.intents.operations("alice")
    finally:
        await close_subscription(sub)


@pytest_asyncio.fixture
async def async_db(tmp_path: Path) -> AsyncGenerator[Database]:
    db = Database(path=tmp_path / "state.sqlite3", start_backup=False)
    await db.start()
    try:
        yield db
    finally:
        await db.close()


async def create_alice(db: Database) -> None:
    await db.create_user(
        username="alice",
        uuid=USER_UUID,
        token="a" * 40,
        fingerprint="chrome",
        displayname="Alice",
        bw_limit_gb=10,
        wl_limit_gb=5,
    )
