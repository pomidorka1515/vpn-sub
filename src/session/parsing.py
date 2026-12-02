"""Normalize panel API representations before validating inbound fields."""

from __future__ import annotations

from typing import TYPE_CHECKING

from dacite import from_dict

from custom_types import Inbound

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = ["parse_inbound"]


def parse_inbound(row: Mapping[str, object]) -> Inbound:
    """Accept 3x-ui's null stats for empty inbounds without relaxing validation."""
    data = dict(row)
    if "clientStats" in data and data["clientStats"] is None:
        data["clientStats"] = []
    return from_dict(Inbound, data)
