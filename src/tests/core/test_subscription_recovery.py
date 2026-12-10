from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

from db.database import Database
from db.device_intents import DeviceIntentStore
from errors import (
    ConflictError,
    NotFoundError,
    PanelUnavailableError,
)
from session.transport import PanelResponse
from tests.support.panels import FakePanel, make_inbound, make_panel_client
from tests.support.subscriptions import close_subscription, make_subscription
from tests.support.users import USER_UUID

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Coroutine, Mapping, Sequence
    from pathlib import Path

    from config import JsonValue
    from db.device_intents import DeviceOperation
    from session.client import XUiSession

NEW_UUID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"


@pytest.mark.asyncio
async def test_subscription_start_runs_recovery_once(
    async_db: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sub = await make_subscription(async_db, tmp_path)
    calls: list[str] = []

    async def recover_codes() -> None:
        calls.append("codes")
        await asyncio.sleep(0)

    async def recover_users() -> None:
        calls.append("users")

    monkeypatch.setattr(sub.business_code_svc, "recover_rollback_failures", recover_codes)
    monkeypatch.setattr(sub.business_svc, "recover_pending", recover_users)
    try:
        await asyncio.gather(sub.start(), sub.start())
        await sub.start()
        assert calls == ["codes", "users"]
    finally:
        await close_subscription(sub)


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement", [False, True])
async def test_recovery_rechecks_device_intent_after_waiting_for_ownership(
    async_db: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    replacement: bool,
) -> None:
    panel = FakePanel(inbounds=[make_inbound(1)])
    sub = await make_subscription(async_db, tmp_path, [panel])
    recovery_waiting = asyncio.Event()
    run = sub.res.coordinator.run

    async def observe_run[T](
        users: Sequence[str], operation: Callable[[], Coroutine[object, object, T]], *, name: str
    ) -> T:
        if name == "core:recover-device-snapshot":
            recovery_waiting.set()
        return await run(users, operation, name=name)

    monkeypatch.setattr(sub.res.coordinator, "run", observe_run)
    try:
        await async_db.create_user(
            username="alice", uuid=NEW_UUID, token="a" * 40, fingerprint="chrome",
            displayname="Alice", device_targets=await sub.device_svc.targets(),
        )
        original = (await sub.device_svc.intents.operations("alice"))[0]
        assert original.new is not None
        panel.clients.append(make_panel_client(original.new["panel_email"], [1], uuid=NEW_UUID))

        async def finish_and_replace() -> asyncio.Task[None]:
            recovery = asyncio.create_task(sub.device_svc.recover_pending())
            await asyncio.wait_for(recovery_waiting.wait(), timeout=5)
            await sub.device_svc.intents.finish(original)
            if replacement:
                await sub.device_svc.intents.reserve_retirement(
                    "alice", original.device_id, "reset", await sub.device_svc.targets()
                )
            return recovery

        recovery = await run(["alice"], finish_and_replace, name="test:replace-device-intent")
        await recovery
        assert await async_db.user_exists("alice")
        assert len(panel.clients) == 1
        assert panel.clients[0].uuid == NEW_UUID
        assert panel.posts == []
        pending = await sub.device_svc.intents.operations("alice")
        assert len(pending) == int(replacement)
        if pending:
            assert pending[0].kind == "reset"
            assert pending[0].id != original.id
        assert await async_db.get_metadata("user_sync_pending:alice") is None
    finally:
        await close_subscription(sub)


@pytest.mark.asyncio
async def test_registration_recovery_does_not_rollback_confirmed_registration(
    async_db: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    panel = FakePanel(inbounds=[make_inbound(1)])
    sub = await make_subscription(async_db, tmp_path, [panel])
    confirmation_ready = asyncio.Event()
    recovery_waiting = asyncio.Event()
    finish = sub.device_svc.intents.finish
    run = sub.res.coordinator.run

    async def delayed_confirm(operation: DeviceOperation) -> None:
        confirmation_ready.set()
        await asyncio.wait_for(recovery_waiting.wait(), timeout=5)
        await finish(operation)

    async def observe_run[T](
        users: Sequence[str], operation: Callable[[], Coroutine[object, object, T]], *, name: str
    ) -> T:
        if name == "core:recover-device-snapshot":
            recovery_waiting.set()
        return await run(users, operation, name=name)

    monkeypatch.setattr(sub.device_svc.intents, "finish", delayed_confirm)
    monkeypatch.setattr(sub.res.coordinator, "run", observe_run)
    try:
        await sub.code_svc.add_code("invite", "register")
        async with asyncio.TaskGroup() as group:
            registration = group.create_task(
                sub.business_code_svc.register_with_code(
                    code="invite",
                    username="alice",
                    displayname="Alice",
                    ext_username="alice",
                    ext_password="secret",
                ),
            )
            await asyncio.wait_for(confirmation_ready.wait(), timeout=5)
            group.create_task(sub.device_svc.recover_pending())
        created = registration.result()
        user = await async_db.get_user("alice")
        assert user is not None
        devices = await async_db.list_usage_devices()
        assert len(devices) == 1
        assert devices[0]["uuid"] == created.uuid
        assert len(panel.clients) == 1
        assert panel.clients[0].uuid == created.uuid
        assert await async_db.pending_registrations() == []
        assert await async_db.get_code("invite") is None
        assert await async_db.get_metadata("registration_rollback_failed:alice") is None
    finally:
        await close_subscription(sub)


@pytest.mark.asyncio
async def test_registration_recovery_skips_replaced_pending_identity(
    async_db: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    panel = FakePanel(inbounds=[make_inbound(1)], clients=[make_panel_client("alice", [1])])
    sub = await make_subscription(async_db, tmp_path, [panel])
    recovery_waiting = asyncio.Event()
    run = sub.res.coordinator.run

    async def observe_run[T](
        users: Sequence[str], operation: Callable[[], Coroutine[object, object, T]], *, name: str
    ) -> T:
        if name == "core:recover-device-snapshot":
            recovery_waiting.set()
        return await run(users, operation, name=name)

    async def register(uuid: str, code: str) -> None:
        await async_db.register_with_code(
            code=code,
            username="alice",
            uuid=uuid,
            token=uuid,
            fingerprint="chrome",
            displayname="Alice",
            ext_username="alice",
            ext_password_hash="hash",
            device_targets=await sub.device_svc.targets(),
        )

    monkeypatch.setattr(sub.res.coordinator, "run", observe_run)
    try:
        await async_db.add_code("first", "register")
        await async_db.add_code("second", "register")

        async def replace_and_release() -> asyncio.Task[None]:
            await register(NEW_UUID, "first")
            original = (await sub.device_svc.intents.operations("alice"))[0]
            recovery = asyncio.create_task(sub.device_svc.recover_pending())
            await asyncio.wait_for(recovery_waiting.wait(), timeout=5)
            await sub.device_svc.intents.phase(original, "rollback")
            await sub.device_svc.intents.finish(original)
            await register(USER_UUID, "second")
            return recovery

        recovery = await run(["alice"], replace_and_release, name="test:replace-registration")
        await recovery
        assert await async_db.registration_identity("alice") == (USER_UUID, "second", False)
        pending = await sub.device_svc.intents.operations("alice")
        assert len(pending) == 1
        assert pending[0].kind == "account_create"
        assert pending[0].new is not None
        assert pending[0].new["uuid"] == USER_UUID
        assert panel.posts == []
        assert await async_db.get_code("second") is None
        assert await async_db.get_metadata("registration_rollback_failed:alice") is None
    finally:
        await close_subscription(sub)


@pytest.mark.asyncio
async def test_registration_recovery_preserves_marker_without_pending_identity(
    async_db: Database,
    tmp_path: Path,
) -> None:
    panel = FakePanel(inbounds=[make_inbound(1)])
    sub = await make_subscription(async_db, tmp_path, [panel])
    try:
        await sub.business_svc.add_new_user("alice", "Alice", userid=NEW_UUID)
        await async_db.set_metadata("registration_rollback_failed:alice", "123")
        await sub.business_code_svc.recover_rollback_failures()
        assert await async_db.user_exists("alice")
        assert len(panel.clients) == 1
        assert panel.clients[0].uuid == NEW_UUID
        assert await async_db.get_metadata("registration_rollback_failed:alice") == "123"
    finally:
        await close_subscription(sub)


@pytest.mark.asyncio
async def test_startup_preserves_standalone_uuid_failure_until_manual_clearance(
    async_db: Database,
    tmp_path: Path,
) -> None:
    panel = FakePanel(clients=[make_panel_client("alice", [1], uuid=NEW_UUID)])
    sub = await make_subscription(async_db, tmp_path, [panel])
    try:
        await create_alice(async_db)
        await async_db.set_metadata("uuid_rollback_failed:alice", "123:interrupted")
        await async_db.set_metadata(
            "user_delete_pending:alice",
            json.dumps({"uuid": USER_UUID, "perma": True}),
        )
        await sub.business_svc.recover_pending()
        assert await async_db.get_metadata("uuid_rollback_failed:alice") == "123:interrupted"
        assert await async_db.get_metadata("user_delete_pending:alice") is not None
        assert panel.posts == []
        with pytest.raises(ConflictError, match="UUID recovery"):
            await sub.business_svc.update_params("alice", displayname="Changed")

        # Operator repairs the panel and clears the marker, not a blind retry.
        panel.clients[0] = replace(panel.clients[0], uuid=USER_UUID)
        await async_db.delete_metadata("user_delete_pending:alice")
        await sub.business_code_svc.clear_rollback_failure("uuid", "alice")
        await sub.business_svc.update_params("alice", displayname="Changed")
        user = await async_db.get_user("alice")
        assert user is not None
        assert user["displayname"] == "Changed"
    finally:
        await close_subscription(sub)


@pytest.mark.asyncio
async def test_ambiguous_accepted_add_is_compensated(
    async_db: Database,
    tmp_path: Path,
) -> None:
    panel = FakePanel(inbounds=[make_inbound(1)])
    sub = await make_subscription(async_db, tmp_path, [panel])
    original = sub.device_svc._post

    async def lost_response(
        panel: XUiSession,
        route: str,
        body: Mapping[str, JsonValue],
    ) -> None:
        await original(panel, route, body)
        if route.endswith("clients/add"):
            sub.device_svc._post = original  # type: ignore[method-assign]
            raise PanelUnavailableError("response lost after accepted add") from None

    try:
        await sub.code_svc.add_code("invite", "register")
        sub.device_svc._post = lost_response  # type: ignore[method-assign]
        with pytest.raises(PanelUnavailableError):
            await sub.business_code_svc.register_with_code(
                code="invite",
                username="alice",
                displayname="Alice",
                ext_username="alice",
                ext_password="secret",
            )
        assert panel.clients == []
        assert not await async_db.user_exists("alice")
        assert await async_db.get_code("invite") is not None
        with pytest.raises(PanelUnavailableError):
            sub.panel_svc.response_data(
                sub.panels[0],
                PanelResponse.from_json({"success": False}, 404),
                "client query",
            )
    finally:
        await close_subscription(sub)


@pytest.mark.asyncio
async def test_registration_one_shot_code_race(async_db: Database, tmp_path: Path) -> None:
    sub = await make_subscription(async_db, tmp_path)
    try:
        await sub.code_svc.add_code("invite", "register")
        results = await asyncio.gather(
            *(
                sub.business_code_svc.register_with_code(
                    code="invite",
                    username=name,
                    displayname=name,
                    ext_username=name,
                    ext_password="secret",
                )
                for name in ("alice", "bob")
            ),
            return_exceptions=True,
        )
        assert sum(not isinstance(result, Exception) for result in results) == 1
        assert sum(isinstance(result, NotFoundError) for result in results) == 1
        assert len(await async_db.list_users()) == 1
        assert await async_db.pending_registrations() == []
    finally:
        await close_subscription(sub)


@pytest.mark.asyncio
async def test_registration_partial_writes_cleaned_before_code_refund(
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
        await sub.code_svc.add_code("invite", "register")
        with pytest.raises(PanelUnavailableError):
            await sub.business_code_svc.register_with_code(
                code="invite",
                username="alice",
                displayname="Alice",
                ext_username="alice",
                ext_password="secret",
            )
        assert accepted.clients == []
        assert not await async_db.user_exists("alice")
        code = await async_db.get_code("invite")
        assert code is not None
        assert code["uses"] == 1
        assert await async_db.pending_registrations() == []
    finally:
        await close_subscription(sub)


@pytest.mark.asyncio
async def test_failed_panel_cleanup_retains_identity_and_recovery_refunds_once(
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
    original = sub.device_svc._rollback_account

    async def fail_cleanup(username: str) -> None:
        raise PanelUnavailableError("cleanup unavailable") from None

    try:
        await sub.code_svc.add_code("invite", "register")
        sub.device_svc._rollback_account = fail_cleanup  # type: ignore[method-assign]
        with pytest.raises(PanelUnavailableError):
            await sub.business_code_svc.register_with_code(
                code="invite",
                username="alice",
                displayname="Alice",
                ext_username="alice",
                ext_password="secret",
            )
        assert await async_db.user_exists("alice")
        operations = await sub.device_svc.intents.operations("alice")
        assert len(operations) == 1
        assert operations[0].kind == "account_create"
        assert await async_db.get_code("invite") is None
        with pytest.raises(ConflictError):
            await sub.device_svc.reset_device("alice", operations[0].device_id)
        sub.device_svc._rollback_account = original  # type: ignore[method-assign]
        await sub.device_svc.recover_user("alice")
        await sub.device_svc.recover_user("alice")
        assert accepted.clients == []
        assert not await async_db.user_exists("alice")
        code = await async_db.get_code("invite")
        assert code is not None
        assert code["uses"] == 1
    finally:
        await close_subscription(sub)


@pytest.mark.asyncio
async def test_atomic_created_user_intent_and_rollback_repository(async_db: Database) -> None:
    await async_db.create_user(
        username="alice",
        uuid=USER_UUID,
        token="a" * 40,
        fingerprint="chrome",
        displayname="Alice",
        device_targets=('{"name":"panel","whitelist":false,"inbounds":[1]}',),
    )
    store = DeviceIntentStore(async_db)
    operations = await store.operations("alice")
    assert len(operations) == 1
    assert operations[0].kind == "account_create"
    await async_db.set_metadata("user_sync_pending:alice", "reconcile")
    await store.phase(operations[0], "rollback")
    await store.finish(operations[0])
    await store.finish(operations[0])
    assert not await async_db.user_exists("alice")
    assert not await store.operations("alice")
    assert await async_db.get_metadata("user_sync_pending:alice") is None


@pytest.mark.asyncio
async def test_pending_creation_panel_cleanup_recovers(
    async_db: Database,
    tmp_path: Path,
) -> None:
    panel = FakePanel(inbounds=[make_inbound(1)])
    sub = await make_subscription(async_db, tmp_path, [panel])
    try:
        await async_db.create_user(
            username="alice",
            uuid=USER_UUID,
            token="a" * 40,
            fingerprint="chrome",
            displayname="Alice",
            device_targets=await sub.device_svc.targets(),
        )
        operations = await sub.device_svc.intents.operations("alice")
        assert len(operations) == 1
        assert operations[0].new is not None
        credentials = operations[0].new
        panel.clients.append(make_panel_client(credentials["panel_email"], [1], uuid=credentials["uuid"]))
        await sub.device_svc.intents.phase(operations[0], "applying")
        await sub.start()
        assert panel.clients == []
        assert not await async_db.user_exists("alice")
        assert not await sub.device_svc.intents.operations("alice")
    finally:
        await close_subscription(sub)


@pytest.mark.asyncio
async def test_pending_registration_device_intent_is_recovered(
    async_db: Database,
    tmp_path: Path,
) -> None:
    panel = FakePanel(inbounds=[make_inbound(1)])
    sub = await make_subscription(async_db, tmp_path, [panel])
    try:
        await async_db.add_code("invite", "register")
        await async_db.register_with_code(
            code="invite",
            username="alice",
            uuid=USER_UUID,
            token="a" * 40,
            fingerprint="chrome",
            displayname="Alice",
            ext_username="alice",
            ext_password_hash="hash",
            device_targets=await sub.device_svc.targets(),
        )
        operations = await sub.device_svc.intents.operations("alice")
        assert len(operations) == 1
        assert operations[0].new is not None
        credentials = operations[0].new
        panel.clients.append(make_panel_client(credentials["panel_email"], [1], uuid=credentials["uuid"]))
        await sub.device_svc.intents.phase(operations[0], "applying")
        await sub.start()
        assert panel.clients == []
        assert await async_db.pending_registrations() == []
        assert await async_db.get_code("invite") is not None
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
