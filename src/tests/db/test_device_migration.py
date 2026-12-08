from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING

import pytest

from db import Database
from db.device_migration import preflight_legacy_device_migration
from db.schema import SCHEMA_STATEMENTS
from errors import MigrationError

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

__all__: list[str] = []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prefix",
    [
        "registration_rollback_failed:",
        "user_create_pending:",
        "user_delete_pending:",
        "user_reset_pending:",
        "uuid_rollback_failed:",
        "uuid_reservation:",
        "user_sync_pending:",
        "user_notifications_pending:",
    ],
)
@pytest.mark.parametrize("suffix", ["", "orphan-secret"])
async def test_preflight_blocks_unresolved_metadata_without_exposing_secrets(
    database: Database, prefix: str, suffix: str
) -> None:
    await database.set_metadata(prefix + suffix, "private-payload")
    with pytest.raises(MigrationError) as error:
        async with database.transaction(immediate=True) as conn:
            await preflight_legacy_device_migration(conn)
    assert "private-payload" not in str(error.value)
    assert "orphan-secret" not in str(error.value)
    assert await database.get_metadata(prefix + suffix) == "private-payload"


@pytest.mark.asyncio
async def test_preflight_blocks_registration_and_rolls_back_prior_changes(
    database: Database,
) -> None:
    async with database.transaction(immediate=True) as conn:
        await conn.execute("PRAGMA defer_foreign_keys = ON")
        await conn.execute("INSERT INTO codes(code, action, uses) VALUES ('code', 'register', 1)")
        await conn.execute(
            "INSERT INTO users(username, account_id, fingerprint, displayname) "
            "VALUES ('alice', 'account', 'chrome', 'Alice')"
        )
        await conn.execute("INSERT INTO pending_registration_sync VALUES ('alice', 'code', 0)")

    async def attempt_migration() -> None:
        async with database.transaction(immediate=True) as conn:
            await conn.execute("UPDATE codes SET uses = 0")
            await conn.execute("CREATE TABLE should_roll_back (id INTEGER)")
            await preflight_legacy_device_migration(conn)

    with pytest.raises(MigrationError, match="pending registration"):
        await attempt_migration()
    async with database.connection() as conn:
        assert (await conn.rows("SELECT uses FROM codes"))[0][0] == 1
        assert await conn.row("SELECT 1 FROM pending_registration_sync") is not None
        assert await conn.row("SELECT 1 FROM sqlite_master WHERE name = 'should_roll_back'") is None


@pytest.mark.asyncio
async def test_preflight_allows_unrelated_state_and_retry_after_restart(
    database: Database, db_path: Path
) -> None:
    await database.set_metadata("user_sync_pendingly:unrelated", "keep")
    await database.set_metadata("user_reset_pending:", "secret")
    with pytest.raises(MigrationError):
        async with database.transaction(immediate=True) as conn:
            await preflight_legacy_device_migration(conn)
    await database.close()
    restarted = Database(path=db_path, start_backup=False)
    await restarted.start()
    try:
        assert await restarted.get_metadata("user_reset_pending:") == "secret"
        await restarted.delete_metadata("user_reset_pending:")
        async with restarted.transaction(immediate=True) as conn:
            await preflight_legacy_device_migration(conn)
        assert await restarted.get_metadata("user_sync_pendingly:unrelated") == "keep"
    finally:
        await restarted.close()


@pytest.mark.asyncio
async def test_preflight_requires_transaction(database: Database) -> None:
    async with database.connection() as conn:
        with pytest.raises(MigrationError, match="requires a transaction"):
            await preflight_legacy_device_migration(conn)


def make_legacy(path: Path) -> None:
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(
            "CREATE TABLE schema_version (id INTEGER PRIMARY KEY CHECK (id = 1), version INTEGER NOT NULL)"
        )
        conn.execute("INSERT INTO schema_version VALUES (1, 10)")
        for statement in SCHEMA_STATEMENTS:
            conn.execute(statement)
        conn.execute(
            """INSERT INTO users (username, uuid, token, fingerprint, displayname, enabled,
            enabled_time, enabled_wl, admin_disabled, admin_disabled_wl, expires_at, bw_limit_gb,
            bw_used, wl_limit_gb, wl_used, ext_username, ext_password_hash, created_at)
            VALUES ('alice', 'original-uuid', 'original-token', 'firefox', 'Alice', 0, 0, 1,
                    1, 0, 123, 10, 42, 20, 84, 'alice@example.test', 'hash', 100)"""
        )
        conn.execute("INSERT INTO telegram_mappings VALUES ('123', 'alice')")
        conn.execute("INSERT INTO bandwidth_snapshots(username, ts, up) VALUES ('alice', 20, 9)")
        conn.execute("INSERT INTO notification_state VALUES ('alice:expired', '')")
        conn.execute(
            "INSERT INTO usage_baselines VALUES ('main', 'panel', 'alice', 'original-uuid', 3, 4, 7)"
        )
        conn.execute("DELETE FROM usage_dirty")


@pytest.mark.asyncio
async def test_upgrade_preserves_account_credentials_baselines_and_foreign_keys(
    db_path: Path,
) -> None:
    make_legacy(db_path)
    db = Database(path=db_path, start_backup=False)
    await db.start()
    try:
        async with db.connection() as conn:
            user = dict((await conn.rows("SELECT * FROM users"))[0])
            device = dict((await conn.rows("SELECT * FROM devices"))[0])
            baseline = dict((await conn.rows("SELECT * FROM usage_baselines"))[0])
            assert "uuid" not in user
            assert "token" not in user
            assert (
                user["device_limit"],
                user["bw_used"],
                user["wl_used"],
                user["enabled"],
                user["fingerprint"],
            ) == (1, 42, 84, 0, "firefox")
            assert (
                device["account_id"],
                device["panel_email"],
                device["uuid"],
                device["token"],
                device["created_at"],
            ) == (user["account_id"], "alice", "original-uuid", "original-token", 100)
            assert (
                baseline["account_id"],
                baseline["device_id"],
                baseline["generation"],
                baseline["uuid"],
                baseline["up"],
                baseline["down"],
                baseline["total"],
            ) == (user["account_id"], device["id"], 1, "original-uuid", 3, 4, 7)
            assert (await conn.rows("SELECT username FROM telegram_mappings"))[0][0] == "alice"
            assert (await conn.rows("SELECT up FROM bandwidth_snapshots"))[0][0] == 9
            assert (await conn.rows("SELECT kind FROM notification_state"))[0][0] == "alice:expired"
            assert await conn.row("PRAGMA foreign_key_check") is None
            assert (await conn.rows("PRAGMA foreign_keys"))[0][0] == 1
    finally:
        await db.close()
    restarted = Database(path=db_path, start_backup=False)
    await restarted.start()
    try:
        async with restarted.connection() as conn:
            assert (await conn.rows("SELECT id FROM devices"))[0][0] == device["id"]
            assert (await conn.rows("SELECT account_id FROM users"))[0][0] == user["account_id"]
    finally:
        await restarted.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prefix",
    [
        "registration_rollback_failed:",
        "user_create_pending:",
        "user_delete_pending:",
        "user_reset_pending:",
        "uuid_rollback_failed:",
        "uuid_reservation:",
        "user_sync_pending:",
        "user_notifications_pending:",
    ],
)
async def test_upgrade_blocks_pending_legacy_work_and_can_retry(db_path: Path, prefix: str) -> None:
    make_legacy(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO app_metadata VALUES (?, ?)", (prefix + "secret", "secret-payload")
        )
    with pytest.raises(MigrationError) as error:
        await Database(path=db_path, start_backup=False).start()
    assert "secret" not in str(error.value)
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT version FROM schema_version").fetchone()[0] == 10
        assert conn.execute("SELECT uuid, token FROM users").fetchone() == (
            "original-uuid",
            "original-token",
        )
        assert (
            conn.execute(
                "SELECT value FROM app_metadata WHERE key = ?", (prefix + "secret",)
            ).fetchone()[0]
            == "secret-payload"
        )
        assert (
            conn.execute("SELECT name FROM sqlite_master WHERE name = 'devices'").fetchone() is None
        )
        conn.execute("DELETE FROM app_metadata WHERE key = ?", (prefix + "secret",))
    db = Database(path=db_path, start_backup=False)
    await db.start()
    await db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fail_sql",
    [
        "CREATE TEMP TABLE device_migration_credentials",
        "CREATE TABLE users_new",
        "DROP TABLE users",
        "CREATE TABLE devices",
        "INSERT INTO devices",
        "INSERT INTO usage_baselines",
        "DROP TABLE device_migration_credentials",
    ],
)
async def test_interrupted_upgrade_rolls_back_and_retries(
    db_path: Path, monkeypatch: pytest.MonkeyPatch, fail_sql: str
) -> None:
    from db.common import Connection

    make_legacy(db_path)
    original = Connection.execute

    async def failing(self: Connection, sql: str, parameters: Iterable[object] = ()) -> int:
        if sql.startswith(fail_sql):
            raise RuntimeError("injected migration failure")
        return await original(self, sql, parameters)

    with monkeypatch.context() as patch:
        patch.setattr(Connection, "execute", failing)
        with pytest.raises(RuntimeError, match="injected migration failure"):
            await Database(path=db_path, start_backup=False).start()
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT version FROM schema_version").fetchone()[0] == 10
        assert conn.execute("SELECT uuid, token FROM users").fetchone() == (
            "original-uuid",
            "original-token",
        )
        assert conn.execute("SELECT up, down, total FROM usage_baselines").fetchone() == (3, 4, 7)
        assert (
            conn.execute("SELECT name FROM sqlite_master WHERE name = 'devices'").fetchone() is None
        )
    db = Database(path=db_path, start_backup=False)
    await db.start()
    await db.close()


@pytest.mark.asyncio
async def test_fresh_and_upgraded_schema_match(db_path: Path, tmp_path: Path) -> None:
    make_legacy(db_path)
    fresh_path = tmp_path / "fresh.sqlite3"
    for path in (db_path, fresh_path):
        db = Database(path=path, start_backup=False)
        await db.start()
        await db.close()
    with sqlite3.connect(db_path) as upgraded, sqlite3.connect(fresh_path) as fresh:
        query = "SELECT type, name, tbl_name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
        assert upgraded.execute(query).fetchall() == fresh.execute(query).fetchall()


@pytest.mark.asyncio
@pytest.mark.parametrize("version", range(1, 11))
async def test_all_supported_legacy_versions_upgrade(db_path: Path, version: int) -> None:
    from tests.support.schema import drop_usage_cache_schema

    make_legacy(db_path)
    with sqlite3.connect(db_path) as conn:
        if version < 10:
            drop_usage_cache_schema(conn)
        if version < 9:
            conn.execute("DROP TRIGGER usage_baselines_identity")
            conn.execute("DROP TABLE usage_baselines")
        if version < 8:
            conn.execute("DROP TABLE admin_sessions")
            conn.execute("DROP TABLE admin_identities")
        if version < 7:
            conn.execute("ALTER TABLE bandwidth_snapshots DROP COLUMN start_ts")
        if version < 6:
            conn.execute("ALTER TABLE users DROP COLUMN admin_disabled")
            conn.execute("ALTER TABLE users DROP COLUMN admin_disabled_wl")
        if version < 5:
            conn.execute("ALTER TABLE users DROP COLUMN auth_token_expires_at")
        if version < 3:
            sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'users'").fetchone()[0]
            columns = [
                row[1] for row in conn.execute("PRAGMA table_info(users)") if row[1] != "auth_token"
            ]
            conn.execute("PRAGMA legacy_alter_table = ON")
            conn.execute("ALTER TABLE users RENAME TO old_users")
            conn.execute(sql.replace("auth_token TEXT UNIQUE,", ""))
            names = ", ".join(columns)
            conn.execute(f"INSERT INTO users ({names}) SELECT {names} FROM old_users")
            conn.execute("DROP TABLE old_users")
            conn.execute("CREATE INDEX idx_users_token ON users(token)")
            conn.execute("CREATE INDEX idx_users_ext_username ON users(ext_username)")
        if version < 4:
            conn.execute("DELETE FROM app_metadata WHERE key = 'admin_ui_session'")
        conn.execute("UPDATE schema_version SET version = ?", (version,))
    db = Database(path=db_path, start_backup=False)
    await db.start()
    try:
        async with db.connection() as conn:
            assert tuple((await conn.rows("SELECT panel_email, uuid, token FROM devices"))[0]) == (
                "alice",
                "original-uuid",
                "original-token",
            )
            assert (await conn.rows("SELECT version FROM schema_version"))[0][0] == 11
            assert (await conn.rows("SELECT bw_used FROM users"))[0][0] == 42
            assert await conn.row("PRAGMA foreign_key_check") is None
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_pending_registration_blocks_upgrade_without_refunding_code(db_path: Path) -> None:
    make_legacy(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute("INSERT INTO codes(code, action, uses) VALUES ('code', 'register', 0)")
        conn.execute("INSERT INTO pending_registration_sync VALUES ('alice', 'code', 0)")
    with pytest.raises(MigrationError, match="pending registration"):
        await Database(path=db_path, start_backup=False).start()
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT version FROM schema_version").fetchone()[0] == 10
        assert conn.execute("SELECT uses FROM codes").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM pending_registration_sync").fetchone()[0] == 1


@pytest.mark.asyncio
async def test_unmatched_baseline_blocks_upgrade(db_path: Path) -> None:
    make_legacy(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE usage_baselines SET uuid = 'other-uuid'")
    with pytest.raises(MigrationError, match="unmatched usage baselines"):
        await Database(path=db_path, start_backup=False).start()
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT version FROM schema_version").fetchone()[0] == 10
        assert conn.execute("SELECT uuid FROM usage_baselines").fetchone()[0] == "other-uuid"


@pytest.mark.asyncio
async def test_invalid_foreign_keys_abort_the_entire_upgrade(db_path: Path) -> None:
    make_legacy(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute("INSERT INTO telegram_mappings VALUES ('999', 'missing')")
    with pytest.raises(MigrationError, match="foreign key validation"):
        await Database(path=db_path, start_backup=False).start()
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT version FROM schema_version").fetchone()[0] == 10
        assert conn.execute("SELECT token FROM users").fetchone()[0] == "original-token"
        assert (
            conn.execute("SELECT name FROM sqlite_master WHERE name = 'devices'").fetchone() is None
        )
        assert (
            conn.execute(
                "SELECT username FROM telegram_mappings WHERE telegram_id = '999'"
            ).fetchone()[0]
            == "missing"
        )


@pytest.mark.asyncio
async def test_constraints_and_offending_device_deletion(db_path: Path) -> None:
    make_legacy(db_path)
    db = Database(path=db_path, start_backup=False)
    await db.start()
    await db.close()
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        account_id, device_id = conn.execute("SELECT account_id, id FROM devices").fetchone()
        conn.execute(
            "UPDATE account_security SET active_ban_id = 'ban', ban_started_at = 1, ban_expires_at = 2, strikes = 1, incident_id = 'incident', offending_device_id = ?",
            (device_id,),
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE devices SET panel_email = 'other'")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE users SET device_limit = -1")
        conn.execute("DELETE FROM devices WHERE id = ?", (device_id,))
        assert conn.execute(
            "SELECT active_ban_id, strikes, incident_id, offending_device_id FROM account_security WHERE account_id = ?",
            (account_id,),
        ).fetchone() == ("ban", 1, "incident", None)


@pytest.mark.asyncio
async def test_device_changes_preserve_other_device_baselines(db_path: Path) -> None:
    make_legacy(db_path)
    db = Database(path=db_path, start_backup=False)
    await db.start()
    await db.close()
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        account_id = conn.execute("SELECT account_id FROM users").fetchone()[0]
        original = conn.execute("SELECT id FROM devices").fetchone()[0]
        conn.execute("DELETE FROM usage_dirty")
        conn.execute(
            """INSERT INTO devices(id, account_id, label, panel_email, token, uuid, created_at, updated_at)
            VALUES ('second', ?, 'Other', 'email2', 'token2', 'uuid2', 1, 1)""",
            (account_id,),
        )
        assert conn.execute("SELECT username FROM usage_dirty").fetchall() == [("alice",)]
        conn.execute("DELETE FROM usage_dirty")
        conn.execute("UPDATE devices SET generation = 2, uuid = 'uuid3' WHERE id = 'second'")
        assert conn.execute("SELECT username FROM usage_dirty").fetchall() == [("alice",)]
        conn.execute("DELETE FROM devices WHERE id = 'second'")
        assert conn.execute(
            "SELECT device_id, up, down, total FROM usage_baselines"
        ).fetchall() == [(original, 3, 4, 7)]


@pytest.mark.asyncio
async def test_backup_validation_accepts_both_schema_versions(db_path: Path) -> None:
    from db.backup import _validate_snapshot

    make_legacy(db_path)
    with sqlite3.connect(db_path) as conn:
        _validate_snapshot(conn)
    db = Database(path=db_path, start_backup=False)
    await db.start()
    await db.close()
    with sqlite3.connect(db_path) as conn:
        _validate_snapshot(conn)
