from __future__ import annotations

import json
from typing import TYPE_CHECKING, TypedDict, cast

from custom_types import UserRecord
from notify import classify, restored
from notify.kinds import Scope

if TYPE_CHECKING:
    import sqlite3

    from .common import Connection

__all__: list[str] = ["clear_notification_episodes", "record_quota_exhaustion", "record_quota_recovery"]


class _StoredNotice(TypedDict):
    kind: str
    bucket: str
    fields: dict[str, int]
    clears: list[str]


class _StoredOutbox(TypedDict):
    account_id: str
    notices: list[_StoredNotice]


async def record_quota_exhaustion(
    conn: Connection, username: str, previous: sqlite3.Row, current: sqlite3.Row, now: int
) -> None:
    """Preserve terminal warnings when a quota edit disables access immediately."""
    state = cast(UserRecord, dict(current))
    state["enabled"] = previous["enabled"]
    state["enabled_time"] = previous["enabled_time"]
    state["enabled_wl"] = previous["enabled_wl"]
    notices = tuple(item for item in classify(state, now) if item.kind.scope is Scope.EPISODE)
    if not notices:
        return
    key = f"user_notifications_pending:{username}"
    row = await conn.row("SELECT value FROM app_metadata WHERE key = ?", (key,))
    saved: _StoredOutbox | None = cast(_StoredOutbox, json.loads(str(row[0]))) if row is not None else None
    if saved is None or saved.get("account_id") != current["account_id"]:
        saved = {"account_id": str(current["account_id"]), "notices": []}
    for notice in notices:
        recovery = notice.kind.opens_recovery
        saved["notices"] = [
            item for item in saved["notices"]
            if item["kind"] != notice.kind.name
            and (recovery is None or item["kind"] != recovery.name)
        ]
        saved["notices"].append(
            {"kind": notice.kind.name, "bucket": notice.bucket,
             "fields": notice.fields, "clears": list(notice.clears)}
        )
    await conn.execute(
        "INSERT OR REPLACE INTO app_metadata(key, value) VALUES (?, ?)",
        (key, json.dumps(saved)),
    )


async def record_quota_recovery(
    conn: Connection, username: str, previous: sqlite3.Row, current: sqlite3.Row
) -> None:
    """Record recovery alongside a quota edit, before its old state is lost."""
    key = f"user_notifications_pending:{username}"
    row = await conn.row("SELECT value FROM app_metadata WHERE key = ?", (key,))
    saved: _StoredOutbox | None = cast(_StoredOutbox, json.loads(str(row[0]))) if row is not None else None
    if saved is None or saved.get("account_id") != current["account_id"]:
        saved = {"account_id": str(current["account_id"]), "notices": []}
    pending = saved["notices"]
    markers = {
        str(row[0])
        for row in await conn.rows(
            "SELECT kind FROM notification_state WHERE telegram_id = '' AND substr(kind, 1, ?) = ?",
            (len(username) + 1, f"{username}:"),
        )
    }

    def episode(kind: str, enum_name: str) -> bool:
        marker = f"{username}:{kind}"
        return any(item == marker or item.startswith(f"{marker}:") for item in markers) or any(
            item["kind"] == enum_name for item in pending
        )

    main = not previous["enabled"] and bool(current["enabled"]) and episode(
        "traffic_exhausted", "TRAFFIC_EXHAUSTED"
    )
    timing = not previous["enabled_time"] and bool(current["enabled_time"]) and episode(
        "expired", "EXPIRED"
    )
    whitelist = not previous["enabled_wl"] and bool(current["enabled_wl"]) and episode(
        "whitelist_exhausted", "WHITELIST_EXHAUSTED"
    )
    for notice in restored(main=main, time=timing, whitelist=whitelist):
        existing = next((item for item in pending if item["kind"] == notice.kind.name), None)
        if existing is not None:
            existing["clears"] = sorted(set(existing["clears"]) | set(notice.clears))
        else:
            pending.append(
                {"kind": notice.kind.name, "bucket": notice.bucket,
                 "fields": notice.fields, "clears": list(notice.clears)}
            )
    if main or timing or whitelist:
        await conn.execute(
            "INSERT OR REPLACE INTO app_metadata(key, value) VALUES (?, ?)",
            (key, json.dumps(saved)),
        )


async def clear_notification_episodes(
    conn: Connection,
    username: str,
    *,
    sides: set[str],
    identity: bool = False,
    new_uuid: str | None = None,
) -> None:
    """Forget changed warning buckets, but retain delivered outage evidence."""
    thresholds = {f"{side}_soon" for side in sides}
    prefix = f"{username}:"
    rows = await conn.rows(
        "SELECT kind FROM notification_state WHERE telegram_id = '' AND substr(kind, 1, ?) = ?",
        (len(prefix), prefix),
    )
    for marker in rows:
        kind = str(marker[0])[len(prefix) :].partition(":")[0]
        if identity or kind in thresholds:
            await conn.execute(
                "DELETE FROM notification_state WHERE kind = ? AND telegram_id = ''", (marker[0],)
            )
    key = f"user_notifications_pending:{username}"
    row = await conn.row("SELECT value FROM app_metadata WHERE key = ?", (key,))
    if row is None:
        return
    if identity:
        await conn.execute("DELETE FROM app_metadata WHERE key = ?", (key,))
        return
    obsolete = {
        "traffic": {"TRAFFIC_SOON", "TRAFFIC_EXHAUSTED"},
        "whitelist": {"WHITELIST_SOON", "WHITELIST_EXHAUSTED"},
        "expiry": {"EXPIRY_SOON", "EXPIRED"},
    }
    excluded = {kind for side in sides for kind in obsolete[side]}
    saved = json.loads(str(row[0]))
    saved["notices"] = [item for item in saved["notices"] if item["kind"] not in excluded]
    if new_uuid is not None:
        saved["uuid"] = new_uuid
    if saved["notices"]:
        await conn.execute(
            "UPDATE app_metadata SET value = ? WHERE key = ?", (json.dumps(saved), key)
        )
    else:
        await conn.execute("DELETE FROM app_metadata WHERE key = ?", (key,))
