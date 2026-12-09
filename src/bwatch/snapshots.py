from __future__ import annotations

import json
import time
from dataclasses import asdict
from typing import TYPE_CHECKING, cast

from custom_types import BandwidthInfo
from db.state import snapshot_delta
from errors import PanelUnavailableError
from sysutil import SysUtil

from ._base import WatchJobs

if TYPE_CHECKING:
    from config import JsonDict
    from custom_types import UserRecord
    from db.state import StateSnapshot

__all__: list[str] = ["SnapshotJobs"]


class SnapshotJobs(WatchJobs):
    """Daily bandwidth/state snapshots, baselines, and retention."""

    _SNAPSHOT_CHUNK_SIZE = 500

    @staticmethod
    def _daily_snapshot_delta(
        current: BandwidthInfo | None,
        last: BandwidthInfo | None,
        pending: BandwidthInfo | None = None,
    ) -> tuple[int, int, BandwidthInfo | None, BandwidthInfo | None]:
        """Return daily deltas, the baseline, and unconfirmed reset evidence.

        Require two nondecreasing low readings to confirm a reset. Keep the old
        baseline for a single bad reading, but count post-reset traffic once
        confirmed, including traffic present in the first low reading.
        """
        return snapshot_delta(current, last, pending)

    async def _load_snapshot_baselines(self, states: list[UserRecord]) -> bool:
        raw = await self.db.get_metadata("watcher_snapshot_baselines")
        if raw is None:
            return False
        saved = json.loads(raw)
        accounts = {state["account_id"] for state in states}
        identities = {
            (d["username"], d["uuid"])
            for d in await self.db.list_usage_devices(include_pending=True)
            if d["account_id"] in accounts
        }
        self.snap_mem, self.snap_wl_mem = {}, {}
        self._snap_reset_mem, self._snap_reset_wl_mem = {}, {}
        # Aggregate baselines cannot recover independent panel reset domains.
        if saved.get("version") != 2:
            return False
        records = cast(dict[str, list[tuple[str, str, str, int, int, int]]], saved["counters"])
        for kind, target in (
            ("main", self.snap_mem),
            ("whitelist", self.snap_wl_mem),
            ("main_reset", self._snap_reset_mem),
            ("whitelist_reset", self._snap_reset_wl_mem),
        ):
            for panel, name, uuid, up, down, total in records.get(kind, []):
                if (name, uuid) in identities:
                    target[panel, name, uuid] = BandwidthInfo(up, down, total)
        return True

    async def _traffic(
        self,
        states: list[UserRecord],
    ) -> tuple[
        dict[str, dict[tuple[str, str], BandwidthInfo]],
        dict[str, dict[tuple[str, str], BandwidthInfo]],
    ]:
        # Daily samples are all-or-nothing across both traffic classes. A failed
        # read must leave rows and baselines untouched for the scheduled retry.
        devices = await self.db.list_usage_devices()
        known = {d["panel_email"]: d["uuid"] for d in devices}
        owners = {d["panel_email"]: (d["username"], d["uuid"]) for d in devices}
        main = (
            await self.sub.bandwidth_svc.panel_traffic(
                work="background", require_complete=True, known=known
            )
            if any(s["bw_limit_gb"] for s in states)
            else {}
        )
        wl = (
            await self.sub.bandwidth_svc.panel_traffic(
                whitelist=True,
                work="background",
                require_complete=True,
                known=known,
            )
            if any(s["wl_limit_gb"] for s in states)
            else {}
        )

        def attributed(
            values: dict[str, dict[str, BandwidthInfo]],
        ) -> dict[str, dict[tuple[str, str], BandwidthInfo]]:
            return {
                panel: {owners[email]: value for email, value in rows.items() if email in owners}
                for panel, rows in values.items()
            }

        return attributed(main), attributed(wl)

    async def record_daily_snapshot(self) -> None:
        async def operation() -> None:
            sampled_at = int(time.time())
            states = [
                s
                for s in await self.sub.user_svc.list_user_states()
                if s["bw_limit_gb"] or s["wl_limit_gb"]
            ]
            try:
                main, wl = await self._traffic(states)
            except Exception as exc:
                if states:
                    self._failure = {
                        "ts": int(time.time()),
                        "failed": len(states),
                        "eligible": len(states),
                    }
                    await self.db.set_metadata(
                        "daily_bw_snapshot_failures",
                        f"{self._failure['ts']}:{len(states)}:{len(states)}",
                    )
                    raise PanelUnavailableError(
                        f"Daily bandwidth snapshot failed for {len(states)}/{len(states)} eligible user(s)",
                    ) from exc
                raise exc from None

            async def commit() -> None:
                old_by_name = {state["username"]: state for state in states}
                names = list(old_by_name)
                for offset in range(0, len(names), self._SNAPSHOT_CHUNK_SIZE):
                    chunk_names = names[offset : offset + self._SNAPSHOT_CHUNK_SIZE]

                    async def commit_chunk(chunk_names: list[str] = chunk_names) -> None:
                        # Validate under this chunk's locks. This replaces the
                        # isuser()/get_user_state() pair for every user.
                        chunk_states = await self.db.list_sweep_users_for(chunk_names)
                        # Other accounts may settle a retiring device between
                        # chunks. Reload the shared document under these locks;
                        # never overwrite their history checkpoint with our copy.
                        await self._load_snapshot_baselines(
                            await self.sub.user_svc.list_user_states()
                        )
                        raw_chunk = await self.db.get_metadata("watcher_snapshot_baselines")
                        saved_baselines = raw_chunk
                        chunk_saved = json.loads(raw_chunk or "{}")
                        times = {
                            tuple(record[:4]): int(record[4])
                            for record in cast(
                                list[tuple[str, str, str, str, int]],
                                chunk_saved.get("sample_times", []),
                            )
                        }
                        next_main, next_wl = dict(self.snap_mem), dict(self.snap_wl_mem)
                        reset_main, reset_wl = (
                            dict(self._snap_reset_mem),
                            dict(self._snap_reset_wl_mem),
                        )
                        identities = {
                            (d["username"], d["uuid"])
                            for d in await self.db.list_usage_devices(include_pending=True)
                        }
                        current_identities = {
                            (d["username"], d["uuid"]) for d in await self.db.list_usage_devices()
                        }
                        rows: list[tuple[str, int, int, int, int, int]] = []
                        starts: dict[str, int | None] = {}
                        for state in chunk_states:
                            old = old_by_name[state["username"]]
                            if state["account_id"] != old["account_id"]:
                                continue
                            name = state["username"]
                            deltas: list[int] = []
                            interval_starts: set[int | None] = set()
                            for kind, limit, values, baseline_values, resets in (
                                (
                                    "main",
                                    state["bw_limit_gb"] and old["bw_limit_gb"],
                                    main,
                                    next_main,
                                    reset_main,
                                ),
                                (
                                    "whitelist",
                                    state["wl_limit_gb"] and old["wl_limit_gb"],
                                    wl,
                                    next_wl,
                                    reset_wl,
                                ),
                            ):
                                up = down = 0
                                keys = {
                                    key
                                    for key in baseline_values.keys() | resets.keys()
                                    if key[1] == name
                                } | {
                                    (panel, owner, uuid)
                                    for panel, readings in values.items()
                                    for owner, uuid in readings
                                    if owner == name
                                }
                                for key in keys:
                                    time_key = (kind, *key)
                                    if (name, key[2]) in identities and (
                                        name,
                                        key[2],
                                    ) not in current_identities:
                                        continue
                                    if not limit or (name, key[2]) not in current_identities:
                                        baseline_values.pop(key, None)
                                        resets.pop(key, None)
                                        times.pop(time_key, None)
                                        continue
                                    current = values.get(key[0], {}).get((name, key[2]))
                                    previous = baseline_values.get(key)
                                    uncertain = (
                                        current is None
                                        or previous is None
                                        or key in resets
                                        or current.upload < previous.upload
                                        or current.download < previous.download
                                    )
                                    interval_starts.add(None if uncertain else times.get(time_key))
                                    delta_up, delta_down, baseline, pending = (
                                        self._daily_snapshot_delta(
                                            current,
                                            previous,
                                            resets.get(key),
                                        )
                                    )
                                    up += delta_up
                                    down += delta_down
                                    if baseline is not None:
                                        baseline_values[key] = baseline
                                        times[time_key] = sampled_at
                                    if pending is None:
                                        resets.pop(key, None)
                                    else:
                                        resets[key] = pending
                                deltas.extend((up, down))
                            rows.append(
                                (name, sampled_at, deltas[0], deltas[1], deltas[2], deltas[3])
                            )
                            start = (
                                next(iter(interval_starts)) if len(interval_starts) == 1 else None
                            )
                            starts[name] = (
                                start if start is not None and start <= sampled_at else None
                            )

                        baselines = json.dumps(
                            {
                                "version": 2,
                                "sample_times": [
                                    [*key, ts]
                                    for key, ts in times.items()
                                    if (key[2], key[3]) in identities
                                ],
                                "counters": {
                                    kind: [
                                        [
                                            *key,
                                            int(value.upload),
                                            int(value.download),
                                            int(value.total),
                                        ]
                                        for key, value in values.items()
                                        if (key[1], key[2]) in identities
                                    ]
                                    for kind, values in (
                                        ("main", next_main),
                                        ("whitelist", next_wl),
                                        ("main_reset", reset_main),
                                        ("whitelist_reset", reset_wl),
                                    )
                                },
                            }
                        )
                        await self.db.add_bandwidth_snapshots(
                            rows,
                            baselines=baselines if baselines != saved_baselines else None,
                            starts=starts,
                            baseline_names=[row[0] for row in rows],
                        )

                    await self.sub.res.coordinator.run(
                        chunk_names,
                        commit_chunk,
                        name="watcher:snapshot",
                    )
                await self._load_snapshot_baselines(await self.sub.user_svc.list_user_states())
                await self.db.delete_metadata("daily_bw_snapshot_failures")
                self._failure = None

            await commit()
            await self.prune_old_bw_snapshots()

        await self._job("daily bandwidth", operation)

    async def record_snap_snapshot(self) -> None:
        async def operation() -> None:
            sampled_at = int(time.time())
            panels: dict[str, JsonDict] = {}
            statuses = await self.sub.panel_svc.statuses(work="background")
            for panel, status in zip(self.sub.panels, statuses, strict=True):
                if status is None:
                    raise PanelUnavailableError(
                        f"state snapshot could not read panel status: {panel.name}",
                    )
                panels[panel.name] = asdict(status.obj)
            data: StateSnapshot = {
                "ts": sampled_at,
                "host": asdict(await self.sub.res.offloads.metrics.run(SysUtil.full_info)),
                "panels": panels,
            }
            await self.db.upsert_state_snapshot(sampled_at, data)
            await self.prune_old_snap_snapshots()

        await self._job("daily state", operation)

    async def prune_old_bw_snapshots(self) -> None:
        retention = int(await self.db.get_metadata("bw_retention_days", "30") or 30)
        await self.db.prune_bandwidth_snapshots(int(time.time()) - retention * 86400)

    async def prune_old_snap_snapshots(self) -> None:
        retention = int(await self.db.get_metadata("state_retention_days", "30") or 30)
        await self.db.prune_state_snapshots(int(time.time()) - retention * 86400)

    async def _load_failure(self) -> dict[str, int] | None:
        raw = await self.db.get_metadata("daily_bw_snapshot_failures")
        try:
            ts, failed, eligible = (int(v) for v in (raw or "").split(":"))
            return {"ts": ts, "failed": failed, "eligible": eligible}
        except ValueError:
            return None

    def get_daily_snapshot_failure(self) -> dict[str, int] | None:
        return dict(self._failure) if self._failure is not None else None
