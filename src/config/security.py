"""Validated, live-reloadable source-only heuristic policy (durations in seconds)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import cast

from errors import ValidationError

__all__: list[str] = ["SOURCE_FRESH_SECONDS", "SecurityPolicy"]

SOURCE_FRESH_SECONDS: int = 120


@dataclass(frozen=True, slots=True)
class SecurityPolicy:
    enabled: bool = True
    poll_seconds: int = 15
    conflict_seconds: int = 180
    initial_ban_seconds: int = 3600
    multiplier: int = 2
    max_ban_seconds: int = 86400
    strike_reset_seconds: int = 2592000

    @classmethod
    def parse(cls, value: object) -> SecurityPolicy:
        if not isinstance(value, Mapping):
            raise ValidationError("anti_sharing must be an object") from None
        value = cast(Mapping[str, object], value)
        defaults = cls()
        bounds = {
            "poll_seconds": (5, 60, defaults.poll_seconds),
            "conflict_seconds": (SOURCE_FRESH_SECONDS + 1, 86400, defaults.conflict_seconds),
            "initial_ban_seconds": (60, 604800, defaults.initial_ban_seconds),
            "multiplier": (1, 10, defaults.multiplier),
            "max_ban_seconds": (60, 2592000, defaults.max_ban_seconds),
            "strike_reset_seconds": (60, 31536000, defaults.strike_reset_seconds),
        }
        if any(key not in {*bounds, "enabled"} for key in value):
            raise ValidationError("Unknown anti_sharing setting") from None
        enabled = value.get("enabled", True)
        if type(enabled) is not bool:
            raise ValidationError("anti_sharing.enabled must be boolean") from None
        settings: dict[str, int] = {}
        for key, (low, high, default) in bounds.items():
            item = value.get(key, default)
            if type(item) is not int or not low <= item <= high:
                raise ValidationError(f"anti_sharing.{key} must be an integer from {low} to {high}") from None
            settings[key] = item
        result = cls(enabled=enabled, **settings)
        if (result.conflict_seconds < 2 * result.poll_seconds
                or result.max_ban_seconds < result.initial_ban_seconds
                or result.strike_reset_seconds < result.max_ban_seconds):
            raise ValidationError("anti_sharing requires conflict >= 2 polls and initial ban <= cap <= strike reset") from None
        return result

    def ban_seconds(self, strikes: int) -> int:
        duration = self.initial_ban_seconds
        if self.multiplier == 1:
            return duration
        # At most 22 iterations with the validated bounds, even at SQLite's max strike.
        for _ in range(max(0, strikes - 1)):
            duration = min(duration * self.multiplier, self.max_ban_seconds)
            if duration == self.max_ban_seconds:
                break
        return duration
