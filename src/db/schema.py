from __future__ import annotations

import json
from typing import cast

from errors import MigrationError

from .admin import ADMIN_SCHEMA
from .common import ConnectionMixin
from .device_migration import (
    DEVICE_BASELINES_SCHEMA,
    DEVICE_SCHEMA,
    USER_SCHEMA,
    migrate_legacy_devices,
)
from .users import USAGE_MAIN_RECOVERY, USAGE_SWEEP_PREDICATE, USAGE_WHITELIST_RECOVERY

__all__: list[str] = ["CURRENT_SCHEMA_STATEMENTS", "SchemaMixin"]

USAGE_BASELINES_SCHEMA = (
    """CREATE TABLE usage_baselines (
        kind TEXT NOT NULL CHECK (kind IN ('main', 'whitelist', 'main_reset', 'whitelist_reset')),
        panel TEXT NOT NULL,
        username TEXT NOT NULL REFERENCES users(username) ON DELETE CASCADE,
        uuid TEXT NOT NULL,
        up INTEGER NOT NULL,
        down INTEGER NOT NULL,
        total INTEGER NOT NULL,
        PRIMARY KEY(kind, panel, username, uuid)
    )""",
    "CREATE INDEX idx_usage_baselines_username ON usage_baselines(username)",
    """CREATE TRIGGER usage_baselines_identity AFTER UPDATE OF uuid ON users
       WHEN OLD.uuid != NEW.uuid BEGIN
           DELETE FROM usage_baselines WHERE username = NEW.username;
       END""",
)

USAGE_CACHE_SCHEMA = (
    "CREATE TABLE usage_dirty (username TEXT PRIMARY KEY) WITHOUT ROWID",
    """CREATE TRIGGER usage_dirty_insert AFTER INSERT ON users BEGIN
           INSERT INTO usage_dirty VALUES (NEW.username) ON CONFLICT DO NOTHING;
       END""",
    """CREATE TRIGGER usage_dirty_delete AFTER DELETE ON users BEGIN
           INSERT INTO usage_dirty VALUES (OLD.username) ON CONFLICT DO NOTHING;
       END""",
    """CREATE TRIGGER usage_dirty_update AFTER UPDATE OF uuid, bw_limit_gb, wl_limit_gb ON users
       WHEN OLD.uuid != NEW.uuid OR (OLD.bw_limit_gb = 0) != (NEW.bw_limit_gb = 0)
           OR (OLD.wl_limit_gb = 0) != (NEW.wl_limit_gb = 0) BEGIN
           INSERT INTO usage_dirty VALUES (NEW.username) ON CONFLICT DO NOTHING;
           DELETE FROM usage_baselines WHERE username = NEW.username AND (
               (NEW.bw_limit_gb = 0 AND kind IN ('main', 'main_reset')) OR
               (NEW.wl_limit_gb = 0 AND kind IN ('whitelist', 'whitelist_reset'))
           );
       END""",
    "CREATE INDEX idx_users_usage_main_recovery ON users(expires_at, username) WHERE "
    + USAGE_MAIN_RECOVERY,
    "CREATE INDEX idx_users_usage_wl_recovery ON users(username) WHERE " + USAGE_WHITELIST_RECOVERY,
)

SCHEMA_STATEMENTS = (
    """CREATE TABLE users (
        username TEXT PRIMARY KEY,
        uuid TEXT NOT NULL UNIQUE,
        token TEXT NOT NULL UNIQUE,
        auth_token TEXT UNIQUE,
        auth_token_expires_at INTEGER,
        fingerprint TEXT NOT NULL,
        displayname TEXT NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
        enabled_time INTEGER NOT NULL DEFAULT 1 CHECK (enabled_time IN (0, 1)),
        enabled_wl INTEGER NOT NULL DEFAULT 1 CHECK (enabled_wl IN (0, 1)),
        admin_disabled INTEGER NOT NULL DEFAULT 0 CHECK (admin_disabled IN (0, 1)),
        admin_disabled_wl INTEGER NOT NULL DEFAULT 0 CHECK (admin_disabled_wl IN (0, 1)),
        expires_at INTEGER NOT NULL DEFAULT 0 CHECK (expires_at >= 0),
        bw_limit_gb INTEGER NOT NULL DEFAULT 0 CHECK (bw_limit_gb >= 0),
        bw_used INTEGER NOT NULL DEFAULT 0 CHECK (bw_used >= 0),
        wl_limit_gb INTEGER NOT NULL DEFAULT 0 CHECK (wl_limit_gb >= 0),
        wl_used INTEGER NOT NULL DEFAULT 0 CHECK (wl_used >= 0),
        ext_username TEXT UNIQUE,
        ext_password_hash TEXT,
        created_at INTEGER NOT NULL DEFAULT 0
    )""",
    "CREATE INDEX idx_users_token ON users(token)",
    "CREATE INDEX idx_users_auth_token ON users(auth_token)",
    "CREATE INDEX idx_users_ext_username ON users(ext_username)",
    """CREATE TABLE telegram_mappings (
        telegram_id TEXT PRIMARY KEY,
        username TEXT NOT NULL UNIQUE REFERENCES users(username) ON DELETE CASCADE
    )""",
    """CREATE TABLE telegram_preferences (
        telegram_id TEXT PRIMARY KEY,
        language TEXT NOT NULL CHECK (language IN ('ru', 'en'))
    )""",
    """CREATE TABLE codes (
        code TEXT PRIMARY KEY,
        action TEXT NOT NULL CHECK (action IN ('register', 'bonus')),
        permanent INTEGER NOT NULL DEFAULT 0 CHECK (permanent IN (0, 1)),
        uses INTEGER NOT NULL CHECK (uses = -1 OR uses >= 0),
        days INTEGER NOT NULL DEFAULT 0 CHECK (days >= 0),
        gb INTEGER NOT NULL DEFAULT 0 CHECK (gb >= 0),
        wl_gb INTEGER NOT NULL DEFAULT 0 CHECK (wl_gb >= 0),
        created_at INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE pending_registration_sync (
        username TEXT PRIMARY KEY REFERENCES users(username) ON DELETE CASCADE,
        code TEXT NOT NULL REFERENCES codes(code),
        permanent INTEGER NOT NULL CHECK (permanent IN (0, 1))
    )""",
    """CREATE TABLE notification_state (
        kind TEXT NOT NULL,
        telegram_id TEXT NOT NULL,
        PRIMARY KEY(kind, telegram_id)
    )""",
    """CREATE TABLE app_metadata (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )""",
    "INSERT INTO app_metadata(key, value) VALUES ('admin_ui_session', '')",
    *USAGE_BASELINES_SCHEMA,
    *USAGE_CACHE_SCHEMA,
    """CREATE TABLE bandwidth_snapshots (
        username TEXT NOT NULL REFERENCES users(username) ON DELETE CASCADE,
        ts INTEGER NOT NULL,
        start_ts INTEGER,
        up INTEGER NOT NULL DEFAULT 0,
        down INTEGER NOT NULL DEFAULT 0,
        wl_up INTEGER NOT NULL DEFAULT 0,
        wl_down INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(username, ts)
    )""",
    "CREATE INDEX idx_bandwidth_snapshots_ts ON bandwidth_snapshots(ts DESC)",
    """CREATE TABLE state_snapshots (
        ts INTEGER PRIMARY KEY,
        payload TEXT NOT NULL
    )""",
    *ADMIN_SCHEMA,
)

DEVICE_USAGE_CACHE_SCHEMA = (
    *USAGE_CACHE_SCHEMA[1:3],
    """CREATE TRIGGER usage_dirty_update AFTER UPDATE OF bw_limit_gb, wl_limit_gb ON users
       WHEN (OLD.bw_limit_gb = 0) != (NEW.bw_limit_gb = 0)
           OR (OLD.wl_limit_gb = 0) != (NEW.wl_limit_gb = 0) BEGIN
           INSERT INTO usage_dirty VALUES (NEW.username) ON CONFLICT DO NOTHING;
           DELETE FROM usage_baselines WHERE account_id = NEW.account_id AND (
               (NEW.bw_limit_gb = 0 AND kind IN ('main', 'main_reset')) OR
               (NEW.wl_limit_gb = 0 AND kind IN ('whitelist', 'whitelist_reset'))
           );
       END""",
    *USAGE_CACHE_SCHEMA[4:],
)

# The old statements remain available for upgrading earlier versions. A fresh
# database follows the same transactional v10 -> v11 path as an existing one.
DEVICE_USAGE_STATE_TRIGGER = """CREATE TRIGGER IF NOT EXISTS usage_dirty_device_state
    AFTER UPDATE OF state ON devices WHEN OLD.state != NEW.state BEGIN
    INSERT INTO usage_dirty SELECT username FROM users WHERE account_id = NEW.account_id
    ON CONFLICT DO NOTHING;
    END"""

CURRENT_SCHEMA_STATEMENTS = (
    USER_SCHEMA,
    *(
        statement
        for statement in SCHEMA_STATEMENTS[1:]
        if statement
        not in {
            "CREATE INDEX idx_users_token ON users(token)",
            *USAGE_BASELINES_SCHEMA,
            *USAGE_CACHE_SCHEMA,
        }
    ),
    *DEVICE_SCHEMA,
    "CREATE TABLE usage_dirty (username TEXT PRIMARY KEY) WITHOUT ROWID",
    *DEVICE_BASELINES_SCHEMA,
    *DEVICE_USAGE_CACHE_SCHEMA,
    DEVICE_USAGE_STATE_TRIGGER,
)


class SchemaMixin(ConnectionMixin):
    SCHEMA_VERSION = 11

    async def initialize(self) -> None:
        async with self.transaction(immediate=True) as conn:
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_version (id INTEGER PRIMARY KEY CHECK (id = 1), version INTEGER NOT NULL)",
            )
            await conn.execute(
                "INSERT INTO schema_version(id, version) VALUES (1, 0) ON CONFLICT(id) DO NOTHING",
            )
            row = await conn.row("SELECT version FROM schema_version WHERE id = 1")
            if row is None:
                raise MigrationError("schema_version row is missing") from None
            try:
                version = int(row[0])
            except (TypeError, ValueError) as exc:
                raise MigrationError("schema version is not an integer") from exc
            if version < 0:
                raise MigrationError(f"invalid database schema version {version}") from None
            if version > self.SCHEMA_VERSION:
                raise MigrationError(
                    f"database schema {version} is newer than supported {self.SCHEMA_VERSION}",
                ) from None
            if version == 0:
                tables = {
                    str(row[0])
                    for row in await conn.rows(
                        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' AND name != 'schema_version'",
                    )
                }
                if tables:
                    raise MigrationError(
                        f"unversioned database contains existing tables: {', '.join(sorted(tables))}",
                    ) from None
                for statement in SCHEMA_STATEMENTS:
                    await conn.execute(statement)
                version = 10
            if version == 1:
                await conn.execute(
                    "UPDATE bandwidth_snapshots SET up = max(up, 0), down = max(down, 0), wl_up = max(wl_up, 0), wl_down = max(wl_down, 0)",
                )
                version = 2
            if version == 2:
                await conn.execute("ALTER TABLE users ADD COLUMN auth_token TEXT")
                await conn.execute("CREATE UNIQUE INDEX idx_users_auth_token ON users(auth_token)")
                version = 3
            if version == 3:
                await conn.execute(
                    "INSERT INTO app_metadata(key, value) VALUES ('admin_ui_session', '') ON CONFLICT(key) DO NOTHING",
                )
                version = 4
            if version == 4:
                await conn.execute("ALTER TABLE users ADD COLUMN auth_token_expires_at INTEGER")
                # Legacy sessions have no trustworthy issuance time. Require a new login.
                await conn.execute("UPDATE users SET auth_token = NULL")
                await conn.execute(
                    "UPDATE app_metadata SET value = '' WHERE key = 'admin_ui_session'",
                )
                await conn.execute(
                    "DELETE FROM app_metadata WHERE key = 'admin_ui_session_expires_at'",
                )
                version = 5
            if version == 5:
                await conn.execute(
                    "ALTER TABLE users ADD COLUMN admin_disabled INTEGER NOT NULL DEFAULT 0 CHECK (admin_disabled IN (0, 1))",
                )
                await conn.execute(
                    "ALTER TABLE users ADD COLUMN admin_disabled_wl INTEGER NOT NULL DEFAULT 0 CHECK (admin_disabled_wl IN (0, 1))",
                )
                # Old flags have no provenance. Preserve disabled access until an
                # explicit enable rather than guessing that quota caused it.
                await conn.execute(
                    "UPDATE users SET admin_disabled = NOT enabled, admin_disabled_wl = NOT enabled_wl",
                )
                version = 6
            if version == 6:
                await conn.execute("ALTER TABLE bandwidth_snapshots ADD COLUMN start_ts INTEGER")
                version = 7
            if version == 7:
                for statement in ADMIN_SCHEMA:
                    await conn.execute(statement)
                version = 8
            if version == 8:
                for statement in USAGE_BASELINES_SCHEMA:
                    await conn.execute(statement)
                row = await conn.row(
                    "SELECT value FROM app_metadata WHERE key = 'watcher_usage_baselines'"
                )
                if row is not None:
                    try:
                        loaded: object = json.loads(str(row[0]))
                        if not isinstance(loaded, dict):
                            raise ValueError("legacy usage baselines are not an object") from None
                        saved = cast(dict[str, object], loaded)
                        reset = await conn.row(
                            "SELECT value FROM app_metadata WHERE key = 'last_reset_month'"
                        )
                        month_value = saved.get("month")
                        month = (
                            month_value
                            if month_value is not None
                            else str(reset[0])
                            if reset
                            else None
                        )
                        if month is not None and not isinstance(month, str):
                            raise ValueError(
                                "legacy usage baseline month is not a string"
                            ) from None
                        counters: dict[str, object] | None = None
                        if saved.get("version") == 2:
                            raw_counters = saved.get("counters")
                            if not isinstance(raw_counters, dict):
                                raise ValueError(
                                    "legacy usage baseline counters are not an object",
                                ) from None
                            counters = cast(dict[str, object], raw_counters)
                        if month is not None:
                            await conn.execute(
                                "INSERT INTO app_metadata(key, value) VALUES ('watcher_usage_month', ?) "
                                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                                (month,),
                            )
                        if counters is not None and month is not None:
                            for kind in ("main", "whitelist", "main_reset", "whitelist_reset"):
                                raw_records = counters.get(kind, [])
                                records = raw_records
                                if not isinstance(records, list):
                                    raise ValueError(
                                        f"legacy {kind} baselines are not a list",
                                    ) from None
                                record_items = cast(list[object], records)
                                for record in record_items:
                                    if (
                                        not isinstance(record, list)
                                        or len(cast(list[object], record)) != 6
                                    ):
                                        raise ValueError(
                                            f"legacy {kind} baseline has an invalid shape"
                                        ) from None
                                records = cast(list[list[object]], records)
                                await conn.executemany(
                                    "INSERT OR REPLACE INTO usage_baselines "
                                    "(kind, panel, username, uuid, up, down, total) "
                                    "SELECT ?, ?, ?, ?, ?, ?, ? WHERE EXISTS "
                                    "(SELECT 1 FROM users WHERE username = ? AND uuid = ?)",
                                    [
                                        (kind, panel, name, uuid, up, down, total, name, uuid)
                                        for panel, name, uuid, up, down, total in records
                                    ],
                                )
                        await conn.execute(
                            "DELETE FROM app_metadata WHERE key = 'watcher_usage_baselines'"
                        )
                    except (
                        AttributeError,
                        KeyError,
                        TypeError,
                        ValueError,
                        json.JSONDecodeError,
                    ) as exc:
                        raise MigrationError("invalid legacy usage baselines metadata") from exc
                version = 9
            if version == 9:
                for statement in USAGE_CACHE_SCHEMA:
                    await conn.execute(statement)
                version = 10
            if version == 10:
                await migrate_legacy_devices(conn)
                for statement in DEVICE_USAGE_CACHE_SCHEMA:
                    await conn.execute(statement)
            # Additive query acceleration, also installed for restored databases.
            await conn.execute(DEVICE_USAGE_STATE_TRIGGER)
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_users_usage_sweep ON users(username) WHERE "
                + USAGE_SWEEP_PREDICATE
            )
            await conn.execute(
                "UPDATE schema_version SET version = ? WHERE id = 1",
                (self.SCHEMA_VERSION,),
            )
            if await conn.row("PRAGMA foreign_key_check") is not None:
                raise MigrationError("database migration failed foreign key validation") from None
