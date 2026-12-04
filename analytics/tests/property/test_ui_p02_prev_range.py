"""Property 2: Kỳ trước liền kề và cùng độ dài.

**Validates: Requirements 16.2, 6.3**

Kỳ vọng được tính độc lập bằng ``datetime.date`` (không dùng ``key_to_date``/``date_to_key`` của
module): khoảng kết quả có cùng số ngày lịch, ``hi`` là ngày ngay trước ``lo`` của khoảng gốc và
``include_unknown`` sai; đầu vào không phải khoảng đóng hợp lệ cho ``None``.
"""

from __future__ import annotations

from datetime import date, timedelta

from hypothesis import given, settings

from dwh_analytics.dashboard_model import INVALID, Range, prev_range
from tests.property.strategies_ui import ranges


def _d(k: int) -> date:
    return date(k // 10000, k // 100 % 100, k % 100)


# Feature: dwh-dashboard-ui, Property 2: Kỳ trước liền kề và cùng độ dài
@settings(max_examples=300)
@given(r=ranges())
def test_prev_range_adjacent_same_length(r: Range | str) -> None:
    out = prev_range(r)
    if r == INVALID or not isinstance(r, Range) or r.lo is None or r.hi is None or r.lo > r.hi:
        assert out is None
        return
    assert isinstance(out, Range)
    assert out.include_unknown is False
    assert isinstance(out.lo, int) and isinstance(out.hi, int)
    lo, hi = _d(r.lo), _d(r.hi)
    plo, phi = _d(out.lo), _d(out.hi)
    assert phi == lo - timedelta(days=1)
    assert (phi - plo).days + 1 == (hi - lo).days + 1
    assert plo <= phi
