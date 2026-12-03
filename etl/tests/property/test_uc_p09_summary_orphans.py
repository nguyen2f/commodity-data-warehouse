"""Property 9 (PA-UC-15): Bước tổng hợp không để lại tổ hợp mồ côi.

*Với mọi* bảng tổng hợp trước bước tổng hợp (tính từ dòng Fact cũ, cộng dòng mồ côi bất kỳ), mọi tập
dòng Fact mới (dòng cũ có thể đổi tổ hợp, ví dụ ``contract_key`` từ ``-1`` sang hợp đồng thật) và mọi
tập tổ hợp bị ảnh hưởng chứa tổ hợp mới của dòng đổi: sau ``apply_summary_rebuild`` mọi dòng tổng hợp
có ít nhất một dòng Fact; khi tập bị ảnh hưởng chứa cả tổ hợp cũ và mới của dòng đổi, bảng tổng hợp
bằng tổng hợp toàn bộ và tổng ``order_count``/``trade_row_count`` bằng số dòng Fact; áp dụng lại cho
cùng kết quả.

**Validates: Requirements 7.3, 7.4 (PA-UC-15)**
"""

# Feature: dwh-etl-update-capture, Property 9: Bước tổng hợp không để lại tổ hợp mồ côi

from __future__ import annotations

from decimal import Decimal
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from etl_pipeline.load.summary import (
    FACT_ORDERS,
    FACT_TRADES,
    SummaryRow,
    aggregate_summary,
    apply_summary_rebuild,
)

BUY = "zB"
SELL = "zS"
_DATES = [20260101, 20260102]
_CONTRACTS = [-1, 1, 2]
_MEMBERS = [-1, 1]
Key = tuple[int, int, int]


def _key(v: dict[str, Any]) -> Key:
    return v["trade_date_key"], v["contract_key"], v["member_key"]


@st.composite
def scenario(draw: st.DrawFn) -> tuple[list[tuple[str, dict[str, Any]]], list[tuple[str, dict[str, Any]]], set[Key], set[Key]]:
    old: list[tuple[str, dict[str, Any]]] = []
    for i in range(draw(st.integers(min_value=0, max_value=15))):
        table = draw(st.sampled_from([FACT_ORDERS, FACT_TRADES]))
        v: dict[str, Any] = {
            "trade_date_key": draw(st.sampled_from(_DATES)),
            "contract_key": draw(st.sampled_from(_CONTRACTS)),
            "member_key": draw(st.sampled_from(_MEMBERS)),
            "side_code": draw(st.sampled_from([BUY, SELL, None])),
            "match_qty": draw(st.one_of(st.none(), st.integers(min_value=0, max_value=1000))),
        }
        v["order_id" if table == FACT_ORDERS else "trade_id"] = f"k{i}"
        old.append((table, v))
    new: list[tuple[str, dict[str, Any]]] = []
    old_keys_changed: set[Key] = set()
    new_keys_changed: set[Key] = set()
    for table, v in old:
        if draw(st.booleans()):
            nv = dict(v, contract_key=draw(st.sampled_from(_CONTRACTS)))
            if _key(nv) != _key(v):
                old_keys_changed.add(_key(v))
                new_keys_changed.add(_key(nv))
            new.append((table, nv))
        else:
            new.append((table, v))
    return old, new, old_keys_changed, new_keys_changed


@settings(max_examples=200, deadline=None)
@given(sc=scenario(), include_old=st.booleans(), junk=st.sets(
    st.tuples(st.sampled_from(_DATES), st.sampled_from(_CONTRACTS), st.sampled_from(_MEMBERS)), max_size=4))
def test_no_orphan_summary_rows(sc: Any, include_old: bool, junk: set[Key]) -> None:
    old, new, old_changed, new_changed = sc
    stale = aggregate_summary(old, buy_code=BUY, sell_code=SELL)
    for k in junk:  # dòng mồ côi có sẵn (ví dụ để lại bởi Job_Run lỗi trước đó)
        stale.setdefault(k, SummaryRow(order_count=1))
    affected = set(new_changed) | (old_changed if include_old else set())

    result = apply_summary_rebuild(stale, new, affected, buy_code=BUY, sell_code=SELL)
    full = aggregate_summary(new, buy_code=BUY, sell_code=SELL)

    # Không tổ hợp nào không còn dòng Fact.
    assert set(result) <= set(full)
    # Tổ hợp bị ảnh hưởng đúng giá trị tính toàn bộ.
    for k in affected & set(full):
        assert result[k] == full[k]
    if include_old:
        # Tổ hợp không bị ảnh hưởng có cùng dòng Fact trước và sau, nên toàn bảng bằng tính toàn bộ,
        # kể cả khi có dòng mồ côi sẵn từ trước.
        assert result == full
        assert sum(r.order_count for r in result.values()) == sum(1 for t, _ in new if t == FACT_ORDERS)
        assert sum(r.trade_row_count for r in result.values()) == sum(1 for t, _ in new if t == FACT_TRADES)
        assert sum((r.buy_match_qty for r in result.values()), Decimal(0)) == sum(
            (r.buy_match_qty for r in full.values()), Decimal(0))
    # Áp dụng lại cho cùng kết quả.
    assert apply_summary_rebuild(result, new, affected, buy_code=BUY, sell_code=SELL) == result
