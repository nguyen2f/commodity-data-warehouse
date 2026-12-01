"""Property 4: OHLC đúng định nghĩa và không phụ thuộc thứ tự dòng.

**Validates: Requirements 8.2, 8.3, 8.4, 8.5**
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from decimal import Decimal
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_analytics.kpi_reference import DwhData, ref_contract_daily_ohlc
from tests.property.strategies_p4 import dwh_data


@st.composite
def _concentrated(draw: st.DrawFn) -> DwhData:
    """``dwh_data()`` với mọi dòng ``fact_trades`` dồn vào ít nhóm (ngày, hợp đồng).

    Tăng số dòng mỗi nhóm để Open/Close phải phân xử giữa nhiều dòng, thời điểm trùng và giá NULL.
    """
    data = draw(dwh_data(max_trades=20))
    if not data.fact_trades:
        return data
    day_keys = sorted({t["trade_date_key"] for t in data.fact_trades})[:2]
    contract_by_key = {c["contract_key"]: c for c in data.dim_contract}
    contract_keys = sorted(contract_by_key)[:2]
    trades = []
    for t in data.fact_trades:
        ck = draw(st.sampled_from(contract_keys))
        trades.append({
            **t,
            "trade_date_key": draw(st.sampled_from(day_keys)),
            "contract_key": ck,
            "commodity_key": contract_by_key[ck]["commodity_key"],
        })
    return replace(data, fact_trades=trades)


_data = st.one_of(dwh_data(), _concentrated())


def _groups(trades: Sequence[Mapping[str, Any]]) -> dict[tuple[Any, Any], list[Mapping[str, Any]]]:
    out: dict[tuple[Any, Any], list[Mapping[str, Any]]] = {}
    for t in trades:
        out.setdefault((t["trade_date_key"], t["contract_key"]), []).append(t)
    return out


# Feature: dwh-phase4-analytics, Property 4: OHLC đúng định nghĩa và không phụ thuộc thứ tự dòng
@settings(max_examples=300, deadline=None)
@given(data=_data, perm_seed=st.randoms(use_true_random=False))
def test_ohlc_matches_definition_and_ignores_row_order(data: DwhData, perm_seed: Any) -> None:
    rows = ref_contract_daily_ohlc(data)
    contracts = {c["contract_key"]: c for c in data.dim_contract}
    groups = _groups([t for t in data.fact_trades if t["contract_key"] in contracts])

    # Đúng một dòng cho mỗi nhóm (trade_date_key, contract_key).
    keys = [(r["date_key"], r["contract_key"]) for r in rows]
    assert len(keys) == len(set(keys))
    assert set(keys) == set(groups)

    for r in rows:
        ts = groups[(r["date_key"], r["contract_key"])]
        ct = contracts[r["contract_key"]]
        assert r["contract_code"] == ct.get("contract_code")
        assert r["contract_name"] == ct.get("contract_name")
        assert r["commodity_code"] == ct.get("commodity_code")

        # Open/Close: dòng nhỏ nhất/lớn nhất theo (exec_time, trade_id byte UTF-8)
        # trong các dòng có cả exec_time và match_price khác NULL.
        priced = [t for t in ts if t["exec_time"] is not None and t["match_price"] is not None]
        if priced:
            first = min(priced, key=lambda t: (t["exec_time"], t["trade_id"].encode("utf-8")))
            last = max(priced, key=lambda t: (t["exec_time"], t["trade_id"].encode("utf-8")))
            assert r["open_price"] == Decimal(first["match_price"])
            assert r["close_price"] == Decimal(last["match_price"])
        else:
            assert r["open_price"] is None
            assert r["close_price"] is None

        # High/Low: max/min của mọi giá khác NULL; NULL khi mọi giá NULL.
        prices = [Decimal(t["match_price"]) for t in ts if t["match_price"] is not None]
        if prices:
            assert r["high_price"] == max(prices)
            assert r["low_price"] == min(prices)
            for p in (r["open_price"], r["close_price"]):
                if p is not None:
                    assert r["low_price"] <= p <= r["high_price"]
        else:
            assert (r["open_price"], r["close_price"], r["high_price"], r["low_price"]) == (None,) * 4

        # match_qty là tổng (NULL là 0); trade_row_count là số dòng.
        assert r["match_qty"] == sum((Decimal(t["match_qty"]) for t in ts if t["match_qty"] is not None),
                                     Decimal(0))
        assert r["trade_row_count"] == len(ts)

        times = [t["exec_time"] for t in ts if t["exec_time"] is not None]
        assert r["first_exec_time"] == (min(times) if times else None)
        assert r["last_exec_time"] == (max(times) if times else None)

    # Hoán vị thứ tự dòng fact_trades không đổi kết quả.
    shuffled = list(data.fact_trades)
    perm_seed.shuffle(shuffled)
    assert ref_contract_daily_ohlc(replace(data, fact_trades=shuffled)) == rows
    assert ref_contract_daily_ohlc(replace(data, fact_trades=list(reversed(data.fact_trades)))) == rows
