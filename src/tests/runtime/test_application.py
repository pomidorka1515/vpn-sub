from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING

import pytest
from quart import request

from api.application import create_api_application
from app import AppOptions, AppPaths, create_application, verbose_overrides
from app_runtime.lifecycle import RuntimeState
from app_runtime.rate_limit import AsyncRateLimiter
from bots.discord.host import SharedDiscordClient
from errors import PanelTooOldError, PanelVersionCheckError, SchemaValidationError, ValidationError
from fonts import FONT_FILES, font_version
from tests.support.api import OpenRedis
from tests.support.paths import REPO_ROOT

if TYPE_CHECKING:
    from pathlib import Path

__all__: list[str] = []


def test_verbose_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    for raw in ("bwatch", "bwatch,", ",bwatch,", " BWATCH "):
        assert verbose_overrides(raw) == frozenset({"bwatch"})
    assert verbose_overrides(",, ") == frozenset()
    monkeypatch.setenv("VERBOSE_LOGGING_OVERRIDES", "bwatch,core,panels")
    assert verbose_overrides() == frozenset({"bwatch", "core", "panels"})
    assert verbose_overrides("bwatch,nope") == frozenset({"bwatch", "nope"})
    monkeypatch.delenv("VERBOSE_LOGGING_OVERRIDES")
    assert verbose_overrides() == frozenset()


@pytest.mark.asyncio
@pytest.mark.parametrize(("configured", "expected"), [(None, 4), (1, 1), (10, 10)])
async def test_database_reader_count_at_startup(
    paths: AppPaths, configured: int | None, expected: int
) -> None:
    document = json.loads(paths.config.read_text())
    document["3xui"] = {}
    if configured is not None:
        document["db_connections"] = configured
    paths.config.write_text(json.dumps(document))
    runtime = await create_application(
        paths,
        AppOptions(
            start_background=False,
            start_bots=False,
            limiter=AsyncRateLimiter("redis://test", client=OpenRedis()),
        ),
    )
    try:
        assert runtime.dependencies.db._read_count == expected
        assert len(runtime.dependencies.db._readers) == expected
    finally:
        await runtime.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("whitelist", [False, True])
@pytest.mark.parametrize("version", ["3.9.9", None])
async def test_startup_checks_all_panels_before_recovery_and_unwinds(
    paths: AppPaths, monkeypatch: pytest.MonkeyPatch, whitelist: bool, version: str | None
) -> None:
    from core import Subscription
    from tests.support.panels import FakePanel, PanelTransport

    document = json.loads(paths.config.read_text())
    section = next(iter(document["3xui"].values()))
    document["3xui"]["second"] = {**section, "name": "second", "whitelist": whitelist}
    paths.config.write_text(json.dumps(document))
    good = FakePanel()
    bad = FakePanel(status_payload={"success": True, "obj": {"panelVersion": version}})
    panels = iter((good, bad))
    recovered: list[bool] = []

    async def recover(subscription: Subscription) -> None:
        del subscription
        recovered.append(True)

    monkeypatch.setattr(Subscription, "start", recover)
    error = PanelTooOldError if version else PanelVersionCheckError
    with pytest.raises(error, match="second"):
        await create_application(
            paths,
            AppOptions(
                start_background=False,
                start_bots=False,
                limiter=AsyncRateLimiter("redis://test", client=OpenRedis()),
                panel_transport_factory=lambda: PanelTransport(next(panels)),
            ),
        )
    assert not recovered
    assert len(good.gets) == 1
    assert good.gets[0].endswith("/panel/api/server/status")
    assert len(bad.gets) == 1
    assert bad.gets[0].endswith("/panel/api/server/status")

    # A second startup can acquire the same lock after failed composition.
    runtime = await create_application(
        paths,
        AppOptions(
            start_background=False,
            start_bots=False,
            limiter=AsyncRateLimiter("redis://test", client=OpenRedis()),
            panel_transport_factory=lambda: PanelTransport(FakePanel()),
        ),
    )
    try:
        assert runtime.ready
        assert recovered == [True]
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_startup_rejects_multiple_whitelist_panels(paths: AppPaths) -> None:
    document = json.loads(paths.config.read_text())
    panel = next(iter(document["3xui"].values()))
    panel["whitelist"] = True
    document["3xui"]["second"] = {**panel, "name": "second"}
    paths.config.write_text(json.dumps(document))
    with pytest.raises(SchemaValidationError, match="At most one whitelist panel"):
        await create_application(paths, AppOptions(start_background=False, start_bots=False))


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["profile_node", "removed_node", "username", "password"])
async def test_startup_rejects_business_invalid_config(paths: AppPaths, invalid: str) -> None:
    document = json.loads(paths.config.read_text())
    if invalid == "profile_node":
        next(iter(document["profiles"].values()))["node"] = "missing"
    elif invalid == "removed_node":
        document["nodes"] = {}
    else:
        document["api_admin_ui_auth"][0 if invalid == "username" else 1] = ""
    paths.config.write_text(json.dumps(document))
    message = "not a key of nodes" if "node" in invalid else "entries must not be empty"
    with pytest.raises(ValidationError, match=message):
        await create_application(paths, AppOptions(start_background=False, start_bots=False))
    assert not paths.database.exists()


def test_from_env_defaults_to_project_root(monkeypatch: pytest.MonkeyPatch) -> None:
    from paths import runtime_dir

    for name in (
        "DIR_DATA",
        "DIR_BACKUPS",
        "PATH_CONFIG",
        "PATH_LANG",
        "PATH_DB",
        "PATH_AUDIT",
    ):
        monkeypatch.delenv(name, raising=False)
    root = REPO_ROOT
    data = root / "data"
    assert AppPaths.from_env() == AppPaths(
        data=data,
        backups=data / "backup",
        config=data / "config.json",
        language=root / "lang.jsonc",
        database=data / "state.sqlite3",
        audit=data / "audit.jsonl",
        primary_lock=runtime_dir(data) / ".primary.lock",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["empty", "required", "type", "unknown", "remote"])
async def test_factory_rejects_invalid_config_without_schema(
    paths: AppPaths,
    invalid: str,
) -> None:
    document = json.loads(paths.config.read_text())
    document.pop("$schema")
    match = "Schema validation error"
    if invalid == "empty":
        document = {}
    elif invalid == "required":
        document.pop("uri")
    elif invalid == "type":
        document["uri"] = 42
    elif invalid == "unknown":
        document["unexpected"] = True
    else:
        document["$schema"] = "https://example.test/schema.json"
        match = "Remote JSON schemas"
    paths.config.write_text(json.dumps(document))
    with pytest.raises(SchemaValidationError, match=match):
        await create_application(paths, AppOptions(start_background=False, start_bots=False))


@pytest.mark.asyncio
@pytest.mark.parametrize("compiled", [False, True])
async def test_factory_schema_verbose_and_browser_assets(
    paths: AppPaths,
    monkeypatch: pytest.MonkeyPatch,
    compiled: bool,
) -> None:
    from paths import bundled_root
    from tests.support.panels import FakePanel, PanelTransport

    schema_root = bundled_root()
    if compiled:
        schema_root = paths.data / "payload"
        schema_root.mkdir()
        (schema_root / "config.schema.json").write_bytes(
            (bundled_root() / "config.schema.json").read_bytes(),
        )
    monkeypatch.setattr("app.bundled_root", lambda: schema_root)
    document = json.loads(paths.config.read_text())
    document.pop("$schema")
    paths.config.write_text(json.dumps(document))
    monkeypatch.setenv("VERBOSE_LOGGING_OVERRIDES", "core,panels")
    runtime = await create_application(
        paths,
        AppOptions(
            start_background=False,
            limiter=AsyncRateLimiter("redis://test", client=OpenRedis()),
            panel_transport_factory=lambda: PanelTransport(FakePanel()),
        ),
    )
    try:
        deps = runtime.dependencies
        assert deps.cfg._require_store().schema_path == str(schema_root / "config.schema.json")
        assert deps.subscription.res.verbose is True
        assert deps.panels
        assert all(panel.verbose for panel in deps.panels)
        assert paths.audit.exists()
        client = runtime.app.test_client()
        assert (await client.get("/sub/privapi/api/health")).status_code == 401
        token = "a" * 40
        await deps.db.create_user(
            username="alice",
            uuid="01234567-89ab-cdef-0123-456789abcdef",
            token=token,
            fingerprint="chrome",
            displayname="Alice",
        )
        client_response = await client.get(
            f"/sub?token={token}&lang=en",
            headers={"User-Agent": "v2ray"},
        )
        assert client_response.status_code == 200
        async with deps.db.connection() as conn:
            device = await conn.row("SELECT last_fetch_at FROM devices WHERE token = ?", (token,))
        assert device is not None
        assert device["last_fetch_at"] is not None
        response = await client.get(
            f"/sub?token={token}&lang=en",
            headers={"User-Agent": "Mozilla/5.0 Chrome/122.0.0.0"},
        )
        assert response.status_code == 403
        assert response.mimetype == "text/html"
        body = await response.get_data()
        assert isinstance(body, bytes)
        assert b"Use a VPN client." in body
        assert b"Use a VPN client to get the subscription." in body
        for name in FONT_FILES:
            assert f"url('/sub/fonts/{name}?v={font_version()}')".encode() in body
        for part in (
            b"fonts.googleapis",
            b"fonts.gstatic",
            b"__FONT_BASE__",
            b"__FONT_VERSION__",
            b"/* __FONTS__ */",
        ):
            assert part not in body
        for route, message in (
            ("/sub", "A valid token is required to retrieve the subscription."),
            ("/sub/", "A valid token is required to retrieve the subscription."),
            ("/sub?lang=ru", "Для получения подписки требуется действительный токен."),
            ("/sub?lang=de", "A valid token is required to retrieve the subscription."),
        ):
            response = await client.get(
                route,
                headers={"User-Agent": "Mozilla/5.0 Chrome/122.0.0.0"},
            )
            assert response.status_code == 403
            assert response.mimetype == "text/html"
            assert response.headers["Cache-Control"] == "private, no-store"
            body = await response.get_data()
            assert isinstance(body, bytes)
            assert message.encode() in body
            for name in FONT_FILES:
                assert f"url('/sub/fonts/{name}?v={font_version()}')".encode() in body
    finally:
        await runtime.stop()


@pytest.fixture
def paths(tmp_path: Path) -> AppPaths:
    root = REPO_ROOT
    data = tmp_path / "data"
    data.mkdir()
    config = data / "config.json"
    document = json.loads((root / "docs/EXAMPLE.config.json").read_text())
    document["$schema"] = str(root / "config.schema.json")
    document["bot"]["token"] = ""
    config.write_text(json.dumps(document))
    return AppPaths(
        data=data,
        backups=data / "backup",
        config=config,
        language=root / "lang.jsonc",
        database=data / "state.sqlite3",
        audit=data / "audit.jsonl",
        primary_lock=data / ".primary.lock",
    )


@pytest.mark.asyncio
async def test_factory_recovers_once_before_starting_producers(
    paths: AppPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bwatch.watch import BWatch
    from core import Subscription

    document = json.loads(paths.config.read_text())
    document["3xui"] = {}
    paths.config.write_text(json.dumps(document))
    events: list[str] = []
    start_subscription = Subscription.start
    start_watcher = BWatch.start

    async def recover(subscription: Subscription) -> None:
        events.append("recovery")
        await start_subscription(subscription)

    async def produce(watcher: BWatch) -> None:
        events.append("watcher")
        await start_watcher(watcher)

    monkeypatch.setattr(Subscription, "start", recover)
    monkeypatch.setattr(BWatch, "start", produce)
    runtime = await create_application(
        paths,
        AppOptions(
            start_background=False,
            start_bots=False,
            limiter=AsyncRateLimiter("redis://test", client=OpenRedis()),
        ),
    )
    try:
        await runtime.start()
        assert events == ["recovery", "watcher"]
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_factory_without_panels(paths: AppPaths) -> None:
    document = json.loads(paths.config.read_text())
    document["3xui"] = {}
    paths.config.write_text(json.dumps(document))
    runtime = await create_application(
        paths,
        AppOptions(
            start_background=True,
            start_bots=False,
            limiter=AsyncRateLimiter("redis://test", client=OpenRedis()),
        ),
    )
    try:
        assert runtime.dependencies.subscription.panels == []
        assert runtime.dependencies.watcher._started
        response = await runtime.app.test_client().get(
            "/sub/privapi/api/user/list",
            headers={"Authorization": document["api_token"]},
        )
        assert response.status_code == 200
        response = await runtime.app.test_client().post(
            "/sub/privapi/api/user/add",
            headers={"Authorization": document["api_token"]},
            json={"user": "alice", "displayname": "Alice"},
        )
        assert response.status_code == 503
        assert (await response.get_json())["msg"] == "No panels configured"
        assert await runtime.dependencies.db.list_users() == []
    finally:
        await runtime.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_optional_discord_shares_runtime(
    paths: AppPaths,
    monkeypatch: pytest.MonkeyPatch,
    enabled: bool,
) -> None:
    from tests.support.panels import FakePanel, PanelTransport

    document = json.loads(paths.config.read_text())
    document["discord"] = {"token": "token" if enabled else "", "whitelist": [7]}
    paths.config.write_text(json.dumps(document))
    logged_in: list[str] = []

    async def login(self: SharedDiscordClient, token: str) -> None:
        del self
        logged_in.append(token)

    async def connect(self: SharedDiscordClient, *, reconnect: bool = True) -> None:
        del self, reconnect
        await asyncio.Event().wait()

    monkeypatch.setattr(SharedDiscordClient, "login", login)
    monkeypatch.setattr(SharedDiscordClient, "connect", connect)
    runtime = await create_application(
        paths,
        AppOptions(
            start_background=False,
            limiter=AsyncRateLimiter("redis://test", client=OpenRedis()),
            panel_transport_factory=lambda: PanelTransport(FakePanel()),
        ),
    )
    bot = runtime.dependencies.discord_bot
    try:
        assert (bot is not None) == enabled
        assert logged_in == (["token"] if enabled else [])
        if bot is not None:
            assert bot.db is runtime.dependencies.db
            assert bot.sub is runtime.dependencies.subscription
            assert bot.runner is not None
    finally:
        await runtime.stop()
    if bot is not None:
        assert bot.runner is None
        assert bot.client.is_closed()


@pytest.mark.asyncio
async def test_factory_routes_and_idempotent_stop(paths: AppPaths) -> None:
    from tests.support.panels import FakePanel, PanelTransport

    runtime = await create_application(
        paths,
        AppOptions(
            start_background=False,
            limiter=AsyncRateLimiter("redis://test", client=OpenRedis()),
            panel_transport_factory=lambda: PanelTransport(FakePanel()),
        ),
    )
    try:
        assert runtime.ready
        assert runtime.app.extensions["runtime"] is runtime
        assert paths.database.exists()
        assert paths.primary_lock.exists()
        assert (await runtime.app.test_client().get("/sub")).status_code == 401
        assert any(rule.rule == "/sub" for rule in runtime.app.url_map.iter_rules())
        with pytest.raises(RuntimeError, match="primary lock"):
            await create_application(
                paths,
                AppOptions(
                    start_background=False,
                    limiter=AsyncRateLimiter("redis://test", client=OpenRedis()),
                ),
            )
    finally:
        await runtime.stop()
    await runtime.stop()
    assert runtime.state is RuntimeState.STOPPED


@pytest.mark.asyncio
async def test_factory_unwinds_failed_startup(paths: AppPaths) -> None:
    class BrokenRedis(OpenRedis):
        async def ping(self) -> bool:
            raise OSError("Redis unavailable") from None

    with pytest.raises(OSError, match="Redis unavailable"):
        await create_application(
            paths,
            AppOptions(limiter=AsyncRateLimiter("redis://test", client=BrokenRedis())),
        )
    # Primary lock was released by failed composition.
    from app_runtime.composition import PrimaryLock

    lock = PrimaryLock(paths.primary_lock)
    await lock.start()
    await lock.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_close", [False, True])
async def test_factory_cleanup_continues_after_close_failures(
    paths: AppPaths,
    monkeypatch: pytest.MonkeyPatch,
    cancel_close: bool,
) -> None:
    from app_runtime.composition import PrimaryLock
    from app_runtime.offload import OffloadServices

    events: list[str] = []
    close_offloads = OffloadServices.close

    class BrokenRedis(OpenRedis):
        async def ping(self) -> bool:
            raise OSError("Redis unavailable") from None

        async def aclose(self) -> None:
            events.append("redis")
            if cancel_close:
                raise asyncio.CancelledError("Redis close cancelled") from None
            raise ValueError("Redis close failed") from None

    async def broken_offloads_close(self: OffloadServices) -> None:
        await close_offloads(self)
        events.append("offloads")
        raise OSError("offloads close failed") from None

    monkeypatch.setattr(OffloadServices, "close", broken_offloads_close)
    limiter = AsyncRateLimiter("redis://test", client=BrokenRedis())
    limiter._owned = True
    with pytest.RaisesGroup(
        asyncio.CancelledError if cancel_close else ValueError,
        OSError,
        match="runtime cleanup failed",
    ) as caught:
        await create_application(
            paths,
            AppOptions(
                start_background=False,
                limiter=limiter,
            ),
        )
    assert events == ["redis", "offloads"]
    errors = caught.value.exceptions
    assert len(errors) == 2
    assert isinstance(errors[0], asyncio.CancelledError if cancel_close else ValueError)
    assert errors[0].__notes__ == ["closing runtime resource: Redis"]
    assert errors[1].__notes__ == ["closing runtime offloads"]
    assert isinstance(caught.value.__context__, OSError)
    lock = PrimaryLock(paths.primary_lock)
    await lock.start()
    await lock.close()


@pytest.mark.asyncio
async def test_factory_retains_cleanup_after_repeated_cancellation(
    paths: AppPaths,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import app as application
    from app_runtime.composition import PrimaryLock
    from app_runtime.offload import OffloadServices

    starting = asyncio.Event()
    closing = asyncio.Event()
    release = asyncio.Event()
    offloads_closed = asyncio.Event()
    close_offloads = OffloadServices.close

    class BlockingRedis(OpenRedis):
        async def ping(self) -> bool:
            starting.set()
            await asyncio.Event().wait()
            return True

        async def aclose(self) -> None:
            closing.set()
            await release.wait()
            raise OSError("detached Redis close failed") from None

    async def record_offloads_close(self: OffloadServices) -> None:
        await close_offloads(self)
        offloads_closed.set()

    monkeypatch.setattr(OffloadServices, "close", record_offloads_close)
    limiter = AsyncRateLimiter("redis://test", client=BlockingRedis())
    limiter._owned = True
    caller = asyncio.create_task(
        create_application(
            paths,
            AppOptions(
                start_background=False,
                limiter=limiter,
            ),
        ),
    )
    try:
        await asyncio.wait_for(starting.wait(), timeout=5)
        caller.cancel()
        await asyncio.wait_for(closing.wait(), timeout=5)
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        assert application._startup_cleanup_tasks.active_count == 1
        assert not offloads_closed.is_set()
        cleanup = tuple(application._startup_cleanup_tasks._tasks)
        release.set()
        results = await asyncio.wait_for(
            asyncio.gather(*cleanup, return_exceptions=True),
            timeout=5,
        )
        assert isinstance(results[0], ExceptionGroup)
        assert offloads_closed.is_set()
        assert application._startup_cleanup_tasks.active_count == 0
        assert "application:startup-unwind failed" in caplog.text
        lock = PrimaryLock(paths.primary_lock)
        await lock.start()
        await lock.close()
    finally:
        release.set()
        if not caller.done():
            caller.cancel()
        await asyncio.gather(caller, return_exceptions=True)
        await asyncio.gather(
            *application._startup_cleanup_tasks._tasks,
            return_exceptions=True,
        )


@pytest.mark.asyncio
async def test_factory_failed_producer_drains_mutations_despite_unwind_cancellation(
    paths: AppPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app as application
    from app_runtime.composition import PrimaryLock
    from app_runtime.tasks import AdmissionClosedError
    from bwatch.watch import BWatch
    from core import Subscription
    from db import Database

    document = json.loads(paths.config.read_text())
    document["3xui"] = {}
    document["discord"] = {"token": "token", "whitelist": [7]}
    paths.config.write_text(json.dumps(document))
    events: list[str] = []
    entered = asyncio.Event()
    quiesced = asyncio.Event()
    release = asyncio.Event()
    callers: list[asyncio.Task[None]] = []
    watchers: list[BWatch] = []
    close_watcher = BWatch.close
    close_subscription = Subscription.close
    close_db = Database.close
    close_lock = PrimaryLock.close

    async def start_watcher(watcher: BWatch) -> None:
        watchers.append(watcher)

        async def mutation() -> None:
            entered.set()
            await release.wait()
            await watcher.db.list_users()
            events.append("mutation")

        callers.append(
            asyncio.create_task(watcher.sub.res.coordinator.run([], mutation, name="test"))
        )
        await entered.wait()

    async def stop_watcher(watcher: BWatch) -> None:
        events.append("watcher")
        await close_watcher(watcher)
        quiesced.set()

    async def stop_subscription(subscription: Subscription) -> None:
        events.append("subscription")
        await close_subscription(subscription)

    async def stop_db(db: Database) -> None:
        events.append("database")
        await close_db(db)

    async def stop_lock(lock: PrimaryLock) -> None:
        events.append("lock")
        await close_lock(lock)

    class BrokenDiscord:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def start(self) -> None:
            raise ValueError("Discord startup failed") from None

        async def close(self) -> None:
            events.append("discord")

    monkeypatch.setattr(BWatch, "start", start_watcher)
    monkeypatch.setattr(BWatch, "close", stop_watcher)
    monkeypatch.setattr(Subscription, "close", stop_subscription)
    monkeypatch.setattr(Database, "close", stop_db)
    monkeypatch.setattr(PrimaryLock, "close", stop_lock)
    monkeypatch.setattr(application, "DiscordApplication", BrokenDiscord)
    caller = asyncio.create_task(
        create_application(
            paths,
            AppOptions(
                start_background=False,
                limiter=AsyncRateLimiter("redis://test", client=OpenRedis()),
            ),
        ),
    )
    try:
        await asyncio.wait_for(quiesced.wait(), 5)
        assert events == ["discord", "watcher"]
        with pytest.raises(AdmissionClosedError):
            await watchers[0].sub.res.coordinator.run([], lambda: asyncio.sleep(0), name="late")
        caller.cancel()
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        cleanup = tuple(application._startup_cleanup_tasks._tasks)
        assert len(cleanup) == 1
        assert not cleanup[0].done()
        release.set()
        await asyncio.wait_for(asyncio.gather(*cleanup), 5)
        await asyncio.gather(*callers)
        assert events == [
            "discord",
            "watcher",
            "mutation",
            "discord",
            "watcher",
            "subscription",
            "database",
            "lock",
        ]
    finally:
        release.set()
        await asyncio.gather(caller, *callers, return_exceptions=True)
        await asyncio.gather(*application._startup_cleanup_tasks._tasks, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_factory_optional_async_bots_and_notice_wiring(
    paths: AppPaths,
    enabled: bool,
) -> None:
    from unittest.mock import AsyncMock, patch

    from tests.support.panels import FakePanel, PanelTransport

    document = json.loads(paths.config.read_text())
    document["bot"]["token"] = "123:test"
    document["publicbot"] = {"token": "456:test"}
    paths.config.write_text(json.dumps(document))

    async def polling() -> None:
        await asyncio.Event().wait()

    with patch(
        "bots.telegram.polling.TelegramPollingMixin._poll_forever",
        new=AsyncMock(side_effect=polling),
    ):
        runtime = await create_application(
            paths,
            AppOptions(
                start_background=False,
                start_bots=enabled,
                limiter=AsyncRateLimiter("redis://test", client=OpenRedis()),
                panel_transport_factory=lambda: PanelTransport(FakePanel()),
            ),
        )
        try:
            dependencies = runtime.dependencies
            assert (dependencies.admin_bot is not None) is enabled
            assert (dependencies.public_bot is not None) is enabled
            assert (dependencies.watcher.notifier is not None) is enabled
            assert (dependencies.watcher.alert is not None) is enabled
        finally:
            await runtime.stop()
        if dependencies.public_bot is not None:
            assert dependencies.public_bot._handlers.active_count == 0
        if dependencies.admin_bot is not None:
            assert dependencies.admin_bot._handlers.active_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("peer", "forwarded", "expected", "status"),
    [
        ("127.0.0.1", "203.0.113.5", "203.0.113.5", 200),
        ("::1", "203.0.113.5", "203.0.113.5", 200),
        ("10.0.0.1", "127.0.0.1", "", 400),
    ],
)
async def test_proxy_guard_before_forwarding(
    peer: str,
    forwarded: str,
    expected: str,
    status: int,
) -> None:
    app = create_api_application(require_proxy=True)

    @app.route("/remote")
    async def remote() -> str:
        return request.remote_addr or ""

    response = await app.test_client().get(
        "/remote",
        headers={"X-Forwarded-For": forwarded},
        scope_base={"client": (peer, 1234)},
    )
    assert response.status_code == status
    if status == 200:
        assert await response.get_data(as_text=True) == expected


@pytest.mark.asyncio
async def test_untrusted_peer_cannot_spoof_forwarded_headers() -> None:
    app = create_api_application()

    @app.route("/remote")
    async def remote() -> str:
        return f"{request.remote_addr}|{request.scheme}|{request.host}"

    response = await app.test_client().get(
        "/remote",
        headers={
            "X-Forwarded-For": "203.0.113.5",
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "evil.test",
        },
        scope_base={"client": ("10.0.0.1", 1234)},
    )
    assert await response.get_data(as_text=True) == "10.0.0.1|http|localhost"


@pytest.mark.asyncio
async def test_access_logging_redacts_tokens(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    import logging

    from api import middleware

    # Middleware is constructed lazily and sets its threshold from this
    # independent HTTP setting on the first request. Use a dedicated logger so
    # other tests replacing the process-wide HTTP logger cannot retain its cache.
    monkeypatch.setenv("LOGLEVEL_HTTP", "TRACE")
    monkeypatch.setattr(middleware, "log", logging.getLogger("test.http.redaction"))
    app = create_api_application(proxy_hops=0)

    @app.route("/sub")
    async def subscription() -> str:
        return "ok"

    @app.route("/api/state/polling")
    async def polling() -> str:
        return "ok"

    with caplog.at_level(5, logger="test.http.redaction"):
        await app.test_client().get(
            "/sub?token=secret&password=hidden",
            headers={"User-Agent": "Happ/1 agentsecret"},
        )
        await app.test_client().get("/api/state/polling")
        await app.test_client().get(
            "/private-token-203.0.113.9?uuid=private-uuid",
            headers={"User-Agent": "private-agent 203.0.113.8"},
            scope_base={"client": ("203.0.113.7", 1234)},
        )
    assert "secret" not in caplog.text
    assert "hidden" not in caplog.text
    assert "203.0.113" not in caplog.text
    assert "private-" not in caplog.text
    records = [record for record in caplog.records if record.name == "test.http.redaction"]
    assert records[0].levelno == logging.DEBUG
    assert '/<redacted> HTTP/1.1" \x1b[32m200\x1b[0m 2b "-"' in records[0].getMessage()
    assert records[1].levelno == 5
