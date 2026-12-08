from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING

from errors import PanelTooOldError, PanelVersionCheckError

if TYPE_CHECKING:
    from session.client import XUiSession

__all__ = ["check_panel_version"]

_RELEASE = re.compile(
    r"v?(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)
_DEV = re.compile(r"dev\+[0-9a-fA-F]{1,8}")
_MINIMUM = (3, 10, 0)


async def check_panel_version(panel: XUiSession) -> None:
    """Verify a panel before recovery or other application operations."""
    response = await panel.get("panel/api/server/status")
    try:
        payload = response.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        payload = None
    if response.status_code != 200 or not isinstance(payload, dict):
        raise PanelVersionCheckError(f"Panel {panel.name}: could not check 3x-ui version") from None
    obj = payload.get("obj")
    if payload.get("success") is not True or not isinstance(obj, dict):
        raise PanelVersionCheckError(f"Panel {panel.name}: could not check 3x-ui version") from None
    version = obj.get("panelVersion")
    if not isinstance(version, str) or len(version) > 128:
        raise PanelVersionCheckError(f"Panel {panel.name}: invalid 3x-ui version") from None
    if _DEV.fullmatch(version):
        panel.log.warning(
            f"Panel {panel.name}: development build; minimum 3x-ui version cannot be verified"
        )
        return
    match = _RELEASE.fullmatch(version)
    if match is None:
        raise PanelVersionCheckError(f"Panel {panel.name}: invalid 3x-ui version") from None
    release = tuple(int(match.group(index)) for index in (1, 2, 3))
    if release < _MINIMUM or (release == _MINIMUM and match.group(4) is not None):
        raise PanelTooOldError(
            f"Panel {panel.name}: 3x-ui is too old to work properly; version 3.10.0 or newer is required"
        ) from None
