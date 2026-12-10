from __future__ import annotations

from typing import TYPE_CHECKING

import discord

from util import make_qr

if TYPE_CHECKING:
    from app_runtime.offload import BoundedOffload
    from bots.devices import DeviceFlows, DeviceScreen
    from bots.discord.sessions import SessionStore
    from config import DiscordLangConfig
    from core import Subscription
    from core.common import Snapshot
    from loggers import Logger

__all__ = ["DeviceTransportMixin"]


class DeviceTransportMixin:
    device_flows: DeviceFlows
    sub: Subscription
    lang_cfg: Snapshot[DiscordLangConfig]
    rendering: BoundedOffload
    log: Logger
    sessions: SessionStore
    admin_uids: list[int]

    async def device_send(
        self, interaction: discord.Interaction, screen: DeviceScreen, *, admin: bool = False
    ) -> None:
        try:
            await self._device_deliver(interaction, screen, admin=admin)
        except Exception:
            self.log.error("device interaction delivery failed")  # ruff: ignore[error-instead-of-exception]

    async def _device_deliver(
        self, interaction: discord.Interaction, screen: DeviceScreen, *, admin: bool
    ) -> None:
        prefix = "admin:device:" if admin else "device:"
        if screen.prompt is not None and not interaction.response.is_done():
            modal = discord.ui.Modal(title=screen.text[:45], custom_id=f"{prefix}{screen.prompt}")
            modal.add_item(
                discord.ui.TextInput(
                    label=screen.text[:45], custom_id="value", min_length=1, max_length=128
                )
            )
            await interaction.response.send_modal(modal)
            return
        view = discord.ui.View(timeout=300)
        for label, key in screen.buttons:
            view.add_item(discord.ui.Button(label=label[:80], custom_id=f"{prefix}{key}"))
        file: discord.File | None = None
        text = screen.text
        if screen.link is not None:
            qr = await self.rendering.run(make_qr, screen.link)
            if not await self.device_flows.link_current(screen):
                return
            uid = interaction.user.id
            if admin:
                if uid not in self.admin_uids:
                    return
            else:
                session = self.sessions.get(uid)
                if session.generation is not screen.link_authority:
                    return
                owner = await self.sub.user_svc.auth_token_to_user(session.token) if session.token else None
                if screen.link_owner is None or owner != screen.link_owner[1] or self.sessions.get(uid).generation is not session.generation:
                    return
            file = discord.File(qr, filename="device-qr.png")
            text += "\n" + screen.link + "\n" + f"happ://add/{screen.link}"
            view.add_item(discord.ui.Button(label="↗", url=screen.link))
        # Always private, even when an admin opens a device menu in a guild.
        if interaction.response.is_done():
            if file is None:
                await interaction.followup.send(
                    content=text,
                    view=view,
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            else:
                await interaction.followup.send(
                    content=text,
                    view=view,
                    file=file,
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
        elif file is None:
            await interaction.response.send_message(
                content=text,
                view=view,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        else:
            await interaction.response.send_message(
                content=text,
                view=view,
                file=file,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
