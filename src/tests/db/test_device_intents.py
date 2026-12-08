from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING

import pytest

from db.device_intents import DeviceIntentStore
from errors import ConflictError, NotFoundError

if TYPE_CHECKING:
    from pathlib import Path

    from db import Database

__all__: list[str] = []


async def seed(database: Database, *, limit: int = 1, count: int = 1) -> None:
    async with database.transaction(immediate=True) as conn:
        await conn.execute(
            "INSERT INTO users(username, account_id, device_limit, fingerprint, displayname) "
            "VALUES ('alice', 'account', ?, 'chrome', 'Alice')",
            (limit,),
        )
        for index in range(count):
            await conn.execute(
                "INSERT INTO devices(id, account_id, label, panel_email, token, uuid, "
                "created_at, updated_at) VALUES (?, 'account', 'Device', ?, ?, ?, 1, 1)",
                (f"device-{index}", f"email-{index}", f"token-{index}", f"uuid-{index}"),
            )


@pytest.mark.asyncio
async def test_concurrent_reservations_cannot_exceed_limit(database: Database) -> None:
    await seed(database, limit=2)
    store = DeviceIntentStore(database)
    results = await asyncio.gather(
        store.reserve_create("alice", "one", ("main", "whitelist")),
        store.reserve_create("alice", "two", ("main", "whitelist")),
        return_exceptions=True,
    )
    assert sum(isinstance(result, tuple) for result in results) == 1
    assert sum(isinstance(result, ConflictError) for result in results) == 1
    async with database.connection() as conn:
        assert (await conn.rows("SELECT count(*) FROM devices"))[0][0] == 2
        operation = (await conn.rows("SELECT * FROM device_operations"))[0]
        assert operation["kind"] == "create"
        assert json.loads(operation["targets"]) == ["main", "whitelist"]
        assert len(await conn.rows("SELECT * FROM device_identity_claims")) == 3
        assert (
            await conn.rows("SELECT state FROM devices WHERE id = ?", (operation["device_id"],))
        )[0][0] == "provisioning"


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [1, 2])
async def test_limit_at_or_below_current_count_rejects_create(
    database: Database, limit: int
) -> None:
    await seed(database, limit=limit, count=2)
    with pytest.raises(ConflictError, match="limit"):
        await DeviceIntentStore(database).reserve_create("alice", "new", ("main",))


@pytest.mark.asyncio
async def test_unlimited_and_invalid_target_rollback(database: Database) -> None:
    await seed(database, limit=0)
    store = DeviceIntentStore(database)
    with pytest.raises(ValueError, match="distinct panel targets"):
        await store.reserve_create("alice", "new", ())
    with pytest.raises(ValueError, match="distinct panel targets"):
        await store.reserve_create("alice", "new", ("main", "main"))
    async with database.connection() as conn:
        assert not await conn.rows("SELECT * FROM device_operations")
        assert (await conn.rows("SELECT count(*) FROM devices"))[0][0] == 1
    await store.reserve_create("alice", "new", ("main",))


@pytest.mark.asyncio
async def test_reset_reserves_both_generations_and_blocks_conflicting_operations(
    database: Database,
) -> None:
    await seed(database, count=2)
    store = DeviceIntentStore(database)
    operation_id = await store.reserve_retirement("alice", "device-0", "reset", ("main",))
    async with database.connection() as conn:
        row = (await conn.rows("SELECT * FROM device_operations WHERE id = ?", (operation_id,)))[0]
        old, new = json.loads(row["old_credentials"]), json.loads(row["new_credentials"])
        assert old == {"panel_email": "email-0", "token": "token-0", "uuid": "uuid-0"}
        assert new["panel_email"] == old["panel_email"]
        assert new["token"] != old["token"]
        assert new["uuid"] != old["uuid"]
        assert len(await conn.rows("SELECT * FROM device_identity_claims")) == 5
        states = await conn.rows("SELECT id, state FROM devices ORDER BY id")
        assert [(row[0], row[1]) for row in states] == [
            ("device-0", "resetting"),
            ("device-1", "active"),
        ]
    with pytest.raises(ConflictError, match="recovery"):
        await store.reserve_retirement("alice", "device-1", "delete", ("main",))


@pytest.mark.asyncio
async def test_delete_ownership_and_last_slot(database: Database) -> None:
    await seed(database)
    store = DeviceIntentStore(database)
    with pytest.raises(NotFoundError):
        await store.reserve_retirement("alice", "missing", "delete", ("main",))
    with pytest.raises(NotFoundError):
        await store.reserve_retirement("other", "device-0", "delete", ("main",))
    with pytest.raises(ConflictError, match="final"):
        await store.reserve_retirement("alice", "device-0", "delete", ("main",))
    async with database.connection() as conn:
        assert not await conn.rows("SELECT * FROM device_operations")
        assert (await conn.rows("SELECT state FROM devices"))[0][0] == "active"


@pytest.mark.asyncio
async def test_pending_reset_and_identity_claims_survive_restart(
    database: Database, db_path: Path
) -> None:
    from db import Database

    await seed(database)
    operation_id = await DeviceIntentStore(database).reserve_retirement(
        "alice", "device-0", "reset", ("main", "whitelist")
    )
    await database.close()
    restarted = Database(path=db_path, start_backup=False)
    await restarted.start()
    try:
        async with restarted.connection() as conn:
            operation = await conn.row(
                "SELECT targets FROM device_operations WHERE id = ?", (operation_id,)
            )
            assert operation is not None
            assert json.loads(operation[0]) == ["main", "whitelist"]
            assert len(await conn.rows("SELECT * FROM device_identity_claims")) == 5
            assert (await conn.rows("SELECT state FROM devices"))[0][0] == "resetting"
        with pytest.raises(ConflictError, match="recovery"):
            await DeviceIntentStore(restarted).reserve_create("alice", "new", ("main",))
    finally:
        await restarted.close()
