from __future__ import annotations

from typing import TYPE_CHECKING, cast
from urllib.parse import quote

from telebot import types

from util import make_qr

from .common import BotStateMixin, TelegramIOMixin
from .conversations import ConversationMixin

if TYPE_CHECKING:
    from bots.devices import DeviceFlows, DeviceScreen

__all__ = ["DeviceTransportMixin"]


class DeviceTransportMixin(TelegramIOMixin, BotStateMixin, ConversationMixin):
    device_flows: DeviceFlows

    async def device_authority(self, uid: int, *, admin: bool) -> str | None:
        if admin:
            return "admin" if self._authorized(uid) else None
        username = await self.sub.telegram_svc.get_username_telegram(uid)
        return username if isinstance(username, str) else None

    async def device_open(self, chat_id: int, uid: int, username: str, *, admin: bool) -> None:
        authority = await self.device_authority(uid, admin=admin)
        if authority is None or (not admin and authority != username):
            return
        lang = "ru" if admin else await self.sub.telegram_svc.get_telegram_language(uid)
        texts = self.lang_cfg.view()["publicbot"][lang]
        screen = await self.device_flows.open(uid, username, authority, texts, admin=admin)
        await self.device_send(chat_id, uid, screen, admin=admin)

    async def device_action(self, call: types.CallbackQuery, *, admin: bool) -> None:
        uid = call.from_user.id
        authority = await self.device_authority(uid, admin=admin)
        await self._answer_callback(call.id)
        if authority is None:
            return
        lang = "ru" if admin else await self.sub.telegram_svc.get_telegram_language(uid)
        texts = self.lang_cfg.view()["publicbot"][lang]
        screen = await self.device_flows.run(
            (call.data or "").removeprefix("device:"), uid, authority, texts, admin=admin
        )
        await self.device_send(cast(types.Message, call.message).chat.id, uid, screen, admin=admin)

    async def device_text(
        self, message: types.Message, key: str, original_authority: str, admin: bool
    ) -> None:
        uid = cast(types.User, message.from_user).id
        authority = await self.device_authority(uid, admin=admin)
        if authority is None or authority != original_authority:
            return
        lang = "ru" if admin else await self.sub.telegram_svc.get_telegram_language(uid)
        screen = await self.device_flows.run(
            key,
            uid,
            authority,
            self.lang_cfg.view()["publicbot"][lang],
            admin=admin,
            value=message.text or "",
        )
        await self.device_send(message.chat.id, uid, screen, admin=admin)

    async def device_send(
        self, chat_id: int, uid: int, screen: DeviceScreen, *, admin: bool
    ) -> None:
        markup = types.InlineKeyboardMarkup(row_width=2)
        if screen.prompt is None:
            for label, key in screen.buttons:
                markup.add(types.InlineKeyboardButton(label, callback_data=f"device:{key}"))  # pyright: ignore[reportUnknownMemberType]
        if screen.link is not None:
            qr = await self.sub.res.offloads.rendering.run(make_qr, screen.link)
            if not await self.device_flows.link_current(screen):
                return
            if await self.device_authority(uid, admin=admin) != screen.link_authority:
                return
            # Links are only delivered following an explicit, actor-bound action.
            markup.add(types.InlineKeyboardButton("↗", url=screen.link))  # pyright: ignore[reportUnknownMemberType]
            conf = self.cfg.view()
            redirect = f"{conf['domain'].rstrip('/')}/{conf['uri'].strip('/')}/redirect?url={quote(screen.link, safe='')}&prefix={quote('happ://add/', safe='')}"
            markup.add(types.InlineKeyboardButton("Happ", url=redirect))  # pyright: ignore[reportUnknownMemberType]
            try:
                await self.bot.send_photo(
                    chat_id,
                    qr,
                    screen.text + "\n" + screen.link,
                    reply_markup=markup,
                    protect_content=True,
                )
            except Exception:
                self.log.error("device link delivery failed")  # ruff: ignore[error-instead-of-exception]
            return
        msg = await self.bot.send_message(chat_id, screen.text, reply_markup=markup)
        if screen.prompt is not None:
            authority = await self.device_authority(uid, admin=admin)
            if authority is not None:
                self._expect(msg, self.device_text, screen.prompt, authority, admin)
