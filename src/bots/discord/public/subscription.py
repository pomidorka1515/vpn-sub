from __future__ import annotations

import time
from typing import TYPE_CHECKING

from bots.discord.composition import PublicFeatureMixin
from bots.presentation import presentation_template
from util import fmt_bytes, fmt_timestamp

if TYPE_CHECKING:
    import discord

    from custom_types import AccountInfo

__all__ = ["PublicSubscriptionMixin"]


class PublicSubscriptionMixin(PublicFeatureMixin):
    def _quota(self, lang: str, used: float, limit: float) -> str:
        unlimited = self.text(lang, "unlimited") or "Unlimited"
        if not limit:
            return f"*{unlimited}*"
        return f"{fmt_bytes(used)} / {limit} GB"

    def _info_text(self, lang: str, obj: AccountInfo) -> str | None:
        t = self.TEXTS[lang]
        template = presentation_template(t, "info_text", obj.show_whitelist)
        if not template:
            return None
        daystext = t["days_word"]
        expiry_i = obj.time
        if expiry_i:
            days_left = str((expiry_i - int(time.time())) // 86400)
            date_end = fmt_timestamp(expiry_i)
            time_str = f"{days_left} {daystext} ({date_end})"
        else:
            time_str = t.get("lifetime", "Lifetime")
        bandwidth = obj.bandwidth
        total = bandwidth.total
        wl_total = bandwidth.wl_total
        monthly = bandwidth.monthly
        wl_monthly = bandwidth.wl_monthly
        limit = bandwidth.limit
        wl_limit = bandwidth.wl_limit
        upload = total.upload
        download = total.download
        wl_up = wl_total.upload
        wl_down = wl_total.download
        return template.format(
            username=obj.displayname,
            status="🟢" if obj.enabled else "🔴",
            wl_status="🟢" if obj.wl_enabled else "🔴",
            online="🟢" if obj.online else "🔴",
            total=fmt_bytes(int(upload) + int(download)),
            monthly=self._quota(lang, monthly, limit),
            wl_total=fmt_bytes(int(wl_up) + int(wl_down)),
            wl_monthly=self._quota(lang, wl_monthly, wl_limit),
            up=fmt_bytes(upload),
            down=fmt_bytes(download),
            wl_up=fmt_bytes(wl_up),
            wl_down=fmt_bytes(wl_down),
            days=time_str,
            fingerprint=obj.fingerprint,
        )

    async def send_info(self, interaction: discord.Interaction) -> None:
        uid = interaction.user.id
        token = self.sessions.token(uid)
        if not token:
            await self._reply_key(interaction, "not_logged_in")
            return
        obj = await self.sub.business_svc.get_info(await self.username(interaction))
        lang = self.get_lang(uid)
        text = self._info_text(lang, obj)
        if text:
            await self._respond(interaction, text)

    async def cmd_info(self, interaction: discord.Interaction) -> None:
        await self._defer(interaction)
        await self.send_info(interaction)

    async def send_sub(self, interaction: discord.Interaction) -> None:
        uid = interaction.user.id
        if not await self.require_login(interaction):
            return
        await self._defer(interaction, ephemeral=True)
        lang = self.get_lang(uid)
        session = self.sessions.get(uid)
        username = await self.username(interaction)
        if self.sessions.get(uid).generation is not session.generation:
            return
        screen = await self.device_flows.open(
            uid, username, session.generation, self.TEXTS[lang]
        )
        if self.sessions.get(uid).generation is not session.generation:
            return
        await self.device_send(interaction, screen)

    async def device_interaction(
        self, interaction: discord.Interaction, key: str, *, value: str | None = None
    ) -> None:
        if not await self.require_login(interaction):
            return
        uid = interaction.user.id
        session = self.sessions.get(uid)
        await self.username(interaction)
        if self.sessions.get(uid).generation is not session.generation:
            return
        if not self.device_flows.needs_prompt(key, value):
            await self._defer(interaction, ephemeral=True)
            if not interaction.response.is_done():
                return
        screen = await self.device_flows.run(
            key,
            uid,
            session.generation,
            self.TEXTS[self.get_lang(uid)],
            value=value,
        )
        await self.device_send(interaction, screen)

    async def cmd_sub(self, interaction: discord.Interaction) -> None:
        await self.send_sub(interaction)
