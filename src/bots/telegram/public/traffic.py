"""Public traffic chart workflows."""

from __future__ import annotations

from typing import cast

from telebot import types

from bots.presentation import presentation_template
from chart import bandwidth_chart
from errors import AppError
from util import fmt_bytes, format_usage, truncate_utf8

from ..composition import PublicFeatureMixin

__all__ = ["PublicTrafficMixin"]


class PublicTrafficMixin(PublicFeatureMixin):
    """Chart selection and background rendering workflows."""

    async def chart_callback(self, call: types.CallbackQuery) -> None:
        data = cast(str, call.data)
        message = cast(types.Message, call.message)
        uid = call.from_user.id

        if not await self.sub.telegram_svc.is_registered(uid):
            return

        lang = await self.get_lang(uid)
        t = self.TEXTS[lang]

        try:
            days = int(data.split("_", 1)[1])
            if not 1 <= days <= 90:
                raise ValueError from None
        except ValueError, IndexError:
            await self._answer_callback(call.id, t["chart_invalid_period"])
            return

        username = await self.sub.telegram_svc.get_username_telegram(uid)
        if not isinstance(username, str):
            return

        await self._answer_callback(call.id, t["chart_generating"])

        try:
            await self._render_chart(
                uid=uid,
                username=username,
                days=days,
                lang=lang,
                chat_id=message.chat.id,
            )
        except Exception:
            self.log.exception("chart submission failed")
            await self._send_message(message.chat.id, t["error_generic"])

    async def _render_chart(
        self,
        *,
        uid: int,
        username: str,
        days: int,
        lang: str,
        chat_id: int,
    ) -> None:
        t = self.TEXTS[lang]
        try:
            snapshots = await self.sub.bandwidth_svc.get_bw_history(username, days=days)
            info = await self.sub.business_svc.get_info(username, pretty=False)

            bandwidths = info.bandwidth

            upload_fmt = fmt_bytes(bandwidths.total.upload)
            download_fmt = fmt_bytes(bandwidths.total.download)
            wl_upload_fmt = fmt_bytes(bandwidths.wl_total.upload)
            wl_download_fmt = fmt_bytes(bandwidths.wl_total.download)

            limit = bandwidths.limit
            monthly = bandwidths.monthly

            used_str, limit_str, percent_str = format_usage(monthly, limit, t["unlimited"])

            wl_limit = bandwidths.wl_limit
            wl_monthly = bandwidths.wl_monthly

            wl_used_str, wl_limit_str, wl_percent_str = format_usage(
                wl_monthly,
                wl_limit,
                t["unlimited"],
            )

            text = presentation_template(t, "chart_text", info.show_whitelist).format(
                days=days,
                upload=upload_fmt,
                download=download_fmt,
                used=used_str,
                limit=limit_str,
                percent=percent_str,
                wl_upload=wl_upload_fmt,
                wl_download=wl_download_fmt,
                wl_used=wl_used_str,
                wl_limit=wl_limit_str,
                wl_percent=wl_percent_str,
            )

            text = truncate_utf8(text, 1024)

            language = self.lang_cfg.view()
            chart_img = await self.sub.res.offloads.rendering.run(
                bandwidth_chart,
                snapshots,
                label=info.displayname,
                lang=language["chart"][lang],
                show_whitelist=info.show_whitelist,
            )
            if chart_img is not None:
                await self.bot.send_photo(
                    chat_id,
                    chart_img,
                    caption=text,
                    parse_mode="HTML",
                    reply_markup=await self.get_menu(uid),
                )
            else:
                await self.bot.send_message(
                    chat_id,
                    text + "\n\n" + t["no_data"],
                    parse_mode="HTML",
                    reply_markup=await self.get_menu(uid),
                )
        except AppError as error:
            await self._send_message(chat_id, error.message, reply_markup=await self.get_menu(uid))
        except Exception:
            self.log.exception(f"Chart error for uid {uid}")
            await self._send_message(
                chat_id,
                t["error_generic"],
                reply_markup=await self.get_menu(uid),
            )
