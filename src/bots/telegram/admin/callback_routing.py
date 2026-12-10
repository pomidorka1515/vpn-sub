"""Administrator callback-query routing and action dispatch."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import cast

from telebot import types

from errors import AppError

from ..composition import AdminFeatureMixin
from .user_callbacks import user_reference

__all__ = ["AdminCallbackRoutingMixin"]


class AdminCallbackRoutingMixin(AdminFeatureMixin):
    """Dispatch administrator callback data to focused handlers."""

    ROUTES: tuple[tuple[str, str, bool], ...] = (
        ("cancel", "_handle_cancel", False),
        ("noop", "_handle_noop", False),
        ("online_users", "_handle_online_users", False),
        ("list_users", "_handle_list_users", False),
        ("page_list_users_", "_handle_list_users_page", True),
        ("refresh_all", "_handle_refresh", False),
        ("reset_user", "_handle_reset_user", False),
        ("add_user", "_handle_add_user", False),
        ("info_user", "_handle_info_menu", False),
        ("page_info_", "_handle_info_page", True),
        ("info_code", "_handle_info_code", False),
        ("info_", "_handle_info_user", True),
        ("action_del", "_handle_delete_menu", False),
        ("page_dodel_", "_handle_delete_page", True),
        ("dodel_", "_handle_delete_user", True),
        ("codes_menu", "_handle_codes_menu", False),
        ("list_codes", "_handle_list_codes", False),
        ("del_code", "_handle_delete_code", False),
        ("add_code", "_handle_add_code", False),
        ("status_panels", "_handle_panel_status", False),
        ("codetype_", "_handle_code_type", True),
        ("codecancel:", "_handle_code_cancel", True),
        ("chart", "_handle_chart", False),
        ("leaderboard", "_handle_leaderboard", False),
        ("edit_user_", "_handle_edit_user", True),
        ("edit_", "_handle_edit", True),
        ("fp_save_", "_handle_fingerprint_save", True),
        ("lbt_", "_handle_leaderboard_type", True),
        ("lbo_", "_handle_leaderboard_order", True),
    )

    async def handle_callbacks(self, call: types.CallbackQuery) -> None:
        if not self.is_admin(call.from_user.id):
            return
        if (call.data or "").startswith("device:"):
            await self.device_action(call, admin=True)
            return

        data = cast(str, call.data)
        message = cast(types.Message, call.message)
        chat_id = message.chat.id
        await self._answer_callback(call.id)

        try:
            for route, handler_name, is_prefix in self.ROUTES:
                if data.startswith(route) if is_prefix else data == route:
                    handler = cast(
                        Callable[[str, int, types.Message], Awaitable[None]],
                        getattr(self, handler_name),
                    )
                    await handler(data, chat_id, message)
                    return
        except Exception:
            self.log.exception("Ошибка в боте")
            await self._send_message(chat_id, "⚠️ Внутренняя ошибка")

    async def _handle_cancel(self, data: str, chat_id: int, message: types.Message) -> None:
        del data
        self._clear_pending(chat_id)
        await self.bot.edit_message_text(
            "Действие отменено. Главное меню:",
            chat_id,
            message.message_id,
            reply_markup=self.get_main_menu(),
        )
        self._clear_steps(chat_id)

    async def _handle_noop(self, data: str, chat_id: int, message: types.Message) -> None:
        del data, chat_id, message

    async def _handle_online_users(self, data: str, chat_id: int, message: types.Message) -> None:
        del data, message
        await self._cb_online_users(chat_id)

    async def _handle_list_users(self, data: str, chat_id: int, message: types.Message) -> None:
        del data, message
        await self._cb_list_users(chat_id)

    async def _handle_list_users_page(
        self,
        data: str,
        chat_id: int,
        message: types.Message,
    ) -> None:
        del message
        await self._cb_list_users(chat_id, int(data.rsplit("_", 1)[1]))

    async def _handle_refresh(self, data: str, chat_id: int, message: types.Message) -> None:
        del data, message
        await self._cb_refresh(chat_id)

    async def _handle_reset_user(self, data: str, chat_id: int, message: types.Message) -> None:
        del data, message
        msg = await self.bot.send_message(chat_id, "Введите username пользователя:")
        self._expect(msg, self._step_reset_user)  # pyright: ignore[reportUnknownMemberType]

    async def _handle_add_user(self, data: str, chat_id: int, message: types.Message) -> None:
        del data, message
        msg = await self.bot.send_message(
            chat_id,
            "Введите username нового пользователя (или /start для отмены):",
        )
        self._expect(msg, self._step_add_user_name)  # pyright: ignore[reportUnknownMemberType]

    async def _handle_info_menu(self, data: str, chat_id: int, message: types.Message) -> None:
        del data
        if not await self.sub.user_svc.list_users():
            await self.bot.send_message(
                chat_id,
                "Список пользователей пуст.",
                reply_markup=self.get_main_menu(),
            )
            return
        page = self._pagination_state.get(chat_id, {}).get("info_page", 0)
        self._pagination_state.setdefault(chat_id, {})["info_page"] = page
        await self.bot.edit_message_text(
            "👤 Выберите пользователя для просмотра информации:",
            chat_id,
            message.message_id,
            reply_markup=await self.get_users_menu("info", page),
        )

    async def _handle_info_page(self, data: str, chat_id: int, message: types.Message) -> None:
        page = int(data.rsplit("_", 1)[1])
        self._pagination_state.setdefault(chat_id, {})["info_page"] = page
        await self.bot.edit_message_text(
            "👤 Выберите пользователя для просмотра информации:",
            chat_id,
            message.message_id,
            reply_markup=await self.get_users_menu("info", page),
        )

    async def _handle_info_user(self, data: str, chat_id: int, message: types.Message) -> None:
        del message
        username = await self._resolve_user_callback(data.split("info_", 1)[1], chat_id)
        if username is not None:
            await self._cb_info_user(chat_id, username)

    async def _resolve_user_callback(self, reference: str, chat_id: int) -> str | None:
        if not reference.startswith(":"):
            return reference
        matches = [
            username
            for username in await self.sub.user_svc.list_users()
            if user_reference(username) == reference
        ]
        # Never resolve by list position or silently pick an ambiguous target.
        if len(matches) == 1:
            return matches[0]
        await self.bot.send_message(
            chat_id,
            "❌ Сессия истекла, выберите пользователя заново.",
            reply_markup=self.get_main_menu(),
        )
        return None

    async def _handle_delete_menu(self, data: str, chat_id: int, message: types.Message) -> None:
        del data
        if not await self.sub.user_svc.list_users():
            await self.bot.send_message(chat_id, "Список пуст.", reply_markup=self.get_main_menu())
            return
        page = self._pagination_state.get(chat_id, {}).get("del_page", 0)
        await self.bot.edit_message_text(
            "Выберите пользователя для УДАЛЕНИЯ ⚠️:",
            chat_id,
            message.message_id,
            reply_markup=await self.get_users_menu("dodel", page),
        )

    async def _handle_delete_page(self, data: str, chat_id: int, message: types.Message) -> None:
        page = int(data.rsplit("_", 1)[1])
        self._pagination_state.setdefault(chat_id, {})["del_page"] = page
        await self.bot.edit_message_text(
            "Выберите пользователя для УДАЛЕНИЯ ⚠️:",
            chat_id,
            message.message_id,
            reply_markup=await self.get_users_menu("dodel", page),
        )

    async def _handle_delete_user(self, data: str, chat_id: int, message: types.Message) -> None:
        del message
        username = await self._resolve_user_callback(data.split("dodel_", 1)[1], chat_id)
        if username is not None:
            await self._cb_del_user(chat_id, username)

    async def _handle_codes_menu(self, data: str, chat_id: int, message: types.Message) -> None:
        del data
        await self.bot.edit_message_text(
            "🎟 Управление кодами:",
            chat_id,
            message.message_id,
            reply_markup=self.get_codes_menu(),
        )

    async def _handle_list_codes(self, data: str, chat_id: int, message: types.Message) -> None:
        del data, message
        await self._cb_list_codes(chat_id)

    async def _handle_info_code(self, data: str, chat_id: int, message: types.Message) -> None:
        del data, message
        msg = await self.bot.send_message(chat_id, "Введите код (или /start для отмены):")
        self._expect(msg, self._step_info_code)  # pyright: ignore[reportUnknownMemberType]

    async def _handle_delete_code(self, data: str, chat_id: int, message: types.Message) -> None:
        del data, message
        msg = await self.bot.send_message(
            chat_id,
            "Введите код для удаления (или /start для отмены):",
        )
        self._expect(msg, self._step_del_code)  # pyright: ignore[reportUnknownMemberType]

    async def _handle_add_code(self, data: str, chat_id: int, message: types.Message) -> None:
        del data, message
        self._pending_codes.pop(chat_id, None)
        msg = await self.bot.send_message(chat_id, "Введите название кода (или /start для отмены):")
        self._expect(msg, self._step_add_code_name)  # pyright: ignore[reportUnknownMemberType]

    async def _handle_panel_status(self, data: str, chat_id: int, message: types.Message) -> None:
        del data, message
        await self._cb_all_panels_status(chat_id)

    async def _handle_code_type(self, data: str, chat_id: int, message: types.Message) -> None:
        del message
        action, _, generation = data.partition(":")
        pending = self._pending_codes.get(chat_id, "")
        current_generation, separator, code_name = pending.partition(":")
        code_type = action.removeprefix("codetype_")
        if (
            not separator
            or not generation
            or not code_name
            or generation != current_generation
            or code_type not in {"register", "bonus"}
        ):
            await self.bot.send_message(chat_id, "❌ Сессия истекла, начните заново.")
            return
        self._pending_codes.pop(chat_id, None)
        msg = await self.bot.send_message(
            chat_id,
            f"Тип: <b>{code_type}</b>\nВведите количество дней:",
            parse_mode="HTML",
        )
        self._expect(msg, self._step_add_code_days, code_type, code_name)  # pyright: ignore[reportUnknownMemberType]

    async def _handle_code_cancel(self, data: str, chat_id: int, message: types.Message) -> None:
        generation = data.removeprefix("codecancel:")
        pending = self._pending_codes.get(chat_id, "")
        current_generation, separator, _ = pending.partition(":")
        if not separator or not generation or generation != current_generation:
            await self.bot.send_message(chat_id, "❌ Сессия истекла, начните заново.")
            return
        self._pending_codes.pop(chat_id, None)
        await self._handle_codes_menu("codes_menu", chat_id, message)

    async def _handle_chart(self, data: str, chat_id: int, message: types.Message) -> None:
        del data, message
        msg = await self.bot.send_message(
            chat_id,
            "Введите username пользователя (или /start для отмены):",
        )
        self._expect(msg, self._step_chart_username)  # pyright: ignore[reportUnknownMemberType]

    async def _handle_leaderboard(self, data: str, chat_id: int, message: types.Message) -> None:
        del data, message
        await self._cb_leaderboard_type(chat_id)

    async def _handle_edit_user(self, data: str, chat_id: int, message: types.Message) -> None:
        del message
        username = await self._resolve_user_callback(data.split("edit_user_", 1)[1], chat_id)
        if username is not None:
            await self._cb_edit_user_options(chat_id, username)

    async def _handle_edit(self, data: str, chat_id: int, message: types.Message) -> None:
        del message
        action, _, generation = data.partition(":")
        pending = self._pending_edits.get(chat_id)
        if not pending or not generation or pending.get("generation") != generation:
            await self.bot.send_message(
                chat_id,
                "❌ Сессия истекла, начните с /info",
                reply_markup=self.get_main_menu(),
            )
            return
        handlers = {
            "fp": self._cb_edit_fingerprint,
            "limit": self._cb_edit_limit,
            "used": self._cb_edit_used,
            "wl_used": self._cb_edit_wl_used,
            "wl_limit": self._cb_edit_wl_limit,
            "time": self._cb_edit_time,
            "name": self._cb_edit_name,
            "login": self._cb_edit_login,
            "date": self._cb_edit_date,
            "password": self._cb_password_reset,
        }
        handler = handlers.get(action.split("_", 1)[1])
        if handler is not None:
            await handler(chat_id, pending["username"])

    async def _handle_fingerprint_save(
        self,
        data: str,
        chat_id: int,
        message: types.Message,
    ) -> None:
        del message
        action, _, generation = data.partition(":")
        pending = self._pending_edits.get(chat_id)
        if not pending or not generation or pending.get("generation") != generation:
            await self.bot.send_message(
                chat_id,
                "❌ Сессия истекла, начните с /info",
                reply_markup=self.get_main_menu(),
            )
            return
        fp = action.split("fp_save_", 1)[1]
        try:
            await self.sub.business_svc.update_params(username=pending["username"], fingerprint=fp)
        except AppError as error:
            await self._send_message(
                chat_id,
                f"❌ Ошибка: {error.message}",
                reply_markup=self.get_main_menu(),
            )
        else:
            await self._send_message(
                chat_id,
                f"✅ fingerprint обновлён: <code>{fp}</code>",
                parse_mode="HTML",
                reply_markup=self.get_main_menu(),
            )
        if self._pending_edits.get(chat_id) is pending:
            self._pending_edits.pop(chat_id, None)

    async def _handle_leaderboard_type(
        self,
        data: str,
        chat_id: int,
        message: types.Message,
    ) -> None:
        del message
        action, _, generation = data.partition(":")
        pending = self._pending_leaderboard.get(chat_id)
        bw_type = action.removeprefix("lbt_")
        if (
            not pending
            or not generation
            or pending.get("generation") != generation
            or pending.get("stage") != "type"
            or bw_type not in {"total", "monthly", "wl_monthly"}
        ):
            await self.bot.send_message(chat_id, "❌ Сессия истекла, начните заново.")
            return
        pending["type"] = bw_type
        pending["stage"] = "order"
        await self._cb_leaderboard_order(chat_id)

    async def _handle_leaderboard_order(
        self,
        data: str,
        chat_id: int,
        message: types.Message,
    ) -> None:
        del message
        action, _, generation = data.partition(":")
        pending = self._pending_leaderboard.get(chat_id)
        order = action.removeprefix("lbo_")
        if (
            not pending
            or not generation
            or pending.get("generation") != generation
            or pending.get("stage") != "order"
            or order not in {"asc", "desc"}
        ):
            await self.bot.send_message(chat_id, "❌ Сессия истекла, начните заново.")
            return
        pending["order"] = order
        pending["stage"] = "window"
        await self._cb_leaderboard_window(chat_id)
