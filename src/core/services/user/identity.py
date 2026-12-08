from __future__ import annotations

from typing import TYPE_CHECKING, Unpack, cast

from config import JsonValue
from errors import (
    ConflictError,
    DuplicateError,
    NotFoundError,
    ValidationError,
)
from util import sanitize

from ...coordination import panel_mutation, user_mutation
from .base import BusinessUserBase

if TYPE_CHECKING:
    from custom_types import ResetUserObject, UserFields, UserUpdateFields

__all__: list[str] = ["UserIdentityService"]


class UserIdentityService(BusinessUserBase):
    async def _recover_reset(self, username: str) -> None:
        await self.device_svc.require_recovered(username)
        if await self.db.get_metadata(f"user_reset_pending:{username}") is not None:
            raise ConflictError("Legacy credential recovery requires operator repair") from None

    @user_mutation
    async def update_params(
        self,
        username: str,
        displayname: str | None = None,
        ext_username: str | None = None,
        ext_password: str | None = None,
        token: str | None = None,
        fingerprint: str | None = None,
        limit: int | None = None,
        wl_limit: int | None = None,
        timee: int | None = None,
    ) -> None:
        await self.require_recovered(username)
        user = await self.user_svc.user(username)
        fields = await self._prepare_params(
            displayname=displayname,
            ext_username=ext_username,
            ext_password=ext_password,
            token=token,
            fingerprint=fingerprint,
            limit=limit,
            wl_limit=wl_limit,
            timee=timee,
        )
        if ext_password is not None and user["ext_username"] is None and ext_username is None:
            raise ValidationError("External username required") from None
        await self._commit_params(username, fields)
        audit_fields = cast(dict[str, JsonValue], dict(fields))
        await self.audit_svc.audit_committed(
            name="user_update_params",
            info={
                "username": username,
                **{
                    key: value
                    for key, value in audit_fields.items()
                    if key not in {"token", "ext_password"}
                },
            },
        )

    async def _prepare_params(
        self,
        *,
        displayname: str | None = None,
        ext_username: str | None = None,
        ext_password: str | None = None,
        token: str | None = None,
        fingerprint: str | None = None,
        limit: int | None = None,
        wl_limit: int | None = None,
        timee: int | None = None,
    ) -> UserFields:
        fields: UserFields = {}
        if displayname is not None:
            if len(displayname) > 16:
                raise ValidationError("Displayname too long") from None
            fields["displayname"] = sanitize(displayname, "display")
        if ext_username is not None:
            if len(ext_username) > 32:
                raise ValidationError("Username too long") from None
            fields["ext_username"] = sanitize(ext_username, "external")
        if fingerprint is not None:
            if fingerprint not in self.cfg.view()["fingerprints"]:
                raise ValidationError("Invalid fingerprint") from None
            fields["fingerprint"] = fingerprint
        for name, value, maximum in (
            ("time", timee, 2**63 - 1),
            ("limit", limit, (2**63 - 1) // 10**9),
            ("wl_limit", wl_limit, (2**63 - 1) // 10**9),
        ):
            if value is not None and (type(value) is not int or not 0 <= value <= maximum):
                raise ValidationError(
                    f"{name} must be an integer in range 0 to {maximum}"
                ) from None
        if timee is not None:
            fields["expiry_time"] = timee
        if token is not None:
            raise ValidationError(
                "Subscription credentials require an explicit device reset"
            ) from None
        if limit is not None:
            fields["bw_limit"] = limit
        if wl_limit is not None:
            fields["wl_bw_limit"] = wl_limit
        if ext_password is not None:
            self.password_svc.validate_new_password(ext_password)
            fields["ext_password"] = await self.password_svc.hash(ext_password)
        return fields

    async def _commit_params(self, username: str, fields: UserFields) -> None:
        try:
            await self.db.update_user(username, **fields)
        except DuplicateError as exc:
            raise ConflictError("Ext username exists") from exc
        if fields.keys() & {"expiry_time", "bw_limit", "bw_used", "wl_bw_limit", "wl_bw_used"}:
            await self.device_svc.reconcile_user(username)
        await self._drop_cache()

    async def edit_user(self, username: str, **changes: Unpack[UserUpdateFields]) -> list[str]:
        async def update() -> list[str]:
            await self.require_recovered(username)
            user = await self.user_svc.user(username)
            if "new_username" in changes and user["ext_username"] is None:
                raise NotFoundError("Unknown external username") from None
            fields = await self._prepare_params(
                ext_username=changes.get("new_username"),
                displayname=changes.get("displayname"),
                fingerprint=changes.get("fingerprint"),
                timee=changes.get("timee"),
                limit=changes.get("limit"),
                wl_limit=changes.get("wl_limit"),
            )
            for key, column, value in (
                ("used", "bw_used", changes.get("used")),
                ("wl_used", "wl_bw_used", changes.get("wl_used")),
            ):
                if value is not None:
                    if type(value) is not int or not 0 <= value <= 2**63 - 1:
                        raise ValidationError(
                            f"{key} must be an integer in range 0 to {2**63 - 1}"
                        ) from None
                    if column == "bw_used":
                        fields["bw_used"] = value
                    else:
                        fields["wl_bw_used"] = value
            updated = [
                public
                for key, public in (
                    ("new_username", "username"),
                    ("displayname", "displayname"),
                    ("fingerprint", "fingerprint"),
                    ("timee", "time"),
                    ("limit", "limit"),
                    ("used", "used"),
                    ("wl_limit", "wl_limit"),
                    ("wl_used", "wl_used"),
                )
                if key in changes
            ]
            await self._commit_params(username, fields)
            await self.audit_svc.audit_committed(
                name="user_edit",
                info={
                    "username": username,
                    "user": username,
                    **cast(dict[str, JsonValue], dict(changes)),
                },
                result={"updated": cast(list[JsonValue], updated)},
            )
            return updated

        return await self.res.coordinator.run([username], update, name="core:user-edit")

    @panel_mutation
    async def update_uuid(self, username: str, uid: str, *, _resetting: bool = False) -> None:
        del username, uid, _resetting
        raise ValidationError("Subscription credentials require an explicit device reset") from None

    @panel_mutation
    async def reset_user(self, username: str) -> ResetUserObject:
        del username
        raise ValidationError("Select a device to reset") from None
