from __future__ import annotations

from typing import TYPE_CHECKING

from errors import MigrationError

if TYPE_CHECKING:
    from .common import Connection

__all__: list[str] = [
    "DEVICE_BASELINES_SCHEMA",
    "DEVICE_SCHEMA",
    "USER_SCHEMA",
    "migrate_legacy_devices",
    "preflight_legacy_device_migration",
]

# The old account table is rebuilt, rather than retaining two writable copies
# of a credential. These statements are also used by a fresh installation.
USER_SCHEMA: str = """CREATE TABLE users (
    username TEXT PRIMARY KEY,
    account_id TEXT NOT NULL UNIQUE,
    device_limit INTEGER NOT NULL DEFAULT 1 CHECK (typeof(device_limit) = 'integer' AND device_limit >= 0),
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
)"""

DEVICE_SCHEMA: tuple[str, ...] = (
    """CREATE TABLE devices (
        id TEXT PRIMARY KEY NOT NULL,
        account_id TEXT NOT NULL REFERENCES users(account_id) ON DELETE CASCADE,
        label TEXT NOT NULL,
        panel_email TEXT NOT NULL UNIQUE,
        token TEXT NOT NULL UNIQUE,
        uuid TEXT NOT NULL UNIQUE,
        generation INTEGER NOT NULL DEFAULT 1 CHECK (typeof(generation) = 'integer' AND generation > 0),
        state TEXT NOT NULL DEFAULT 'active' CHECK (state IN ('provisioning', 'active', 'resetting', 'revoking')),
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL,
        client TEXT CHECK (client IS NULL OR length(client) <= 128),
        platform TEXT CHECK (platform IS NULL OR length(platform) <= 128),
        last_fetch_at INTEGER,
        UNIQUE(account_id, id)
    )""",
    "CREATE INDEX idx_devices_account ON devices(account_id)",
    """CREATE TRIGGER devices_immutable BEFORE UPDATE OF id, account_id, panel_email ON devices
       WHEN NEW.id != OLD.id OR NEW.account_id != OLD.account_id OR NEW.panel_email != OLD.panel_email
       BEGIN SELECT RAISE(ABORT, 'immutable device identity'); END""",
    """CREATE TRIGGER users_account_id_immutable BEFORE UPDATE OF account_id ON users
       WHEN NEW.account_id != OLD.account_id
       BEGIN SELECT RAISE(ABORT, 'immutable account identity'); END""",
    """CREATE TABLE account_security (
        account_id TEXT PRIMARY KEY NOT NULL REFERENCES users(account_id) ON DELETE CASCADE,
        active_ban_id TEXT,
        ban_started_at INTEGER,
        ban_expires_at INTEGER,
        strikes INTEGER NOT NULL DEFAULT 0 CHECK (typeof(strikes) = 'integer' AND strikes >= 0),
        last_violation_at INTEGER,
        reason TEXT,
        offending_device_id TEXT REFERENCES devices(id) ON DELETE SET NULL,
        incident_id TEXT,
        CHECK ((active_ban_id IS NULL AND ban_started_at IS NULL AND ban_expires_at IS NULL)
            OR (active_ban_id IS NOT NULL AND ban_started_at IS NOT NULL AND ban_expires_at IS NOT NULL))
    )""",
    """CREATE TRIGGER users_security_insert AFTER INSERT ON users BEGIN
       INSERT INTO account_security(account_id) VALUES (NEW.account_id);
       END""",
    """CREATE TRIGGER security_device_owner_insert BEFORE INSERT ON account_security
       WHEN NEW.offending_device_id IS NOT NULL AND NOT EXISTS
       (SELECT 1 FROM devices WHERE id = NEW.offending_device_id AND account_id = NEW.account_id)
       BEGIN SELECT RAISE(ABORT, 'device owner mismatch'); END""",
    """CREATE TRIGGER security_device_owner_update BEFORE UPDATE OF offending_device_id, account_id ON account_security
       WHEN NEW.offending_device_id IS NOT NULL AND NOT EXISTS
       (SELECT 1 FROM devices WHERE id = NEW.offending_device_id AND account_id = NEW.account_id)
       BEGIN SELECT RAISE(ABORT, 'device owner mismatch'); END""",
    """CREATE TABLE security_events (
        id TEXT PRIMARY KEY NOT NULL,
        account_id TEXT NOT NULL REFERENCES users(account_id) ON DELETE CASCADE,
        incident_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        created_at INTEGER NOT NULL
    )""",
    "CREATE INDEX idx_security_events_created_at ON security_events(created_at)",
    """CREATE TABLE device_operations (
        id TEXT PRIMARY KEY NOT NULL,
        account_id TEXT NOT NULL,
        device_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        generation INTEGER NOT NULL CHECK (typeof(generation) = 'integer' AND generation > 0),
        phase TEXT NOT NULL,
        targets TEXT NOT NULL,
        old_credentials TEXT,
        new_credentials TEXT,
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL
    )""",
    "CREATE INDEX idx_device_operations_account ON device_operations(account_id)",
    """CREATE TABLE device_identity_claims (
        kind TEXT NOT NULL CHECK (kind IN ('uuid', 'token', 'panel_email', 'username')),
        value TEXT NOT NULL,
        operation_id TEXT NOT NULL REFERENCES device_operations(id) ON DELETE CASCADE,
        PRIMARY KEY(kind, value)
    ) WITHOUT ROWID""",
)

DEVICE_BASELINES_SCHEMA: tuple[str, ...] = (
    """CREATE TABLE usage_baselines (
        kind TEXT NOT NULL CHECK (kind IN ('main', 'whitelist', 'main_reset', 'whitelist_reset')),
        panel TEXT NOT NULL,
        account_id TEXT NOT NULL,
        device_id TEXT NOT NULL,
        generation INTEGER NOT NULL CHECK (typeof(generation) = 'integer' AND generation > 0),
        uuid TEXT NOT NULL,
        up INTEGER NOT NULL,
        down INTEGER NOT NULL,
        total INTEGER NOT NULL,
        PRIMARY KEY(kind, panel, account_id, device_id, generation),
        FOREIGN KEY(account_id, device_id) REFERENCES devices(account_id, id) ON DELETE CASCADE
    )""",
    "CREATE INDEX idx_usage_baselines_account ON usage_baselines(account_id)",
    """CREATE TRIGGER usage_dirty_device_insert AFTER INSERT ON devices BEGIN
       INSERT INTO usage_dirty SELECT username FROM users WHERE account_id = NEW.account_id ON CONFLICT DO NOTHING;
       END""",
    """CREATE TRIGGER usage_dirty_device_delete AFTER DELETE ON devices BEGIN
       INSERT INTO usage_dirty SELECT username FROM users WHERE account_id = OLD.account_id ON CONFLICT DO NOTHING;
       END""",
    """CREATE TRIGGER usage_dirty_device_update AFTER UPDATE OF generation, uuid ON devices
       WHEN OLD.generation != NEW.generation OR OLD.uuid != NEW.uuid BEGIN
       INSERT INTO usage_dirty SELECT username FROM users WHERE account_id = NEW.account_id ON CONFLICT DO NOTHING;
       END""",
)

_RECOVERY_PREFIXES: tuple[str, ...] = (
    "registration_rollback_failed:",
    "user_create_pending:",
    "user_delete_pending:",
    "user_reset_pending:",
    "uuid_rollback_failed:",
    "uuid_reservation:",
    "user_sync_pending:",
)
_NOTIFICATION_PREFIX: str = "user_notifications_pending:"


async def preflight_legacy_device_migration(conn: Connection) -> None:
    """Reject unresolved legacy work before changing credentials or schema.

    The migration calls this inside its immediate transaction after upgrading
    older schemas and before making any device-schema changes. The previous
    binary remains responsible for recovering work that blocks the upgrade.
    """
    if not conn.connection.in_transaction:
        raise MigrationError("device migration preflight requires a transaction") from None

    if await conn.row("SELECT 1 FROM pending_registration_sync LIMIT 1") is not None:
        raise MigrationError(
            "device migration blocked by pending registration; run legacy recovery "
            "with the original panel configuration before retrying"
        ) from None

    # Do not read or report keys or values: even malformed keys and payloads may
    # contain credentials. Prefix matching also catches orphaned entries.
    for prefix in _RECOVERY_PREFIXES:
        if (
            await conn.row(
                "SELECT 1 FROM app_metadata WHERE substr(key, 1, ?) = ? LIMIT 1",
                (len(prefix), prefix),
            )
            is not None
        ):
            raise MigrationError(
                "device migration blocked by legacy recovery or identity reservation; "
                "run legacy recovery with the original panel configuration or use "
                "the legacy root-only manual repair procedure before retrying"
            ) from None

    # Pending delivery embeds a UUID. Until its conversion is implemented and
    # verified, require the legacy notification worker to settle it instead of
    # guessing whether the episode can be discarded or reassigned.
    if (
        await conn.row(
            "SELECT 1 FROM app_metadata WHERE substr(key, 1, ?) = ? LIMIT 1",
            (len(_NOTIFICATION_PREFIX), _NOTIFICATION_PREFIX),
        )
        is not None
    ):
        raise MigrationError(
            "device migration blocked by pending legacy notifications; settle "
            "notification delivery with the previous version before retrying"
        ) from None


async def migrate_legacy_devices(conn: Connection) -> None:
    """Backfill and replace legacy credentials within the caller's transaction."""
    foreign_keys = await conn.row("PRAGMA foreign_keys")
    if foreign_keys is None or foreign_keys[0] != 0:
        raise MigrationError(
            "device migration requires foreign keys disabled before the transaction"
        ) from None
    await preflight_legacy_device_migration(conn)
    # A stale baseline cannot be safely assigned to the active generation.
    if (
        await conn.row(
            "SELECT 1 FROM usage_baselines b LEFT JOIN users u ON u.username = b.username "
            "WHERE u.username IS NULL OR b.uuid != u.uuid LIMIT 1"
        )
        is not None
    ):
        raise MigrationError(
            "device migration blocked by unmatched usage baselines; repair legacy accounting before retrying"
        ) from None

    await conn.execute(
        "CREATE TEMP TABLE device_migration_credentials AS SELECT username, uuid, token, lower(hex(randomblob(16))) AS device_id FROM users"
    )
    await conn.execute(USER_SCHEMA.replace("CREATE TABLE users (", "CREATE TABLE users_new (", 1))
    await conn.execute(
        """INSERT INTO users_new
        (username, account_id, device_limit, auth_token, auth_token_expires_at, fingerprint,
         displayname, enabled, enabled_time, enabled_wl, admin_disabled, admin_disabled_wl,
         expires_at, bw_limit_gb, bw_used, wl_limit_gb, wl_used, ext_username, ext_password_hash, created_at)
        SELECT username, lower(hex(randomblob(16))), 1, auth_token, auth_token_expires_at, fingerprint,
         displayname, enabled, enabled_time, enabled_wl, admin_disabled, admin_disabled_wl,
         expires_at, bw_limit_gb, bw_used, wl_limit_gb, wl_used, ext_username, ext_password_hash, created_at
        FROM users"""
    )
    await conn.execute("DROP TRIGGER usage_baselines_identity")
    await conn.execute("ALTER TABLE usage_baselines RENAME TO usage_baselines_legacy")
    await conn.execute("DROP TABLE users")
    await conn.execute("ALTER TABLE users_new RENAME TO users")
    for statement in (
        "CREATE INDEX idx_users_auth_token ON users(auth_token)",
        "CREATE INDEX idx_users_ext_username ON users(ext_username)",
    ):
        await conn.execute(statement)
    for statement in DEVICE_SCHEMA:
        await conn.execute(statement)
    await conn.execute("INSERT INTO account_security(account_id) SELECT account_id FROM users")
    await conn.execute(
        """INSERT INTO devices(id, account_id, label, panel_email, token, uuid, created_at, updated_at)
        SELECT c.device_id, u.account_id, 'Device', u.username, c.token, c.uuid, u.created_at, u.created_at
        FROM device_migration_credentials c JOIN users u ON u.username = c.username"""
    )
    for statement in DEVICE_BASELINES_SCHEMA:
        await conn.execute(statement)
    await conn.execute(
        """INSERT INTO usage_baselines(kind, panel, account_id, device_id, generation, uuid, up, down, total)
        SELECT b.kind, b.panel, u.account_id, c.device_id, 1, b.uuid, b.up, b.down, b.total
        FROM usage_baselines_legacy b JOIN users u ON u.username = b.username
        JOIN device_migration_credentials c ON c.username = b.username"""
    )
    await conn.execute("DROP TABLE usage_baselines_legacy")
    await conn.execute("DROP TABLE device_migration_credentials")
