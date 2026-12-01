"""Property 2: Order_To_Trade_Ratio làm tròn đúng và NULL khi không có lệnh khớp.

**Validates: Requirements 5.1, 5.2**
"""

from __future__ import annotations

from decimal import Decimal
from fractions import Fraction

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_analytics.kpi_reference import DwhData, ratio, ref_member_activity, ref_trading_overview
from tests.property.strategies_p4 import dwh_data

_SCALE = 10**6


def _expected_ratio(orders: int, executed: int) -> Decimal | None:
    """Oracle độc lập: ``orders / executed`` làm tròn nửa xa số 0 tới 6 chữ số bằng số nguyên.

    Với số không âm: ``round_half_up(q * 10^6) = floor((2 * orders * 10^6 + executed) / (2 * executed))``.
    """
    if executed == 0:
        return None
    units = (2 * orders * _SCALE + executed) // (2 * executed)
    return Decimal(units).scaleb(-6)


@st.composite
def _order_counts(draw: st.DrawFn) -> tuple[int, int]:
    """(Số lệnh, Số lệnh khớp) với 0 <= Số lệnh khớp <= Số lệnh; gồm số nhỏ (biên .5) và số lớn."""
    orders = draw(st.one_of(st.integers(0, 50), st.integers(0, 10**12)))
    executed = draw(st.integers(0, orders))
    return orders, executed


def _check(orders: int, executed: int, value: Decimal | None) -> None:
    if executed == 0:
        assert value is None
        return
    assert value is not None
    assert isinstance(value, Decimal)
    assert value == _expected_ratio(orders, executed)
    assert value.as_tuple().exponent == -6
    # Sai số làm tròn không quá nửa đơn vị ở chữ số thứ 6.
    assert abs(Fraction(value) - Fraction(orders, executed)) <= Fraction(1, 2 * _SCALE)
    assert value >= 1


# Feature: dwh-phase4-analytics, Property 2: Order_To_Trade_Ratio làm tròn đúng và NULL khi không có lệnh khớp
@settings(max_examples=100, deadline=None)
@given(counts=_order_counts(), data=dwh_data())
def test_order_to_trade_ratio_rounding_and_null(counts: tuple[int, int], data: DwhData) -> None:
    orders, executed = counts
    _check(orders, executed, ratio(orders, executed))

    # Tham chiếu theo ngày và theo thành viên dùng cùng định nghĩa trên số đếm của chính dòng đó.
    for rows in (ref_trading_overview(data), ref_member_activity(data)):
        for r in rows:
            assert r["executed_order_count"] <= r["order_count"]
            _check(r["order_count"], r["executed_order_count"], r["order_to_trade_ratio"])
