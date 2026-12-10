from __future__ import annotations

import json
import sqlite3
import time
import uuid as uuidlib
from typing import TYPE_CHECKING, Unpack, cast

from constants import SESSION_MAX_AGE
from custom_types import SweepUser, UpdateUser, UserRecord
from errors import ConflictError, DatabaseError, DuplicateError

from .common import ConnectionMixin
from .device_intents import insert_first_device
from .notification_episodes import (
    clear_notification_episodes,
    record_quota_exhaustion,
    record_quota_recovery,
)
from .telegram import set_telegram_mapping

USAGE_SWEEP_PREDICATE = (
    "bw_limit_gb > 0 OR wl_limit_gb > 0 "
    "OR enabled = 0 OR enabled_time = 0 OR enabled_wl = 0 "
    "OR admin_disabled = 1 OR admin_disabled_wl = 1"
)
USAGE_WHITELIST_RECOVERY = (
    "(enabled_wl = 0 AND admin_disabled_wl = 0 "
    "AND (wl_limit_gb = 0 OR wl_used < wl_limit_gb * 1000000000))"
)
USAGE_MAIN_RECOVERY = (
    "enabled_time = 0 OR (enabled = 0 AND admin_disabled = 0 "
    "AND (bw_limit_gb = 0 OR bw_used < bw_limit_gb * 1000000000))"
)
USAGE_RECOVERY_SQL = (
    f"SELECT username FROM users WHERE ({USAGE_MAIN_RECOVERY}) AND expires_at = 0 "
    f"UNION SELECT username FROM users WHERE ({USAGE_MAIN_RECOVERY}) AND expires_at > ? "
    "UNION SELECT username FROM users INDEXED BY idx_users_usage_wl_recovery "
    f"WHERE {USAGE_WHITELIST_RECOVERY} "
    "UNION SELECT username FROM users WHERE username IN ("
    "SELECT substr(key, 19) FROM app_metadata WHERE key GLOB 'user_sync_pending:*')"
)

if TYPE_CHECKING:
    from collections.abc import Collection

    from custom_types import UserFields

    from .common import Connection

__all__: list[str] = ["UsersMixin", "check_uuid_available"]


async def check_uuid_available(conn: Connection, uuid: str, owner: str | None = None) -> None:
    row = await conn.row("SELECT u.username FROM devices d JOIN users u ON u.account_id = d.account_id WHERE d.uuid = ?", (uuid,))
    claim = await conn.row(
        "SELECT value FROM app_metadata WHERE key = ?", (f"uuid_reservation:{uuid}",)
    )
    if (row is not None and row[0] != owner) or (claim is not None and claim[0] != owner):
        raise DuplicateError("UUID already exists or is reserved") from None
    if await conn.row("SELECT 1 FROM device_identity_claims WHERE kind = 'uuid' AND value = ?", (uuid,)) is not None:
        raise DuplicateError("UUID already exists or is reserved") from None


class UsersMixin(ConnectionMixin):
    async def reset_password(self, username: str, password_hash: str) -> None:
        async with self.transaction(immediate=True) as conn:
            await conn.execute(
                "UPDATE users SET ext_password_hash = ?, auth_token = NULL, "
                "auth_token_expires_at = NULL WHERE username = ?",
                (password_hash, username),
            )

    async def get_user(self, username: str) -> UserRecord | None:
        async with self.connection() as conn:
            row = await conn.row("SELECT * FROM users WHERE username = ?", (username,))
            return cast(UserRecord, dict(row)) if row is not None else None

    async def list_users(self) -> list[str]:
        return [user["username"] for user in await self.list_user_records()]

    async def list_user_records(self) -> list[UserRecord]:
        async with self.connection() as conn:
            return [
                cast(UserRecord, dict(row))
                for row in await conn.rows("SELECT * FROM users ORDER BY username")
            ]

    async def list_sweep_users(self, *, active: bool = False) -> list[SweepUser]:
        async with self.connection() as conn:
            query = (
                "SELECT username, account_id, enabled, enabled_time, enabled_wl, admin_disabled, "
                "admin_disabled_wl, expires_at, bw_limit_gb, bw_used, wl_limit_gb, wl_used "
                "FROM users"
            )
            if active:
                query += (
                    " WHERE username IN (SELECT username FROM users WHERE "
                    + USAGE_SWEEP_PREDICATE
                    + " UNION SELECT substr(key, 19) FROM app_metadata "
                    "WHERE key GLOB 'user_sync_pending:*' "
                    "UNION SELECT u.username FROM usage_baselines b JOIN users u USING(account_id)) ORDER BY username"
                )
            else:
                query += " ORDER BY username"
            return [cast(SweepUser, dict(row)) for row in await conn.rows(query)]

    async def list_sweep_users_for(
        self, names: Collection[str], *, clean_usage: bool = False
    ) -> list[SweepUser]:
        if not names:
            return []
        async with self.connection() as conn:
            return [
                cast(SweepUser, dict(row))
                for row in await conn.rows(
                    "SELECT username, account_id, enabled, enabled_time, enabled_wl, admin_disabled, "
                    "admin_disabled_wl, expires_at, bw_limit_gb, bw_used, wl_limit_gb, wl_used "
                    "FROM users WHERE username IN (SELECT value FROM json_each(?))"
                    + (
                        " AND NOT EXISTS (SELECT 1 FROM usage_dirty WHERE username = users.username)"
                        if clean_usage
                        else ""
                    ),
                    (json.dumps(list(names)),),
                )
            ]

    async def usage_recovery_users(self, now: int) -> list[str]:
        async with self.connection() as conn:
            rows = await conn.rows(USAGE_RECOVERY_SQL, (now,))
        # ORDER BY on the compound query can make SQLite scan the username
        # index instead of using the expiry range on the sparse recovery index.
        return sorted(str(row[0]) for row in rows)

    async def list_update_users(self, names: Collection[str]) -> list[UpdateUser]:
        if not names:
            return []
        async with self.connection() as conn:
            return [
                cast(UpdateUser, dict(row))
                for row in await conn.rows(
                    "SELECT username, account_id, enabled, enabled_time, enabled_wl, admin_disabled, "
                    "admin_disabled_wl, expires_at, bw_limit_gb, bw_used, wl_limit_gb, wl_used, "
                    "auth_token, auth_token_expires_at, fingerprint, displayname "
                    "FROM users WHERE username IN (SELECT value FROM json_each(?))",
                    (json.dumps(list(names)),),
                )
            ]

    async def all_users(self) -> list[str]:
        return await self.list_users()

    async def user_exists(self, username: str) -> bool:
        async with self.connection() as conn:
            return await conn.row("SELECT 1 FROM users WHERE username = ?", (username,)) is not None

    async def usernames(self) -> set[str]:
        async with self.connection() as conn:
            return {str(row[0]) for row in await conn.rows("SELECT username FROM users")}

    async def username_exts(self) -> dict[str, str | None]:
        async with self.connection() as conn:
            return {
                str(row[0]): None if row[1] is None else str(row[1])
                for row in await conn.rows("SELECT username, ext_username FROM users")
            }

    async def create_user(
        self,
        *,
        username: str,
        uuid: str,
        token: str,
        fingerprint: str,
        displayname: str,
        expires_at: int = 0,
        bw_limit_gb: int = 0,
        wl_limit_gb: int = 0,
        ext_username: str | None = None,
        ext_password_hash: str | None = None,
        enabled: bool = True,
        enabled_time: bool = True,
        enabled_wl: bool = True,
        pending_sync: bool = False,
        device_targets: tuple[str, ...] = (),
    ) -> None:
        try:
            async with self.transaction(immediate=True) as conn:
                await check_uuid_available(conn, uuid)
                account_id = uuidlib.uuid4().hex
                await conn.execute(
                    """INSERT INTO users
                    (username, account_id, fingerprint, displayname, enabled,
                     enabled_time, enabled_wl, expires_at, bw_limit_gb, wl_limit_gb,
                     ext_username, ext_password_hash, created_at, admin_disabled, admin_disabled_wl)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        username,
                        account_id,
                        fingerprint,
                        displayname,
                        int(enabled),
                        int(enabled_time),
                        int(enabled_wl),
                        expires_at,
                        bw_limit_gb,
                        wl_limit_gb,
                        ext_username,
                        ext_password_hash,
                        int(time.time()),
                        int(not enabled),
                        int(not enabled_wl),
                    ),
                )
                await insert_first_device(conn, account_id=account_id, username=username, token=token, uid=uuid, targets=device_targets)
                await clear_notification_episodes(conn, username, sides=set(), identity=True)
                if pending_sync and not device_targets:
                    await conn.execute(
                        "INSERT INTO app_metadata(key, value) VALUES (?, ?)",
                        (f"user_create_pending:{username}", uuid),
                    )
        except DatabaseError as exc:
            if isinstance(exc.__cause__, sqlite3.IntegrityError) and getattr(
                exc.__cause__,
                "sqlite_errorcode",
                None,
            ) in {sqlite3.SQLITE_CONSTRAINT_UNIQUE, sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY}:
                raise DuplicateError(
                    "username, UUID, token or external username already exists",
                ) from exc
            raise

    async def set_user(self, username: str, **fields: Unpack[UserFields]) -> None:
        if {"uuid", "userid", "token"} & fields.keys():
            raise ConflictError("Subscription credentials require an explicit device reset") from None
        mapping = {
            "userid": "uuid",
            "uuid": "uuid",
            "token": "token",
            "fingerprint": "fingerprint",
            "displayname": "displayname",
            "status": "enabled",
            "status_time": "enabled_time",
            "status_wl": "enabled_wl",
            "bw_limit": "bw_limit_gb",
            "bw_used": "bw_used",
            "wl_bw_limit": "wl_limit_gb",
            "wl_bw_used": "wl_used",
            "expiry_time": "expires_at",
            "ext_username": "ext_username",
            "ext_password": "ext_password_hash",
            "tgid": None,
        }
        updates = {mapping[k]: v for k, v in fields.items() if mapping.get(k)}
        updates = {
            k: int(bool(v)) if k in {"enabled", "enabled_time", "enabled_wl"} else v
            for k, v in updates.items()
        }
        try:
            async with self.transaction(immediate=True) as conn:
                if updates:
                    previous = await conn.row("SELECT * FROM users WHERE username = ?", (username,))
                    if "uuid" in updates:
                        await check_uuid_available(conn, str(updates["uuid"]), username)
                    assignments = ", ".join(f"{key} = ?" for key in updates)
                    await conn.execute(
                        f"UPDATE users SET {assignments} WHERE username = ?",
                        (*updates.values(), username),
                    )
                    if previous is not None:
                        current = None
                        now = int(time.time())
                        if updates.keys() & {
                            "expires_at", "bw_limit_gb", "bw_used", "wl_limit_gb", "wl_used"
                        }:
                            # Publish derived state and its retry marker with the
                            # changed limits/usage. A crash before panel I/O must
                            # not leave old quota flags as a second authority.
                            await conn.execute(
                                "UPDATE users SET "
                                "enabled_time = (expires_at = 0 OR expires_at >= ?), "
                                "enabled = (admin_disabled = 0 AND (expires_at = 0 OR expires_at >= ?) "
                                "AND (bw_limit_gb = 0 OR bw_used < bw_limit_gb * 1000000000)), "
                                "enabled_wl = (admin_disabled_wl = 0 AND "
                                "(wl_limit_gb = 0 OR wl_used < wl_limit_gb * 1000000000)) WHERE username = ?",
                                (now, now, username),
                            )
                            await conn.execute(
                                "INSERT OR REPLACE INTO app_metadata(key, value) VALUES (?, ?)",
                                (f"user_sync_pending:{username}", "enabled"),
                            )
                            current = await conn.row("SELECT * FROM users WHERE username = ?", (username,))
                            if current is not None:
                                await record_quota_recovery(conn, username, previous, current)
                        identity = "uuid" in updates and updates["uuid"] != previous["uuid"]
                        sides = {
                            side
                            for side, columns in (
                                ("traffic", ("bw_limit_gb", "bw_used")),
                                ("whitelist", ("wl_limit_gb", "wl_used")),
                                ("expiry", ("expires_at",)),
                            )
                            if any(
                                column in updates and updates[column] != previous[column]
                                for column in columns
                            )
                        }
                        if identity:
                            sides.update(("traffic", "whitelist", "expiry"))
                        if sides:
                            await clear_notification_episodes(
                                conn,
                                username,
                                sides=sides,
                                new_uuid=str(updates["uuid"]) if identity else None,
                            )
                        if updates.keys() & {
                            "expires_at", "bw_limit_gb", "bw_used", "wl_limit_gb", "wl_used"
                        } and current is not None:
                            await record_quota_exhaustion(conn, username, previous, current, now)
                if "tgid" in fields:
                    telegram_id = fields["tgid"]
                    await set_telegram_mapping(
                        conn,
                        username,
                        None if telegram_id is None else str(telegram_id),
                    )
        except DatabaseError as exc:
            if isinstance(exc.__cause__, sqlite3.IntegrityError) and getattr(
                exc.__cause__,
                "sqlite_errorcode",
                None,
            ) in {sqlite3.SQLITE_CONSTRAINT_UNIQUE, sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY}:
                raise DuplicateError("unique user field already exists") from exc
            raise

    async def update_user(self, username: str, **fields: Unpack[UserFields]) -> None:
        await self.set_user(username, **fields)

    async def reserve_uuid(
        self, username: str, expected_uuid: str, uuid: str, marker: str, *, reset: str | None = None
    ) -> None:
        """Reserve the target and publish the recovery marker in one transaction."""
        async with self.transaction(immediate=True) as conn:
            user = await conn.row("SELECT uuid FROM users WHERE username = ?", (username,))
            if user is None or user[0] != expected_uuid:
                raise DatabaseError("UUID update identity changed") from None
            await check_uuid_available(conn, uuid, username)
            await conn.execute(
                "INSERT INTO app_metadata(key, value) VALUES (?, ?) ON CONFLICT(key) DO NOTHING",
                (f"uuid_reservation:{uuid}", username),
            )
            await conn.execute(
                "INSERT OR REPLACE INTO app_metadata(key, value) VALUES (?, ?)",
                (f"uuid_rollback_failed:{username}", marker),
            )
            if reset is not None:
                await conn.execute(
                    "INSERT INTO app_metadata(key, value) VALUES (?, ?)",
                    (f"user_reset_pending:{username}", reset),
                )

    async def finalize_uuid(self, username: str, expected_uuid: str, uuid: str) -> None:
        """Commit the UUID and release only this operation's claim and marker."""
        async with self.transaction(immediate=True) as conn:
            claim = await conn.row(
                "SELECT value FROM app_metadata WHERE key = ?", (f"uuid_reservation:{uuid}",)
            )
            if claim is None or claim[0] != username:
                raise DatabaseError("UUID reservation ownership changed") from None
            count = await conn.execute(
                "UPDATE users SET uuid = ? WHERE username = ? AND uuid = ?",
                (uuid, username, expected_uuid),
            )
            if count != 1:
                raise DatabaseError("UUID update identity changed") from None
            if uuid != expected_uuid:
                await clear_notification_episodes(
                    conn, username, sides={"traffic", "whitelist", "expiry"}, new_uuid=uuid
                )
            await conn.execute(
                "DELETE FROM app_metadata WHERE key = ? AND value = ?",
                (f"uuid_reservation:{uuid}", username),
            )
            await conn.execute(
                "DELETE FROM app_metadata WHERE key = ?", (f"uuid_rollback_failed:{username}",)
            )

    async def clear_uuid_failure(self, username: str) -> None:
        """Release standalone claims only after an operator clears the failure."""
        async with self.transaction(immediate=True) as conn:
            pending = await conn.row(
                "SELECT 1 FROM app_metadata WHERE key = ?", (f"user_reset_pending:{username}",)
            )
            if pending is None:
                await conn.execute(
                    "DELETE FROM app_metadata WHERE substr(key, 1, 17) = 'uuid_reservation:' AND value = ?",
                    (username,),
                )
            await conn.execute(
                "DELETE FROM app_metadata WHERE key = ?", (f"uuid_rollback_failed:{username}",)
            )

    async def set_enabled_pending(
        self,
        username: str,
        *,
        enabled: bool | None,
        enabled_time: bool | None,
        enabled_wl: bool | None,
        quota: bool = False,
        notification_intent: str | None = None,
    ) -> None:
        """Atomically publish flags, retry identity, and optional notification outbox."""
        async with self.transaction(immediate=True) as conn:
            if not quota:
                for column, value in (
                    ("admin_disabled", enabled),
                    ("admin_disabled_wl", enabled_wl),
                ):
                    if value is not None:
                        await conn.execute(
                            f"UPDATE users SET {column} = ? WHERE username = ?",
                            (int(not value), username),
                        )
            for column, value in (
                ("enabled", enabled),
                ("enabled_time", enabled_time if enabled is not None else None),
                ("enabled_wl", enabled_wl),
            ):
                if value is not None:
                    # Quota changes never override administrative intent, even
                    # when the intent was recorded while already exhausted.
                    guard = ""
                    if quota and value:
                        guard = {
                            "enabled": " AND admin_disabled = 0",
                            "enabled_wl": " AND admin_disabled_wl = 0",
                        }.get(column, "")
                    await conn.execute(
                        f"UPDATE users SET {column} = ? WHERE username = ?{guard}",
                        (int(value), username),
                    )
            await conn.execute(
                "INSERT OR REPLACE INTO app_metadata(key, value) VALUES (?, ?)",
                (f"user_sync_pending:{username}", "enabled"),
            )
            if notification_intent is not None:
                await conn.execute(
                    "INSERT OR REPLACE INTO app_metadata(key, value) VALUES (?, ?)",
                    (f"user_notifications_pending:{username}", notification_intent),
                )

    async def rollback_created_user(self, username: str, expected_uuid: str) -> None:
        async with self.transaction(immediate=True) as conn:
            row = await conn.row("SELECT uuid FROM users WHERE username = ?", (username,))
            if row is not None and row[0] != expected_uuid:
                raise DatabaseError("created-user recovery identity changed") from None
            deleted = await conn.execute("DELETE FROM users WHERE username = ?", (username,))
            if deleted:
                await clear_notification_episodes(conn, username, sides=set(), identity=True)
            await conn.executemany(
                "DELETE FROM app_metadata WHERE key = ?",
                [(f"user_create_pending:{username}",), (f"user_sync_pending:{username}",)],
            )

    async def finalize_reset(self, username: str, expected_uuid: str, token: str) -> None:
        """Publish reset credentials and remove intent atomically after UUID sync."""
        async with self.transaction(immediate=True) as conn:
            count = await conn.execute(
                "UPDATE users SET token = ?, auth_token = NULL, auth_token_expires_at = NULL WHERE username = ? AND uuid = ?",
                (token, username, expected_uuid),
            )
            if count != 1:
                raise DatabaseError("reset UUID has not committed") from None
            await conn.execute(
                "DELETE FROM app_metadata WHERE key = ?",
                (f"user_reset_pending:{username}",),
            )

    async def delete_user(self, username: str) -> None:
        async with self.transaction(immediate=True) as conn:
            await conn.execute("DELETE FROM users WHERE username = ?", (username,))
            await clear_notification_episodes(conn, username, sides=set(), identity=True)

    async def token_to_user(self, token: str) -> str | None:
        async with self.connection() as conn:
            row = await conn.row(
                "SELECT u.username FROM devices d JOIN users u ON u.account_id = d.account_id WHERE d.token = ? AND d.state = 'active'",
                (token,),
            )
            return str(row[0]) if row else None

    async def user_by_token(self, token: str, *, include_banned: bool = False) -> UserRecord | None:
        async with self.connection() as conn:
            row = await conn.row(
                "SELECT u.*, d.token, d.uuid, d.panel_email, d.id AS device_id, d.generation AS device_generation, s.active_ban_id, s.strikes FROM devices d JOIN users u ON u.account_id = d.account_id JOIN account_security s ON s.account_id = u.account_id WHERE d.token = ? AND d.state = 'active' AND (s.active_ban_id IS NULL OR ?)",
                (token, include_banned),
            )
            return cast(UserRecord, dict(row)) if row is not None else None

    async def record_subscription_fetch(
        self,
        token: str,
        device_id: str,
        generation: int,
        client: str | None,
        platform: str | None,
        now: int,
    ) -> None:
        """Record only a still-published generation; never persist the raw user agent."""
        async with self.transaction(immediate=True) as conn:
            await conn.execute(
                """UPDATE devices SET client = ?, platform = ?, last_fetch_at = ?
                   WHERE id = ? AND token = ? AND generation = ? AND state = 'active'
                     AND (last_fetch_at IS NULL OR last_fetch_at <= ?)
                     AND EXISTS (SELECT 1 FROM account_security s
                                 WHERE s.account_id = devices.account_id AND s.active_ban_id IS NULL)""",
                (client, platform, now, device_id, token, generation, now - 60),
            )

    async def auth_token_to_user(self, auth_token: str) -> str | None:
        async with self.connection() as conn:
            row = await conn.row(
                "SELECT username FROM users WHERE auth_token = ? AND auth_token_expires_at > ?",
                (auth_token, time.time()),
            )
            return str(row[0]) if row else None

    async def set_auth_token(self, username: str, auth_token: str | None) -> None:
        async with self.transaction(immediate=True) as conn:
            count = await conn.execute(
                "UPDATE users SET auth_token = ?, auth_token_expires_at = ? WHERE username = ?",
                (auth_token, int(time.time()) + SESSION_MAX_AGE if auth_token else None, username),
            )
            if count != 1:
                raise DatabaseError("failed to set auth token") from None

    async def ext_to_user(self, ext_username: str) -> str | None:
        async with self.connection() as conn:
            row = await conn.row(
                "SELECT username FROM users WHERE ext_username = ?",
                (ext_username,),
            )
            return str(row[0]) if row else None

    async def user_to_ext(self, username: str) -> str | None:
        async with self.connection() as conn:
            row = await conn.row("SELECT ext_username FROM users WHERE username = ?", (username,))
            return str(row[0]) if row and row[0] is not None else None

    async def ext_password(self, ext_username: str) -> str | None:
        async with self.connection() as conn:
            row = await conn.row(
                "SELECT ext_password_hash FROM users WHERE ext_username = ?",
                (ext_username,),
            )
            return str(row[0]) if row and row[0] is not None else None
