from __future__ import annotations

from dataclasses import asdict

import pytest
from dacite.exceptions import MissingValueError, WrongTypeError

from session.parsing import parse_inbound
from tests.support.panels import make_inbound

__all__: list[str] = []


def test_empty_inbound_null_stats_are_normalized_without_mutating_payload() -> None:
    row: dict[str, object] = asdict(make_inbound(1))
    row["clientStats"] = None

    assert parse_inbound(row).clientStats == []
    assert row["clientStats"] is None


@pytest.mark.parametrize("value", [{}, "", [{}], 0, False])
def test_invalid_stats_remain_rejected(value: object) -> None:
    row: dict[str, object] = asdict(make_inbound(1))
    row["clientStats"] = value

    with pytest.raises((WrongTypeError, MissingValueError)):
        parse_inbound(row)


def test_missing_stats_remain_rejected() -> None:
    row: dict[str, object] = asdict(make_inbound(1))
    del row["clientStats"]

    with pytest.raises(MissingValueError):
        parse_inbound(row)
