"""Property 10: Cửa sổ 30 ngày tại Anchor_Date.

**Validates: Requirements 12.2**
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, timedelta
from typing import Any

from hypothesis import given, settings

from dwh_analytics.kpi_reference import UNKNOWN_KEY, anchor_date, window_30
from tests.property.strategies_p4 import daily_rows


def _day(row: Mapping[str, Any]) -> date:
    """Ngày của dòng (``full_date`` dạng ``date`` hoặc chuỗi ISO); chỉ gọi cho dòng khác ``-1``."""
    full = row["full_date"]
    return full if isinstance(full, date) else date.fromisoformat(full)


def _active(row: Mapping[str, Any]) -> bool:
    return row["order_count"] > 0 or row["trade_row_count"] > 0


# Feature: dwh-phase4-analytics, Property 10: Cửa sổ 30 ngày tại Anchor_Date
@settings(max_examples=100, deadline=None)
@given(rows=daily_rows())
def test_anchor_date_and_window_30(rows: list[dict[str, Any]]) -> None:
    known = [r for r in rows if r["date_key"] != UNKNOWN_KEY]
    active = [r for r in known if _active(r)]

    # Anchor_Date: date_key lớn nhất khác -1 có hoạt động, None khi không có.
    expected_anchor = max((r["date_key"] for r in active), default=None)
    anchor = anchor_date(rows)
    assert anchor == expected_anchor

    window = window_30(rows, anchor)
    if anchor is None:
        assert window == []
        return

    # Cửa sổ tính theo full_date của dòng Anchor_Date: [Anchor_Date - 29 ngày, Anchor_Date].
    end = next(_day(r) for r in known if r["date_key"] == anchor)
    start = end - timedelta(days=29)
    expected = sorted((r for r in known if start <= _day(r) <= end), key=_day)

    assert [id(r) for r in window] == [id(r) for r in expected]
    assert all(r["date_key"] != UNKNOWN_KEY for r in window)
    days = [_day(r) for r in window]
    assert days == sorted(days)
    assert all(start <= d <= end for d in days)
    # Dòng Anchor_Date luôn nằm cuối cửa sổ.
    assert window[-1]["date_key"] == anchor
