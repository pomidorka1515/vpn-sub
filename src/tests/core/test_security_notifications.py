from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from bots.telegram import TelegramAdminBot, TelegramPublicBot
from core.services.security_audit import record_security_event
from notify.security import SecurityNotifications
from tests.core.test_bot_devices import LANGUAGE
from tests.support.telegram import telegram_mock

if TYPE_CHECKING:
    from core import Subscription
    from db import Database

__all__: list[str] = []
pytestmark = pytest.mark.asyncio


async def pending(database: Database) -> list[str]:
    async with database.connection() as conn:
        return [
            str(row[0])
            for row in await conn.rows(
                "SELECT value FROM app_metadata WHERE key LIKE 'security_notice:%'"
            )
        ]


async def test_events_are_durable_deduplicated_and_localized(
    subscription: Subscription, database: Database
) -> None:
    await subscription.business_svc.add_new_user("alice", "Alice")
    await subscription.telegram_svc.set_telegram_user(42, "alice")
    public = MagicMock(spec=TelegramPublicBot)
    public.get_lang = AsyncMock(return_value="en")
    public.send_notice = AsyncMock()
    admin = MagicMock(spec=TelegramAdminBot)
    admin.admin_uids = [7, 8]
    admin.bot = telegram_mock()
    async with database.transaction(immediate=True) as conn:
        account = await conn.row("SELECT account_id FROM users WHERE username='alice'")
        assert account is not None
        for kind in ("conflict_start", "ban", "unban"):
            assert await record_security_event(conn, str(account[0]), kind, incident_id="a" * 32)
            assert not await record_security_event(
                conn, str(account[0]), kind, incident_id="a" * 32
            )
    assert len(await pending(database)) == 3
    notices = SecurityNotifications(subscription, LANGUAGE, public, admin)
    await notices.deliver_pending()
    assert not await pending(database)
    assert public.send_notice.await_count == 3
    assert admin.bot.send_message.await_count == 6
    text = str(public.send_notice.await_args_list)
    assert "heuristic" in text
    assert "restricted" in text
    assert "expired" in text
    assert "Инцидент" in str(admin.bot.send_message.await_args_list)
    assert "token=" not in text
    assert "192.0.2." not in text
    await SecurityNotifications(subscription, LANGUAGE, public, admin).deliver_pending()
    assert public.send_notice.await_count == 3


async def test_partial_delivery_retries_only_failed_recipients_and_is_bounded(
    subscription: Subscription, database: Database, caplog: pytest.LogCaptureFixture
) -> None:
    await subscription.business_svc.add_new_user("alice", "Alice")
    await subscription.telegram_svc.set_telegram_user(42, "alice")
    public = MagicMock(spec=TelegramPublicBot)
    public.get_lang = AsyncMock(return_value="ru")
    public.send_notice = AsyncMock()
    admin = MagicMock(spec=TelegramAdminBot)
    admin.admin_uids = [7, 8]
    admin.bot = telegram_mock()

    async def send(uid: int, text: str, *, parse_mode: str) -> None:
        assert parse_mode == "HTML"
        assert "token=" not in text
        if uid == 8:
            raise RuntimeError("credential-bearing upstream failure: token=private")

    admin.bot.send_message.side_effect = send
    async with database.transaction(immediate=True) as conn:
        row = await conn.row("SELECT account_id FROM users WHERE username='alice'")
        assert row is not None
        await record_security_event(conn, str(row[0]), "ban")
    notices = SecurityNotifications(subscription, LANGUAGE, public, admin)
    await notices.deliver_pending()
    assert json.loads((await pending(database))[0])["admin_done"] == [7]
    # Restart retains recipient acceptance, and no retry resends to the user or admin 7.
    notices = SecurityNotifications(subscription, LANGUAGE, public, admin)
    for _ in range(9):
        await notices.deliver_pending()
    assert not await pending(database)
    public.send_notice.assert_awaited_once()
    assert sum(call.args[0] == 7 for call in admin.bot.send_message.await_args_list) == 1
    assert sum(call.args[0] == 8 for call in admin.bot.send_message.await_args_list) == 8
    assert "token=private" not in caplog.text


async def test_delivery_is_background_owned_and_missing_bots_do_not_block(
    subscription: Subscription, database: Database
) -> None:
    await subscription.business_svc.add_new_user("alice", "Alice")
    await subscription.telegram_svc.set_telegram_user(42, "alice")
    async with database.transaction(immediate=True) as conn:
        row = await conn.row("SELECT account_id FROM users WHERE username='alice'")
        assert row is not None
        await record_security_event(conn, str(row[0]), "conflict_start")
    public = MagicMock(spec=TelegramPublicBot)
    public.get_lang = AsyncMock(return_value="en")
    entered = asyncio.Event()

    async def stalled(uid: int, text: str) -> None:
        entered.set()
        await asyncio.Event().wait()

    public.send_notice = AsyncMock(side_effect=stalled)
    notices = SecurityNotifications(subscription, LANGUAGE, public, None)
    await notices.start()
    await asyncio.wait_for(entered.wait(), 2)
    # A slow Telegram call cannot hold the mutation coordinator or SQLite writer.
    await asyncio.wait_for(subscription.device_svc.set_device_limit("alice", 4), 2)
    await asyncio.wait_for(notices.close(), 2)
    assert await pending(database)
    await SecurityNotifications(subscription, LANGUAGE, None, None).deliver_pending()
    assert not await pending(database)


async def test_delivery_does_not_retarget_recreated_account(
    subscription: Subscription, database: Database
) -> None:
    await subscription.business_svc.add_new_user("alice", "Alice")
    await subscription.telegram_svc.set_telegram_user(42, "alice")
    async with database.transaction(immediate=True) as conn:
        account = await conn.row("SELECT account_id FROM users WHERE username='alice'")
        assert account is not None
        await record_security_event(conn, str(account[0]), "ban")

    async def replace_account(uid: int) -> str:
        async with database.transaction(immediate=True) as conn:
            await conn.execute("DELETE FROM telegram_mappings WHERE username='alice'")
            await conn.execute("UPDATE users SET username='former' WHERE username='alice'")
        await subscription.business_svc.add_new_user("alice", "Replacement")
        await subscription.telegram_svc.set_telegram_user(uid, "alice")
        return "en"

    public = MagicMock(spec=TelegramPublicBot)
    public.get_lang = AsyncMock(side_effect=replace_account)
    public.send_notice = AsyncMock()
    await SecurityNotifications(subscription, LANGUAGE, public, None).deliver_pending()
    public.send_notice.assert_not_awaited()
    assert not await pending(database)


async def test_evicted_notice_is_not_recreated_by_inflight_delivery(
    subscription: Subscription, database: Database
) -> None:
    await subscription.business_svc.add_new_user("alice", "Alice")
    await subscription.telegram_svc.set_telegram_user(42, "alice")
    async with database.transaction(immediate=True) as conn:
        account = await conn.row("SELECT account_id FROM users WHERE username='alice'")
        assert account is not None
        await record_security_event(conn, str(account[0]), "ban")

    async def evict(uid: int, text: str) -> None:
        async with database.transaction(immediate=True) as conn:
            await conn.execute("DELETE FROM app_metadata WHERE key LIKE 'security_notice:%'")

    public = MagicMock(spec=TelegramPublicBot)
    public.get_lang = AsyncMock(return_value="en")
    public.send_notice = AsyncMock(side_effect=evict)
    admin = MagicMock(spec=TelegramAdminBot)
    admin.admin_uids = [7]
    admin.bot = telegram_mock()
    await SecurityNotifications(subscription, LANGUAGE, public, admin).deliver_pending()
    assert not await pending(database)
    admin.bot.send_message.assert_not_awaited()


async def test_outbox_capacity_and_expiry_are_bounded_and_observable(subscription: Subscription, database: Database) -> None:
    await subscription.business_svc.add_new_user("alice", "Alice")
    async with database.transaction(immediate=True) as conn:
        account = await conn.row("SELECT account_id FROM users WHERE username='alice'")
        assert account is not None
        for index in range(2049):
            await record_security_event(conn, str(account[0]), "conflict_start", incident_id=f"{index:032x}")
        count = await conn.row("SELECT count(*) FROM security_events WHERE kind='delivery_failure'")
        assert count is not None
        assert count[0] == 1
        await conn.execute("UPDATE app_metadata SET value = json_set(value, '$.created_at', 1) WHERE key LIKE 'security_notice:%'")
    assert len(await pending(database)) == 2048
    notices = SecurityNotifications(subscription, LANGUAGE, None, None)
    await notices.deliver_pending()
    assert len(await pending(database)) == 2032
