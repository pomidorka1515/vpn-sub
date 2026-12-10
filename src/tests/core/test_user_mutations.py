from __future__ import annotations

import asyncio
import uuid
from dataclasses import replace
from typing import TYPE_CHECKING, cast

import pytest

from errors import (
    ConflictError,
    DuplicateError,
    PanelUnavailableError,
    ValidationError,
)
from tests.support.panels import FakePanel, make_inbound, make_panel_client
from tests.support.subscriptions import make_subscription
from tests.support.users import USER_UUID, create_alice

if TYPE_CHECKING:
    from collections.abc import Mapping

    from config import JsonValue
    from core import Subscription
    from db import Database
    from db.state import UsageDevice
    from session.client import XUiSession

NEW_UUID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"


@pytest.mark.asyncio
async def test_expiry_signed_64_bit_round_trip(database: Database) -> None:
    panel = FakePanel(name="panel", inbounds=[make_inbound(1)])
    subscription = await make_subscription(database, panels=[panel])
    maximum = 2**63 - 1
    await subscription.business_svc.add_new_user("alice", "Alice", timee=maximum)
    user = await database.get_user("alice")
    assert user is not None
    assert user["expires_at"] == maximum
    assert panel.clients[0].expiryTime == 0
    await subscription.business_svc.update_params("alice", timee=2**31 + 1)
    await subscription.business_svc.edit_user("alice", timee=maximum)
    user = await database.get_user("alice")
    assert user is not None
    assert user["expires_at"] == maximum
    with pytest.raises(ValidationError):
        await subscription.business_svc.update_params("alice", timee=maximum + 1)
    with pytest.raises(ValidationError):
        await subscription.business_svc.add_new_user("bob", "Bob", timee=maximum + 1)


def _post_bodies(panel: FakePanel, fragment: str) -> list[dict[str, object]]:
    return [
        cast(dict[str, object], kwargs.get("json"))
        for url, kwargs in panel.posts
        if fragment in url
    ]


async def _device(database: Database, username: str = "alice") -> UsageDevice:
    devices = [device for device in await database.list_usage_devices() if device["username"] == username]
    assert len(devices) == 1
    return devices[0]


@pytest.mark.asyncio
async def test_add_users_creates_client_once_per_panel(database: Database) -> None:
    panel = FakePanel(
        name="panel",
        inbounds=[make_inbound(1), make_inbound(2), make_inbound(3, protocol="trojan")],
    )
    subscription = await make_subscription(database, panels=[panel])
    (await create_alice(database))
    device = await _device(database)

    (await subscription.business_svc.add_users("alice"))

    adds = _post_bodies(panel, "clients/add")
    assert len(adds) == 1
    client = cast(dict[str, object], adds[0]["client"])
    assert client["email"] == device["panel_email"]
    assert client["id"] == USER_UUID
    assert client["flow"] == "xtls-rprx-vision"
    assert (client["limitIp"], client["totalGB"], client["expiryTime"]) == (0, 0, 0)
    assert client["enable"] is True
    assert adds[0]["inboundIds"] == [1, 2]  # trojan inbound excluded
    assert panel.clients[0].inboundIds == [1, 2]


@pytest.mark.asyncio
async def test_add_users_attaches_missing_inbounds(database: Database) -> None:
    panel = FakePanel(
        name="panel",
        inbounds=[make_inbound(1), make_inbound(2)],
    )
    subscription = await make_subscription(database, panels=[panel])
    (await create_alice(database))
    device = await _device(database)
    panel.clients.append(make_panel_client(device["panel_email"], [1], uuid=device["uuid"]))

    (await subscription.business_svc.add_users("alice"))

    assert _post_bodies(panel, "clients/add") == []
    attaches = _post_bodies(panel, "/attach")
    assert attaches == [{"inboundIds": [2]}]
    assert panel.clients[0].inboundIds == [1, 2]


@pytest.mark.asyncio
async def test_add_users_verifies_fully_attached_device(database: Database) -> None:
    panel = FakePanel(
        name="panel",
        inbounds=[make_inbound(1)],
    )
    subscription = await make_subscription(database, panels=[panel])
    (await create_alice(database))
    device = await _device(database)
    panel.clients.append(make_panel_client(device["panel_email"], [1], uuid=device["uuid"]))

    (await subscription.business_svc.add_users("alice"))

    assert len(panel.clients) == 1
    assert panel.clients[0].uuid == device["uuid"]
    assert panel.clients[0].inboundIds == [1]
    assert _post_bodies(panel, "clients/add") == []
    assert _post_bodies(panel, "/attach") == []


@pytest.mark.asyncio
async def test_add_users_verifies_each_device_with_live_reads(database: Database) -> None:
    panel = FakePanel(
        name="panel",
        inbounds=[make_inbound(1)],
    )
    subscription = await make_subscription(database, panels=[panel])
    (await create_alice(database))
    (
        await database.create_user(
            username="bob",
            uuid="bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
            token="b" * 40,
            fingerprint="chrome",
            displayname="Bob",
        )
    )
    for name in ("alice", "bob"):
        device = await _device(database, name)
        panel.clients.append(make_panel_client(device["panel_email"], [1], uuid=device["uuid"]))

    (await subscription.business_svc.add_users("alice"))
    (await subscription.business_svc.add_users("bob"))

    for name in ("alice", "bob"):
        device = await _device(database, name)
        assert panel.gets.count(f"panel/api/clients/get/{device['panel_email']}") >= 2
    assert _post_bodies(panel, "clients/add") == []
    assert len(panel.clients) == 2


@pytest.mark.asyncio
async def test_add_users_retries_rejected_update_before_attaching(database: Database) -> None:
    panel = FakePanel(
        name="panel",
        inbounds=[make_inbound(1), make_inbound(2)],
        post_queue=[
            {"success": False, "msg": "duplicate email", "obj": None},
        ],
    )
    subscription = await make_subscription(database, panels=[panel])
    (await create_alice(database))
    device = await _device(database)
    panel.clients.append(make_panel_client(device["panel_email"], [1], uuid=device["uuid"]))
    with pytest.raises(PanelUnavailableError):
        await subscription.business_svc.add_users("alice")
    assert await database.get_metadata("user_sync_pending:alice") is not None
    await subscription.business_svc.add_users("alice")

    assert f"panel/api/clients/get/{device['panel_email']}" in panel.gets
    assert _post_bodies(panel, "/attach") == [{"inboundIds": [2]}]
    assert await database.get_metadata("user_sync_pending:alice") is None


@pytest.mark.asyncio
async def test_add_users_skips_panel_without_vless_inbounds(database: Database) -> None:
    panel = FakePanel(name="panel", inbounds=[make_inbound(1, protocol="trojan")])
    subscription = await make_subscription(database, panels=[panel])
    (await create_alice(database))

    (await subscription.business_svc.add_users("alice"))

    assert panel.posts == []


@pytest.mark.asyncio
async def test_add_users_rejects_foreign_client_with_same_email(database: Database) -> None:
    panel = FakePanel(
        name="panel",
        inbounds=[make_inbound(1)],
    )
    subscription = await make_subscription(database, panels=[panel])
    (await create_alice(database))
    device = await _device(database)
    panel.clients.append(
        make_panel_client(device["panel_email"], [1], uuid="ffffffff-ffff-ffff-ffff-ffffffffffff")
    )

    with pytest.raises(PanelUnavailableError, match="reconciliation is partial"):
        (await subscription.business_svc.add_users("alice"))
    assert panel.clients[0].uuid == "ffffffff-ffff-ffff-ffff-ffffffffffff"
    assert await database.get_metadata("user_sync_pending:alice") is not None


@pytest.mark.asyncio
async def test_delete_user_calls_clients_del_once_per_panel(database: Database) -> None:
    panel = FakePanel(
        name="panel",
        inbounds=[make_inbound(1), make_inbound(2)],
    )
    subscription = await make_subscription(database, panels=[panel])
    (await create_alice(database))
    device = await _device(database)
    panel.clients.append(make_panel_client(device["panel_email"], [1, 2], uuid=device["uuid"]))

    (await subscription.business_svc.delete_user("alice"))

    paths = [url for url, _ in panel.posts]
    assert paths.count(f"panel/api/clients/del/{device['panel_email']}") == 1
    assert paths.index("panel/api/clients/bulkDisable") < paths.index(paths[-1])
    assert panel.clients == []
    assert not await database.user_exists("alice")


@pytest.mark.asyncio
async def test_update_user_disables_regular_panel_only(
    database: Database,
) -> None:
    regular = FakePanel(
        name="regular",
        inbounds=[make_inbound(1)],
    )
    whitelist = FakePanel(
        name="whitelist",
        inbounds=[make_inbound(2)],
        local=False,
    )
    subscription = await make_subscription(
        database,
        panels=[regular],
        whitelist_panel=whitelist,
    )
    (await create_alice(database))
    device = await _device(database)
    regular.clients.append(make_panel_client(device["panel_email"], [1], uuid=device["uuid"]))
    whitelist.clients.append(make_panel_client(device["panel_email"], [2], uuid=device["uuid"]))

    (await subscription.business_svc.update_user("alice", enable=False, timee=True))

    record = await database.get_user("alice")
    assert record is not None
    assert (record["enabled"], record["enabled_time"]) == (0, 1)
    assert _post_bodies(regular, "bulkDisable") == [{"emails": [device["panel_email"]]}]
    assert regular.clients[0].enable is False
    assert whitelist.clients[0].enable is True


@pytest.mark.asyncio
async def test_update_user_enable_restores_device(database: Database) -> None:
    panel = FakePanel(
        name="panel",
        inbounds=[make_inbound(1)],
    )
    subscription = await make_subscription(database, panels=[panel])
    (await create_alice(database))
    device = await _device(database)
    panel.clients.append(replace(make_panel_client(device["panel_email"], [1], uuid=device["uuid"]), enable=False))

    (await subscription.business_svc.update_user("alice", enable=True))

    assert panel.clients[0].uuid == device["uuid"]
    assert panel.clients[0].enable is True


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_side", ["main", "whitelist"])
@pytest.mark.parametrize("later_side", ["main", "whitelist", "neither"])
@pytest.mark.parametrize("still_failing", [False, True])
async def test_update_user_repairs_previous_failed_sync(
    database: Database,
    failed_side: str,
    later_side: str,
    still_failing: bool,
) -> None:
    regular = FakePanel(name="regular", inbounds=[make_inbound(1)])
    whitelist = FakePanel(name="whitelist", inbounds=[make_inbound(2)])
    failed = regular if failed_side == "main" else whitelist
    rejection: dict[str, JsonValue] = {"success": False, "msg": "rejected", "obj": None}
    failed._post_payload = rejection
    subscription = await make_subscription(
        database,
        panels=[regular],
        whitelist_panel=whitelist,
    )
    await create_alice(database)
    device = await _device(database)
    regular.clients.append(make_panel_client(device["panel_email"], [1], uuid=device["uuid"]))
    whitelist.clients.append(make_panel_client(device["panel_email"], [2], uuid=device["uuid"]))

    with pytest.raises(PanelUnavailableError):
        await subscription.business_svc.update_user("alice", enable=False, wl_enable=False)
    assert await database.get_metadata("user_sync_pending:alice") is not None
    assert failed.clients[0].enable is True

    if not still_failing:
        failed._post_payload = None

    async def update() -> None:
        await subscription.business_svc.update_user(
            "alice",
            enable=True if later_side == "main" else None,
            wl_enable=True if later_side == "whitelist" else None,
        )

    if still_failing:
        with pytest.raises(PanelUnavailableError):
            await update()
        assert await database.get_metadata("user_sync_pending:alice") is not None
        failed._post_payload = None
        await subscription.business_svc.recover_pending()
    else:
        await update()

    record = await database.get_user("alice")
    assert record is not None
    assert regular.clients[0].enable == bool(record["enabled"]) == (later_side == "main")
    assert whitelist.clients[0].enable == bool(record["enabled_wl"]) == (later_side == "whitelist")
    assert await database.get_metadata("user_sync_pending:alice") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("whitelist", [True, False])
async def test_update_user_rejects_foreign_client(
    database: Database,
    enabled: bool,
    whitelist: bool,
) -> None:
    panel = FakePanel(name="panel", inbounds=[make_inbound(1)])
    subscription = await make_subscription(
        database,
        panels=[] if whitelist else [panel],
        whitelist_panel=panel if whitelist else None,
    )
    await create_alice(database)
    device = await _device(database)
    client = replace(make_panel_client(device["panel_email"], [1], uuid=NEW_UUID), enable=not enabled)
    panel.clients.append(client)

    with pytest.raises(PanelUnavailableError, match="reconciliation is partial"):
        await subscription.business_svc.update_user(
            "alice",
            enable=None if whitelist else enabled,
            wl_enable=enabled if whitelist else None,
        )

    assert panel.posts == []
    assert panel.clients == [client]
    assert await database.get_metadata("user_sync_pending:alice") is not None


@pytest.mark.asyncio
async def test_update_user_rejection_does_not_expose_panel_message(database: Database) -> None:
    panel = FakePanel(
        name="panel",
        inbounds=[make_inbound(1)],
        post_payload={"success": False, "msg": "client not found: alice", "obj": None},
    )
    subscription = await make_subscription(database, panels=[panel])
    (await create_alice(database))
    device = await _device(database)
    panel.clients.append(make_panel_client(device["panel_email"], [1], uuid=device["uuid"]))

    with pytest.raises(PanelUnavailableError, match="reconciliation is partial") as exc:
        (await subscription.business_svc.update_user("alice", enable=False))
    assert "client not found" not in str(exc.value)
    assert await database.get_metadata("user_sync_pending:alice") is not None


@pytest.mark.asyncio
async def test_update_user_skips_panels_without_the_client(database: Database) -> None:
    # add_users never creates a client on a panel with no managed VLESS
    # inbounds; enable/disable must not fail on such panels
    absent = FakePanel(name="absent", inbounds=[make_inbound(1, protocol="trojan")], clients=[])
    present = FakePanel(
        name="present",
        inbounds=[make_inbound(1)],
    )
    subscription = await make_subscription(
        database,
        panels=[absent, present],
    )
    (await create_alice(database))
    device = await _device(database)
    present.clients.append(make_panel_client(device["panel_email"], [1], uuid=device["uuid"]))

    (await subscription.business_svc.update_user("alice", enable=False))

    assert absent.posts == []
    assert present.clients[0].enable is False


@pytest.mark.asyncio
async def test_whitelist_status_persists_without_whitelist_panel(
    database: Database,
    subscription: Subscription,
) -> None:
    (await create_alice(database))
    (await subscription.business_svc.update_user("alice", wl_enable=False))
    record = await database.get_user("alice")
    assert record is not None
    assert record["enabled_wl"] == 0


@pytest.mark.asyncio
async def test_account_update_rejects_device_uuid_mutation(
    database: Database,
    subscription: Subscription,
) -> None:
    (await create_alice(database))
    before = await _device(database)
    with pytest.raises(ConflictError, match="explicit device reset"):
        await database.update_user("alice", uuid="not-a-uuid")
    assert await _device(database) == before


@pytest.mark.asyncio
async def test_device_reset_preserves_panel_fields_with_new_identity(database: Database) -> None:
    panel = FakePanel(name="panel", inbounds=[make_inbound(1), make_inbound(2)])
    subscription = await make_subscription(database, panels=[panel])
    (await create_alice(database))
    before = await _device(database)
    old_link = await subscription.device_svc.get_link("alice", before["id"])
    panel.clients.append(
        replace(
            make_panel_client(before["panel_email"], [1, 2], uuid=before["uuid"]),
            subId="sub-123",
            comment="keep me",
            tgId="777",
        )
    )

    await subscription.device_svc.reset_device("alice", before["id"])

    after = await _device(database)
    assert after["id"] == before["id"]
    assert after["uuid"] != before["uuid"]
    assert await subscription.device_svc.get_link("alice", before["id"]) != old_link
    assert panel.clients[0].uuid == after["uuid"]
    assert panel.clients[0].email == before["panel_email"]
    assert (panel.clients[0].subId, panel.clients[0].comment, panel.clients[0].tgId) == (
        "sub-123", "keep me", "777"
    )
    assert panel.clients[0].inboundIds == [1, 2]


@pytest.mark.asyncio
@pytest.mark.parametrize("foreign_uuid", [NEW_UUID, "ffffffff-ffff-ffff-ffff-ffffffffffff"])
async def test_device_reset_rejects_foreign_client(database: Database, foreign_uuid: str) -> None:
    panel = FakePanel(name="panel", inbounds=[make_inbound(1)])
    subscription = await make_subscription(database, panels=[panel])
    await create_alice(database)
    device = await _device(database)
    client = make_panel_client(device["panel_email"], [1], uuid=foreign_uuid)
    panel.clients.append(client)

    with pytest.raises(ConflictError, match="another client"):
        await subscription.device_svc.reset_device("alice", device["id"])

    assert panel.posts == []
    assert panel.clients == [client]
    operations = await subscription.device_svc.intents.operations("alice")
    assert len(operations) == 1
    assert operations[0].kind == "reset"
    assert operations[0].old is not None
    assert operations[0].old["uuid"] == device["uuid"]


@pytest.mark.asyncio
async def test_reset_recovery_rejects_foreign_client(database: Database) -> None:
    panel = FakePanel(name="panel", inbounds=[make_inbound(1)])
    subscription = await make_subscription(database, panels=[panel])
    await create_alice(database)
    device = await _device(database)
    client = make_panel_client(device["panel_email"], [1], uuid="ffffffff-ffff-ffff-ffff-ffffffffffff")
    panel.clients.append(client)

    with pytest.raises(ConflictError, match="another client"):
        await subscription.device_svc.reset_device("alice", device["id"])
    with pytest.raises(ConflictError, match="another client"):
        await subscription.device_svc.recover_user("alice")

    assert panel.posts == []
    assert panel.clients == [client]
    operations = await subscription.device_svc.intents.operations("alice")
    assert len(operations) == 1
    assert operations[0].old is not None
    assert operations[0].old["uuid"] == device["uuid"]


@pytest.mark.asyncio
async def test_device_reset_waits_for_missing_panel_client(database: Database) -> None:
    synced = FakePanel(
        name="synced",
        inbounds=[make_inbound(1)],
    )
    unsynced = FakePanel(name="unsynced", inbounds=[make_inbound(2)])
    subscription = await make_subscription(
        database,
        panels=[synced, unsynced],
    )
    (await create_alice(database))
    device = await _device(database)
    synced.clients.append(make_panel_client(device["panel_email"], [1], uuid=device["uuid"]))

    with pytest.raises(PanelUnavailableError):
        await subscription.device_svc.reset_device("alice", device["id"])

    assert unsynced.posts == []
    assert await subscription.device_svc.intents.operations("alice")
    unsynced.clients.append(make_panel_client(device["panel_email"], [2], uuid=device["uuid"]))
    await subscription.device_svc.recover_user("alice")
    updated = await _device(database)
    assert updated["uuid"] != device["uuid"]
    assert synced.clients[0].uuid == unsynced.clients[0].uuid == updated["uuid"]
    assert not await subscription.device_svc.intents.operations("alice")


@pytest.mark.asyncio
async def test_rejected_device_reset_retains_intent_for_retry(
    database: Database,
) -> None:
    panel = FakePanel(
        name="panel",
        inbounds=[make_inbound(1), make_inbound(2)],
        post_queue=[
            {"success": False, "msg": "rejected", "obj": None, "status_code": 201},
        ],
    )
    subscription = await make_subscription(database, panels=[panel])
    (await create_alice(database))
    device = await _device(database)
    panel.clients.append(make_panel_client(device["panel_email"], [1, 2], uuid=device["uuid"]))

    with pytest.raises(PanelUnavailableError):
        await subscription.device_svc.reset_device("alice", device["id"])

    operations = await subscription.device_svc.intents.operations("alice")
    assert len(operations) == 1
    assert operations[0].old is not None
    assert operations[0].old["uuid"] == device["uuid"]
    assert len(panel.posts) == 1
    await subscription.device_svc.recover_user("alice")
    assert not await subscription.device_svc.intents.operations("alice")
    updated = await _device(database)
    assert updated["uuid"] != device["uuid"]
    assert panel.clients[0].uuid == updated["uuid"]


@pytest.mark.asyncio
async def test_device_uuid_collision_does_not_touch_panels(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    panel = FakePanel(
        name="panel",
        inbounds=[make_inbound(1)],
    )
    subscription = await make_subscription(database, panels=[panel])
    (await create_alice(database))
    device = await _device(database)
    panel.clients.append(make_panel_client(device["panel_email"], [1], uuid=device["uuid"]))
    (
        await database.create_user(
            username="bob",
            uuid=NEW_UUID,
            token="b" * 40,
            fingerprint="chrome",
            displayname="Bob",
        )
    )

    monkeypatch.setattr(uuid, "uuid4", lambda: uuid.UUID(NEW_UUID))
    with pytest.raises(ConflictError, match="identity is already in use"):
        await subscription.device_svc.reset_device("alice", device["id"])

    assert panel.posts == []
    assert panel.clients[0].uuid == USER_UUID
    assert await _device(database) == device
    assert not await subscription.device_svc.intents.operations("alice")


@pytest.mark.asyncio
async def test_concurrent_uuid_claims_and_creation_are_serialized(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    bob_uuid = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    panel = FakePanel(inbounds=[make_inbound(1)])
    subscription = await make_subscription(database, panels=[panel])
    await create_alice(database)
    await database.create_user(
        username="bob", uuid=bob_uuid, token="b" * 40, fingerprint="chrome", displayname="Bob"
    )
    alice = await _device(database)
    bob = await _device(database, "bob")
    for device in (alice, bob):
        panel.clients.append(make_panel_client(device["panel_email"], [1], uuid=device["uuid"]))
    await database.add_code("invite", "register", uses=1)
    reserved, release = asyncio.Event(), asyncio.Event()
    original_uuid4 = uuid.uuid4
    calls = 0

    def conflicting_uuid4() -> uuid.UUID:
        nonlocal calls
        calls += 1
        return uuid.UUID(NEW_UUID) if calls in {1, 3} else original_uuid4()

    post = subscription.device_svc._post

    async def hold_claim(panel: XUiSession, route: str, body: Mapping[str, JsonValue]) -> None:
        reserved.set()
        await release.wait()
        await post(panel, route, body)

    monkeypatch.setattr(uuid, "uuid4", conflicting_uuid4)
    monkeypatch.setattr(subscription.device_svc, "_post", hold_claim)
    task = asyncio.create_task(subscription.device_svc.reset_device("alice", alice["id"]))
    try:
        await asyncio.wait_for(reserved.wait(), 5)
        with pytest.raises(ConflictError, match="identity is already in use"):
            await subscription.device_svc.reset_device("bob", bob["id"])
        with pytest.raises(DuplicateError):
            await database.create_user(
                username="carol",
                uuid=NEW_UUID,
                token="c" * 40,
                fingerprint="chrome",
                displayname="Carol",
            )
        with pytest.raises(ConflictError, match="explicit device reset"):
            await database.update_user("bob", uuid=NEW_UUID)
        with pytest.raises(DuplicateError):
            await database.register_with_code(
                code="invite",
                username="dave",
                uuid=NEW_UUID,
                token="d" * 40,
                fingerprint="chrome",
                displayname="Dave",
                ext_username="dave",
                ext_password_hash="hash",
            )
        code = await database.get_code("invite")
        assert code is not None
        assert code["uses"] == 1
        assert panel.posts == []
        assert not await subscription.device_svc.intents.operations("bob")
    finally:
        release.set()
        await task
    assert (await _device(database))["uuid"] == NEW_UUID
    assert not await subscription.device_svc.intents.operations("alice")


@pytest.mark.asyncio
async def test_failed_reset_reserves_identity_until_successful_recovery(
    database: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    panel = FakePanel(
        inbounds=[make_inbound(1)],
        post_payload={"success": False, "msg": "rejected", "obj": None},
    )
    subscription = await make_subscription(database, panels=[panel])
    await create_alice(database)
    device = await _device(database)
    panel.clients.append(make_panel_client(device["panel_email"], [1], uuid=device["uuid"]))
    monkeypatch.setattr(uuid, "uuid4", lambda: uuid.UUID(NEW_UUID))
    with pytest.raises(PanelUnavailableError):
        await subscription.device_svc.reset_device("alice", device["id"])
    with pytest.raises(PanelUnavailableError):
        await subscription.device_svc.recover_user("alice")
    assert len(await subscription.device_svc.intents.operations("alice")) == 1
    with pytest.raises(DuplicateError, match="UUID already exists or is reserved"):
        await database.create_user(
            username="bob", uuid=NEW_UUID, token="b" * 40, fingerprint="chrome", displayname="Bob"
        )
    await subscription.business_code_svc.clear_rollback_failure("uuid", "bob")
    assert len(await subscription.device_svc.intents.operations("alice")) == 1
    panel._post_payload = None
    await subscription.device_svc.recover_user("alice")
    assert (await _device(database))["uuid"] == NEW_UUID
    assert not await subscription.device_svc.intents.operations("alice")


@pytest.mark.asyncio
async def test_reset_reservation_survives_manual_clear_and_releases_after_replay(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    panel = FakePanel(
        inbounds=[make_inbound(1)],
        post_payload={"success": False, "msg": "rejected", "obj": None},
    )
    subscription = await make_subscription(database, panels=[panel])
    await create_alice(database)
    device = await _device(database)
    panel.clients.append(make_panel_client(device["panel_email"], [1], uuid=device["uuid"]))
    monkeypatch.setattr(uuid, "uuid4", lambda: uuid.UUID(NEW_UUID))
    with pytest.raises(PanelUnavailableError):
        await subscription.device_svc.reset_device("alice", device["id"])
    await subscription.business_code_svc.clear_rollback_failure("uuid", "alice")
    assert len(await subscription.device_svc.intents.operations("alice")) == 1
    with pytest.raises(DuplicateError, match="UUID already exists or is reserved"):
        await database.create_user(
            username="bob", uuid=NEW_UUID, token="b" * 40, fingerprint="chrome", displayname="Bob"
        )
    panel._post_payload = None
    await subscription.device_svc.recover_user("alice")
    assert (await _device(database))["uuid"] == NEW_UUID
    assert panel.clients[0].uuid == NEW_UUID
    assert not await subscription.device_svc.intents.operations("alice")


@pytest.mark.asyncio
async def test_interrupted_claim_and_finalization_preserve_ownership(database: Database) -> None:
    panel = FakePanel(inbounds=[make_inbound(1)])
    subscription = await make_subscription(database, panels=[panel])
    await create_alice(database)
    device = await _device(database)
    panel.clients.append(make_panel_client(device["panel_email"], [1], uuid=device["uuid"]))
    await subscription.device_svc.intents.reserve_retirement(
        "alice", device["id"], "reset", await subscription.device_svc.targets()
    )
    operations = await subscription.device_svc.intents.operations("alice")
    assert len(operations) == 1
    assert operations[0].new is not None
    new_uuid = operations[0].new["uuid"]
    with pytest.raises(ConflictError, match="owner changed"):
        await subscription.device_svc.intents.finish(replace(operations[0], account_id="wrong-owner"))
    with pytest.raises(DuplicateError, match="UUID already exists or is reserved"):
        await database.create_user(
            username="bob", uuid=new_uuid, token="b" * 40, fingerprint="chrome", displayname="Bob"
        )
    assert await subscription.device_svc.intents.operations("alice") == operations
    await subscription.device_svc.recover_user("alice")
    assert (await _device(database))["uuid"] == new_uuid
    assert not await subscription.device_svc.intents.operations("alice")


@pytest.mark.asyncio
async def test_add_new_user_rolls_back_db_row_when_panel_rejects(
    database: Database,
) -> None:
    panel = FakePanel(
        inbounds=[make_inbound(1)],
        post_payload={"success": False, "msg": "rejected", "obj": None},
        post_status=201,
    )
    subscription = await make_subscription(database, panels=[panel])
    with pytest.raises(PanelUnavailableError, match="provisioning failed"):
        (
            await subscription.business_svc.add_new_user(
                "alice",
                "Alice",
                ext_username="alice-login",
                ext_password="secret",
                limit=10,
                wl_limit=5,
            )
        )
    assert not (await database.user_exists("alice"))


@pytest.mark.asyncio
async def test_add_users_uses_device_email_in_attach_path(database: Database) -> None:
    panel = FakePanel(
        name="panel",
        inbounds=[make_inbound(1), make_inbound(2)],
    )
    subscription = await make_subscription(database, panels=[panel])
    (
        await database.create_user(
            username="quoted_user",
            uuid=USER_UUID,
            token="q" * 40,
            fingerprint="chrome",
            displayname="Quoted",
        )
    )
    device = await _device(database, "quoted_user")
    panel.clients.append(make_panel_client(device["panel_email"], [1], uuid=device["uuid"]))

    (await subscription.business_svc.add_users("quoted_user"))

    assert f"panel/api/clients/{device['panel_email']}/attach" in [url for url, _ in panel.posts]


@pytest.mark.asyncio
async def test_delete_user_uses_device_email_in_path(database: Database) -> None:
    panel = FakePanel(
        name="panel",
        inbounds=[make_inbound(1)],
    )
    subscription = await make_subscription(database, panels=[panel])
    (
        await database.create_user(
            username="quoted_user",
            uuid=USER_UUID,
            token="q" * 40,
            fingerprint="chrome",
            displayname="Quoted",
        )
    )
    device = await _device(database, "quoted_user")
    panel.clients.append(make_panel_client(device["panel_email"], [1], uuid=device["uuid"]))

    (await subscription.business_svc.delete_user("quoted_user"))

    assert f"panel/api/clients/del/{device['panel_email']}" in [url for url, _ in panel.posts]


@pytest.mark.asyncio
async def test_delete_user_waits_for_missing_retirement_counters(database: Database) -> None:
    absent = FakePanel(name="absent", inbounds=[make_inbound(1)], clients=[])
    present = FakePanel(
        name="present",
        inbounds=[make_inbound(1)],
    )
    subscription = await make_subscription(
        database,
        panels=[absent, present],
    )
    (await create_alice(database))
    device = await _device(database)
    present.clients.append(make_panel_client(device["panel_email"], [1], uuid=device["uuid"]))

    with pytest.raises(PanelUnavailableError, match="pending device recovery"):
        await subscription.business_svc.delete_user("alice")

    assert absent.posts == []
    assert await database.user_exists("alice")
    operations = await subscription.device_svc.intents.operations("alice")
    assert len(operations) == 1
    assert operations[0].kind == "account_delete"
    absent.clients.append(make_panel_client(device["panel_email"], [1], uuid=device["uuid"]))
    await subscription.device_svc.recover_user("alice")
    assert not await database.user_exists("alice")
    assert present.clients == absent.clients == []


@pytest.mark.asyncio
async def test_add_new_user_rejects_panel_unsafe_username(database: Database) -> None:
    subscription = await make_subscription(database)
    with pytest.raises(ValidationError):
        (await subscription.business_svc.add_new_user("bad name", "Bad"))
    with pytest.raises(ValidationError):
        (await subscription.business_svc.add_new_user("sl/ash", "Slash"))
    assert not (await database.user_exists("bad name"))
