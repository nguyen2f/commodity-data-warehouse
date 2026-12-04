"""Property test cho ``dashboard_model.shares`` (design Property 8, Req 16.8, 8.2, 9.2, 9.3).

Danh sách số hữu hạn (gồm số âm, 0, số nguyên, danh sách rỗng). Kỳ vọng tính độc lập: tổng phần dương
cộng theo thứ tự; tổng dương -> mỗi phần tử bằng ``round6(max(v, 0) / tổng)``, phần tử của giá trị
không dương bằng 0, tổng các phần tử lệch 1 không quá ``len · 1e-6``; tổng không dương -> toàn ``None``.
Cùng độ dài với đầu vào trong mọi trường hợp.
"""

# Feature: dwh-dashboard-ui, Property 8: Tỷ trọng

from __future__ import annotations

import math

from hypothesis import example, given, settings
from hypothesis import strategies as st

from dwh_analytics.dashboard_model import shares
from tests.property.strategies_hd import finite_floats

_value = st.one_of(
    st.sampled_from((0.0, -0.0, 1.0, -1.0, 0.5, 1e-6, 1e12, -1e12)),
    st.integers(min_value=-10**9, max_value=10**9),
    finite_floats(),
)


def _round6(x: float) -> float:
    return math.floor(x * 1e6 + 0.5) / 1e6


@settings(max_examples=300)
@given(values=st.lists(_value, max_size=12))
@example(values=[])
@example(values=[0, 0])
@example(values=[-5.0, 0.0])
@example(values=[1, 0])
@example(values=[0, 1])
@example(values=[1, 1, 1])
@example(values=[1e12, 1e-6])
def test_shares(values: list[float]) -> None:
    """**Validates: Requirements 16.8, 8.2, 9.2, 9.3**"""
    got = shares(values)

    assert len(got) == len(values)
    total = 0.0
    for v in values:
        total += max(float(v), 0.0)
    if not total > 0:
        assert got == [None] * len(values), (values, got)
        return
    for v, s in zip(values, got):
        assert s == _round6(max(float(v), 0.0) / total), (values, got)
        if v <= 0:
            assert s == 0
        assert 0 <= s <= 1
    assert abs(sum(got) - 1) <= len(values) * 1e-6, (values, got)


def test_shares_buy_sell_examples() -> None:
    """**Validates: Requirements 9.2, 9.3**"""
    assert shares([3, 1]) == [0.75, 0.25]
    assert shares([1, 2]) == [0.333333, 0.666667]
    assert shares([0, 0]) == [None, None]
    assert shares([-1, -2]) == [None, None]
    assert shares([]) == []
