"""Property 3: Thay đổi phần trăm theo công thức.

**Validates: Requirements 16.3, 6.3, 6.4, 6.5**

Kỳ vọng tính độc lập theo công thức của design (làm tròn 6 chữ số ``floor(x · 1e6 + 0.5) / 1e6``
viết lại trong test, không dùng ``round6`` của module): ``prev = 0`` hoặc có ``None`` cho ``None``;
``pct_change(x, x) = 0`` với ``x ≠ 0``; kết quả khác 0 cùng dấu với ``cur − prev``.
"""

from __future__ import annotations

import math

from hypothesis import given, settings

from dwh_analytics.dashboard_model import pct_change
from tests.property.strategies_ui import num_or_none


def _expected(cur: float, prev: float) -> float:
    return math.floor((cur - prev) / abs(prev) * 1e6 + 0.5) / 1e6


# Feature: dwh-dashboard-ui, Property 3: Thay đổi phần trăm theo công thức
@settings(max_examples=300)
@given(cur=num_or_none(), prev=num_or_none())
def test_pct_change_formula(cur: float | None, prev: float | None) -> None:
    out = pct_change(cur, prev)
    if cur is None or prev is None or prev == 0:
        assert out is None
    else:
        assert out == _expected(cur, prev)
        if out != 0:
            assert (out > 0) == (cur - prev > 0)
            assert cur != prev

    # Cùng giá trị khác 0 -> 0.
    for x in (cur, prev):
        if x is not None and x != 0:
            assert pct_change(x, x) == 0
