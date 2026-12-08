from __future__ import annotations

import sqlite3
import time
import uuid as uuidlib
from typing import TYPE_CHECKING, cast

from custom_types import CodeRecord
from errors import CodeError, DatabaseError, DuplicateError, ValidationError

from .common import ConnectionMixin
from .device_intents import insert_first_device
from .notification_episodes import clear_notification_episodes
from .users import check_uuid_available

if TYPE_CHECKING:
    from custom_types import BonusResult, RegisterCodeResult

__all__: list[str] = ["CodesMixin", "RegistrationIdentity"]


type RegistrationIdentity = tuple[str, str, bool]  # UUID, code, permanent


class CodesMixin(ConnectionMixin):
    async def registration_identities(self) -> dict[str, RegistrationIdentity]:
        async with self.connection() as conn:
            rows = await conn.rows(
                """SELECT p.username, d.uuid, p.code, p.permanent
                FROM pending_registration_sync AS p JOIN users AS u ON u.username = p.username
                JOIN devices d ON d.account_id = u.account_id""",
            )
            return {
                str(row["username"]): (str(row["uuid"]), str(row["code"]), bool(row["permanent"]))
                for row in rows
            }

    async def registration_identity(self, username: str) -> RegistrationIdentity | None:
        async with self.connection() as conn:
            row = await conn.row(
                """SELECT d.uuid, p.code, p.permanent FROM pending_registration_sync AS p
                JOIN users AS u ON u.username = p.username JOIN devices d ON d.account_id = u.account_id WHERE p.username = ?""",
                (username,),
            )
            return (str(row[0]), str(row[1]), bool(row[2])) if row is not None else None

    async def pending_registrations(self) -> list[str]:
        async with self.connection() as conn:
            return [
                str(row[0])
                for row in await conn.rows(
                    "SELECT username FROM pending_registration_sync ORDER BY username",
                )
            ]

    async def registration_pending(self, username: str) -> bool:
        async with self.connection() as conn:
            return (
                await conn.row(
                    "SELECT 1 FROM pending_registration_sync WHERE username = ?",
                    (username,),
                )
                is not None
            )

    async def add_code(
        self,
        code: str,
        action: str,
        *,
        permanent: bool = False,
        uses: int = 1,
        days: int = 0,
        gb: int = 0,
        wl_gb: int = 0,
    ) -> None:
        try:
            async with self.transaction(immediate=True) as conn:
                await conn.execute(
                    "INSERT INTO codes(code, action, permanent, uses, days, gb, wl_gb, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        code,
                        action,
                        int(permanent),
                        -1 if permanent else uses,
                        days,
                        gb,
                        wl_gb,
                        int(time.time()),
                    ),
                )
        except DatabaseError as exc:
            if isinstance(exc.__cause__, sqlite3.IntegrityError) and getattr(
                exc.__cause__,
                "sqlite_errorcode",
                None,
            ) in {sqlite3.SQLITE_CONSTRAINT_UNIQUE, sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY}:
                raise DuplicateError(f"code '{code}' already exists") from exc
            raise

    async def get_code(self, code: str) -> CodeRecord | None:
        async with self.connection() as conn:
            row = await conn.row(
                "SELECT * FROM codes WHERE code = ? AND (permanent = 1 OR uses > 0)",
                (code,),
            )
            if row is None:
                return None
            result = dict(row)
            result["perma"] = bool(result.pop("permanent"))
            return cast(CodeRecord, result)

    async def all_codes(self) -> list[CodeRecord]:
        async with self.connection() as conn:
            rows = [
                dict(row)
                for row in await conn.rows(
                    "SELECT * FROM codes WHERE permanent = 1 OR uses > 0 ORDER BY code",
                )
            ]
        for row in rows:
            row["perma"] = bool(row.pop("permanent"))
        return cast(list[CodeRecord], rows)

    async def delete_code(self, code: str) -> bool:
        async with self.transaction(immediate=True) as conn:
            return await conn.execute("DELETE FROM codes WHERE code = ?", (code,)) == 1

    async def consume_code(self, code: str, action: str) -> CodeRecord:
        async with self.transaction(immediate=True) as conn:
            row = await conn.row("SELECT * FROM codes WHERE code = ?", (code,))
            if (
                row is None
                or row["action"] != action
                or (not row["permanent"] and int(row["uses"]) < 1)
            ):
                raise CodeError("invalid code") from None
            remaining = -1 if row["permanent"] else int(row["uses"]) - 1
            if remaining == 0:
                await conn.execute("DELETE FROM codes WHERE code = ?", (code,))
            else:
                await conn.execute("UPDATE codes SET uses = ? WHERE code = ?", (remaining, code))
            result = dict(row)
            result["perma"] = bool(result.pop("permanent"))
            result["uses"] = remaining
            return cast(CodeRecord, result)

    async def register_with_code(
        self,
        *,
        code: str,
        username: str,
        uuid: str,
        token: str,
        fingerprint: str,
        displayname: str,
        ext_username: str,
        ext_password_hash: str,
        device_targets: tuple[str, ...] = (),
    ) -> RegisterCodeResult:
        try:
            async with self.transaction(immediate=True) as conn:
                row = await conn.row(
                    "SELECT * FROM codes WHERE code = ? AND action = 'register'",
                    (code,),
                )
                if row is None or (not row["permanent"] and int(row["uses"]) < 1):
                    raise CodeError("invalid code") from None
                await check_uuid_available(conn, uuid)
                account_id = uuidlib.uuid4().hex
                remaining = -1 if row["permanent"] else int(row["uses"]) - 1
                await conn.execute("UPDATE codes SET uses = ? WHERE code = ?", (remaining, code))
                expires_at = int(time.time()) + int(row["days"]) * 86400 if int(row["days"]) else 0
                if expires_at > 2**63 - 1:
                    raise ValidationError("Invalid timestamp") from None
                await conn.execute(
                    """INSERT INTO users
                    (username, account_id, fingerprint, displayname, expires_at,
                     bw_limit_gb, wl_limit_gb, ext_username, ext_password_hash, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        username,
                        account_id,
                        fingerprint,
                        displayname,
                        expires_at,
                        int(row["gb"]),
                        int(row["wl_gb"]),
                        ext_username,
                        ext_password_hash,
                        int(time.time()),
                    ),
                )
                await insert_first_device(conn, account_id=account_id, username=username, token=token, uid=uuid, targets=device_targets)
                await clear_notification_episodes(conn, username, sides=set(), identity=True)
                await conn.execute(
                    "INSERT INTO pending_registration_sync(username, code, permanent) VALUES (?, ?, ?)",
                    (username, code, int(row["permanent"])),
                )
                return {
                    "days": int(row["days"]),
                    "gb": int(row["gb"]),
                    "wl_gb": int(row["wl_gb"]),
                    "uses": remaining,
                    "perma": bool(row["permanent"]),
                    "time": expires_at,
                }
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

    async def adjust_bonus(self, username: str, code: str) -> BonusResult:
        async with self.transaction(immediate=True) as conn:
            user = await conn.row("SELECT * FROM users WHERE username = ?", (username,))
            if user is None:
                raise CodeError("unknown user") from None
            row = await conn.row("SELECT * FROM codes WHERE code = ? AND action = 'bonus'", (code,))
            if row is None or (not row["permanent"] and int(row["uses"]) < 1):
                raise CodeError("unknown code") from None
            remaining = -1 if row["permanent"] else int(row["uses"]) - 1
            if remaining == 0:
                await conn.execute("DELETE FROM codes WHERE code = ?", (code,))
            else:
                await conn.execute("UPDATE codes SET uses = ? WHERE code = ?", (remaining, code))
            now = int(time.time())
            days = int(row["days"])
            current = int(user["expires_at"])
            new_time = current if current == 0 or days == 0 else max(current, now) + days * 86400
            if new_time > 2**63 - 1:
                raise ValidationError("Invalid timestamp") from None
            # Zero means unlimited independently for each allowance, as in enforcement.
            limit = int(user["bw_limit_gb"])
            wl_limit = int(user["wl_limit_gb"])
            if limit != 0:
                limit += int(row["gb"])
            if wl_limit != 0:
                wl_limit += int(row["wl_gb"])
            await conn.execute(
                "UPDATE users SET expires_at = ?, bw_limit_gb = ?, wl_limit_gb = ? WHERE username = ?",
                (new_time, limit, wl_limit, username),
            )
            sides = {
                side
                for side, changed in (
                    ("expiry", new_time != current),
                    ("traffic", limit != int(user["bw_limit_gb"])),
                    ("whitelist", wl_limit != int(user["wl_limit_gb"])),
                )
                if changed
            }
            if sides:
                await clear_notification_episodes(conn, username, sides=sides)
            return {
                "days": days,
                "gb": int(row["gb"]),
                "wl_gb": int(row["wl_gb"]),
                "perma": bool(row["permanent"]),
                "uses": remaining,
                "time": new_time,
                "limit": limit,
                "wl_limit": wl_limit,
            }

    async def confirm_registration_sync(self, username: str) -> None:
        async with self.transaction(immediate=True) as conn:
            row = await conn.row(
                "SELECT code FROM pending_registration_sync WHERE username = ?",
                (username,),
            )
            await conn.execute(
                "DELETE FROM pending_registration_sync WHERE username = ?",
                (username,),
            )
            if row is not None:
                await conn.execute(
                    """DELETE FROM codes WHERE code = ? AND permanent = 0 AND uses = 0
                    AND NOT EXISTS (
                        SELECT 1 FROM pending_registration_sync WHERE code = codes.code
                    )""",
                    (str(row["code"]),),
                )

    async def rollback_registration_sync(
        self, username: str, expected: RegistrationIdentity
    ) -> None:
        async with self.transaction(immediate=True) as conn:
            row = await conn.row(
                """SELECT u.uuid, p.code, p.permanent FROM pending_registration_sync AS p
                JOIN users AS u ON u.username = p.username WHERE p.username = ?""",
                (username,),
            )
            if row is None or (str(row[0]), str(row[1]), bool(row[2])) != expected:
                return
            if not bool(row["permanent"]):
                await conn.execute(
                    "UPDATE codes SET uses = uses + 1 WHERE code = ? AND action = 'register' AND permanent = 0",
                    (str(row["code"]),),
                )
            await conn.execute(
                "DELETE FROM users WHERE username = ? AND uuid = ?", (username, expected[0])
            )
            await clear_notification_episodes(conn, username, sides=set(), identity=True)
            await conn.executemany(
                "DELETE FROM app_metadata WHERE key = ?",
                [(f"registration_rollback_failed:{username}",), (f"user_sync_pending:{username}",)],
            )
