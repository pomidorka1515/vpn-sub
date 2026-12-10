from __future__ import annotations

import asyncio
import time
from dataclasses import asdict
from typing import TYPE_CHECKING, ClassVar, cast

from quart import Response, g, make_response, request, send_file  # pyright: ignore[reportUnknownVariableType]  # Upstream PathLike lacks a type argument.

from api.common import Route
from api.decorators import (
    requires_args,
    requires_fields,
    requires_fields_strict,
    requires_webapi_auth,
)
from api.web._base import AsyncWebApiMixin
from core.services.updates import UPDATE_INTERVAL
from custom_types import JsonifyValue
from util import err, make_qr, ok, parse_bool

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from api.common import ResponseType


class AsyncAccountRoutes(AsyncWebApiMixin):
    """Authenticated account, stats, and subscription helpers."""

    ROUTES: ClassVar[tuple[Route, ...]] = (
        Route("GET", "/webapi/updates", "updates", 20),
        Route("POST", "/webapi/bonus", "bonus", 15),
        Route("GET", "/webapi/stats", "stats", 20),
        Route("POST", "/webapi/password-reset", "password_reset", 10),
        Route("POST", "/webapi/settings", "settings", 15),
        Route("GET", "/webapi/fingerprints", "fps", None),
        Route("GET", "/webapi/profiles", "profiles", 60),
        Route("GET", "/webapi/history", "bandwidth_history", 30),
        Route("GET", "/webapi/devices", "devices", 30),
        Route("POST", "/webapi/devices/create", "device_create", 5),
        Route("POST", "/webapi/devices/rename", "device_rename", 10),
        Route("POST", "/webapi/devices/reset", "device_reset", 3),
        Route("POST", "/webapi/devices/delete", "device_delete", 3),
        Route("GET", "/webapi/devices/link", "device_link", 20),
        Route("GET", "/webapi/devices/qr", "device_qr", 20),
        Route("GET", "/webapi/security", "security_status", 30),
    )

    @requires_webapi_auth
    async def updates(self, username: str) -> ResponseType:
        auth_token = request.cookies.get("auth_token", "")

        async def events() -> AsyncIterator[bytes]:
            self.sub.update_svc.add_viewer(username)
            try:
                async for frame in account_events():
                    yield frame
            finally:
                self.sub.update_svc.remove_viewer(username)

        async def account_events() -> AsyncIterator[bytes]:
            previous: bytes | None = None
            last_sent = time.monotonic()
            while True:
                started = time.monotonic()
                try:
                    async with asyncio.timeout(UPDATE_INTERVAL):
                        snapshot = await self.sub.update_svc.snapshot(username)
                except Exception:
                    # Keep heartbeats during outages, but never resend stale secrets.
                    # Reconnecting every viewer would create an authentication SQL storm.
                    frame = previous
                else:
                    frame = snapshot.authorized_frame(username, auth_token)
                    if frame is None:
                        return
                if frame is not None and frame != previous:
                    previous = frame
                    last_sent = time.monotonic()
                    yield frame
                elif time.monotonic() - last_sent >= 20:
                    last_sent = time.monotonic()
                    yield b": ping\n\n"
                await asyncio.sleep(max(0, UPDATE_INTERVAL - (time.monotonic() - started)))

        response = Response(events(), mimetype="text/event-stream")
        response.timeout = None
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Accel-Buffering"] = "no"
        return response

    async def password_reset(self) -> ResponseType:
        token = request.args.get("token")
        await self.sub.account_svc.password_reset(token)
        content = await request.get_json(silent=True)
        if not isinstance(content, dict):
            return err("Password required", 400)
        password = cast(dict[str, object], content).get("password")
        if not isinstance(password, str):
            return err("Password required", 400)
        await self.sub.account_svc.reset_password(token, password)
        response, status = ok()
        response.headers["Cache-Control"] = "no-store"
        return response, status

    @requires_webapi_auth
    @requires_args("device")
    async def device_qr(self, username: str) -> ResponseType:
        lang = request.args.get("lang", "en")
        if lang not in {"en", "ru"}:
            lang = "en"

        link = await self.sub.device_svc.get_link(username, request.args["device"])
        link += f"&lang={lang}"

        if parse_bool(request.args.get("happ")):
            link = f"happ://add/{link}"

        try:
            buf = await self.sub.res.offloads.rendering.run(make_qr, link)
        except ValueError:
            return err("Invalid request", 400)

        response = await make_response(await send_file(buf, mimetype="image/png"))
        response.headers["Cache-Control"] = "no-store"
        return response

    @requires_webapi_auth
    async def profiles(self, username: str) -> ResponseType:
        del username
        lang = request.args.get("lang")
        if lang not in {"ru", "en"}:
            return err("Unknown language", 400)

        index = 0 if lang == "en" else 1
        obj: dict[str, str] = {}
        conf = self.cfg.view()
        for profile in conf["profiles"].values():
            name = profile["name"][index]
            desc = profile["description"][index]
            obj[name] = desc
        return ok(obj=obj)

    @requires_webapi_auth
    async def fps(self, username: str) -> ResponseType:
        del username
        conf = self.cfg.view()
        return ok(obj=conf["fingerprints"])

    @requires_webapi_auth
    @requires_fields()
    async def settings(self, username: str) -> ResponseType:
        """Update users display name or fingerprint.
        Changing ext_username or ext_password requires `current_password` in body."""
        content = g.json_obj
        displayname: str | None = content.get("name", None)
        fingerprint: str | None = content.get("fingerprint", None)
        ext_username: str | None = content.get("username", None)
        ext_password: str | None = content.get("password", None)
        current_password: str | None = content.get("current_password", None)
        await self.sub.account_svc.settings(
            username=username,
            ext_username=ext_username,
            ext_password=ext_password,
            displayname=displayname,
            fingerprint=fingerprint,
            current_password=current_password,
        )
        return ok()

    @requires_webapi_auth
    async def devices(self, username: str) -> ResponseType:
        limit, devices = await self.sub.device_svc.list_devices(username)
        return ok(obj={"limit": limit, "devices": cast(JsonifyValue, devices)})

    @requires_webapi_auth
    async def security_status(self, username: str) -> ResponseType:
        return ok(obj=await self.sub.device_svc.security_status(username))

    @requires_webapi_auth
    @requires_fields_strict(("label", str))
    async def device_create(self, username: str) -> ResponseType:
        device_id = await self.sub.device_svc.create_device(username, g.json_obj["label"])
        return ok("Created", 201, obj={"id": device_id})

    @requires_webapi_auth
    @requires_fields_strict(("device", str), ("label", str))
    async def device_rename(self, username: str) -> ResponseType:
        await self.sub.device_svc.rename_device(username, g.json_obj["device"], g.json_obj["label"])
        return ok()

    @requires_webapi_auth
    @requires_fields_strict(("device", str))
    async def device_reset(self, username: str) -> ResponseType:
        await self.sub.device_svc.reset_device(username, g.json_obj["device"])
        return ok()

    @requires_webapi_auth
    @requires_fields_strict(("device", str))
    async def device_delete(self, username: str) -> ResponseType:
        await self.sub.device_svc.delete_device(username, g.json_obj["device"])
        return ok()

    @requires_webapi_auth
    @requires_args("device")
    async def device_link(self, username: str) -> ResponseType:
        link = await self.sub.device_svc.get_link(username, request.args["device"])
        response, status = ok(obj={"link": link})
        response.headers["Cache-Control"] = "no-store"
        return response, status

    @requires_webapi_auth
    @requires_fields_strict(("code", str))
    async def bonus(self, username: str) -> ResponseType:
        """Apply bonus code."""
        content = g.json_obj

        result = await self.sub.code_svc.apply_bonus_code(
            username=username,
            code=cast(str, content["code"]),
        )
        return ok(obj=asdict(result))

    @requires_webapi_auth
    async def stats(self, username: str) -> ResponseType:
        """Get user info from token."""
        x = await self.sub.business_svc.get_account_info(username)
        return ok(obj=asdict(x))

    @requires_webapi_auth
    async def bandwidth_history(self, username: str) -> ResponseType:
        """Return bandwidth history snapshots for the authenticated user."""
        try:
            days = int(request.args.get("days", 30))
        except ValueError, TypeError:
            return err("'days' must be an integer")
        days = max(1, min(days, 90))
        snapshots = await self.sub.bandwidth_svc.get_bw_history(username, days)
        return ok(
            obj=[asdict(s) for s in snapshots],
            extra={"show_whitelist": await self.sub.bandwidth_svc.show_whitelist(username)},
        )
