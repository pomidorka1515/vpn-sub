from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from errors import PanelUnavailableError
from tests.support.panels import FakePanel, make_inbound, make_panel_client, panel_client
from tests.support.users import create_alice

if TYPE_CHECKING:
    from core import Subscription
    from db import Database

__all__: list[str] = []


@pytest.mark.asyncio
async def test_add_users_retains_pending_reconciliation_on_panel_rejection(
    database: Database,
    subscription: Subscription,
) -> None:
    (await create_alice(database, ext_username="alice-login", ext_password_hash="hash"))
    panel = FakePanel(
        inbounds=[make_inbound(1)],
        local=False,
        post_payload={"success": False, "msg": "rejected", "obj": None},
        post_status=201,
    )
    await panel_client(subscription, panel)
    with pytest.raises(PanelUnavailableError, match="reconciliation is partial"):
        (await subscription.business_svc.add_users("alice"))
    assert await database.get_metadata("user_sync_pending:alice") is not None
    assert panel.posts


@pytest.mark.asyncio
async def test_delete_user_retains_pending_recovery_on_panel_rejection(
    database: Database,
    subscription: Subscription,
) -> None:
    (await create_alice(database))
    devices = await database.list_usage_devices()
    assert len(devices) == 1
    device = devices[0]
    panel = FakePanel(
        inbounds=[make_inbound(1)],
        # the client must exist on the panel for the delete to be attempted
        clients=[make_panel_client(device["panel_email"], [1], uuid=device["uuid"])],
        post_payload={"success": False, "msg": "rejected", "obj": None},
    )
    await panel_client(subscription, panel)
    with pytest.raises(PanelUnavailableError, match="pending device recovery"):
        (await subscription.business_svc.delete_user("alice"))
    # DB delete must not run when the panel rejected
    assert await database.user_exists("alice")
    assert await subscription.device_svc.intents.operations("alice")
    assert panel.posts


@pytest.mark.asyncio
async def test_device_reset_retains_pending_recovery_on_panel_rejection(
    database: Database,
    subscription: Subscription,
) -> None:
    (await create_alice(database))
    devices = await database.list_usage_devices()
    assert len(devices) == 1
    device = devices[0]
    panel = FakePanel(
        inbounds=[make_inbound(1)],
        post_payload={"success": False, "msg": "rejected", "obj": None},
        post_status=201,
    )
    await panel_client(subscription, panel)
    panel.clients.append(make_panel_client(device["panel_email"], [1], uuid=device["uuid"]))
    with pytest.raises(PanelUnavailableError):
        await subscription.device_svc.reset_device("alice", device["id"])
    assert await subscription.device_svc.intents.operations("alice")
    assert panel.posts
