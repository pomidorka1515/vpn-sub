from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

from db.database import Database
from errors import (
    ConflictError,
    NotFoundError,
    PanelRejectedError,
    PanelUnavailableError,
    ValidationError,
)
from tests.support.panels import FakePanel, make_inbound, make_panel_client
from tests.support.subscriptions import close_subscription, make_subscription
from tests.support.users import USER_UUID

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable
    from pathlib import Path

    from config import JsonValue

NEW_UUID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation",
    [
        "params",
        "create_account",
        "create_device",
        "reset",
        "delete_device",
    ],
)
async def test_pending_device_operation_blocks_conflicting_mutations(
    async_db: Database,
    tmp_path: Path,
    operation: str,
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
        before = await async_db.get_user("alice")
        pending = await sub.device_svc.intents.operations("alice")
        svc = sub.business_svc
        operations: dict[str, Callable[[], Awaitable[object]]] = {
            "params": lambda: svc.update_params("alice", displayname="Changed"),
            "create_account": lambda: svc.add_new_user("alice", "Changed"),
            "create_device": lambda: sub.device_svc.create_device("alice", "Other"),
            "reset": lambda: sub.device_svc.reset_device("alice", device["id"]),
            "delete_device": lambda: sub.device_svc.delete_device("alice", device["id"]),
        }
        with pytest.raises(ConflictError, match="device operation recovery"):
            await operations[operation]()
        assert await async_db.get_user("alice") == before
        assert await sub.device_svc.intents.operations("alice") == pending
        assert panel.posts == []
    finally:
        await close_subscription(sub)


@pytest.mark.asyncio
async def test_online_health_cache_rename_and_retry(
    async_db: Database,
    tmp_path: Path,
) -> None:
    good = FakePanel(
        name="good",
        post_payload={"success": True, "msg": "", "obj": []},
    )
    invalid = FakePanel(
        name="invalid",
        post_payload={"success": True, "msg": "", "obj": ["alice", 1]},
    )
    dead = FakePanel(name="dead")
    sub = await make_subscription(async_db, tmp_path, [good, invalid, dead])
    sub.panels[2].dead = True
    try:
        await create_alice(async_db)
        devices = await async_db.list_usage_devices()
        assert len(devices) == 1
        online: list[JsonValue] = [devices[0]["panel_email"], "foreign"]
        online_payload: dict[str, JsonValue] = {"success": True, "msg": "", "obj": online}
        good._post_payload = online_payload
        await async_db.update_user("alice", ext_username="old")
        status = await sub.panel_svc.get_online_status()
        assert status.users == ["alice"]
        assert status.panel_health == {"good": "ok", "invalid": "invalid", "dead": "unavailable"}
        await async_db.update_user("alice", ext_username="new")
        assert (await sub.panel_svc.get_online_status(new=True)).users == {"alice": "new"}
        assert len(good.posts) == 1
        for panel in sub.panels:
            panel.dead = True
        with pytest.raises(PanelUnavailableError):
            await sub.panel_svc.get_online_status(fresh=True)
        sub.panels[0].dead = False
        assert (await sub.panel_svc.get_online_status(fresh=True)).users == ["alice"]
    finally:
        await close_subscription(sub)


@pytest.mark.asyncio
async def test_user_code_credentials_and_telegram_workflow(
    async_db: Database,
    tmp_path: Path,
) -> None:
    sub = await make_subscription(async_db, tmp_path, fingerprints=["chrome", "firefox"])
    try:
        with pytest.raises(NotFoundError):
            await sub.business_svc.get_info("missing")
        await sub.business_svc.add_new_user(
            "alice",
            "Alice",
            ext_username="alice-login",
            ext_password="secret",
            limit=10,
        )
        with pytest.raises(ConflictError):
            await sub.business_svc.add_new_user("alice", "Alice")
        with pytest.raises(ValidationError):
            await sub.business_svc.update_params("alice", fingerprint="invalid")
        assert await sub.password_svc.validate_credentials("alice-login", "wrong") is None
        assert await sub.password_svc.validate_credentials("alice-login", "secret") == "alice"
        await sub.telegram_svc.set_telegram_user(123, "alice")
        await sub.telegram_svc.set_telegram_language(123, "en")
        assert await sub.telegram_svc.get_username_telegram(123) == "alice"
        assert await sub.telegram_svc.get_username_telegram("alice", reverse=True) == 123
        assert await sub.telegram_svc.get_telegram_language(123) == "en"
        await sub.code_svc.add_code("bonus", "bonus", gb=3, wl_gb=2)
        bonus = await sub.telegram_svc.bonus_code(123, "bonus")
        assert (bonus.limit, bonus.wl_limit) == (13, 7)
        await sub.business_svc.update_params("alice", displayname="Alice 2", fingerprint="firefox")
        info = await sub.business_svc.get_info("alice")
        assert (info.displayname, info.fingerprint) == ("Alice 2", "firefox")
        assert not hasattr(info, "link")
        assert not hasattr(info, "uuid")
        assert not hasattr(info, "token")
        await sub.user_svc.set_auth_token("alice", "x" * 100)
        _, devices = await sub.device_svc.list_devices("alice")
        device_id = str(devices[0]["id"])
        link = await sub.device_svc.get_link("alice", device_id)
        await sub.device_svc.reset_device("alice", device_id)
        assert await sub.device_svc.get_link("alice", device_id) != link
        assert await sub.user_svc.auth_token_to_user("x" * 100) == "alice"
        await sub.business_svc.delete_user("alice")
        assert not await sub.user_svc.isuser("alice")
        assert sub.res.coordinator.lock_count == 0
    finally:
        await close_subscription(sub)


@pytest.mark.asyncio
async def test_bandwidth_history_leaderboard_and_legacy_password(
    async_db: Database,
    tmp_path: Path,
) -> None:
    regular = FakePanel(
        name="regular",
        clients=[make_panel_client("foreign", [1], up=999, down=999)],
    )
    whitelist = FakePanel(name="whitelist")
    sub = await make_subscription(async_db, tmp_path, [regular], whitelist)
    try:
        await create_alice(async_db)
        devices = await async_db.list_usage_devices()
        assert len(devices) == 1
        device = devices[0]
        regular.clients.append(make_panel_client(device["panel_email"], [1, 2], up=10, down=20, uuid=device["uuid"]))
        whitelist.clients.append(make_panel_client(device["panel_email"], [3], up=5, down=7, uuid=device["uuid"]))
        await async_db.set_user(
            "alice",
            ext_username="alice",
            ext_password=sub.password_svc.legacy_hash("secret"),
        )
        assert await sub.password_svc.validate_credentials("alice", "secret") == "alice"
        stored = await async_db.ext_password("alice")
        assert stored is not None
        assert stored.startswith("$argon2id$")
        assert await sub.password_svc.validate_credentials("alice", "wrong") is None
        await async_db.set_user("alice", ext_password="$argon2id$corrupt")
        assert await sub.password_svc.validate_credentials("alice", "secret") is None
        assert (await sub.bandwidth_svc.bandwidth("alice")).total == 30
        assert (await sub.bandwidth_svc.bandwidth("alice", whitelist=True)).total == 12
        totals = await sub.bandwidth_svc.all_traffic(work="background")
        assert list(totals) == ["alice"]
        assert totals["alice"].total == 30
        await async_db.increment_usage("alice", regular=100, whitelist=50)
        assert await sub.leaderboard_svc.leaderboard("total") == {"alice": 30}
        assert await sub.leaderboard_svc.leaderboard("monthly", use_displaynames=True) == {
            "Alice": 100,
        }
        assert await sub.leaderboard_svc.leaderboard("wl_monthly") == {"alice": 50}
        assert await sub.bandwidth_svc.get_bw_history("alice") == []
        assert await sub.bandwidth_svc.get_snapshots() == []
    finally:
        await close_subscription(sub)


@pytest.mark.asyncio
async def test_device_reset_partial_failure_recovers_all_panels(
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
        with pytest.raises(PanelUnavailableError):
            await sub.device_svc.reset_device("alice", device["id"])
        operations = await sub.device_svc.intents.operations("alice")
        assert len(operations) == 1
        assert operations[0].kind == "reset"
        assert operations[0].new is not None
        expected_uuid = operations[0].new["uuid"]
        rejected._post_payload = None
        await sub.device_svc.recover_user("alice")
        assert not await sub.device_svc.intents.operations("alice")
        assert accepted.clients[0].uuid == rejected.clients[0].uuid == expected_uuid
    finally:
        await close_subscription(sub)


@pytest.mark.asyncio
async def test_deleted_user_is_not_recreated_by_reconciliation(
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
        await sub.business_svc.delete_user("alice")
        assert not await async_db.user_exists("alice")
        assert panel.clients == []
        assert await sub.business_svc.reconcile() == []
        assert panel.clients == []
    finally:
        await close_subscription(sub)


@pytest.mark.asyncio
@pytest.mark.parametrize("restart", [False, True])
async def test_delete_recovery_completes_durable_intent(
    async_db: Database,
    tmp_path: Path,
    restart: bool,
) -> None:
    panel = FakePanel(inbounds=[make_inbound(1)])
    sub = await make_subscription(async_db, tmp_path, [panel])
    try:
        await create_alice(async_db)
        devices = await async_db.list_usage_devices()
        assert len(devices) == 1
        device = devices[0]
        panel.clients.append(make_panel_client(device["panel_email"], [1], uuid=device["uuid"]))
        await sub.device_svc.intents.reserve_account_delete("alice", await sub.device_svc.targets())
        assert await sub.device_svc.intents.operations("alice")
        if restart:
            await sub.start()
        else:
            await sub.device_svc.recover_user("alice")
        assert not await async_db.user_exists("alice")
        assert panel.clients == []
        assert not await sub.device_svc.intents.operations("alice")
    finally:
        await close_subscription(sub)


@pytest.mark.asyncio
async def test_failed_disable_and_delete_are_recovered(
    async_db: Database,
    tmp_path: Path,
) -> None:
    panel = FakePanel(
        inbounds=[make_inbound(1)],
        post_payload={"success": False, "msg": "rejected", "obj": None},
    )
    sub = await make_subscription(async_db, tmp_path, [panel])
    try:
        await create_alice(async_db)
        devices = await async_db.list_usage_devices()
        assert len(devices) == 1
        device = devices[0]
        panel.clients.append(make_panel_client(device["panel_email"], [1], uuid=device["uuid"]))
        with pytest.raises(PanelUnavailableError):
            await sub.business_svc.update_user("alice", enable=False)
        user = await async_db.get_user("alice")
        assert user is not None
        assert not user["enabled"]
        assert panel.clients[0].enable
        assert await async_db.get_metadata("user_sync_pending:alice") is not None
        panel._post_payload = None
        await sub.business_svc.recover_pending()
        assert not bool(panel.clients[0].enable)
        assert await async_db.get_metadata("user_sync_pending:alice") is None
        rejected_payload: dict[str, JsonValue] = {"success": False, "msg": "rejected", "obj": None}
        panel._post_payload = rejected_payload
        with pytest.raises(PanelUnavailableError):
            await sub.business_svc.delete_user("alice")
        assert await sub.device_svc.intents.operations("alice")
        panel._post_payload = None
        await sub.device_svc.recover_user("alice")
        assert panel.clients == []
        assert not await async_db.user_exists("alice")
        assert not await sub.device_svc.intents.operations("alice")
    finally:
        await close_subscription(sub)


@pytest.mark.asyncio
@pytest.mark.parametrize("user_count", [0, 1, 9])
async def test_reconcile_uses_bounded_workers_and_user_ownership(
    async_db: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    user_count: int,
) -> None:
    sub = await make_subscription(async_db, tmp_path)
    users = [f"user{index}" for index in range(user_count)]
    started: list[str] = []
    active = 0
    peak = 0
    saturated = asyncio.Event()
    release = asyncio.Event()

    async def list_users() -> list[str]:
        return users

    async def sync_enabled(username: str, *, work: str = "foreground") -> None:
        nonlocal active, peak
        assert work == "background"
        task = asyncio.current_task()
        assert task is not None
        assert sub.res.coordinator._owners[task] == frozenset([username])
        started.append(username)
        active += 1
        peak = max(peak, active)
        if active == min(4, user_count):
            saturated.set()
        try:
            await release.wait()
        finally:
            active -= 1
        if int(username.removeprefix("user")) % 2 == 0:
            raise PanelRejectedError("test reconciliation failure") from None

    monkeypatch.setattr(sub.user_svc, "list_users", list_users)
    monkeypatch.setattr(sub.business_svc, "_sync_enabled", sync_enabled)
    reconcile = asyncio.create_task(sub.business_svc.reconcile())
    try:
        if users:
            async with asyncio.timeout(5):
                await saturated.wait()
            assert len(started) == min(4, user_count)
            workers = [
                task
                for task in asyncio.all_tasks()
                if task.get_name().startswith("core:reconcile-worker:")
            ]
            assert len(workers) == min(4, user_count)
        release.set()
        async with asyncio.timeout(5):
            assert await reconcile == users[::2]
        assert sorted(started) == users
        assert peak == min(4, user_count)
        assert sub.res.coordinator.lock_count == 0
    finally:
        release.set()
        await reconcile
        await close_subscription(sub)


@pytest.mark.asyncio
async def test_panel_payloads_reconcile_and_whitelist_separation(
    async_db: Database,
    tmp_path: Path,
) -> None:
    regular = FakePanel(
        name="regular",
        inbounds=[make_inbound(1), make_inbound(2), make_inbound(3, protocol="trojan")],
    )
    whitelist = FakePanel(name="whitelist", inbounds=[make_inbound(4)])
    sub = await make_subscription(async_db, tmp_path, [regular], whitelist)
    try:
        await create_alice(async_db)
        await sub.business_svc.add_users("alice")
        body = regular.posts[0][1]["json"]
        assert isinstance(body, dict)
        assert body["inboundIds"] == [1, 2]
        assert (
            regular.clients[0].totalGB,
            regular.clients[0].expiryTime,
            regular.clients[0].limitIp,
        ) == (0, 0, 0)
        regular._inbounds.append(make_inbound(5))
        await sub.panel_svc.invalidate_inbounds(sub.panels[0])
        assert await sub.business_svc.reconcile() == []
        assert regular.clients[0].inboundIds == [1, 2, 5]
        await sub.business_svc.update_user("alice", enable=False)
        assert not regular.clients[0].enable
        assert whitelist.clients[0].enable
        regular.clients[0] = replace(regular.clients[0], comment="keep", tgId="777", subId="sub-id")
        devices = await async_db.list_usage_devices()
        assert len(devices) == 1
        before = devices[0]
        await sub.device_svc.reset_device("alice", before["id"])
        devices = await async_db.list_usage_devices()
        assert len(devices) == 1
        assert devices[0]["uuid"] != before["uuid"]
        updated = regular.clients[0]
        assert (updated.uuid, updated.comment, updated.tgId, updated.subId) == (
            devices[0]["uuid"],
            "keep",
            "777",
            "sub-id",
        )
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
