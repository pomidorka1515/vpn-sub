from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlsplit

import pytest
import pytest_asyncio
from quart import Quart

from builders.subscription import _fetch_times, _subscription_cache, get_subscription
from errors import (
    CommittedAuditError,
    ConflictError,
    NoPanelsConfiguredError,
    NotFoundError,
    PanelUnavailableError,
    ValidationError,
)
from tests.support.panels import FakePanel, make_client, make_inbound, make_panel_client
from tests.support.subscriptions import close_subscription, make_subscription

if TYPE_CHECKING:
    from collections.abc import Mapping

    from requests import Response

    from config import JsonValue
    from core import Subscription
    from custom_types import BandwidthInfo, ClientTraffic
    from db import Database
    from session.client import XUiSession

__all__: list[str] = []


@pytest_asyncio.fixture
async def lifecycle(database: Database) -> tuple[Subscription, FakePanel, FakePanel]:
    main = FakePanel(name="main", inbounds=[make_inbound(1), make_inbound(2)])
    whitelist = FakePanel(name="whitelist", inbounds=[make_inbound(3)])
    sub = await make_subscription(database, panels=[main], whitelist_panel=whitelist)
    await sub.business_svc.add_new_user("alice", "Alice", limit=10)
    return sub, main, whitelist


async def device_rows(database: Database, username: str = "alice") -> list[dict[str, object]]:
    async with database.connection() as conn:
        return [
            dict(row)
            for row in await conn.rows(
                "SELECT d.* FROM devices d JOIN users u USING(account_id) WHERE u.username = ? ORDER BY d.created_at, d.id",
                (username,),
            )
        ]


@pytest.mark.asyncio
async def test_first_slot_and_add_provision_every_panel_and_inbound(
    lifecycle: tuple[Subscription, FakePanel, FakePanel],
) -> None:
    sub, main, whitelist = lifecycle
    first = (await device_rows(sub.res.db))[0]
    assert first["state"] == "active"
    assert main.clients[0].uuid == whitelist.clients[0].uuid == first["uuid"]
    assert main.clients[0].inboundIds == [1, 2]
    assert whitelist.clients[0].inboundIds == [3]
    with pytest.raises(ConflictError, match="limit"):
        await sub.device_svc.create_device("alice", "Laptop")
    await sub.device_svc.set_device_limit("alice", 2)
    device_id = await sub.device_svc.create_device("alice", "Laptop")
    second = next(row for row in await device_rows(sub.res.db) if row["id"] == device_id)
    assert second["panel_email"] != first["panel_email"]
    assert second["uuid"] != first["uuid"]
    assert len(main.clients) == len(whitelist.clients) == 2
    assert parse_qs(urlsplit(await sub.device_svc.get_link("alice", device_id)).query)["token"] == [
        second["token"]
    ]
    await sub.device_svc.rename_device("alice", device_id, "Renamed")
    assert (
        next(row for row in await device_rows(sub.res.db) if row["id"] == device_id)["panel_email"]
        == second["panel_email"]
    )


@pytest.mark.asyncio
async def test_reset_only_rotates_selected_slot_and_preserves_sessions_and_usage(
    lifecycle: tuple[Subscription, FakePanel, FakePanel],
) -> None:
    sub, main, whitelist = lifecycle
    await sub.device_svc.set_device_limit("alice", 0)
    selected = await sub.device_svc.create_device("alice", "Laptop")
    before = await device_rows(sub.res.db)
    other = next(row for row in before if row["id"] != selected)
    old = next(row for row in before if row["id"] == selected)
    await sub.res.db.set_auth_token("alice", "session")
    for panel in (main, whitelist):
        panel.clients = [
            replace(client, traffic=replace(client.traffic, up=17, down=23))
            if client.email == old["panel_email"] and client.traffic is not None
            else client
            for client in panel.clients
        ]
    await sub.device_svc.reset_device("alice", selected)
    after = next(row for row in await device_rows(sub.res.db) if row["id"] == selected)
    assert after["panel_email"] == old["panel_email"]
    assert after["token"] != old["token"]
    assert after["uuid"] != old["uuid"]
    assert after["generation"] == 2
    assert next(row for row in await device_rows(sub.res.db) if row["id"] != selected) == other
    assert await sub.res.db.user_by_token(str(old["token"])) is None
    assert await sub.res.db.user_by_token(str(after["token"])) is not None
    user = await sub.res.db.get_user("alice")
    assert user is not None
    assert user["auth_token"] == "session"
    assert (user["bw_used"], user["wl_used"]) == (40, 40)
    for panel in (main, whitelist):
        assert all(client.uuid != old["uuid"] for client in panel.clients)
    await sub.device_svc.recover_user("alice")
    assert (await sub.user_svc.user("alice"))["bw_used"] == 40


@pytest.mark.asyncio
async def test_partial_reset_revokes_token_blocks_link_and_recovers_forward(
    lifecycle: tuple[Subscription, FakePanel, FakePanel],
) -> None:
    sub, main, whitelist = lifecycle
    device = (await device_rows(sub.res.db))[0]
    whitelist._post_error = OSError("private upstream failure")
    with pytest.raises(PanelUnavailableError, match="pending") as error:
        await sub.device_svc.reset_device("alice", str(device["id"]))
    assert "private" not in str(error.value)
    assert (await device_rows(sub.res.db))[0]["state"] == "resetting"
    assert await sub.res.db.user_by_token(str(device["token"])) is None
    with pytest.raises(ConflictError):
        await sub.device_svc.get_link("alice", str(device["id"]))
    with pytest.raises(ConflictError):
        await sub.business_svc.delete_user("alice")
    with pytest.raises(ConflictError):
        await sub.device_svc.reconcile_user("alice")
    whitelist._post_error = None
    await sub.device_svc.recover_user("alice")
    after = (await device_rows(sub.res.db))[0]
    assert after["state"] == "active"
    assert main.clients[0].uuid == whitelist.clients[0].uuid == after["uuid"]
    assert not await sub.device_svc.intents.operations()


@pytest.mark.asyncio
async def test_partial_create_reserves_count_and_is_not_revealable(
    lifecycle: tuple[Subscription, FakePanel, FakePanel],
) -> None:
    sub, _main, whitelist = lifecycle
    await sub.device_svc.set_device_limit("alice", 2)
    whitelist._post_error = OSError("unavailable")
    with pytest.raises(PanelUnavailableError):
        await sub.device_svc.create_device("alice", "Laptop")
    operation = (await sub.device_svc.intents.operations("alice"))[0]
    with pytest.raises(ConflictError):
        await sub.device_svc.get_link("alice", operation.device_id)
    with pytest.raises(ConflictError):
        await sub.device_svc.create_device("alice", "another")
    whitelist._post_error = None
    await sub.device_svc.recover_user("alice")
    assert len(await device_rows(sub.res.db)) == 2
    assert await sub.device_svc.get_link("alice", operation.device_id)


@pytest.mark.asyncio
async def test_delete_is_durable_and_final_slot_is_protected(
    lifecycle: tuple[Subscription, FakePanel, FakePanel],
) -> None:
    sub, main, whitelist = lifecycle
    await sub.device_svc.set_device_limit("alice", 0)
    second = await sub.device_svc.create_device("alice", "Laptop")
    old = next(row for row in await device_rows(sub.res.db) if row["id"] == second)
    whitelist._post_error = OSError("unavailable")
    with pytest.raises(PanelUnavailableError):
        await sub.device_svc.delete_device("alice", second)
    assert await sub.res.db.user_by_token(str(old["token"])) is None
    assert all(client.email != old["panel_email"] for client in main.clients)
    assert len(await device_rows(sub.res.db)) == 2
    whitelist._post_error = None
    await sub.device_svc.recover_user("alice")
    first = (await device_rows(sub.res.db))[0]
    with pytest.raises(ConflictError, match="final"):
        await sub.device_svc.delete_device("alice", str(first["id"]))
    assert len(main.clients) == len(whitelist.clients) == 1


@pytest.mark.asyncio
async def test_foreign_identity_is_never_overwritten(
    lifecycle: tuple[Subscription, FakePanel, FakePanel],
) -> None:
    sub, main, whitelist = lifecycle
    await sub.device_svc.set_device_limit("alice", 2)
    operation_id, device_id = await sub.device_svc.intents.reserve_create(
        "alice", "Laptop", await sub.device_svc.targets()
    )
    operation = next(
        row for row in await sub.device_svc.intents.operations() if row.id == operation_id
    )
    assert operation.new is not None
    foreign = make_panel_client(operation.new["panel_email"], [3], uuid="foreign")
    whitelist.clients.append(foreign)
    with pytest.raises(ConflictError, match="already in use"):
        await sub.device_svc.recover_user("alice")
    assert len(main.clients) == 1
    assert foreign in whitelist.clients
    assert (await sub.device_svc.intents.operations())[0].device_id == device_id


@pytest.mark.asyncio
async def test_account_delete_cleans_all_slots_before_removing_owner(
    lifecycle: tuple[Subscription, FakePanel, FakePanel],
) -> None:
    sub, main, whitelist = lifecycle
    await sub.device_svc.set_device_limit("alice", 0)
    await sub.device_svc.create_device("alice", "Laptop")
    old = await device_rows(sub.res.db)
    whitelist._post_error = OSError("unavailable")
    with pytest.raises(PanelUnavailableError):
        await sub.business_svc.delete_user("alice")
    assert await sub.res.db.user_exists("alice")
    for device in old:
        assert await sub.res.db.user_by_token(str(device["token"])) is None
    whitelist._post_error = None
    await sub.device_svc.recover_user("alice")
    assert not await sub.res.db.user_exists("alice")
    assert not main.clients
    assert not whitelist.clients
    assert not await sub.device_svc.intents.operations()


@pytest.mark.asyncio
async def test_account_creation_compensates_partial_failure_and_refunds_code(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    main = FakePanel(name="main", inbounds=[make_inbound(1)])
    whitelist = FakePanel(name="whitelist", inbounds=[make_inbound(2)])

    def fail(_url: str, **_kwargs: object) -> Response:
        whitelist._get_error = OSError("read unavailable")
        raise OSError("write result unknown")

    monkeypatch.setattr(whitelist, "post", fail)
    sub = await make_subscription(database, panels=[main], whitelist_panel=whitelist)
    await database.add_code("registration", "register", uses=1)
    with pytest.raises(PanelUnavailableError):
        await sub.business_code_svc.register_with_code(
            code="registration",
            username="alice",
            displayname="Alice",
            ext_username="alice",
            ext_password="long-enough-password",
        )
    # Cleanup is also unavailable, so code/owner/claims remain reserved.
    assert await database.user_exists("alice")
    async with database.connection() as conn:
        assert (await conn.rows("SELECT uses FROM codes"))[0][0] == 0
    whitelist._get_error = None
    monkeypatch.undo()
    await sub.device_svc.recover_user("alice")
    assert not await database.user_exists("alice")
    assert not main.clients
    assert not whitelist.clients
    code = await database.get_code("registration")
    assert code is not None
    assert code["uses"] == 1
    await sub.device_svc.recover_user("alice")
    code = await database.get_code("registration")
    assert code is not None
    assert code["uses"] == 1


@pytest.mark.asyncio
async def test_successful_registration_publishes_first_slot(database: Database) -> None:
    panel = FakePanel(name="main", inbounds=[make_inbound(1)])
    sub = await make_subscription(database, panels=[panel])
    await database.add_code("registration", "register", uses=1)
    result = await sub.business_code_svc.register_with_code(
        code="registration",
        username="alice",
        displayname="Alice",
        ext_username="alice",
        ext_password="long-enough-password",
    )
    assert len(panel.clients) == 1
    assert panel.clients[0].uuid == result.uuid
    assert not await database.registration_pending("alice")
    assert await database.get_code("registration") is None
    assert (await device_rows(database))[0]["state"] == "active"


@pytest.mark.asyncio
async def test_ownership_no_panels_and_removed_implicit_reset(
    lifecycle: tuple[Subscription, FakePanel, FakePanel], database: Database
) -> None:
    sub, _main, _whitelist = lifecycle
    device_id = str((await device_rows(database))[0]["id"])
    with pytest.raises(NotFoundError):
        await sub.device_svc.get_link("bob", device_id)
    with pytest.raises(NotFoundError):
        await sub.device_svc.reset_device("bob", device_id)
    with pytest.raises(ValidationError, match="Select a device"):
        await sub.business_svc.reset_user("alice")
    empty = await make_subscription(database, panels=[])
    with pytest.raises(NoPanelsConfiguredError):
        await empty.device_svc.create_device("alice", "Laptop")


@pytest.mark.asyncio
async def test_limit_decrease_preserves_devices_and_concurrent_create_is_bounded(
    lifecycle: tuple[Subscription, FakePanel, FakePanel],
) -> None:
    sub, _main, _whitelist = lifecycle
    await sub.device_svc.set_device_limit("alice", 2)
    results = await asyncio.gather(
        sub.device_svc.create_device("alice", "one"),
        sub.device_svc.create_device("alice", "two"),
        return_exceptions=True,
    )
    assert sum(isinstance(item, str) for item in results) == 1
    assert sum(isinstance(item, ConflictError) for item in results) == 1
    await sub.device_svc.set_device_limit("alice", 1)
    assert len(await device_rows(sub.res.db)) == 2
    with pytest.raises(ConflictError, match="limit"):
        await sub.device_svc.create_device("alice", "three")


@pytest.mark.asyncio
async def test_active_ban_survives_reset_and_new_slots(
    lifecycle: tuple[Subscription, FakePanel, FakePanel],
) -> None:
    sub, main, whitelist = lifecycle
    await sub.device_svc.set_device_limit("alice", 0)
    async with sub.res.db.transaction(immediate=True) as conn:
        await conn.execute(
            "UPDATE account_security SET active_ban_id = 'ban', ban_started_at = 1, ban_expires_at = 9999999999, strikes = 2"
        )
    first = (await device_rows(sub.res.db))[0]
    await sub.device_svc.reset_device("alice", str(first["id"]))
    await sub.device_svc.create_device("alice", "Laptop")
    assert all(not client.enable for panel in (main, whitelist) for client in panel.clients)
    async with sub.res.db.connection() as conn:
        assert (await conn.rows("SELECT active_ban_id, strikes FROM account_security"))[0][
            "strikes"
        ] == 2


@pytest.mark.asyncio
async def test_changed_panel_identity_blocks_recovery(
    lifecycle: tuple[Subscription, FakePanel, FakePanel],
) -> None:
    sub, _main, whitelist = lifecycle
    first = (await device_rows(sub.res.db))[0]
    whitelist._post_error = OSError("unavailable")
    with pytest.raises(PanelUnavailableError):
        await sub.device_svc.reset_device("alice", str(first["id"]))
    original = sub.panels.pop()
    try:
        with pytest.raises(ConflictError, match="original panel"):
            await sub.device_svc.recover_user("alice")
        assert await sub.device_svc.intents.operations()
    finally:
        sub.panels.append(original)


@pytest.mark.asyncio
async def test_committed_audit_failure_does_not_repeat_reset(
    lifecycle: tuple[Subscription, FakePanel, FakePanel], monkeypatch: pytest.MonkeyPatch
) -> None:
    sub, _main, _whitelist = lifecycle
    device_id = str((await device_rows(sub.res.db))[0]["id"])

    async def fail(**_kwargs: object) -> None:
        raise OSError("audit unavailable")

    monkeypatch.setattr(sub.audit_svc, "audit", fail)
    with pytest.raises(CommittedAuditError) as error:
        await sub.device_svc.reset_device("alice", device_id)
    assert error.value.result == {"device_id": device_id}
    assert (await device_rows(sub.res.db))[0]["generation"] == 2
    await sub.device_svc.recover_user("alice")
    assert (await device_rows(sub.res.db))[0]["generation"] == 2


@pytest.mark.asyncio
async def test_lost_add_reply_is_recovered_by_fresh_identity_read(
    lifecycle: tuple[Subscription, FakePanel, FakePanel], monkeypatch: pytest.MonkeyPatch
) -> None:
    sub, main, _whitelist = lifecycle
    await sub.device_svc.set_device_limit("alice", 2)
    post = main.post
    lost = False

    def lose_reply(url: str, **kwargs: object) -> Response:
        nonlocal lost
        response = post(url, **kwargs)
        if "clients/add" in url and not lost:
            lost = True
            raise OSError("reply lost after commit")
        return response

    monkeypatch.setattr(main, "post", lose_reply)
    with pytest.raises(PanelUnavailableError):
        await sub.device_svc.create_device("alice", "Laptop")
    assert len(main.clients) == 2
    await sub.device_svc.recover_user("alice")
    assert len(main.clients) == 2
    assert not await sub.device_svc.intents.operations()


@pytest.mark.asyncio
async def test_partial_reset_recovers_after_database_and_runtime_restart(
    lifecycle: tuple[Subscription, FakePanel, FakePanel],
) -> None:
    from db import Database

    sub, main, whitelist = lifecycle
    database = sub.res.db
    first = (await device_rows(database))[0]
    whitelist._post_error = OSError("unavailable")
    with pytest.raises(PanelUnavailableError):
        await sub.device_svc.reset_device("alice", str(first["id"]))
    await close_subscription(sub)
    await database.close()
    restarted_db = Database(path=database.path, start_backup=False)
    await restarted_db.start()
    fresh = await make_subscription(restarted_db, panels=[main], whitelist_panel=whitelist)
    try:
        assert await restarted_db.user_by_token(str(first["token"])) is None
        whitelist._post_error = None
        await fresh.start()
        after = (await device_rows(restarted_db))[0]
        assert after["generation"] == 2
        assert main.clients[0].uuid == whitelist.clients[0].uuid == after["uuid"]
        await fresh.device_svc.recover_user("alice")
        assert (await device_rows(restarted_db))[0]["generation"] == 2
    finally:
        await close_subscription(fresh)
        await restarted_db.close()


def mock_builders(monkeypatch: pytest.MonkeyPatch) -> None:
    def links(**kwargs: object) -> str:
        return str(kwargs["user_uuid"])

    def description(**_kwargs: object) -> str:
        return "description"

    monkeypatch.setattr("builders.build_link_array", links)
    monkeypatch.setattr("builders.build_json", links)
    monkeypatch.setattr("builders.build_description", description)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ua", "force_json"), [("v2ray", ""), ("Happ/1.0", ""), ("v2rayn", ""), ("client", "1")]
)
async def test_cached_credentials_cannot_survive_reset_or_delete(
    lifecycle: tuple[Subscription, FakePanel, FakePanel],
    monkeypatch: pytest.MonkeyPatch,
    ua: str,
    force_json: str,
) -> None:
    sub, _main, _whitelist = lifecycle
    mock_builders(monkeypatch)
    first = (await device_rows(sub.res.db))[0]
    app = Quart(__name__)
    async with app.app_context():
        response, status = await get_subscription(
            sub, token=str(first["token"]), lang="en", ua=ua, force_json=force_json
        )
        assert status == 200
        assert await response.get_data(as_text=True) == first["uuid"]
        assert _subscription_cache[sub]
        await sub.device_svc.reset_device("alice", str(first["id"]))
        assert not _subscription_cache[sub]
        _, status = await get_subscription(
            sub, token=str(first["token"]), lang="en", ua=ua, force_json=force_json
        )
        assert status == 401
        after = (await device_rows(sub.res.db))[0]
        response, status = await get_subscription(
            sub, token=str(after["token"]), lang="en", ua=ua, force_json=force_json
        )
        assert status == 200
        assert await response.get_data(as_text=True) == after["uuid"]
        await sub.device_svc.set_device_limit("alice", 0)
        await sub.device_svc.create_device("alice", "Laptop")
        await sub.device_svc.delete_device("alice", str(after["id"]))
        _, status = await get_subscription(
            sub, token=str(after["token"]), lang="en", ua=ua, force_json=force_json
        )
        assert status == 401


@pytest.mark.asyncio
async def test_inflight_generation_revalidates_after_reset(
    lifecycle: tuple[Subscription, FakePanel, FakePanel], monkeypatch: pytest.MonkeyPatch
) -> None:
    sub, _main, _whitelist = lifecycle
    mock_builders(monkeypatch)
    first = (await device_rows(sub.res.db))[0]
    started, release = asyncio.Event(), asyncio.Event()
    original = sub.bandwidth_svc.subscription_bandwidth

    async def pause(email: str, uid: str) -> BandwidthInfo:
        started.set()
        await release.wait()
        return await original(email, uid)

    monkeypatch.setattr(sub.bandwidth_svc, "subscription_bandwidth", pause)
    app = Quart(__name__)
    async with app.app_context():
        task = asyncio.create_task(
            get_subscription(sub, token=str(first["token"]), lang="en", ua="v2ray", force_json="")
        )
        await started.wait()
        try:
            await sub.device_svc.reset_device("alice", str(first["id"]))
        finally:
            release.set()
        response, status = await task
        assert status == 401
        assert str(first["uuid"]) not in await response.get_data(as_text=True)
        assert not _subscription_cache.get(sub)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ua", "force_json"),
    [("Happ/1 Android", ""), ("v2rayN Windows", ""), ("client", "1"), ("client", "")],
)
async def test_subscription_selects_each_slot_and_rechecks_account_state(
    lifecycle: tuple[Subscription, FakePanel, FakePanel],
    monkeypatch: pytest.MonkeyPatch,
    ua: str,
    force_json: str,
) -> None:
    sub, _, _ = lifecycle
    mock_builders(monkeypatch)
    calls: list[bool] = []

    def render(**kwargs: object) -> str:
        calls.append(bool(kwargs["status"]))
        return str(kwargs["user_uuid"])

    monkeypatch.setattr("builders.build_link_array", render)
    monkeypatch.setattr("builders.build_json", render)
    await sub.device_svc.set_device_limit("alice", 2)
    await sub.device_svc.create_device("alice", "Laptop")
    slots = await device_rows(sub.res.db)
    async with Quart(__name__).app_context():
        for slot in slots:
            for _ in range(2):
                response, status = await get_subscription(
                    sub, token=str(slot["token"]), lang="en", ua=ua, force_json=force_json
                )
                assert status == 200
                assert await response.get_data(as_text=True) == slot["uuid"]
                assert response.headers["Cache-Control"] == "private, no-store"
        async with sub.res.db.transaction(immediate=True) as conn:
            await conn.execute("UPDATE users SET enabled = 0 WHERE username = 'alice'")
        # A cached response is rebuilt with the changed account state.
        response, status = await get_subscription(
            sub, token=str(slots[0]["token"]), lang="en", ua=ua, force_json=force_json
        )
        assert status == 200
        assert calls == [True, True, False]
        async with sub.res.db.transaction(immediate=True) as conn:
            await conn.execute(
                "UPDATE account_security SET active_ban_id = 'ban', ban_started_at = 1, ban_expires_at = 2"
            )
        for slot in slots:
            response, status = await get_subscription(
                sub, token=str(slot["token"]), lang="en", ua=ua, force_json=force_json
            )
            assert status == 401
            assert str(slot["uuid"]) not in await response.get_data(as_text=True)


@pytest.mark.asyncio
async def test_fetch_metadata_is_bounded_coalesced_and_never_uses_raw_user_agent(
    lifecycle: tuple[Subscription, FakePanel, FakePanel],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sub, _, _ = lifecycle
    mock_builders(monkeypatch)
    slot = (await device_rows(sub.res.db))[0]
    token = str(slot["token"])
    async with Quart(__name__).app_context():
        _, status = await get_subscription(
            sub, token="invalid", lang="en", ua="Happ/1 Android secret", force_json=""
        )
        assert status == 401
        assert (await device_rows(sub.res.db))[0]["last_fetch_at"] is None
        _, status = await get_subscription(
            sub, token=token, lang="en", ua="Happ/1 Android secret=" + "x" * 5000, force_json=""
        )
        assert status == 200
        first = (await device_rows(sub.res.db))[0]
        assert (first["client"], first["platform"]) == ("Happ", "Android")
        assert isinstance(first["last_fetch_at"], int)
        _, status = await get_subscription(
            sub, token=token, lang="en", ua="Happ/2 Windows", force_json=""
        )
        assert status == 200
        assert (await device_rows(sub.res.db))[0]["platform"] == "Android"
        # Simulate the coalescing interval passing, including for a cache hit.
        _fetch_times[sub].clear()
        async with sub.res.db.transaction(immediate=True) as conn:
            await conn.execute("UPDATE devices SET last_fetch_at = last_fetch_at - 61")
        _, status = await get_subscription(
            sub, token=token, lang="en", ua="Happ/2 Windows", force_json=""
        )
        assert status == 200
        assert (await device_rows(sub.res.db))[0]["platform"] == "Windows"

        async def render_browser(*args: object, **kwargs: object) -> str:
            return "browser"

        def is_browser(ua: str) -> bool:
            return True

        def embed(html: str, prefix: str) -> str:
            return html

        monkeypatch.setattr("builders.isbrowser", is_browser)
        monkeypatch.setattr("builders.render_template", render_browser)
        monkeypatch.setattr("builders.embed_font_faces", embed)
        _fetch_times[sub].clear()
        before_browser = (await device_rows(sub.res.db))[0]
        _, status = await get_subscription(sub, token=token, lang="en", ua="Mozilla", force_json="")
        assert status == 403
        assert (await device_rows(sub.res.db))[0] == before_browser


@pytest.mark.asyncio
async def test_metadata_write_race_with_revocation_reauthorizes_cached_response(
    lifecycle: tuple[Subscription, FakePanel, FakePanel],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sub, _, _ = lifecycle
    mock_builders(monkeypatch)
    slot = (await device_rows(sub.res.db))[0]
    token = str(slot["token"])
    async with Quart(__name__).app_context():
        assert (await get_subscription(sub, token=token, lang="en", ua="client", force_json=""))[
            1
        ] == 200
        async with sub.res.db.transaction(immediate=True) as conn:
            await conn.execute("UPDATE devices SET last_fetch_at = NULL WHERE id = ?", (slot["id"],))
        _fetch_times[sub].clear()
        entered, release = asyncio.Event(), asyncio.Event()
        original = sub.user_svc.record_subscription_fetch

        async def pause(
            token: str,
            device_id: str,
            generation: int,
            client: str | None,
            platform: str | None,
            now: int,
        ) -> None:
            entered.set()
            await release.wait()
            await original(token, device_id, generation, client, platform, now)

        monkeypatch.setattr(sub.user_svc, "record_subscription_fetch", pause)
        task = asyncio.create_task(
            get_subscription(sub, token=token, lang="en", ua="client", force_json="")
        )
        await entered.wait()
        try:
            await sub.device_svc.reset_device("alice", str(slot["id"]))
        finally:
            release.set()
        response, status = await task
        assert status == 401
        assert str(slot["uuid"]) not in await response.get_data(as_text=True)
        assert (await device_rows(sub.res.db))[0]["last_fetch_at"] is None


@pytest.mark.asyncio
async def test_metadata_failure_is_throttled_and_does_not_break_delivery(
    lifecycle: tuple[Subscription, FakePanel, FakePanel],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sub, _, _ = lifecycle
    mock_builders(monkeypatch)
    token = str((await device_rows(sub.res.db))[0]["token"])
    writes = 0

    async def fail(
        token: str,
        device_id: str,
        generation: int,
        client: str | None,
        platform: str | None,
        now: int,
    ) -> None:
        nonlocal writes
        writes += 1
        raise RuntimeError("untrusted-secret")

    monkeypatch.setattr(sub.user_svc, "record_subscription_fetch", fail)
    async with Quart(__name__).app_context():
        for _ in range(2):
            response, status = await get_subscription(
                sub, token=token, lang="en", ua="client", force_json=""
            )
            assert status == 200
            assert "untrusted-secret" not in await response.get_data(as_text=True)
    assert writes == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("transition", ["disable", "ban", "delete"])
async def test_inflight_generation_revalidates_account_transitions(
    lifecycle: tuple[Subscription, FakePanel, FakePanel],
    monkeypatch: pytest.MonkeyPatch,
    transition: str,
) -> None:
    sub, _, _ = lifecycle
    mock_builders(monkeypatch)
    slot = (await device_rows(sub.res.db))[0]
    entered, release = asyncio.Event(), asyncio.Event()
    original = sub.bandwidth_svc.subscription_bandwidth

    async def pause(email: str, uuid: str) -> BandwidthInfo:
        entered.set()
        await release.wait()
        return await original(email, uuid)

    monkeypatch.setattr(sub.bandwidth_svc, "subscription_bandwidth", pause)
    async with Quart(__name__).app_context():
        task = asyncio.create_task(
            get_subscription(sub, token=str(slot["token"]), lang="en", ua="client", force_json="")
        )
        await entered.wait()
        try:
            async with sub.res.db.transaction(immediate=True) as conn:
                if transition == "disable":
                    await conn.execute("UPDATE users SET enabled = 0 WHERE username = 'alice'")
                elif transition == "ban":
                    await conn.execute(
                        "UPDATE account_security SET active_ban_id = 'ban', ban_started_at = 1, ban_expires_at = 2"
                    )
                else:
                    await conn.execute("DELETE FROM users WHERE username = 'alice'")
        finally:
            release.set()
        response, status = await task
        assert status == 401
        assert str(slot["uuid"]) not in await response.get_data(as_text=True)


@pytest.mark.asyncio
async def test_cancellation_settles_provisioning_before_releasing_account_lock(
    lifecycle: tuple[Subscription, FakePanel, FakePanel], monkeypatch: pytest.MonkeyPatch
) -> None:
    sub, _main, _whitelist = lifecycle
    await sub.device_svc.set_device_limit("alice", 2)
    entered, release = asyncio.Event(), asyncio.Event()
    original = sub.device_svc._post

    async def pause(panel: XUiSession, route: str, body: Mapping[str, JsonValue]) -> None:
        if "clients/add" in route:
            entered.set()
            await release.wait()
        await original(panel, route, body)

    monkeypatch.setattr(sub.device_svc, "_post", pause)
    task = asyncio.create_task(sub.device_svc.create_device("alice", "Laptop"))
    await entered.wait()
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    # Caller cancellation is immediate; the registry still owns the mutation.
    # A subsequent account mutation must wait for its complete settlement.
    await sub.device_svc.set_device_limit("alice", 2)
    assert len(await device_rows(sub.res.db)) == 2
    assert all(row["state"] == "active" for row in await device_rows(sub.res.db))
    assert not await sub.device_svc.intents.operations()
    assert sub.res.coordinator.lock_count == 0


@pytest.mark.asyncio
async def test_delete_account_and_reset_share_account_serialization(
    lifecycle: tuple[Subscription, FakePanel, FakePanel],
) -> None:
    sub, main, whitelist = lifecycle
    device_id = str((await device_rows(sub.res.db))[0]["id"])
    outcomes = await asyncio.gather(
        sub.device_svc.reset_device("alice", device_id),
        sub.business_svc.delete_user("alice"),
        return_exceptions=True,
    )
    assert all(outcome is None for outcome in outcomes)
    assert not await sub.res.db.user_exists("alice")
    assert not main.clients
    assert not whitelist.clients
    assert not await sub.device_svc.intents.operations()


@pytest.mark.asyncio
async def test_password_reset_identity_is_independent_of_device_reset(
    lifecycle: tuple[Subscription, FakePanel, FakePanel],
) -> None:
    sub, _main, _whitelist = lifecycle
    await sub.business_svc.add_new_user(
        "bob", "Bob", ext_username="bob", ext_password="long-enough-password"
    )
    password_url = await sub.account_svc.issue_password_reset("bob")
    password_token = parse_qs(urlsplit(password_url).query)["token"][0]
    before = await sub.account_svc.password_reset(password_token)
    device_id = str((await device_rows(sub.res.db, "bob"))[0]["id"])
    await sub.device_svc.reset_device("bob", device_id)
    assert await sub.account_svc.password_reset(password_token) == before
    await sub.business_svc.delete_user("bob")
    await sub.business_svc.add_new_user(
        "bob", "Bob", ext_username="bob", ext_password="long-enough-password"
    )
    with pytest.raises(NotFoundError):
        await sub.account_svc.password_reset(password_token)


@pytest.mark.asyncio
async def test_observed_positive_delta_is_durable_when_following_sample_is_missing(
    lifecycle: tuple[Subscription, FakePanel, FakePanel], monkeypatch: pytest.MonkeyPatch
) -> None:
    sub, main, _whitelist = lifecycle
    first = (await device_rows(sub.res.db))[0]
    original = sub.panel_svc.client_traffic
    reads = 0

    async def sample(panel: XUiSession, email: str) -> ClientTraffic | None:
        nonlocal reads
        if panel.name == main.name:
            reads += 1
            if reads == 1:
                return replace(make_client(str(first["uuid"]), 40, 60), email=email)
            return None
        return await original(panel, email)

    monkeypatch.setattr(sub.panel_svc, "client_traffic", sample)
    with pytest.raises(PanelUnavailableError):
        await sub.device_svc.reset_device("alice", str(first["id"]))
    assert (await sub.user_svc.user("alice"))["bw_used"] == 100
    assert (await device_rows(sub.res.db))[0]["state"] == "resetting"
    assert main.clients[0].uuid == first["uuid"]


@pytest.mark.asyncio
async def test_missing_old_counter_is_not_treated_as_zero(
    lifecycle: tuple[Subscription, FakePanel, FakePanel],
) -> None:
    sub, main, _whitelist = lifecycle
    device_id = str((await device_rows(sub.res.db))[0]["id"])
    main.clients.clear()
    with pytest.raises(PanelUnavailableError):
        await sub.device_svc.reset_device("alice", device_id)
    assert (await device_rows(sub.res.db))[0]["state"] == "resetting"
    assert not main.clients


@pytest.mark.asyncio
async def test_lost_delete_reply_preserves_settlement_checkpoint(
    lifecycle: tuple[Subscription, FakePanel, FakePanel], monkeypatch: pytest.MonkeyPatch
) -> None:
    sub, main, _whitelist = lifecycle
    device_id = str((await device_rows(sub.res.db))[0]["id"])
    original = main.post
    lost = False

    def lose_reply(url: str, **kwargs: object) -> Response:
        nonlocal lost
        response = original(url, **kwargs)
        if "clients/del/" in url and not lost:
            lost = True
            raise OSError("reply lost")
        return response

    monkeypatch.setattr(main, "post", lose_reply)
    with pytest.raises(PanelUnavailableError):
        await sub.device_svc.reset_device("alice", device_id)
    assert not main.clients
    assert await sub.res.db.list_metadata("device_retired:")
    await sub.device_svc.recover_user("alice")
    assert (await device_rows(sub.res.db))[0]["generation"] == 2
    assert not await sub.res.db.list_metadata("device_retired:")


@pytest.mark.asyncio
async def test_unwritten_registration_is_compensated_on_startup(database: Database) -> None:
    panel = FakePanel(name="main", inbounds=[make_inbound(1)])
    sub = await make_subscription(database, panels=[panel])
    await database.add_code("registration", "register", uses=1)
    await database.register_with_code(
        code="registration",
        username="alice",
        uuid="pending-uuid",
        token="pending-token",
        fingerprint="chrome",
        displayname="Alice",
        ext_username="alice",
        ext_password_hash="hash",
        device_targets=await sub.device_svc.targets(),
    )
    await sub.start()
    assert not await database.user_exists("alice")
    code = await database.get_code("registration")
    assert code is not None
    assert code["uses"] == 1
    assert not panel.posts
    assert not await sub.device_svc.intents.operations()


@pytest.mark.asyncio
async def test_reset_preserves_existing_panel_settings(
    lifecycle: tuple[Subscription, FakePanel, FakePanel],
) -> None:
    sub, main, _whitelist = lifecycle
    main.clients = [
        replace(client, flow="", comment="custom comment", tgId=123) for client in main.clients
    ]
    device_id = str((await device_rows(sub.res.db))[0]["id"])
    await sub.device_svc.reset_device("alice", device_id)
    assert main.clients[0].flow == ""
    assert main.clients[0].comment == "custom comment"
    assert main.clients[0].tgId == 123


@pytest.mark.asyncio
async def test_counter_drop_preserves_observed_growth_and_requires_confirmation(
    lifecycle: tuple[Subscription, FakePanel, FakePanel], monkeypatch: pytest.MonkeyPatch
) -> None:
    sub, main, _whitelist = lifecycle
    first = (await device_rows(sub.res.db))[0]
    async with sub.res.db.transaction(immediate=True) as conn:
        await conn.execute("UPDATE users SET bw_used = 100 WHERE username = 'alice'")
        await conn.execute("UPDATE usage_baselines SET up = 100, total = 100 WHERE kind = 'main'")
    values = iter([200, 50, 60, 70])
    original = sub.panel_svc.client_traffic

    async def sample(panel: XUiSession, email: str) -> ClientTraffic | None:
        if panel.name == main.name:
            return replace(make_client(str(first["uuid"]), next(values), 0), email=email)
        return await original(panel, email)

    monkeypatch.setattr(sub.panel_svc, "client_traffic", sample)
    with pytest.raises(PanelUnavailableError):
        await sub.device_svc.reset_device("alice", str(first["id"]))
    assert (await sub.user_svc.user("alice"))["bw_used"] == 200
    assert main.clients[0].uuid == first["uuid"]
    await sub.device_svc.recover_user("alice")
    assert (await sub.user_svc.user("alice"))["bw_used"] == 270
    assert (await device_rows(sub.res.db))[0]["generation"] == 2
