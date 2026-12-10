"""Validation of 3x-ui v3.12's timestamped node attribution response.

HTTP success and recent observations cannot establish scanner health or actual
simultaneous connections. The detector separately validates detectable coverage.
"""

from __future__ import annotations

import json
from ipaddress import IPv6Address, ip_address, ip_network
from typing import cast

from config.security import SOURCE_FRESH_SECONDS

__all__: list[str] = ["parse_node_conflicts", "source_coverage"]

_MAX_NODES: int = 256
_MAX_EMAIL_ROWS: int = 100_000
_MAX_ENTRIES: int = 500_000
_MAX_ENTRIES_PER_ROW: int = 256
_MAX_TARGETS: int = 100_000
_MAX_KEY_LENGTH: int = 256


def parse_node_conflicts(
    payloads: list[object], targets: set[str], *, now: int,
) -> tuple[dict[str, bool], bool]:
    """Return per-email conflicts and whether any source entry was stale.

    Input is the complete JSON envelope from each panel's ``clientIpsByGuid``. Untrusted
    input errors always raise the same credential-free exception. The boolean
    results are meaningful only after the caller verifies panel coverage. The
    returned values contain no IP addresses and the function retains none.
    """
    def invalid() -> ValueError:
        return ValueError("Invalid security observation response")

    if type(now) is not int or now < 0 or not payloads or len(payloads) > _MAX_NODES or len(targets) > _MAX_TARGETS:
        raise invalid() from None
    if any(not key or len(key) > _MAX_KEY_LENGTH for key in targets):
        raise invalid() from None
    # Keep IPs only within this call and only for selected emails. Do not stop
    # validating after a conflict: malformed data must make the poll unknown.
    networks: dict[str, tuple[set[str], set[str]]] = {key: (set(), set()) for key in targets}
    row_count = 0
    entry_count = 0
    node_count = 0
    stale = False
    for payload in payloads:
        if not isinstance(payload, dict):
            raise invalid() from None
        envelope = cast(dict[object, object], payload)
        nodes_value = envelope.get("obj")
        if envelope.get("success") is not True or not isinstance(nodes_value, dict):
            raise invalid() from None
        nodes = cast(dict[object, object], nodes_value)
        node_count += len(nodes)
        if node_count > _MAX_NODES:
            raise invalid() from None
        for node, rows in nodes.items():
            if not isinstance(node, str) or not node or len(node) > _MAX_KEY_LENGTH or not isinstance(rows, dict):
                raise invalid() from None
            rows = cast(dict[object, object], rows)
            row_count += len(rows)
            if row_count > _MAX_EMAIL_ROWS:
                raise invalid() from None
            for email, entries in rows.items():
                if not isinstance(email, str) or not email or len(email) > _MAX_KEY_LENGTH or not isinstance(entries, list):
                    raise invalid() from None
                entries = cast(list[object], entries)
                entry_count += len(entries)
                if len(entries) > _MAX_ENTRIES_PER_ROW or entry_count > _MAX_ENTRIES:
                    raise invalid() from None
                for entry in entries:
                    if not isinstance(entry, dict):
                        raise invalid() from None
                    entry = cast(dict[object, object], entry)
                    raw, timestamp = entry.get("ip"), entry.get("timestamp")
                    if not isinstance(raw, str) or not raw or len(raw) > 45 or "%" in raw:
                        raise invalid() from None
                    if type(timestamp) is not int or timestamp <= 0 or timestamp > now:
                        raise invalid() from None
                    try:
                        address = ip_address(raw)
                    except ValueError:
                        raise invalid() from None
                    if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
                        address = address.ipv4_mapped
                    if now - timestamp > SOURCE_FRESH_SECONDS:
                        stale = True
                    elif (
                        address.is_global
                        and not address.is_multicast
                        and not (isinstance(address, IPv6Address) and address.is_site_local)
                        and email in networks
                    ):
                        family = 1 if isinstance(address, IPv6Address) else 0
                        source = str(ip_network(f"{address}/64", strict=False)) if family else str(address)
                        networks[email][family].add(source)
    # One IPv4 network and one IPv6 network may be the same dual-stack device.
    # There is no reliable association in this API, so require two networks of
    # the same family rather than treating a mixed-family pair as a conflict.
    return {email: any(len(family) > 1 for family in values) for email, values in networks.items()}, stale


def source_coverage(payload: object, topology: object, *, now: int) -> tuple[str, ...]:
    """Require fresh attribution per reported/expected node, not empty == offline.

    Node inventory includes transitive nodes in 3x-ui 3.12. Missing GUIDs,
    offline nodes and stale heartbeats are unknown. Empty attribution is unknown
    even on an idle standalone panel: there is no scanner heartbeat in this API.
    Old entries alongside fresh entries are normal in the persisted merge.
    """
    def obj(value: object) -> dict[str, object]:
        if not isinstance(value, dict):
            raise ValueError("Unknown security source coverage") from None
        return cast(dict[str, object], value)

    sources = obj(obj(payload).get("obj"))
    inventory = obj(topology)
    rows = inventory.get("obj")
    if inventory.get("success") is not True or not isinstance(rows, list):
        raise ValueError("Unknown security source coverage") from None
    rows = cast(list[object], rows)
    if len(rows) > _MAX_NODES:
        raise ValueError("Unknown security source coverage") from None
    expected: set[str] = set()
    signature: list[str] = []
    for raw in rows:
        node = obj(raw)
        guid, parent = node.get("guid"), node.get("parentGuid", "")
        enabled = node.get("enable")
        if type(enabled) is not bool or not isinstance(guid, str) or not isinstance(parent, str):
            raise ValueError("Unknown security source coverage") from None
        signature.append(json.dumps({key: node.get(key) for key in (
            "guid", "parentGuid", "enable", "id", "scheme", "address", "port", "basePath", "inboundSyncMode", "inboundTags")}, sort_keys=True))
        if enabled:
            heartbeat = node.get("lastHeartbeat")
            if (not guid or len(guid) > _MAX_KEY_LENGTH or node.get("status") != "online"
                    or type(heartbeat) is not int or not 0 <= now - heartbeat <= SOURCE_FRESH_SECONDS):
                raise ValueError("Unknown security source coverage") from None
            if guid in expected:
                raise ValueError("Unknown security source coverage") from None
            expected.add(guid)
    # A direct node's parent is the local panel, so missing local attribution is
    # detectable too. Transitive parents are already included in the inventory.
    expected.update(
        str(obj(raw)["parentGuid"]) for raw in rows
        if obj(raw).get("enable") is True and obj(raw).get("parentGuid")
    )
    if not sources or not expected <= sources.keys():
        raise ValueError("Unknown security source coverage") from None
    for emails in sources.values():
        fresh = False
        for entries in obj(emails).values():
            if not isinstance(entries, list):
                raise ValueError("Unknown security source coverage") from None
            for entry in cast(list[object], entries):
                timestamp = obj(entry).get("timestamp")
                if type(timestamp) is int and 0 <= now - timestamp <= SOURCE_FRESH_SECONDS:
                    fresh = True
        if not fresh:
            raise ValueError("Unknown security source coverage") from None
    return tuple(sorted([*signature, *sources.keys()]))
