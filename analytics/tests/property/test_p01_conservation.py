"""Property 1: KPI_Reference bảo toàn tổng của Fact.

**Validates: Requirements 4.1, 4.2, 6.2, 7.3**
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from decimal import Decimal
from typing import Any

from hypothesis import given, settings

from dwh_analytics.kpi_reference import (
    DwhData,
    ref_commodity_group_activity,
    ref_contract_daily_ohlc,
    ref_member_activity,
    ref_member_market_share,
    ref_trading_overview,
)
from tests.property.strategies_p4 import dwh_data


def _total(rows: Iterable[Mapping[str, Any]], column: str) -> Decimal:
    """Tổng chính xác của một cột; NULL tính là 0."""
    total = Decimal(0)
    for r in rows:
        v = r.get(column)
        if v is not None:
            total = total + Decimal(v)
    return total


# Feature: dwh-phase4-analytics, Property 1: KPI_Reference bảo toàn tổng của Fact
@settings(max_examples=100, deadline=None)
@given(data=dwh_data())
def test_kpi_reference_conserves_fact_totals(data: DwhData) -> None:
    overview = ref_trading_overview(data)
    activity = ref_member_activity(data)
    groups = ref_commodity_group_activity(data)
    share = ref_member_market_share(data)
    ohlc = ref_contract_daily_ohlc(data)

    # Tổng exec_qty của mọi tham chiếu dựa trên lệnh bằng tổng exec_qty của fact_orders.
    fact_exec = _total(data.fact_orders, "exec_qty")
    for name, rows in (
        ("v_powerbi_trading_overview", overview),
        ("v_member_activity", activity),
        ("v_commodity_group_activity", groups),
        ("v_member_market_share", share),
    ):
        assert _total(rows, "exec_qty") == fact_exec, name

    # Tổng order_count của ba tham chiếu theo ngày bằng số dòng fact_orders.
    n_orders = len(data.fact_orders)
    for name, rows in (
        ("v_powerbi_trading_overview", overview),
        ("v_member_activity", activity),
        ("v_commodity_group_activity", groups),
    ):
        assert sum(r["order_count"] for r in rows) == n_orders, name

    # Tổng match_qty của tổng quan và OHLC bằng tổng match_qty của fact_trades.
    fact_match = _total(data.fact_trades, "match_qty")
    assert _total(overview, "match_qty") == fact_match
    assert _total(ohlc, "match_qty") == fact_match

    # Tập date_key của tổng quan bằng hợp tập trade_date_key của hai Fact.
    fact_days = {o["trade_date_key"] for o in data.fact_orders} | {t["trade_date_key"] for t in data.fact_trades}
    overview_days = [r["date_key"] for r in overview]
    assert len(overview_days) == len(set(overview_days))
    assert set(overview_days) == fact_days
