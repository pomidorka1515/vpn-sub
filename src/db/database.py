from __future__ import annotations

import asyncio
import os
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING

import aiosqlite

from app_runtime.offload import BoundedOffload
from errors import DatabaseError
from loggers import Logger
from obfuscator import no_rename

from .admin import AdminMixin
from .backup import do_backup, instance_backup_dir, prune_backups
from .codes import CodesMixin
from .common import Connection, settle
from .schema import SchemaMixin
from .state import StateMixin
from .telegram import TelegramMixin
from .users import UsersMixin

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator


def _database_error(exc: sqlite3.Error | OSError) -> DatabaseError:
    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(exc, sqlite3.IntegrityError) and code in {
        sqlite3.SQLITE_CONSTRAINT_UNIQUE,
        sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY,
        sqlite3.SQLITE_CONSTRAINT_FOREIGNKEY,
        sqlite3.SQLITE_CONSTRAINT_CHECK,
        sqlite3.SQLITE_CONSTRAINT_NOTNULL,
    }:
        return DatabaseError(
            str(exc),
            status=400,
            public_message="Database constraint conflict",
        )
    if code is not None and code & 0xFF in {
        sqlite3.SQLITE_BUSY,
        sqlite3.SQLITE_LOCKED,
        sqlite3.SQLITE_CANTOPEN,
    }:
        return DatabaseError(
            str(exc),
            status=503,
            public_message="Database temporarily unavailable",
        )
    return DatabaseError(str(exc))


@no_rename
class Database(
    AdminMixin,
    UsersMixin,
    CodesMixin,
    TelegramMixin,
    StateMixin,
    SchemaMixin,
):
    """Single-loop repository with a transaction-owned writer and leased readers."""

    def __init__(
        self,
        *,
        path: str | Path,
        timeout: float = 5.0,
        read_connections: int = 4,
        backup_dir: str | Path | None = None,
        backup_interval: float = 7200,
        backup_retention: int = 3,
        start_backup: bool = True,
    ) -> None:
        if type(read_connections) is not int or not 1 <= read_connections <= 10:
            raise ValueError("read_connections must be an integer from 1 to 10") from None
        if backup_interval <= 0 or backup_retention < 1:
            raise ValueError("backup interval and retention must be positive") from None
        self.path = os.path.normpath(Path(path).absolute())
        self.timeout = timeout
        self.log = Logger(type(self).__name__)
        self.backup_dir = str(backup_dir) if backup_dir else None
        self.backup_interval = backup_interval
        self.backup_retention = backup_retention
        self._start_backup = start_backup
        self._read_count = read_connections
        self._writer: aiosqlite.Connection | None = None
        self._readers: list[aiosqlite.Connection] = []
        self._write_lock = asyncio.Lock()
        self._read_locks = [asyncio.Lock() for _ in range(read_connections)]
        self._read_slots: asyncio.Queue[int] = asyncio.Queue()
        self._owners: set[asyncio.Task[object]] = set()
        self._files = BoundedOffload(capacity=1, name="database-files")
        self._backup_lock = asyncio.Lock()
        self._backup_task: asyncio.Task[None] | None = None
        self._start_task: asyncio.Task[None] | None = None
        self._close_task: asyncio.Task[None] | None = None
        self._closing = False
        self._ready = False

    async def start(self) -> None:
        if self._closing:
            raise DatabaseError("database is closed") from None
        if self._start_task is None:
            self._start_task = asyncio.create_task(self._start(), name="database:start")
        await settle(self._wait_start())

    async def _wait_start(self) -> None:
        if self._start_task is not None:
            await asyncio.shield(self._start_task)

    async def _open(self, *, reader: bool = False) -> aiosqlite.Connection:
        conn = await aiosqlite.connect(self.path, timeout=self.timeout, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            wrapped = Connection(conn)
            for statement in (
                "PRAGMA foreign_keys = ON",
                f"PRAGMA busy_timeout = {max(1, int(self.timeout * 1000))}",
                "PRAGMA journal_mode = WAL",
                "PRAGMA synchronous = NORMAL",
                "PRAGMA cache_size = -65536",
                "PRAGMA mmap_size = 268435456",
            ):
                await wrapped.execute(statement)
            if reader:
                await wrapped.execute("PRAGMA query_only = ON")
            return conn
        except BaseException:
            await settle(conn.close())
            raise

    async def _start(self) -> None:
        try:
            await self._files.run(Path(self.path).parent.mkdir, parents=True, exist_ok=True)
            self._writer = await self._open()
            # Initialization owns the writer before admission is published.
            self._ready = True
            # SQLite requires foreign keys to be disabled outside the transaction
            # while the legacy users table is rebuilt. initialize() checks every
            # foreign key before commit; no readers or application work are admitted.
            await Connection(self._writer).execute("PRAGMA foreign_keys = OFF")
            try:
                await self.initialize()
            finally:
                await Connection(self._writer).execute("PRAGMA foreign_keys = ON")
            for index in range(self._read_count):
                self._readers.append(await self._open(reader=True))
                self._read_slots.put_nowait(index)
            if self.backup_dir and self._start_backup and not self._closing:
                self._backup_task = asyncio.create_task(self._backup_loop(), name="database:backup")
        except BaseException as exc:
            self._ready = False
            await self._close_connections()
            await self._files.close()
            if isinstance(exc, (sqlite3.Error, OSError)):
                raise _database_error(exc) from exc
            raise exc from None

    def _check(self) -> asyncio.Task[object]:
        task = asyncio.current_task()
        if not self._ready or self._closing or task is None:
            raise DatabaseError("database is not accepting operations") from None
        if (
            self._start_task is not None
            and not self._start_task.done()
            and task is not self._start_task
        ):
            raise DatabaseError("database startup is not complete") from None
        if task in self._owners:
            raise DatabaseError(
                "nested repository leases are not supported; reuse the leased connection",
            ) from None
        return task

    @asynccontextmanager
    async def connection(self) -> AsyncGenerator[Connection]:
        task = self._check()
        index = await self._read_slots.get()
        try:
            async with self._read_locks[index]:
                self._check()
                self._owners.add(task)
                conn = self._readers[index]
                try:
                    yield Connection(conn)
                except BaseException as exc:
                    await self._finish_reader(index, discard=isinstance(exc, sqlite3.Error))
                    if isinstance(exc, sqlite3.Error):
                        raise _database_error(exc) from exc
                    raise
                else:
                    await self._finish_reader(index)
                finally:
                    self._owners.discard(task)
        finally:
            self._read_slots.put_nowait(index)

    async def _finish_reader(self, index: int, *, discard: bool = False) -> None:
        try:
            await settle(self._recover_reader(index, discard=discard))
        except (sqlite3.Error, OSError) as exc:
            raise _database_error(exc) from exc

    async def _recover_reader(self, index: int, *, discard: bool = False) -> None:
        conn = self._readers[index]
        try:
            if conn.in_transaction:
                await Connection(conn).execute("ROLLBACK")
            if conn.in_transaction:
                raise DatabaseError("rollback left an active transaction") from None
        except Exception:
            discard = True
        if discard:
            await self._replace_reader(index)

    async def _replace_reader(self, index: int) -> None:
        try:
            await self._readers[index].close()
            self._readers[index] = await self._open(reader=True)
        except BaseException:
            self._ready = False
            raise

    @asynccontextmanager
    async def transaction(self, *, immediate: bool = False) -> AsyncGenerator[Connection]:
        task = self._check()
        async with self._write_lock:
            self._check()
            self._owners.add(task)
            try:
                if self._writer is None:
                    try:
                        await settle(self._open_writer())
                    except (sqlite3.Error, OSError) as exc:
                        raise _database_error(exc) from exc
                conn = self._writer
                if conn is None:
                    raise DatabaseError("database writer is unavailable") from None
                wrapped = Connection(conn)
                try:
                    await wrapped.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
                    yield wrapped
                    # Cancellation waits for COMMIT's actual outcome. A committed
                    # operation is never retried automatically by this repository.
                    await wrapped.execute("COMMIT")
                except BaseException as exc:
                    await settle(self._recover_writer(conn, discard=isinstance(exc, sqlite3.Error)))
                    if isinstance(exc, sqlite3.Error):
                        raise _database_error(exc) from exc
                    raise
            finally:
                self._owners.discard(task)

    async def _open_writer(self) -> None:
        # Publish ownership inside the settled task, even if its waiter cancels.
        self._writer = await self._open()

    async def _recover_writer(self, conn: aiosqlite.Connection, *, discard: bool = False) -> None:
        try:
            if conn.in_transaction:
                await Connection(conn).execute("ROLLBACK")
            if conn.in_transaction:
                raise DatabaseError("rollback left an active transaction") from None
            if discard:
                self._writer = None
                await conn.close()
        except Exception:
            self._writer = None
            await conn.close()

    async def backup_now(self) -> None:
        self._check()
        async with self._backup_lock:
            self._check()
            if self.backup_dir is None:
                raise DatabaseError(
                    "backup_now() requires a backup_dir to be configured."
                ) from None
            await self._files.run(self._backup)

    async def optimize(self) -> None:
        """Refresh SQLite's query planner statistics."""
        self._check()
        async with self._write_lock:
            self._check()
            if self._writer is None:
                raise DatabaseError("database writer is unavailable") from None
            try:
                await Connection(self._writer).execute("PRAGMA optimize")
            except (sqlite3.Error, OSError) as exc:
                raise _database_error(exc) from exc

    def _backup(self) -> None:
        if self.backup_dir is None:
            raise DatabaseError("backup directory is not configured") from None
        directory = instance_backup_dir(self.path, self.backup_dir)
        do_backup(self.path, self.timeout, directory, self.log)
        prune_backups(directory, self.backup_retention, self.log)

    async def _backup_loop(self) -> None:
        failures = 0
        delay = self.backup_interval
        while True:
            await asyncio.sleep(delay)
            try:
                await self.backup_now()
                failures = 0
                delay = self.backup_interval
            except Exception:
                failures += 1
                delay = min(self.backup_interval, 60 * failures)
                if failures == 1 or failures % 3 == 0:
                    self.log.exception("database backup failed (%s attempts)", failures)

    async def close(self) -> None:
        if asyncio.current_task() in self._owners:
            raise DatabaseError("cannot close database from an active lease") from None
        if self._close_task is None:
            self._closing = True
            self._close_task = asyncio.create_task(self._close(), name="database:close")
        await settle(self._wait_close())

    async def _wait_close(self) -> None:
        if self._close_task is not None:
            await asyncio.shield(self._close_task)

    async def _close(self) -> None:
        if self._start_task is not None:
            await asyncio.gather(self._start_task, return_exceptions=True)
        if self._backup_task is not None:
            self._backup_task.cancel()
            await asyncio.gather(self._backup_task, return_exceptions=True)
        async with self._backup_lock:
            await self._files.close()
        async with self._write_lock:
            for lock in self._read_locks:
                await lock.acquire()
            try:
                await self._close_connections()
                self._ready = False
            finally:
                for lock in self._read_locks:
                    lock.release()

    async def _close_connections(self) -> None:
        connections = [*self._readers]
        if self._writer is not None:
            connections.append(self._writer)
        self._readers.clear()
        self._writer = None
        for conn in connections:
            await conn.close()
