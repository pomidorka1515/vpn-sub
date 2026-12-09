from __future__ import annotations

import copy
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

from errors import CommittedAuditError

if TYPE_CHECKING:
    from collections.abc import Mapping

    from config import JsonDict, JsonValue
    from config.store import AsyncLinesConfig

__all__: list[str] = ["AUDIT_VALUES", "AuditService"]


class AuditService:
    """Durable mutation auditing."""

    def __init__(self, store: AsyncLinesConfig | None) -> None:
        self._store = store

    async def audit(
        self,
        *,
        name: AUDIT_VALUES,
        info: Mapping[str, JsonValue] | None = None,
    ) -> None:
        if self._store is None:
            return
        await self._store.append(self._record(name, info))

    @staticmethod
    def _record(name: AUDIT_VALUES, info: Mapping[str, JsonValue] | None) -> JsonDict:
        now = datetime.now(UTC)
        return {
            "ts": now.timestamp(),
            "date": now.strftime("%d.%m.%Y %H:%M:%S"),
            "action": name,
            "info": copy.deepcopy(dict(info)) if info is not None else None,
        }

    async def audit_committed(
        self,
        *,
        name: AUDIT_VALUES,
        info: Mapping[str, JsonValue] | None = None,
        result: JsonValue = None,
    ) -> None:
        """Distinguish audit failure from failure of an already committed mutation.

        Pending does not imply automatic replay: callers must repair the audit,
        never repeat the business mutation. Preserve any generated credentials.
        """
        try:
            await self.audit(name=name, info=info)
        except Exception:
            # Store errors can contain untrusted payloads or credentials; task
            # failure logging must not print the original exception chain.
            raise CommittedAuditError(result=result) from None


type AUDIT_VALUES = Literal[
    "device_mutation",
    "device_rename",
    "device_limit_update",
    "security_ban_lift",
    "security_strikes_clear",
    "security_detection_summary",
    "security_transition",
    "user_refresh",
    "user_delete",
    "user_reset",
    "user_password_reset",
    "user_update",
    "user_update_params",
    "user_edit",
    "user_add",
    "user_update_uuid",
    "user_consume_code",
    "code_add",
    "code_delete",
    "config_update",
    "admin_auth_create",
    "admin_auth_update",
    "admin_auth_delete",
]
