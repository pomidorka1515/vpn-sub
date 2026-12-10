"""Administrator authentication, menus, and lifecycle glue."""

from __future__ import annotations

from typing import cast

from telebot import types

from loggers.delivery import DeliveryResult

from ..common import AdminStateMixin, TelegramIOMixin
from ..composition import AdminFeatureMixin
from ..conversations import ConversationMixin
from ..polling import TelegramPollingMixin
from .callback_routing import AdminCallbackRoutingMixin
from .user_callbacks import user_callback

__all__ = ["AdminCommonMixin"]


class AdminCommonMixin(
    TelegramPollingMixin,
    TelegramIOMixin,
    AdminStateMixin,
    AdminCallbackRoutingMixin,
    ConversationMixin,
    AdminFeatureMixin,
):
    USERS_PER_PAGE = 10

    """Authentication, menus, and shared lifecycle glue."""

    def is_admin(self, user_id: int) -> bool:
        # Non-HTTP administrators are trusted root (*) operators. Scoped HTTP
        # identities never participate in this whitelist-only boundary.
        return user_id in self.admin_uids

    async def msg(self, text: str, parse_mode: str = "HTML") -> None:
        await self.send_alert(text, parse_mode=parse_mode)

    async def send_alert(self, text: str, parse_mode: str = "HTML") -> bool:
        """Report acceptance by every configured admin; empty/partial sends fail.

        Acceptance is Telegram API success, not proof that a human read the alert.
        Cancellation propagates, including after partial delivery.
        """
        accepted = bool(self.admin_uids)
        for uid in self.admin_uids:
            try:
                await self.bot.send_message(uid, text, parse_mode=parse_mode)
            except Exception:
                accepted = False
                self.log.exception("failed to send message to admin ID %s", uid)
        return accepted

    async def send_log_alert(
        self, text: str, recipients: tuple[int, ...] | None = None
    ) -> DeliveryResult:
        """Send a log record and report only recipients needing another attempt.

        Transport exceptions are deliberately not logged: they may contain
        credentials, and logging them here could recursively generate alerts.
        """
        recipients = tuple(dict.fromkeys(self.admin_uids)) if recipients is None else recipients
        if not recipients:
            return DeliveryResult(no_recipients=True)
        failed: list[int] = []
        for uid in recipients:
            try:
                await self.bot.send_message(uid, text, parse_mode="HTML")
            except Exception:
                failed.append(uid)
        return DeliveryResult(failed_recipients=tuple(failed))

    def get_main_menu(self) -> types.InlineKeyboardMarkup:
        return types.InlineKeyboardMarkup(row_width=2).add(  # pyright: ignore[reportUnknownMemberType]
            types.InlineKeyboardButton("👥 Список юзеров", callback_data="list_users"),
            types.InlineKeyboardButton("ℹ️ Инфо о юзере", callback_data="info_user"),
            types.InlineKeyboardButton("➕ Добавить", callback_data="add_user"),
            types.InlineKeyboardButton("❌ Удалить", callback_data="action_del"),
            types.InlineKeyboardButton("🔄 Обновить всех", callback_data="refresh_all"),
            types.InlineKeyboardButton("🎟 Коды", callback_data="codes_menu"),
            types.InlineKeyboardButton("🟢 Пользователи онлайн", callback_data="online_users"),
            types.InlineKeyboardButton("📱 Устройства и безопасность", callback_data="reset_user"),
            types.InlineKeyboardButton("📈 История трафика", callback_data="chart"),
            types.InlineKeyboardButton("🏆 Таблица лидеров", callback_data="leaderboard"),
            types.InlineKeyboardButton("ℹ️ Статус панелей", callback_data="status_panels"),
        )

    def get_codes_menu(self) -> types.InlineKeyboardMarkup:
        return types.InlineKeyboardMarkup(row_width=2).add(  # pyright: ignore[reportUnknownMemberType]
            types.InlineKeyboardButton("➕ Добавить код", callback_data="add_code"),
            types.InlineKeyboardButton("❌ Удалить код", callback_data="del_code"),
            types.InlineKeyboardButton("📋 Список кодов", callback_data="list_codes"),
            types.InlineKeyboardButton("ℹ️ Инфо о коде", callback_data="info_code"),
            types.InlineKeyboardButton("🔙 В меню", callback_data="cancel"),
        )

    async def get_users_menu(self, prefix: str, page: int = 0) -> types.InlineKeyboardMarkup:
        """Get paginated user list with navigation buttons."""
        all_users = await self.sub.user_svc.list_users()
        total_users = len(all_users)
        total_pages = max(1, (total_users - 1) // self.USERS_PER_PAGE + 1)

        page = max(0, min(page, total_pages - 1))
        start_idx = page * self.USERS_PER_PAGE
        end_idx = min(start_idx + self.USERS_PER_PAGE, total_users)
        page_users = all_users[start_idx:end_idx]

        markup = types.InlineKeyboardMarkup(row_width=2)
        buttons: list[types.InlineKeyboardButton] = [
            types.InlineKeyboardButton(user, callback_data=user_callback(prefix, user))
            for user in page_users
        ]
        markup.add(*buttons)  # pyright: ignore[reportUnknownMemberType]

        nav_buttons: list[types.InlineKeyboardButton] = []
        if page > 0:
            nav_buttons.append(
                types.InlineKeyboardButton("◀️", callback_data=f"page_{prefix}_{page - 1}"),
            )
        if page < total_pages - 1:
            nav_buttons.append(
                types.InlineKeyboardButton("▶️", callback_data=f"page_{prefix}_{page + 1}"),
            )

        if nav_buttons:
            markup.add(*nav_buttons)  # pyright: ignore[reportUnknownMemberType]
            markup.add(  # pyright: ignore[reportUnknownMemberType]
                types.InlineKeyboardButton(f"📄 {page + 1}/{total_pages}", callback_data="noop"),
            )

        markup.add(types.InlineKeyboardButton("🔙 Отмена / В меню", callback_data="cancel"))  # pyright: ignore[reportUnknownMemberType]
        return markup

    async def cmd_start(self, message: types.Message) -> None:
        if not self.is_admin(cast(types.User, message.from_user).id):
            return
        await self.bot.send_message(
            message.chat.id,
            "👋 Привет! Панель управления VPN запущена.",
            reply_markup=self.get_main_menu(),
        )

    def _authorized(self, uid: int) -> bool:
        return self.is_admin(uid)

    def _clear_pending(self, chat_id: int) -> None:
        self._pending_codes.pop(chat_id, None)
        self._pending_edits.pop(chat_id, None)
        self._pending_leaderboard.pop(chat_id, None)

    async def close(self) -> None:
        await super().close()
        for values in (
            self._pending_codes,
            self._pending_edits,
            self._pending_leaderboard,
            self._pagination_state,
        ):
            values.clear()
