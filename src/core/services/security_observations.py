from __future__ import annotations

import time
from ipaddress import ip_address
from itertools import islice
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__: list[str] = ["SecurityObservations"]


class SecurityObservations:
    """Bounded volatile snapshots, never serialized or included in repr/logs.

    A rejected snapshot is unknown coverage, not an empty observation. Consumers
    must apply their own shorter freshness policy; retention is not freshness.
    """

    def __init__(self) -> None:
        self._snapshots: dict[str, tuple[float, float, frozenset[str]]] = {}

    def put(self, key: str, addresses: Iterable[str]) -> bool:
        self.prune()
        if not key or len(key) > 128:
            return False
        values = list(islice(addresses, 33))
        if len(values) > 32:
            self._snapshots.pop(key, None)
            return False
        try:
            if any(len(value) > 45 or "%" in value for value in values):
                raise ValueError("Invalid address")
            normalized = frozenset(str(ip_address(value)) for value in values)
        except ValueError:
            self._snapshots.pop(key, None)
            return False
        if key not in self._snapshots and len(self._snapshots) >= 1024:
            return False
        self._snapshots[key] = (time.monotonic(), time.time(), normalized)
        return True

    def get(self, key: str) -> frozenset[str] | None:
        self.prune()
        snapshot = self._snapshots.get(key)
        return snapshot[2] if snapshot is not None else None

    def prune(self) -> None:
        # Hourly maintenance has a one-hour margin before the 24-hour limit.
        cutoff = time.monotonic() - 23 * 3600
        wall_cutoff = time.time() - 23 * 3600
        for key, (observed_at, wall_at, _) in list(self._snapshots.items()):
            # Wall time includes device suspend; monotonic time survives a
            # backwards wall-clock adjustment without extending retention.
            if observed_at <= cutoff or wall_at <= wall_cutoff:
                del self._snapshots[key]

    def clear(self) -> None:
        self._snapshots.clear()
