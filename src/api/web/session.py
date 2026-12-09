from __future__ import annotations

from dataclasses import asdict
from typing import TYPE_CHECKING, ClassVar
from uuid import uuid4

from quart import g, request

from api.common import Route
from api.decorators import (
    requires_fields_strict,
    requires_no_auth,
    requires_webapi_auth,
)
from api.web._base import AsyncWebApiMixin
from constants import SESSION_MAX_AGE
from errors import ValidationError
from util import err, ok, sanitize

if TYPE_CHECKING:
    from quart import Response

    from api.common import ResponseType


class AsyncSessionRoutes(AsyncWebApiMixin):
    """Registration, login, logout, and account deletion."""

    ROUTES: ClassVar[tuple[Route, ...]] = (
        Route("POST", "/webapi/register", "register", 5),
        Route("POST", "/webapi/login", "login", 10),
        Route("POST", "/webapi/logout", "logout", 20),
        Route("POST", "/webapi/delete", "delete", 3),
        Route("GET", "/webapi/validate", "validate_username", 80),
        Route("POST", "/webapi/validate-code", "validate_registration_code", 20),
        Route("GET", "/webapi/settings/validate", "validate_settings_username", 80),
    )

    async def validate_auth_token(self, auth_token: str | None = None) -> str | None:
        async def _v(token: str | None) -> str | None:
            if not token or len(token) != 100:
                return None
            username = await self.sub.user_svc.auth_token_to_user(token)
            return username if isinstance(username, str) else None

        if auth_token is not None:
            return await _v(auth_token)
        return await _v(request.cookies.get("auth_token"))

    def _clear_auth_cookies(self, response: Response) -> None:
        for name in ("auth_token", "token"):
            response.set_cookie(name, "", max_age=0, httponly=True, secure=True, samesite="Lax")

    async def validate_credentials(self, username: str, password: str) -> str | bool:
        """Validate username+password. Returns internal username on success."""
        return await self.sub.password_svc.validate_credentials(username, password) or False

    async def validate_username(self) -> ResponseType:
        """Check usernames only for holders of an available registration code."""
        if not await self.sub.code_svc.is_registration_code_valid(request.args.get("code", "")):
            return err("Invalid code", 403)
        return await self._validate_username()

    @requires_fields_strict(("code", str))
    async def validate_registration_code(self) -> ResponseType:
        valid = await self.sub.code_svc.is_registration_code_valid(g.json_obj["code"])
        return ok(obj={"valid": valid})

    @requires_webapi_auth
    async def validate_settings_username(self, _username: str) -> ResponseType:
        return await self._validate_username()

    async def _validate_username(self) -> ResponseType:
        """Check if a username is valid (no illegal chars)."""
        raw = request.args.get("username", None)
        if not raw:
            return err("'username' field is missing")
        try:
            sanitized = sanitize(raw, "external")
        except ValidationError:
            sanitized = ""
        valid = raw == sanitized
        taken = bool(sanitized) and await self.sub.user_svc.external_username_exists(sanitized)
        return ok(obj={"MAX_LENGTH": 32, "valid": valid, "taken": taken, "sanitized": sanitized})

    @requires_webapi_auth
    @requires_fields_strict(("current_password", str))
    async def delete(self, username: str) -> ResponseType:
        content = g.json_obj
        current_password: str = content.get("current_password")
        await self.sub.account_svc.delete(username, current_password)

        resp, code = ok(msg="Deleted account")
        self._clear_auth_cookies(resp)
        return resp, code

    @requires_webapi_auth
    async def logout(self, username: str) -> ResponseType:
        resp, code = ok(msg="Logged out")
        await self.sub.account_svc.logout(username)
        self._clear_auth_cookies(resp)
        return resp, code

    @requires_no_auth
    @requires_fields_strict(("username", str), ("password", str), ("code", str), ("name", str))
    async def register(self) -> ResponseType:
        """Register a new user via code."""
        content = g.json_obj
        raw_name: str = content.get("name")
        raw_username: str = content.get("username")
        raw_password: str = content.get("password")
        raw_code: str = content.get("code")

        if not (1 <= len(raw_name) <= 16):
            return err("'name' must be 1-16 characters")
        if not (1 <= len(raw_username) <= 32):
            return err("'username' must be 1-32 characters")
        if not (1 <= len(raw_password) <= 128):
            return err("'password' must be 1-128 characters")
        if not (1 <= len(raw_code) <= 64):
            return err("'code' must be 1-64 characters")

        result = await self.sub.business_code_svc.register_with_code(
            code=raw_code,
            username=f"web_{uuid4().hex[:16]}",
            displayname=raw_name,
            ext_username=raw_username,
            ext_password=raw_password,
        )
        data = asdict(result)
        data.pop("token")
        data.pop("uuid")
        return ok("Created", 201, obj=data)

    @requires_fields_strict(("username", str), ("password", str))
    async def login(self) -> ResponseType:
        """Get the cookie for auth."""
        content = g.json_obj
        auth_token = await self.sub.account_svc.login(content["username"], content["password"])
        r, code = ok(msg="Successful login", obj={"username": content["username"]})
        r.set_cookie(
            key="auth_token",
            value=auth_token,
            max_age=SESSION_MAX_AGE,
            httponly=True,
            secure=True,
            samesite="Lax",
        )
        r.set_cookie(key="token", value="", max_age=0, httponly=True, secure=True, samesite="Lax")
        return r, code
