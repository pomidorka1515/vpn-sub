from __future__ import annotations

import asyncio
import time
import uuid
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from config import JsonValue
    from db import Database
    from db.common import Connection

    from .audit import AuditService

__all__: list[str] = ["SecurityAudit", "record_security_event", "security_notice"]

type SecurityEvent = Literal["conflict_start", "conflict_clear", "ban", "unban", "ban_lift", "strikes_clear", "delivery_failure"]
type DetectionCount = Literal["valid_polls", "degraded_polls", "conflicts", "bans", "delivery_failures"]

_EVENTS: frozenset[str] = frozenset({"conflict_start", "conflict_clear", "ban", "unban", "ban_lift", "strikes_clear", "delivery_failure"})
_COUNTS: tuple[DetectionCount, ...] = ("valid_polls", "degraded_polls", "conflicts", "bans", "delivery_failures")
_MAX_COUNT: int = 2**31 - 1
_RETENTION: int = 90 * 86400
_PRUNE_INTERVAL: int = 3600
_SUMMARY_INTERVAL: int = 300
_NOTICES: dict[SecurityEvent, str] = {
    "conflict_start": "A possible device sharing conflict was detected.",
    "conflict_clear": "The device sharing conflict has cleared.",
    "ban": "Account access was temporarily restricted by the sharing policy.",
    "unban": "The sharing-policy restriction has expired.",
    "ban_lift": "An administrator lifted the sharing-policy restriction.",
    "strikes_clear": "An administrator cleared the sharing-policy strikes.",
    "delivery_failure": "A security notification could not be delivered.",
}


def _validate_event(kind: SecurityEvent, incident_id: str) -> None:
    if kind not in _EVENTS:
        raise ValueError("Invalid security event kind") from None
    if len(incident_id) != 32 or any(char not in "0123456789abcdef" for char in incident_id):
        raise ValueError("Invalid security incident identifier") from None


def security_notice(kind: SecurityEvent, incident_id: str) -> str:
    """Credential-free alert body; accepts no observation or exception text."""
    _validate_event(kind, incident_id)
    return f"{_NOTICES[kind]} Incident: {incident_id}"


async def record_security_event(
    conn: Connection, account_id: str, kind: SecurityEvent, *, incident_id: str | None = None
) -> bool:
    """Write only fixed event kinds and opaque random identifiers in the caller's transaction."""
    if incident_id is None:
        incident_id = uuid.uuid4().hex
    _validate_event(kind, incident_id)
    event_id = uuid.uuid5(uuid.NAMESPACE_OID, f"{account_id}:{incident_id}:{kind}").hex
    if await conn.row(
        "SELECT 1 FROM security_events WHERE id = ?",
        (event_id,),
    ) is not None:
        return False
    await conn.execute(
        "INSERT INTO security_events(id, account_id, incident_id, kind, created_at) VALUES (?, ?, ?, ?, ?)",
        (event_id, account_id, incident_id, kind, int(time.time())),
    )
    return True


class SecurityAudit:
    """Fixed-size counters; no observation, user input, or per-poll audit writes."""

    def __init__(self, db: Database, audit: AuditService) -> None:
        self.db: Database = db
        self.audit: AuditService = audit
        self._counts: dict[DetectionCount, int] = dict.fromkeys(_COUNTS, 0)
        self._started_at: int = int(time.time())
        self._flush_lock: asyncio.Lock = asyncio.Lock()
        self._next_flush: float = 0

    def count(self, kind: DetectionCount) -> None:
        if kind not in self._counts:
            raise ValueError("Invalid detection counter") from None
        self._counts[kind] = min(_MAX_COUNT, self._counts[kind] + 1)

    async def transition_committed(self, kind: SecurityEvent, incident_id: str) -> None:
        """Call once after a newly inserted event's state transaction commits.

        Producers use record_security_event's boolean for deduplication. Never
        retry a state transition to repair an audit failure.
        """
        _validate_event(kind, incident_id)
        if kind == "conflict_start":
            self.count("conflicts")
        elif kind == "ban":
            self.count("bans")
        elif kind == "delivery_failure":
            self.count("delivery_failures")
        await self.audit.audit_committed(
            name="security_transition", info={"kind": kind, "incident_id": incident_id},
        )

    async def prune(self) -> None:
        # A one-hour safety margin prevents a normally scheduled sweep from
        # retaining an event past 90 days. Startup also catches offline time.
        cutoff = int(time.time()) - _RETENTION + _PRUNE_INTERVAL
        async with self.db.transaction(immediate=True) as conn:
            await conn.execute("DELETE FROM security_events WHERE created_at <= ?", (cutoff,))

    async def flush(self) -> None:
        async with self._flush_lock:
            now = time.monotonic()
            if now < self._next_flush:
                return
            counts = self._counts.copy()
            if not any(counts.values()):
                return
            self._next_flush = now + _SUMMARY_INTERVAL
            end = int(time.time())
            info: dict[str, JsonValue] = {"from": self._started_at, "to": end}
            info.update(dict(counts.items()))
            await self.audit.audit(name="security_detection_summary", info=info)
            for key, value in counts.items():
                self._counts[key] -= value
            self._started_at = end
