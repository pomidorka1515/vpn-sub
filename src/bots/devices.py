"""Bounded, actor-bound device workflows shared by bot transports."""

from __future__ import annotations

import time
from collections import OrderedDict
from dataclasses import dataclass, field
from secrets import token_urlsafe
from typing import TYPE_CHECKING

from errors import AppError, CommittedAuditError

if TYPE_CHECKING:
    from bots.discord.sessions import SessionGeneration
    from core import Subscription

__all__ = ["DeviceFlows", "DeviceScreen"]


@dataclass
class DeviceScreen:
    text: str
    buttons: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    prompt: str | None = None
    link: str | None = None
    link_owner: tuple[str, str, str] | None = None
    link_authority: str | SessionGeneration | None = None


@dataclass(frozen=True)
class DeviceAction:
    actor: int
    account_id: str
    username: str
    authority: str | SessionGeneration
    action: str
    device_id: str
    page: int
    expires: float


class DeviceFlows:
    """One-use callbacks bind immutable account identity, actor and session.

    No credentials are kept in callback state. Expired and evicted buttons fail
    closed; a new menu is always available. Transport authorization is repeated
    before every call, including text and modal continuations.
    """

    def __init__(self, sub: Subscription) -> None:
        self.sub: Subscription = sub
        self.actions: OrderedDict[str, DeviceAction] = OrderedDict()

    def button(self, action: DeviceAction) -> str:
        now = time.monotonic()
        while self.actions and (
            next(iter(self.actions.values())).expires <= now or len(self.actions) >= 2048
        ):
            self.actions.popitem(last=False)
        key = token_urlsafe(16)
        self.actions[key] = action
        return key

    def needs_prompt(self, key: str, value: str | None) -> bool:
        """Modal responses cannot be deferred; all other interactions can."""
        action = self.actions.get(key)
        return value is None and action is not None and action.action in {"create", "rename", "limit"}

    async def link_current(self, screen: DeviceScreen) -> bool:
        if screen.link_owner is None or screen.link is None:
            return False
        account_id, username, device_id = screen.link_owner

        async def verify() -> bool:
            async with self.sub.res.db.connection() as conn:
                row = await conn.row("SELECT account_id FROM users WHERE username = ?", (username,))
            if row is None or row[0] != account_id:
                return False
            try:
                return await self.sub.device_svc.get_link(username, device_id) == screen.link
            except AppError:
                return False

        return await self.sub.res.coordinator.run([username], verify, name="bot:device-link-check")

    async def open(
        self,
        actor: int,
        username: str,
        authority: str | SessionGeneration,
        texts: dict[str, str],
        *,
        admin: bool = False,
    ) -> DeviceScreen:
        async with self.sub.res.db.connection() as conn:
            row = await conn.row("SELECT account_id FROM users WHERE username = ?", (username,))
        if row is None:
            return DeviceScreen(texts["device_missing"])
        action = DeviceAction(
            actor, str(row[0]), username, authority, "list", "", 0, time.monotonic() + 300
        )
        return await self.render(action, texts, admin=admin)

    async def run(
        self,
        key: str,
        actor: int,
        authority: str | SessionGeneration,
        texts: dict[str, str],
        *,
        admin: bool = False,
        value: str | None = None,
    ) -> DeviceScreen:
        action = self.actions.get(key)
        if (
            action is None
            or action.actor != actor
            or action.authority != authority
            or action.expires <= time.monotonic()
        ):
            return DeviceScreen(texts["device_expired"])
        self.actions.pop(key)
        if action.action in {"limit", "lift", "clear", "do_lift", "do_clear"} and not admin:
            return DeviceScreen(texts["device_expired"])

        async def execute() -> DeviceScreen:
            async with self.sub.res.db.connection() as conn:
                row = await conn.row(
                    "SELECT account_id FROM users WHERE username = ?", (action.username,)
                )
            if row is None or str(row[0]) != action.account_id:
                return DeviceScreen(texts["device_expired"])
            return await self.render(action, texts, admin=admin, value=value)

        try:
            # Keep immutable-identity validation and service mutation under the
            # same lock: deletion/recreation or rename cannot retarget a click.
            return await self.sub.res.coordinator.run(
                [action.username], execute, name="bot:device-action"
            )
        except CommittedAuditError:
            return DeviceScreen(texts["device_audit_pending"])
        except AppError:
            # Upstream exception messages are not a bot API or a safe place for secrets.
            return DeviceScreen(texts["device_failed"])
        except Exception:
            return DeviceScreen(texts["device_failed"])

    async def render(
        self, action: DeviceAction, texts: dict[str, str], *, admin: bool, value: str | None = None
    ) -> DeviceScreen:
        from dataclasses import replace

        def button(
            label: str, operation: str, device_id: str = "", page: int = 0
        ) -> tuple[str, str]:
            return texts[label], self.button(
                replace(action, action=operation, device_id=device_id, page=page)
            )

        svc = self.sub.device_svc
        username = action.username
        kind = action.action
        if kind in {"create", "rename", "limit"}:
            if value is None:
                key = self.button(action)
                return DeviceScreen(
                    texts["device_limit_prompt" if kind == "limit" else "device_name_prompt"],
                    [(texts["device_continue"], key)],
                    prompt=key,
                )
            if kind == "create":
                await svc.create_device(username, value.strip())
            elif kind == "rename":
                await svc.rename_device(username, action.device_id, value.strip())
            else:
                if (
                    not value.isascii()
                    or not value.isdecimal()
                    or len(value) > 19
                    or int(value) > 2**63 - 1
                ):
                    return DeviceScreen(texts["device_limit_prompt"])
                await svc.set_device_limit(username, int(value))
        elif kind in {"reset", "delete", "lift", "clear"}:
            return DeviceScreen(
                texts[f"device_confirm_{kind}"],
                [
                    button("device_confirm", f"do_{kind}", action.device_id),
                    button("device_cancel", "list"),
                ],
            )
        elif kind == "do_reset":
            await svc.reset_device(username, action.device_id)
        elif kind == "do_delete":
            await svc.delete_device(username, action.device_id)
        elif kind == "do_lift":
            if not await svc.lift_ban(username):
                return DeviceScreen(texts["device_reconciliation_pending"])
        elif kind == "do_clear":
            await svc.clear_strikes(username)
        elif kind == "link":
            return DeviceScreen(
                texts["device_secret"],
                link=await svc.get_link(username, action.device_id),
                link_owner=(action.account_id, username, action.device_id),
                link_authority=action.authority,
            )
        limit, devices = await svc.list_devices(username)
        if kind == "select":
            device = next((item for item in devices if item["id"] == action.device_id), None)
            if device is None:
                return DeviceScreen(texts["device_missing"])
            text = texts["device_details"].format(
                name=device["label"],
                state=texts[f"device_state_{device['state']}"],
                client=device["client"] or texts["device_unknown"],
                platform=device["platform"] or texts["device_unknown"],
                fetched=device["last_fetch_at"] or texts["device_unknown"],
            )
            return DeviceScreen(
                text,
                [
                    button(f"device_{operation}", operation, action.device_id)
                    for operation in ("link", "rename", "reset", "delete")
                ]
                + [button("device_back", "list")],
            )
        status = await svc.security_status(username)
        text = texts["device_list"].format(count=len(devices), limit=limit or texts["unlimited"])
        text += "\n" + texts["device_heuristic"]
        detection = status.get("detection_status", "unknown")
        if isinstance(detection, str) and detection in {"heuristic", "degraded", "disabled", "unknown"}:
            text += "\n" + texts.get("device_detection_" + str(detection), texts["device_unknown"])
        if status["banned"]:
            text += "\n" + texts["device_banned"].format(
                reason=status["reason"] or texts["device_unknown"],
                device=status["offending_device_id"] or texts["device_unknown"],
                expiry=status["ban_expires_at"] or texts["device_unknown"],
            )
        text += "\n" + texts["device_strikes"].format(strikes=status["strikes"])
        if status["reconciliation_pending"]:
            text += "\n" + texts["device_reconciliation_pending"]
        page = max(0, min(action.page, max(0, (len(devices) - 1) // 8)))
        buttons = [
            (
                item["label"][:64],
                self.button(replace(action, action="select", device_id=item["id"])),
            )
            for item in devices[page * 8 : page * 8 + 8]
        ]
        if page:
            buttons.append(button("device_previous", "list", page=page - 1))
        if (page + 1) * 8 < len(devices):
            buttons.append(button("device_next", "list", page=page + 1))
        buttons.append(button("device_add", "create"))
        if admin:
            buttons.extend(
                button(f"device_{operation}", operation) for operation in ("limit", "lift", "clear")
            )
        return DeviceScreen(text, buttons)
