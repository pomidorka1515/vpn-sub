"""Shared, live whitelist presentation policy (not an access-control rule)."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from config import AppConfig

__all__ = ["whitelist_configured"]


def whitelist_configured(cfg: AppConfig) -> bool:
    """Both a dedicated panel and published whitelist connections are needed."""
    return any(
        panel["whitelist"] and (panel["mode"] == "blacklist" or panel["inbounds_list"])
        for panel in cfg["3xui"].values()
    ) and any(
        profile["whitelist"] for profile in cfg["profiles"].values()
    )
