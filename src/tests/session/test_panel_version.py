from __future__ import annotations

import pytest

from app_runtime.panel_version import check_panel_version
from errors import PanelTooOldError, PanelVersionCheckError
from session import FakePanelTransport, PanelResponse, XUiSession

__all__: list[str] = []


def panel_for(response: PanelResponse) -> XUiSession:
    return XUiSession(
        name="test-panel",
        address="127.0.0.1",
        port=2053,
        uri="secret",
        api_token="private-token",
        transport=FakePanelTransport(response),
        health_check_interval=3600,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["3.10.0", "v3.10.0", "3.10.1", "3.12.0", "4.0.0", "3.10.0+build"])
async def test_supported_versions(version: str) -> None:
    panel = panel_for(PanelResponse.from_json({"success": True, "obj": {"panelVersion": version}}))
    await panel.start()
    try:
        await check_panel_version(panel)
    finally:
        await panel.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["2.10.0", "3.9.99", "3.10.0-rc.1"])
async def test_old_versions_fail(version: str) -> None:
    panel = panel_for(PanelResponse.from_json({"success": True, "obj": {"panelVersion": version}}))
    await panel.start()
    try:
        with pytest.raises(PanelTooOldError, match=r"test-panel.*3\.10\.0"):
            await check_panel_version(panel)
    finally:
        await panel.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        PanelResponse(200, b"not json"),
        PanelResponse.from_json({}, 403),
        PanelResponse.from_json({"success": False, "obj": {"panelVersion": "3.10.0"}}),
        PanelResponse.from_json({"success": True, "obj": None}),
        PanelResponse.from_json({"success": True, "obj": {}}),
        PanelResponse.from_json({"success": True, "obj": {"panelVersion": "3.10"}}),
        PanelResponse.from_json({"success": True, "obj": {"panelVersion": "dev+not-a-commit"}}),
        PanelResponse.from_json({"success": True, "obj": {"panelVersion": "1" * 1000}}),
    ],
)
async def test_unverifiable_version_fails(response: PanelResponse) -> None:
    panel = panel_for(response)
    await panel.start()
    try:
        with pytest.raises(PanelVersionCheckError, match="test-panel") as error:
            await check_panel_version(panel)
        assert "private-token" not in str(error.value)
    finally:
        await panel.close()


@pytest.mark.asyncio
async def test_development_build_warns(monkeypatch: pytest.MonkeyPatch) -> None:
    panel = panel_for(
        PanelResponse.from_json({"success": True, "obj": {"panelVersion": "dev+123abcde"}})
    )
    warnings: list[str] = []
    monkeypatch.setattr(panel.log, "warning", warnings.append)
    await panel.start()
    try:
        await check_panel_version(panel)
        assert len(warnings) == 1
        assert "cannot be verified" in warnings[0]
    finally:
        await panel.close()
