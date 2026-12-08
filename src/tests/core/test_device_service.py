from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, cast

import pytest

from errors import CommittedAuditError, NotFoundError, ValidationError

if TYPE_CHECKING:
    from core import Subscription
    from db import Database

__all__: list[str] = []


async def seed_devices(database: Database) -> None:
    async with database.transaction(immediate=True) as conn:
        for username in ("alice", "bob"):
            await conn.execute(
                "INSERT INTO users(username, account_id, fingerprint, displayname, auth_token) "
                "VALUES (?, ?, 'chrome', ?, ?)",
                (username, f"account-{username}", username, f"session-{username}"),
            )
            await conn.execute(
                "INSERT INTO devices(id, account_id, label, panel_email, token, uuid, "
                "created_at, updated_at) VALUES (?, ?, 'Phone', ?, ?, ?, 1, 1)",
                (
                    f"device-{username}",
                    f"account-{username}",
                    f"panel-{username}",
                    f"secret-token-{username}",
                    f"secret-uuid-{username}",
                ),
            )


@pytest.mark.asyncio
async def test_device_list_and_rename_enforce_ownership_without_leaking_credentials(
    database: Database, subscription: Subscription
) -> None:
    await seed_devices(database)
    service = subscription.device_svc
    limit, devices = await service.list_devices("alice")
    assert limit == 1
    assert len(devices) == 1
    assert devices[0]["id"] == "device-alice"
    assert "secret" not in repr(devices)
    assert "panel_email" not in devices[0]
    with pytest.raises(NotFoundError):
        await service.rename_device("alice", "device-bob", "wrong owner")
    with pytest.raises(NotFoundError):
        await service.rename_device("unknown", "device-alice", "wrong owner")
    with pytest.raises(NotFoundError):
        await service.list_devices("unknown")
    await service.rename_device("alice", "device-alice", "Laptop")
    assert (await service.list_devices("alice"))[1][0]["label"] == "Laptop"
    assert (await service.list_devices("bob"))[1][0]["label"] == "Phone"
    async with database.connection() as conn:
        assert (await conn.rows("SELECT auth_token FROM users WHERE username = 'alice'"))[0][0] == (
            "session-alice"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["", "   ", "x" * 129, "a\nb", "a\x7fb"])
async def test_invalid_device_names_are_rejected(
    database: Database, subscription: Subscription, label: str
) -> None:
    await seed_devices(database)
    with pytest.raises(ValidationError):
        await subscription.device_svc.rename_device("alice", "device-alice", label)
    assert (await subscription.device_svc.list_devices("alice"))[1][0]["label"] == "Phone"


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [-1, 2**63, True, 1.5, "1"])
async def test_invalid_limits_are_rejected(
    database: Database, subscription: Subscription, value: object
) -> None:
    await seed_devices(database)
    with pytest.raises(ValidationError):
        await subscription.device_svc.set_device_limit("alice", cast(int, value))
    assert (await subscription.device_svc.list_devices("alice"))[0] == 1


@pytest.mark.asyncio
async def test_limit_boundaries_and_concurrent_operations(
    database: Database, subscription: Subscription
) -> None:
    await seed_devices(database)
    service = subscription.device_svc
    await service.set_device_limit("alice", 0)
    assert (await service.list_devices("alice"))[0] == 0
    await service.set_device_limit("alice", 2**63 - 1)
    assert (await service.list_devices("alice"))[0] == 2**63 - 1
    await asyncio.gather(
        service.set_device_limit("alice", 1),
        service.rename_device("alice", "device-alice", "Tablet"),
    )
    limit, devices = await service.list_devices("alice")
    assert (limit, devices[0]["label"]) == (1, "Tablet")
    with pytest.raises(NotFoundError):
        await service.set_device_limit("unknown", 1)


@pytest.mark.asyncio
async def test_audit_failure_reports_committed_rename(
    database: Database, subscription: Subscription, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed_devices(database)

    async def fail(**_kwargs: object) -> None:
        raise OSError("audit unavailable")

    monkeypatch.setattr(subscription.audit_svc, "audit", fail)
    with pytest.raises(CommittedAuditError):
        await subscription.device_svc.rename_device("alice", "device-alice", "Tablet")
    assert (await subscription.device_svc.list_devices("alice"))[1][0]["label"] == "Tablet"
