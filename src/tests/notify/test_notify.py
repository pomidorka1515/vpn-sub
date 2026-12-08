from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Unpack
from unittest.mock import Mock

import pytest

from notify import Kind, Notifier, account_key, classify, restored, split_key
from notify.events import Notice

if TYPE_CHECKING:
    from custom_types import UserRecord
    from db import Database
    from tests.support.contracts import UserRecordOverrides

__all__: list[str] = []

TEXTS = {
    "en": {
        "warning_expiry_soon": "{days} days",
        "warning_expired": "expired",
        "warning_traffic_soon": "{used_gb}/{limit_gb} {percent}",
        "warning_traffic_exhausted": "off {limit_gb}",
        "warning_whitelist_soon": "wl {used_gb}/{limit_gb} {percent}",
        "warning_whitelist_exhausted": "wl off {limit_gb}",
        "warning_restored": "back",
        "warning_whitelist_restored": "wl back",
    },
    "ru": {"warning_expired": "истекла"},
}


def _state(**overrides: Unpack[UserRecordOverrides]) -> UserRecord:
    row: UserRecord = {
        "account_id": "alice-account",
        "device_limit": 1,
        "username": "alice",
        "uuid": "u",
        "token": "t",
        "auth_token": None,
        "auth_token_expires_at": None,
        "fingerprint": "chrome",
        "displayname": "Alice",
        "enabled": 1,
        "enabled_time": 1,
        "enabled_wl": 1,
        "admin_disabled": 0,
        "admin_disabled_wl": 0,
        "expires_at": 0,
        "bw_limit_gb": 0,
        "bw_used": 0,
        "wl_limit_gb": 0,
        "wl_used": 0,
        "ext_username": None,
        "ext_password_hash": None,
        "created_at": 0,
    }
    row.update(overrides)
    return row


def _kinds(state: UserRecord, now: int = 1_000_000) -> tuple[Kind, ...]:
    return tuple(notice.kind for notice in classify(state, now))


@pytest.mark.asyncio
async def test_unlimited_never_warns() -> None:
    assert classify(_state(), 1_000_000) == ()


@pytest.mark.asyncio
async def test_expiry_buckets_are_separate() -> None:
    now = 1_000_000
    three = classify(_state(expires_at=now + 3 * 86400 + 10), now)
    two = classify(_state(expires_at=now + 2 * 86400 + 10), now)
    assert three[0].kind is Kind.EXPIRY_SOON
    assert three[0].bucket == "3"
    assert two[0].bucket == "2"
    assert three[0].marker != two[0].marker


@pytest.mark.asyncio
async def test_expiry_does_not_warn_four_days_out() -> None:
    now = 1_000_000
    assert classify(_state(expires_at=now + 4 * 86400), now) == ()


@pytest.mark.asyncio
async def test_expired_only_while_still_enabled() -> None:
    now = 1_000_000
    assert _kinds(_state(expires_at=now - 1)) == (Kind.EXPIRED,)
    assert classify(_state(expires_at=now - 1, enabled_time=0), now) == ()


@pytest.mark.asyncio
async def test_traffic_80_then_95_then_exhausted() -> None:
    limit = 10
    now = 1_000_000
    soon = classify(_state(bw_limit_gb=limit, bw_used=int(limit * 10**9 * 0.81)), now)
    later = classify(_state(bw_limit_gb=limit, bw_used=int(limit * 10**9 * 0.96)), now)
    done = classify(_state(bw_limit_gb=limit, bw_used=limit * 10**9 + 1), now)
    assert soon[0].bucket == "80"
    assert later[0].bucket == "95"
    assert done[0].kind is Kind.TRAFFIC_EXHAUSTED
    assert "traffic_soon" in done[0].clears
    # 9.6 GB must not render as 10/10
    assert soon[0].fields["used_gb"] == 8
    assert later[0].fields["used_gb"] == 9


@pytest.mark.asyncio
async def test_whitelist_is_independent_of_main() -> None:
    state = _state(
        bw_limit_gb=10,
        bw_used=1,
        wl_limit_gb=2,
        wl_used=2 * 10**9 + 1,
    )
    assert _kinds(state) == (Kind.WHITELIST_EXHAUSTED,)


@pytest.mark.parametrize("used", [10**9 - 1, 10**9, 10**9 + 1])
def test_quota_boundary_for_both_sides(used: int) -> None:
    state = _state(bw_limit_gb=1, bw_used=used, wl_limit_gb=1, wl_used=used)
    expected = (
        (Kind.WHITELIST_SOON, Kind.TRAFFIC_SOON)
        if used < 10**9
        else (Kind.WHITELIST_EXHAUSTED, Kind.TRAFFIC_EXHAUSTED)
    )
    assert _kinds(state) == expected


@pytest.mark.asyncio
async def test_disabled_main_does_not_repeat_near_limit() -> None:
    state = _state(enabled=0, bw_limit_gb=10, bw_used=int(9.6 * 10**9))
    assert classify(state, 1_000_000) == ()


class _Sink:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.sent: list[tuple[int, str]] = []

    async def __call__(self, tgid: int, text: str) -> None:
        if self.fail:
            raise RuntimeError("blocked") from None
        self.sent.append((tgid, text))


async def _language(lang: str) -> str:
    return lang


def _notifier(sink: _Sink, lang: str = "en") -> Notifier:
    return Notifier(texts=TEXTS, send=sink, language=lambda _tgid: _language(lang))


@pytest.mark.asyncio
async def test_send_failure_does_not_mark(database: Database) -> None:
    sink = _Sink(fail=True)
    notifier = _notifier(sink)
    seen: set[str] = set()
    now = int(time.time())
    notice = classify(_state(expires_at=now - 1), now)[0]
    assert (await notifier.deliver("alice", 7, notice, seen)) is False
    assert seen == set()
    assert not (await database.notification_seen(account_key("alice", notice.marker), ""))


@pytest.mark.asyncio
async def test_second_call_is_a_no_op() -> None:
    sink = _Sink()
    notifier = _notifier(sink)
    notice = Notice(Kind.EXPIRED, "1", {})
    seen = {account_key("alice", notice.marker)}
    assert (await notifier.deliver("alice", 7, notice, seen)) is False
    assert sink.sent == []


@pytest.mark.asyncio
async def test_missing_key_and_bad_format_are_not_sent() -> None:
    sink = _Sink()
    missing = Notice(Kind.RESTORED, "1", {}, clears=("expired",))
    seen = {"alice:expired:1"}
    empty = Notifier(texts={"en": {}}, send=sink, language=lambda _tgid: _language("en"))
    assert (await empty.deliver("alice", 7, missing, seen)) is False
    broken = Notifier(
        texts={"en": {"warning_restored": "back {missing} extra"}},  # ruff: ignore[missing-f-string-syntax]
        send=sink,
        language=lambda _tgid: _language("en"),
    )
    again = {"alice:expired:1"}
    assert (await broken.deliver("alice", 7, missing, again)) is False
    assert sink.sent == []
    assert seen == {"alice:expired:1"}
    assert again == {"alice:expired:1"}


@pytest.mark.asyncio
async def test_partial_language_falls_back_per_key_and_selected_wins() -> None:
    sink = _Sink()
    notifier = _notifier(sink, "ru")
    assert await notifier.deliver("alice", 7, Notice(Kind.EXPIRED, "1", {}), set())
    assert await notifier.deliver(
        "bob",
        8,
        Notice(
            Kind.TRAFFIC_SOON,
            "80",
            {
                "used_gb": 8,
                "limit_gb": 10,
                "percent": 80,
            },
        ),
        set(),
    )
    assert sink.sent == [(7, "истекла"), (8, "8/10 80")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("recovery", "terminal", "threshold", "unrelated"),
    [
        (restored(main=True)[0], "traffic_exhausted", "traffic_soon", "expired"),
        (restored(time=True)[0], "expired", "expiry_soon", "traffic_exhausted"),
        (restored(whitelist=True)[0], "whitelist_exhausted", "whitelist_soon", "traffic_exhausted"),
    ],
)
async def test_recovery_requires_matching_terminal(
    recovery: Notice, terminal: str, threshold: str, unrelated: str
) -> None:
    sink = _Sink()
    notifier = _notifier(sink)
    seen = {f"alice:{threshold}:80", f"alice:{unrelated}:1"}
    assert not await notifier.deliver("alice", 7, recovery, seen)
    seen.add(f"alice:{terminal}:1")
    assert await notifier.deliver("alice", 7, recovery, seen)
    assert f"alice:{terminal}:1" not in seen
    assert f"alice:{threshold}:80" not in seen
    assert f"alice:{unrelated}:1" in seen


@pytest.mark.asyncio
async def test_template_diagnostics_are_rate_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    warning = Mock()
    monkeypatch.setattr("notify.notifier._diagnostics.warning", warning)
    sink = _Sink()
    notifier = Notifier(texts={}, send=sink, language=lambda _tgid: _language("en"))
    notice = Notice(Kind.EXPIRED, "1", {})
    seen: set[str] = set()
    assert not await notifier.deliver("alice", 7, notice, seen)
    assert not await notifier.deliver("alice", 7, notice, seen)
    assert warning.call_count == 1
    assert not seen


@pytest.mark.asyncio
@pytest.mark.parametrize("stall", ["language", "send"])
async def test_other_accounts_progress_and_timeout_does_not_mark(stall: str) -> None:
    started = asyncio.Event()
    cancelled = asyncio.Event()
    sent: list[int] = []

    async def wait() -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async def language(tgid: int) -> str:
        if tgid == 1 and stall == "language":
            await wait()
        return "en"

    async def send(tgid: int, _text: str) -> None:
        if tgid == 1 and stall == "send":
            await wait()
        sent.append(tgid)

    notifier = Notifier(texts=TEXTS, send=send, language=language, timeout=0.1)
    notice = Notice(Kind.EXPIRED, "1", {})
    seen: set[str] = set()
    async with asyncio.TaskGroup() as group:
        alice = group.create_task(notifier.deliver("alice", 1, notice, seen))
        await started.wait()
        assert await notifier.deliver("bob", 2, notice, seen)
    assert not alice.result()
    assert cancelled.is_set()
    assert seen == {"bob:expired:1"}
    assert sent == [2]


@pytest.mark.asyncio
async def test_delivery_concurrency_is_bounded_and_cancellation_releases_slot() -> None:
    active = 0
    peak = 0
    started = asyncio.Event()
    release = asyncio.Event()

    async def send(_tgid: int, _text: str) -> None:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        started.set()
        try:
            await release.wait()
        finally:
            active -= 1

    notifier = Notifier(texts=TEXTS, send=send, language=lambda _: _language("en"), concurrency=2)
    notice = Notice(Kind.EXPIRED, "1", {})
    seen: set[str] = set()
    async with asyncio.TaskGroup() as group:
        first = group.create_task(notifier.deliver("alice", 1, notice, seen))
        await started.wait()
        group.create_task(notifier.deliver("bob", 2, notice, seen))
        await asyncio.sleep(0.01)
        group.create_task(notifier.deliver("carol", 3, notice, seen))
        await asyncio.sleep(0.01)
        assert peak == 2
        first.cancel()
        await asyncio.sleep(0.01)
        assert active == 2
        release.set()
    assert first.cancelled()
    assert seen == {"bob:expired:1", "carol:expired:1"}


@pytest.mark.asyncio
async def test_recovery_requires_a_prior_episode() -> None:
    sink = _Sink()
    notifier = _notifier(sink)
    notice = restored(main=True)[0]
    seen: set[str] = set()
    assert (await notifier.deliver("alice", 7, notice, seen)) is False
    seen.add(account_key("alice", "traffic_exhausted:1"))
    assert (await notifier.deliver("alice", 7, notice, seen)) is True
    assert sink.sent == [(7, "back")]
    assert account_key("alice", "traffic_exhausted:1") not in seen
    assert account_key("alice", notice.marker) in seen


@pytest.mark.asyncio
async def test_second_outage_can_announce_recovery_again() -> None:
    sink = _Sink()
    notifier = _notifier(sink)
    outage = Notice(Kind.TRAFFIC_EXHAUSTED, "1", {"limit_gb": 1}, clears=("traffic_soon",))
    recovery = restored(main=True)[0]
    seen: set[str] = set()

    assert (await notifier.deliver("alice", 7, outage, seen)) is True
    assert (await notifier.deliver("alice", 7, recovery, seen)) is True
    assert (await notifier.deliver("alice", 7, outage, seen)) is True
    assert (await notifier.deliver("alice", 7, recovery, seen)) is True
    assert [text for _tgid, text in sink.sent] == ["off 1", "back", "off 1", "back"]


@pytest.mark.asyncio
async def test_prefix_username_does_not_inherit_markers() -> None:
    sink = _Sink()
    notifier = _notifier(sink)
    notice = Notice(Kind.EXPIRED, "1", {})
    seen = {account_key("alice", notice.marker)}
    assert split_key(account_key("alice", notice.marker)) == ("alice", notice.marker)
    assert split_key("legacy") is None
    assert (await notifier.deliver("alic", 7, notice, seen)) is True
    assert (await notifier.deliver("alice", 7, notice, seen)) is False
    assert sink.sent == [(7, "expired")]


@pytest.mark.asyncio
async def test_kind_clear_does_not_match_a_longer_kind() -> None:
    sink = _Sink()
    notifier = _notifier(sink)
    notice = Notice(Kind.TRAFFIC_EXHAUSTED, "1", {"limit_gb": 1}, clears=("traffic",))
    seen = {account_key("alice", "traffic_soon:80"), account_key("alice", "traffic:1")}
    assert (await notifier.deliver("alice", 7, notice, seen)) is True
    assert account_key("alice", "traffic_soon:80") in seen
    assert account_key("alice", "traffic:1") not in seen


@pytest.mark.asyncio
async def test_accounts_do_not_share_a_marker() -> None:
    sink = _Sink()
    notifier = _notifier(sink)
    notice = Notice(Kind.EXPIRED, "1", {})
    alice: set[str] = set()
    bob: set[str] = set()
    assert (await notifier.deliver("alice", 7, notice, alice)) is True
    assert (await notifier.deliver("bob", 7, notice, bob)) is True
    assert len(sink.sent) == 2
