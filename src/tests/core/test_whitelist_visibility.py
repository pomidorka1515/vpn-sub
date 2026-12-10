from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest

from custom_types import BandwidthInfo
from tests.support.config import profile_config, subscription_config
from tests.support.subscriptions import make_subscription
from whitelist import whitelist_configured

if TYPE_CHECKING:
    from config import AppConfig, PanelConfig
    from db import Database

__all__: list[str] = []


def whitelist_panel() -> PanelConfig:
    return {
        "name": "wl", "address": "localhost", "port": 2053, "uri": "", "token": "test",
        "https": False, "whitelist": True, "inbounds_list": [1], "mode": "whitelist",
    }


@pytest.mark.parametrize("panel", [False, True])
@pytest.mark.parametrize("profile", [False, True])
def test_availability_requires_both_panel_and_connections(panel: bool, profile: bool) -> None:
    cfg = subscription_config()
    cfg["3xui"] = {"wl": whitelist_panel()} if panel else {}
    cfg["profiles"] = {"wl": profile_config(whitelist=True)} if profile else {}
    assert whitelist_configured(cfg) is (panel and profile)


def test_empty_inbound_allowlist_is_not_available() -> None:
    panel = whitelist_panel()
    panel["inbounds_list"] = []
    cfg = subscription_config(profiles={"wl": profile_config(whitelist=True)})
    cfg["3xui"] = {"wl": panel}
    assert not whitelist_configured(cfg)
    panel["mode"] = "blacklist"
    assert whitelist_configured(cfg)


@pytest.mark.asyncio
async def test_live_config_and_per_user_history_are_not_startup_flags(
    database: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sub = await make_subscription(database)
    for name in ("alice", "bob"):
        await database.create_user(
            username=name, uuid=f"{name}-id", token=f"{name}-token",
            fingerprint="chrome", displayname=name, wl_limit_gb=5,
        )
    cfg: AppConfig = subscription_config()
    monkeypatch.setattr(sub.res.cfg, "snapshot", lambda: cfg)
    svc = sub.bandwidth_svc
    assert not await svc.show_whitelist("alice")  # A nonzero quota is not stats.
    cfg["3xui"]["wl"] = whitelist_panel()
    assert not await svc.show_whitelist("alice")  # No whitelist profiles.
    cfg["profiles"]["wl"] = profile_config(whitelist=True)
    assert await svc.show_whitelist("alice")
    assert (await sub.business_svc.get_account_info("alice")).show_whitelist
    cfg["3xui"].clear()
    assert not await svc.show_whitelist("alice")
    assert not (await sub.business_svc.get_account_info("alice")).show_whitelist
    assert await svc.show_whitelist("alice", used=1)
    assert await svc.show_whitelist("alice", live=BandwidthInfo(1, 0, 1))
    assert await svc.show_whitelist("alice", live=BandwidthInfo(0, 1, 1))
    # Older than any UI's maximum range, and only one byte: neither gets rounded away.
    await database.add_bandwidth_snapshot("alice", 1, 0, 0, 1, 0)
    assert await svc.show_whitelist("alice")
    assert not await svc.show_whitelist("bob")
    assert (await sub.business_svc.get_account_info("alice", pretty=True)).show_whitelist
    await database.add_bandwidth_snapshot("bob", 1, 1000, 2000, 0, 0)
    assert not await svc.show_whitelist("bob")


@pytest.mark.asyncio
async def test_sse_visibility_changes_with_configuration_and_retained_usage(
    database: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sub = await make_subscription(database)
    await database.create_user(
        username="alice", uuid="id", token="token", fingerprint="chrome", displayname="Alice",
    )
    await database.set_auth_token("alice", "a" * 100)
    sub.update_svc.add_viewer("alice")
    cfg = subscription_config()
    monkeypatch.setattr(sub.res.cfg, "snapshot", lambda: cfg)
    clock = [0.0]
    monkeypatch.setattr("core.services.updates.time", Mock(wraps=time, monotonic=lambda: clock[0]))

    async def visible() -> bool:
        snapshot = await sub.update_svc.snapshot("alice")
        frame = snapshot.authorized_frame("alice", "a" * 100)
        assert frame is not None
        data = json.loads(frame.removeprefix(b"data: "))
        return bool(data["show_whitelist"])

    assert not await visible()
    cfg["3xui"]["wl"] = whitelist_panel()
    cfg["profiles"]["wl"] = profile_config(whitelist=True)
    clock[0] += 2
    assert await visible()
    cfg["profiles"].clear()
    clock[0] += 2
    assert not await visible()
    await database.add_bandwidth_snapshot("alice", int(time.time()) - 100 * 86400, 0, 0, 0, 1)
    clock[0] += 2
    assert await visible()
