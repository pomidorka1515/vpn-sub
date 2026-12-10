from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from io import BytesIO
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from telebot import types

from bots.devices import DeviceFlows
from bots.discord.runtime import DiscordLanguage
from bots.telegram import TelegramAdminBot, TelegramPublicBot
from config import Config, LangConfig
from tests.support.discord import FakeInteraction, make_bots, modal_data
from tests.support.paths import REPO_ROOT
from tests.support.telegram import telegram_mock

if TYPE_CHECKING:
    from bots.devices import DeviceScreen
    from core import Subscription
    from db import Database

__all__: list[str] = []

LANGUAGE: Config[LangConfig] = Config[LangConfig](
    path=REPO_ROOT / "lang.jsonc", read_only=True, read_only_jsonc=True
)
TEXTS: dict[str, str] = LANGUAGE.view()["publicbot"]["en"]
pytestmark = pytest.mark.asyncio


def key(screen: DeviceScreen, label: str) -> str:
    return next(value for name, value in screen.buttons if name == TEXTS.get(label, label))


async def test_user_device_lifecycle_and_explicit_reveal(subscription: Subscription) -> None:
    await subscription.business_svc.add_new_user("alice", "Alice")
    flows = DeviceFlows(subscription)
    screen = await flows.open(7, "alice", "session", TEXTS)
    assert screen.link is None
    assert "token=" not in repr(screen)
    selected = await flows.run(screen.buttons[0][1], 7, "session", TEXTS)
    link = await flows.run(key(selected, "device_link"), 7, "session", TEXTS)
    old_link = link.link
    assert old_link is not None
    assert "token=" in old_link
    rename = await flows.run(key(selected, "device_rename"), 7, "session", TEXTS)
    assert rename.prompt is not None
    await flows.run(rename.prompt, 7, "session", TEXTS, value="Laptop <name>")
    assert (await subscription.device_svc.list_devices("alice"))[1][0]["label"] == "Laptop <name>"
    reset = await flows.run(key(selected, "device_reset"), 7, "session", TEXTS)
    async with subscription.res.db.connection() as conn:
        before = await conn.row("SELECT token, uuid FROM devices")
    confirmed = key(reset, "device_confirm")
    await asyncio.gather(
        flows.run(confirmed, 7, "session", TEXTS), flows.run(confirmed, 7, "session", TEXTS)
    )
    async with subscription.res.db.connection() as conn:
        after = await conn.row("SELECT token, uuid FROM devices")
    assert before is not None
    assert after is not None
    assert before[0] != after[0]
    assert before[1] != after[1]
    # The final-slot restriction remains authoritative, even with a valid confirmation.
    delete = await flows.run(key(selected, "device_delete"), 7, "session", TEXTS)
    failed = await flows.run(key(delete, "device_confirm"), 7, "session", TEXTS)
    assert failed.text == TEXTS["device_failed"]
    await subscription.device_svc.set_device_limit("alice", 2)
    screen = await flows.open(7, "alice", "session", TEXTS)
    create = await flows.run(key(screen, "device_add"), 7, "session", TEXTS)
    assert create.prompt is not None
    await flows.run(create.prompt, 7, "session", TEXTS, value="Phone")
    assert len((await subscription.device_svc.list_devices("alice"))[1]) == 2
    selected = await flows.run(
        (await flows.open(7, "alice", "session", TEXTS)).buttons[0][1], 7, "session", TEXTS
    )
    delete = await flows.run(key(selected, "device_delete"), 7, "session", TEXTS)
    await flows.run(key(delete, "device_confirm"), 7, "session", TEXTS)
    assert len((await subscription.device_svc.list_devices("alice"))[1]) == 1


async def test_actor_session_expiry_and_recreated_account_do_not_retarget(
    subscription: Subscription, database: Database
) -> None:
    await subscription.business_svc.add_new_user("alice", "Alice")
    flows = DeviceFlows(subscription)
    screen = await flows.open(7, "alice", "session", TEXTS)
    handle = screen.buttons[0][1]
    for actor, session in ((8, "session"), (7, "new-session")):
        assert (await flows.run(handle, actor, session, TEXTS)).text == TEXTS["device_expired"]
    assert handle in flows.actions
    flows.actions[handle] = replace(flows.actions[handle], expires=time.monotonic() - 1)
    assert (await flows.run(handle, 7, "session", TEXTS)).text == TEXTS["device_expired"]
    screen = await flows.open(7, "alice", "session", TEXTS)
    async with database.transaction(immediate=True) as conn:
        await conn.execute("UPDATE users SET username = 'former' WHERE username = 'alice'")
    await subscription.business_svc.add_new_user("alice", "Replacement")
    assert (await flows.run(screen.buttons[0][1], 7, "session", TEXTS)).text == TEXTS[
        "device_expired"
    ]


async def test_admin_limits_and_security_overrides_are_separate(
    subscription: Subscription, database: Database
) -> None:
    await subscription.business_svc.add_new_user("alice", "Alice")
    async with database.transaction(immediate=True) as conn:
        await conn.execute(
            "UPDATE account_security SET active_ban_id='ban', strikes=3, ban_started_at=1, ban_expires_at=9999999999"
        )
    flows = DeviceFlows(subscription)
    screen = await flows.open(7, "alice", "admin", TEXTS, admin=True)
    assert "9999999999" in screen.text
    limit = await flows.run(key(screen, "device_limit"), 7, "admin", TEXTS, admin=True)
    assert limit.prompt is not None
    await flows.run(limit.prompt, 7, "admin", TEXTS, admin=True, value=str(2**63 - 1))
    assert (await subscription.device_svc.list_devices("alice"))[0] == 2**63 - 1
    lift = await flows.run(key(screen, "device_lift"), 7, "admin", TEXTS, admin=True)
    await flows.run(key(lift, "device_confirm"), 7, "admin", TEXTS, admin=True)
    status = await subscription.device_svc.security_status("alice")
    assert not status["banned"]
    assert status["strikes"] == 3
    clear = await flows.run(key(screen, "device_clear"), 7, "admin", TEXTS, admin=True)
    await flows.run(key(clear, "device_confirm"), 7, "admin", TEXTS, admin=True)
    assert (await subscription.device_svc.security_status("alice"))["strikes"] == 0
    public = await flows.open(8, "alice", "session", TEXTS)
    assert TEXTS["device_limit"] not in dict(public.buttons)
    forged = key(screen, "device_limit")
    assert (await flows.run(forged, 7, "admin", TEXTS)).text == TEXTS["device_expired"]


async def test_discord_routes_use_private_device_controls_and_preserve_session(
    subscription: Subscription,
) -> None:
    await subscription.business_svc.add_new_user("alice", "Alice")
    public, admin, sessions, _ = make_bots()
    public.sub = admin.sub = subscription
    public.device_flows = DeviceFlows(subscription)
    admin.device_flows = DeviceFlows(subscription)
    setattr(public, "username", AsyncMock(return_value="alice"))
    setattr(public, "require_login", AsyncMock(return_value=True))
    for bot, prefix in ((public, "device:"), (admin, "admin:device:")):
        fake = FakeInteraction(guild_id=42)
        interaction = cast(discord.Interaction, fake)
        if bot is public:
            await public.cmd_reset(interaction)
        else:
            await admin.admin_devices_open(interaction, "alice")
        message = fake.response.messages[-1]
        assert message["ephemeral"] is True
        assert fake.response.defers[-1]["ephemeral"] is True
        view = cast(discord.ui.View, message["view"])
        custom_id = cast(discord.ui.Button[discord.ui.View], view.children[0]).custom_id
        assert custom_id is not None
        assert custom_id.startswith(prefix)
        next_fake = FakeInteraction(data={"custom_id": custom_id}, guild_id=42)
        await bot.dispatch_component(cast(discord.Interaction, next_fake))
        assert next_fake.response.defers[-1]["ephemeral"] is True
        assert "token=" not in str(next_fake.response.messages)
        detail_view = cast(discord.ui.View, next_fake.response.messages[-1]["view"])
        rename_id = cast(discord.ui.Button[discord.ui.View], detail_view.children[1]).custom_id
        assert rename_id is not None
        rename_fake = FakeInteraction(data={"custom_id": rename_id})
        await bot.dispatch_component(cast(discord.Interaction, rename_fake))
        assert not rename_fake.response.deferred
        modal = cast(discord.ui.Modal, rename_fake.response.modals[-1])
        submitted = FakeInteraction(data=modal_data(modal.custom_id, {"value": "Renamed"}))
        await bot.dispatch_modal(cast(discord.Interaction, submitted))
        assert submitted.response.defers[-1]["ephemeral"] is True
        assert (await subscription.device_svc.list_devices("alice"))[1][0]["label"] == "Renamed"
    assert sessions.token(7) == "token"
    # Legacy account-wide reset buttons never mutate anything.
    with patch.object(subscription.business_svc, "reset_user", new_callable=AsyncMock) as reset:
        await public.confirm_operation(cast(discord.Interaction, FakeInteraction()), "reset", "old")
        reset.assert_not_awaited()


async def test_shared_localization_reaches_discord() -> None:
    language = DiscordLanguage(LANGUAGE).view()
    for lang in ("en", "ru"):
        for name, value in LANGUAGE.view()["publicbot"][lang].items():
            if name.startswith("device_"):
                assert language["public"][lang][name] == value


@pytest.mark.parametrize("admin", [False, True])
async def test_telegram_selected_device_links_and_text_continuations(subscription: Subscription, admin: bool) -> None:
    await subscription.business_svc.add_new_user("alice", "Alice")
    await subscription.business_svc.add_new_user("bob", "Bob")
    await subscription.telegram_svc.set_telegram_user(7, "alice")
    await subscription.telegram_svc.set_telegram_language(7, "en")
    bot = TelegramAdminBot.__new__(TelegramAdminBot) if admin else TelegramPublicBot.__new__(TelegramPublicBot)
    bot.sub = subscription
    bot.cfg = subscription.res.cfg
    bot.lang_cfg = LANGUAGE
    bot.bot = telegram_mock()
    bot.log = MagicMock()
    bot.device_flows = DeviceFlows(subscription)
    if isinstance(bot, TelegramAdminBot):
        bot.admin_uids = [7]
    else:
        bot.TEXTS = LANGUAGE.view()["publicbot"]
    setattr(bot, "_expect", MagicMock())
    lang = "ru" if admin else "en"
    texts = LANGUAGE.view()["publicbot"][lang]

    def callback(data: str) -> types.CallbackQuery:
        return cast(types.CallbackQuery, SimpleNamespace(id="cb", data=data, from_user=SimpleNamespace(id=7), message=SimpleNamespace(chat=SimpleNamespace(id=7))))

    await bot.device_open(7, 7, "alice", admin=admin)
    markup = cast(MagicMock, bot.bot.send_message).call_args.kwargs["reply_markup"]
    assert all(len(button.callback_data.encode()) <= 64 for row in markup.keyboard for button in row)
    await bot.handle_callbacks(callback(markup.keyboard[0][0].callback_data))
    markup = cast(MagicMock, bot.bot.send_message).call_args.kwargs["reply_markup"]
    link_button = next(button for row in markup.keyboard for button in row if button.text == texts["device_link"])
    rename_button = next(button for row in markup.keyboard for button in row if button.text == texts["device_rename"])
    with patch.object(subscription.res.offloads.rendering, "run", new=AsyncMock(return_value=BytesIO(b"qr"))):
        await bot.handle_callbacks(callback(link_button.callback_data))
    photo = cast(MagicMock, bot.bot.send_photo).call_args
    assert photo.kwargs["protect_content"] is True
    assert "token=" in photo.args[2]
    assert any("happ" in (button.url or "") for row in photo.kwargs["reply_markup"].keyboard for button in row)
    await bot.handle_callbacks(callback(rename_button.callback_data))
    expected = cast(MagicMock, bot._expect).call_args.args
    message = cast(types.Message, SimpleNamespace(text="Laptop", from_user=SimpleNamespace(id=7), chat=SimpleNamespace(id=7)))
    if not admin:
        await subscription.telegram_svc.set_telegram_user(7, "bob")
        await bot.device_text(message, expected[2], expected[3], expected[4])
        assert (await subscription.device_svc.list_devices("alice"))[1][0]["label"] != "Laptop"
        await subscription.telegram_svc.set_telegram_user(7, "alice")
    await bot.device_text(message, expected[2], expected[3], expected[4])
    assert (await subscription.device_svc.list_devices("alice"))[1][0]["label"] == "Laptop"


async def test_link_is_revalidated_after_render_and_callback_cache_is_bounded(subscription: Subscription) -> None:
    await subscription.business_svc.add_new_user("alice", "Alice")
    flows = DeviceFlows(subscription)
    selected = await flows.run((await flows.open(7, "alice", "session", TEXTS)).buttons[0][1], 7, "session", TEXTS)
    link = await flows.run(key(selected, "device_link"), 7, "session", TEXTS)
    assert await flows.link_current(link)
    device_id = (await subscription.device_svc.list_devices("alice"))[1][0]["id"]
    await subscription.device_svc.reset_device("alice", device_id)
    assert not await flows.link_current(link)
    prototype = next(iter(flows.actions.values()))
    first = flows.button(prototype)
    for _ in range(2050):
        flows.button(prototype)
    assert len(flows.actions) == 2048
    assert first not in flows.actions


async def test_discord_link_is_ephemeral_and_logout_during_render_prevents_delivery(
    subscription: Subscription,
) -> None:
    await subscription.business_svc.add_new_user("alice", "Alice")
    public, _, sessions, _ = make_bots()
    public.sub = subscription
    flows = DeviceFlows(subscription)
    public.device_flows = flows

    async def get_link_screen() -> DeviceScreen:
        generation = sessions.get(7).generation
        listing = await flows.open(7, "alice", generation, TEXTS)
        selected = await flows.run(listing.buttons[0][1], 7, generation, TEXTS)
        return await flows.run(key(selected, "device_link"), 7, generation, TEXTS)

    async def render_after_logout(*args: object) -> BytesIO:
        sessions.clear_token(7)
        return BytesIO(b"qr")

    screen = await get_link_screen()
    fake = FakeInteraction(guild_id=42)
    with (
        patch.object(public.rendering, "run", new=AsyncMock(return_value=BytesIO(b"qr"))),
        patch.object(subscription.user_svc, "auth_token_to_user", new=AsyncMock(return_value="alice")),
    ):
        await public.device_send(cast(discord.Interaction, fake), screen)
    message = fake.response.messages[-1]
    assert message["ephemeral"] is True
    assert screen.link is not None
    assert screen.link in str(message["content"])
    assert "happ://add/" in str(message["content"])
    assert isinstance(message["file"], discord.File)

    screen = await get_link_screen()
    fake = FakeInteraction(guild_id=42)
    with patch.object(public.rendering, "run", new=AsyncMock(side_effect=render_after_logout)):
        await public.device_send(cast(discord.Interaction, fake), screen)
    assert not fake.response.messages
