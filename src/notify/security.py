"""Durable, bounded Telegram policy delivery, separate from security transitions."""

from __future__ import annotations

import asyncio
import json
import time
from html import escape
from typing import TYPE_CHECKING, TypedDict, cast

from app_runtime.tasks import TaskRegistry
from loggers import Logger

if TYPE_CHECKING:
    from bots.telegram.admin import TelegramAdminBot
    from bots.telegram.public import TelegramPublicBot
    from config import LangConfig
    from core import Subscription
    from core.common import Snapshot

__all__ = ["SecurityNotifications"]


class DeliveryState(TypedDict):
    created_at: int
    device: str | None
    expiry: int | None
    public_done: bool
    admin_done: list[int]
    attempts: int


class SecurityNotifications:
    def __init__(
        self,
        sub: Subscription,
        language: Snapshot[LangConfig],
        public: TelegramPublicBot | None,
        admin: TelegramAdminBot | None,
    ) -> None:
        self.sub: Subscription = sub
        self.language: Snapshot[LangConfig] = language
        self.public: TelegramPublicBot | None = public
        self.admin: TelegramAdminBot | None = admin
        self.tasks: TaskRegistry = TaskRegistry()
        self.log: Logger = Logger(type(self).__name__)
        self.lock: asyncio.Lock = asyncio.Lock()
        self.started: bool = False

    async def start(self) -> None:
        if not self.started:
            self.started = True
            self.tasks.create(self.loop, name="security:telegram-delivery")

    async def close(self) -> None:
        await self.tasks.drain(cancel=True)

    async def loop(self) -> None:
        while True:
            try:
                await self.deliver_pending()
            except Exception:
                # Never log exception bodies from a token-bearing transport.
                self.log.error("security notification scan failed; retry pending")  # ruff: ignore[error-instead-of-exception]
            await asyncio.sleep(30)

    async def checkpoint(self, key: str, state: DeliveryState) -> bool:
        # A concurrent capacity eviction or account deletion must not recreate
        # an orphaned outbox entry after an external send completes.
        async with self.sub.res.db.transaction(immediate=True) as conn:
            return bool(await conn.execute(
                "UPDATE app_metadata SET value = ? WHERE key = ?", (json.dumps(state), key)
            ))

    async def deliver_pending(self) -> None:
        async with self.lock:
            async with self.sub.res.db.connection() as conn:
                rows = await conn.rows(
                    "SELECT m.key, m.value, e.kind, e.incident_id, e.account_id, u.username, t.telegram_id "
                    "FROM app_metadata m JOIN security_events e ON e.id = substr(m.key, 17) "
                    "JOIN users u USING(account_id) LEFT JOIN telegram_mappings t ON t.username = u.username WHERE m.key LIKE 'security_notice:%' "
                    "ORDER BY json_extract(m.value, '$.attempts'), e.created_at, m.key LIMIT 16"
                )
            for row in rows:
                state = cast(DeliveryState, json.loads(row["value"]))
                # Bounded retries and age; absent bots never obstruct transitions.
                if state["attempts"] >= 8 or state["created_at"] < int(time.time()) - 86400:
                    self.sub.security_audit.count("delivery_failures")
                    self.log.warning("security notification retry budget exhausted or event expired")
                    await self.sub.res.db.delete_metadata(str(row["key"]))
                    continue
                fields: dict[str, str] = {
                    "account": escape(str(row["username"])),
                    "device": escape(state["device"] or "—"),
                    "expiry": str(state["expiry"] or "—"),
                    "incident": str(row["incident_id"]),
                }
                texts = self.language.view()["publicbot"]
                failed = False
                public = self.public
                if not state["public_done"]:
                    if public is None or row["telegram_id"] is None:
                        state["public_done"] = True
                    else:
                        try:
                            async with asyncio.timeout(10):
                                uid = int(row["telegram_id"])
                                lang = await public.get_lang(uid)
                                text = texts.get(lang, texts["en"])[
                                    f"security_{row['kind']}"
                                ].format_map(fields)
                                # Username reuse must not retarget an old account's notice.
                                async with self.sub.res.db.connection() as conn:
                                    owner = await conn.row(
                                        "SELECT u.account_id FROM users u JOIN telegram_mappings t "
                                        "ON t.username = u.username WHERE t.telegram_id = ?",
                                        (str(uid),),
                                    )
                                if owner is not None and owner[0] == row["account_id"]:
                                    await public.send_notice(uid, text)
                                state["public_done"] = True
                                if not await self.checkpoint(str(row["key"]), state):
                                    continue
                        except Exception:
                            failed = True
                admin = self.admin
                recipients = tuple(dict.fromkeys(admin.admin_uids)) if admin is not None else ()
                if admin is not None:
                    for uid in recipients:
                        if uid in state["admin_done"]:
                            continue
                        try:
                            async with asyncio.timeout(10):
                                text = texts["ru"][f"security_{row['kind']}"].format_map(fields)
                                # Same configured whitelist and HTML transport as send_alert.
                                await admin.bot.send_message(uid, text, parse_mode="HTML")
                            state["admin_done"].append(uid)
                            if not await self.checkpoint(str(row["key"]), state):
                                break
                        except Exception:
                            failed = True
                if failed:
                    self.sub.security_audit.count("delivery_failures")
                    self.log.warning("security notification delivery failed; bounded retry pending")
                if state["public_done"] and all(uid in state["admin_done"] for uid in recipients):
                    await self.sub.res.db.delete_metadata(str(row["key"]))
                else:
                    state["attempts"] += 1
                    await self.checkpoint(str(row["key"]), state)
