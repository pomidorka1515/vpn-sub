from __future__ import annotations

import asyncio
import json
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
    conn: Connection, account_id: str, kind: SecurityEvent, *, incident_id: str | None = None,
    device_id: str | None = None,
) -> bool:
    """Write only fixed event kinds and opaque random identifiers in the caller's transaction."""
    if incident_id is None:
        incident_id = uuid.uuid4().hex
    _validate_event(kind, incident_id)
    if device_id is not None and await conn.row(
        "SELECT 1 FROM devices WHERE id = ? AND account_id = ?", (device_id, account_id),
    ) is None:
        raise ValueError("Invalid security device reference") from None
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
    if kind in {"conflict_start", "ban", "unban", "ban_lift"}:
        state = await conn.row("SELECT offending_device_id, ban_expires_at FROM account_security WHERE account_id = ?", (account_id,))
        await conn.execute(
            "INSERT INTO app_metadata(key, value) VALUES (?, ?)",
            (f"security_notice:{event_id}", json.dumps({"created_at": int(time.time()), "device": device_id if device_id is not None else state[0] if state is not None else None, "expiry": state[1] if state is not None else None, "public_done": False, "admin_done": [], "attempts": 0})),
        )
        # A durable, bounded outbox: no per-poll work and no unbounded task fanout.
        dropped = await conn.execute(
            "DELETE FROM app_metadata WHERE key LIKE 'security_notice:%' AND key NOT IN "
            "(SELECT key FROM app_metadata WHERE key LIKE 'security_notice:%' ORDER BY json_extract(value, '$.created_at') DESC, rowid DESC LIMIT 2048)"
        )
        if dropped:
            await record_security_event(conn, account_id, "delivery_failure", incident_id=incident_id)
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
            await conn.execute("DELETE FROM app_metadata WHERE key LIKE 'security_notice:%' AND substr(key, 17) NOT IN (SELECT id FROM security_events)")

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
