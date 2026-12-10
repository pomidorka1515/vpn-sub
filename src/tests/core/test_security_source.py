from __future__ import annotations

import traceback

import pytest

from core.services.security_source import parse_node_conflicts

__all__: list[str] = []


def test_union_is_per_slot_and_normalizes_across_panels() -> None:
    payloads: list[object] = [
        {"success": True, "obj": {"node-a": {
            "alice": [{"ip": "8.8.8.8", "timestamp": 1000}],
            "bob": [{"ip": "8.8.8.8", "timestamp": 1000}],
        }}},
        {"success": True, "obj": {"node-b": {
            "alice": [
                {"ip": "::ffff:8.8.8.8", "timestamp": 1000},
                {"ip": "2001:4860:4860::8888", "timestamp": 880},
            ],
        }}},
    ]
    conflicts, stale = parse_node_conflicts(payloads, {"alice", "bob", "carol"}, now=1000)
    assert conflicts == {"alice": True, "bob": False, "carol": False}
    assert not stale
    assert "8.8.8.8" not in repr((conflicts, stale))


def test_freshness_public_addresses_and_ipv6_deduplication() -> None:
    payload: object = {"success": True, "obj": {"node": {"alice": [
        {"ip": "2001:4860:4860:0:0:0:0:8888", "timestamp": 1000},
        {"ip": "2001:4860:4860::8888", "timestamp": 1000},
        {"ip": "1.1.1.1", "timestamp": 879},
        {"ip": "192.168.1.1", "timestamp": 1000},
        {"ip": "224.0.0.1", "timestamp": 1000},
        {"ip": "fec0::1", "timestamp": 1000},
    ]}}}
    assert parse_node_conflicts([payload], {"alice"}, now=1000) == ({"alice": False}, True)


@pytest.mark.parametrize("entry", [
    {"ip": "secret-token", "timestamp": 1000},
    {"ip": "8.8.8.8", "timestamp": 1001},
    {"ip": "8.8.8.8", "timestamp": True},
    {"ip": "8.8.8.8", "timestamp": 0},
    {"ip": "fe80::1%eth0", "timestamp": 1000},
    {"ip": "8.8.8.8"},
    "8.8.8.8",
])
def test_bad_entry_even_for_unselected_email_invalidates_whole_poll(entry: object) -> None:
    payload: object = {"success": True, "obj": {"node": {
        "alice": [{"ip": "8.8.8.8", "timestamp": 1000}, {"ip": "1.1.1.1", "timestamp": 1000}],
        "other": [entry],
    }}}
    with pytest.raises(ValueError, match="Invalid security observation response") as caught:
        parse_node_conflicts([payload], {"alice"}, now=1000)
    rendered = "".join(traceback.format_exception(caught.value))
    assert "secret-token" not in rendered
    assert "8.8.8.8" not in rendered


@pytest.mark.parametrize("payload", [None, {}, {"success": False, "obj": {}},
                                     {"success": True, "obj": None},
                                     {"success": True, "obj": {"node": []}}])
def test_bad_envelope_is_not_an_empty_poll(payload: object) -> None:
    with pytest.raises(ValueError, match="Invalid security observation response"):
        parse_node_conflicts([payload], {"alice"}, now=1000)


def test_bounded_and_empty_sources() -> None:
    with pytest.raises(ValueError, match="Invalid security observation response"):
        parse_node_conflicts([], {"alice"}, now=1000)
    oversized: object = {"success": True, "obj": {"node": {
        "alice": [{"ip": "8.8.8.8", "timestamp": 1000}] * 257,
    }}}
    with pytest.raises(ValueError, match="Invalid security observation response"):
        parse_node_conflicts([oversized], {"alice"}, now=1000)
    assert parse_node_conflicts([{"success": True, "obj": {}}], {"alice"}, now=1000) == ({"alice": False}, False)
