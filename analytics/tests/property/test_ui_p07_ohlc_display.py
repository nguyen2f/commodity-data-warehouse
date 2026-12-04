"""Property test cho ``dashboard_model.close_series`` và ``ohlc_direction`` (design Property 7, Req 16.7, 16.9, 11.1, 11.3).

``close_series``: tập dòng OHLC từ ``ohlc_sets`` (gồm ``date_key = -1``, giá NULL, nhiều hợp đồng, ngày
trùng, thứ tự ngẫu nhiên), Range hợp lệ từ ``valid_ranges`` và chỉ số hợp đồng từ ``contract_indices``
(gồm ``None`` và chỉ số không có dòng). Kỳ vọng tính độc lập: lấy các dòng khớp hợp đồng, ``date_key``
khác ``-1`` và nằm trong ``[lo, hi]`` (``None`` = không giới hạn), ``close`` khác ``None``; gom theo
từng ``date_key`` tăng dần, trong cùng ngày giữ thứ tự dòng đầu vào (sắp ổn định). ``contract_idx = None``
-> ``[]``.

``ohlc_direction``: cặp giá (gồm ``None``) -> ``up``/``down``/``flat`` theo so sánh ``close`` với ``open``,
``None`` khi có ``None``.
"""

# Feature: dwh-dashboard-ui, Property 7: Chuỗi giá đóng cửa và chiều giá

from __future__ import annotations

from typing import Any

from hypothesis import example, given, settings
from hypothesis import strategies as st

from dwh_analytics.dashboard_model import Range, close_series, ohlc_direction
from tests.property.strategies_hd import finite_floats
from tests.property.strategies_ui import UNKNOWN_DATE_KEY, contract_indices, ohlc_sets, valid_ranges


def _expected_series(ohlc: list[list[Any]], r: Range, contract_idx: int | None) -> list[list[Any]]:
    if contract_idx is None:
        return []
    kept = [
        row for row in ohlc
        if row[1] == contract_idx
        and row[0] != UNKNOWN_DATE_KEY
        and (r.lo is None or row[0] >= r.lo)
        and (r.hi is None or row[0] <= r.hi)
        and row[5] is not None
    ]
    out: list[list[Any]] = []
    for key in sorted({row[0] for row in kept}):
        out.extend([row[0], row[5]] for row in kept if row[0] == key)
    return out


@settings(max_examples=300)
@given(ohlc=ohlc_sets(), r=valid_ranges(), contract_idx=contract_indices())
def test_close_series_filters_and_sorts(ohlc: list[list[Any]], r: Range, contract_idx: int | None) -> None:
    """**Validates: Requirements 16.7, 11.3**"""
    got = close_series(ohlc, r, contract_idx)

    assert got == _expected_series(ohlc, r, contract_idx), (r, contract_idx, ohlc, got)
    assert all(a[0] <= b[0] for a, b in zip(got, got[1:])), got
    assert all(p[0] != UNKNOWN_DATE_KEY and p[1] is not None for p in got), got


_price = st.one_of(st.none(), st.sampled_from((0.0, 1.0, -1.0, 1e7)), finite_floats(-10**7, 10**7))


@settings(max_examples=300)
@given(open_=_price, close=_price)
@example(open_=None, close=None)
@example(open_=None, close=1.0)
@example(open_=1.0, close=None)
@example(open_=1.0, close=1.0)
@example(open_=0.0, close=-0.0)
@example(open_=1.0, close=2.0)
@example(open_=2.0, close=1.0)
def test_ohlc_direction(open_: float | None, close: float | None) -> None:
    """**Validates: Requirements 16.9, 11.1**"""
    got = ohlc_direction(open_, close)

    if open_ is None or close is None:
        assert got is None
    elif close > open_:
        assert got == "up"
    elif close < open_:
        assert got == "down"
    else:
        assert got == "flat"


def test_ohlc_direction_same_value_both_orders() -> None:
    """**Validates: Requirements 16.9, 11.1**"""
    assert ohlc_direction(5, 5) == "flat"
    assert ohlc_direction(5, 7.5) == "up"
    assert ohlc_direction(7.5, 5) == "down"
