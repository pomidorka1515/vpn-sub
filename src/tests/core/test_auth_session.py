from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from core import Subscription
    from db import Database

__all__: list[str] = []


@pytest.mark.asyncio
async def test_device_reset_preserves_auth_session(
    database: Database,
    subscription: Subscription,
) -> None:
    await subscription.business_svc.add_new_user("alice", "Alice")
    (await database.set_auth_token("alice", "b" * 100))
    _, devices = await subscription.device_svc.list_devices("alice")
    assert len(devices) == 1
    old_link = await subscription.device_svc.get_link("alice", devices[0]["id"])
    await subscription.device_svc.reset_device("alice", devices[0]["id"])
    assert await subscription.device_svc.get_link("alice", devices[0]["id"]) != old_link
    record = await database.get_user("alice")
    assert record is not None
    assert record["auth_token"] == "b" * 100
    assert (await subscription.user_svc.auth_token_to_user("b" * 100)) == "alice"
