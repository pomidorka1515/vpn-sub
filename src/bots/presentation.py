"""Select complete bot templates without partially stripping translated text."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = ["presentation_template"]

_NO_WHITELIST: dict[str, str] = {
    "info_text": (
        "Profile: {username}\nEnabled: {status}\nOnline: {online}\n\n"
        "Total traffic: {total}\nThis month: {monthly}\n↑ {up} / ↓ {down}\n\n"
        "Time remaining: {days}\nFingerprint: {fingerprint}"
    ),
    "chart_text": (
        "Traffic: last {days} days\n\nAll-time\n↑ {upload} / ↓ {download}\n"
        "This month: {used} / {limit} GB ({percent})"
    ),
}


def presentation_template(
    texts: Mapping[str, str], key: Literal["info_text", "chart_text"], show_whitelist: bool,
) -> str:
    if show_whitelist:
        return texts.get(key, "")
    # Older custom language files may not yet have the new localized variants.
    return texts.get(f"{key}_no_whitelist", _NO_WHITELIST[key])
