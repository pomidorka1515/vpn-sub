"""Public subscription information and explicit device selection."""

from __future__ import annotations

import time

from bots.presentation import presentation_template
from util import fmt_bytes, fmt_timestamp

from ..composition import PublicFeatureMixin

__all__ = ["PublicSubscriptionMixin"]


class PublicSubscriptionMixin(PublicFeatureMixin):
    async def send_info(self, chat_id: int, uid: int, lang: str) -> None:
        t = self.TEXTS[lang]
        info = await self.sub.telegram_svc.get_info_telegram(uid)
        if not info:
            return
        unlimited = f"<i>{t['unlimited']}</i>"

        def quota(used: float, limit: int) -> str:
            return f"{fmt_bytes(used)} / {limit} GB" if limit else unlimited

        if info.time:
            days_left = str((info.time - int(time.time())) // 86400)
            time_str = f"{days_left} {t['days_word']} ({fmt_timestamp(info.time)})"
        else:
            time_str = t["lifetime"]
        bw = info.bandwidth
        text = presentation_template(t, "info_text", info.show_whitelist).format(
            username=info.displayname,
            status="🟢" if info.enabled else "🔴",
            wl_status="🟢" if info.wl_enabled else "🔴",
            online="🟢" if info.online else "🔴",
            total=fmt_bytes(bw.total.total),
            monthly=quota(bw.monthly, bw.limit),
            wl_total=fmt_bytes(bw.wl_total.total),
            wl_monthly=quota(bw.wl_monthly, bw.wl_limit),
            up=fmt_bytes(bw.total.upload),
            down=fmt_bytes(bw.total.download),
            wl_up=fmt_bytes(bw.wl_total.upload),
            wl_down=fmt_bytes(bw.wl_total.download),
            days=time_str,
            fingerprint=info.fingerprint,
        )
        await self.bot.send_message(
            chat_id, text, parse_mode="HTML", reply_markup=await self.get_menu(uid)
        )

    async def send_link(self, chat_id: int, uid: int, lang: str) -> None:
        del lang
        username = await self.sub.telegram_svc.get_username_telegram(uid)
        if isinstance(username, str):
            await self.device_open(chat_id, uid, username, admin=False)
