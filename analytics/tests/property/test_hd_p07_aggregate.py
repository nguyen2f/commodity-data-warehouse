"""Property 7: Tổng hợp theo khoảng bảo toàn tổng.

**Validates: Requirements 6.2, 6.3, 6.4, 6.5**
"""

from __future__ import annotations

import math
from datetime import date, timedelta
from typing import Any

from hypothesis import assume, given, settings
from hypothesis import strategies as st

from dwh_analytics.dashboard_model import (
    INVALID,
    Range,
    daily_series,
    group_slices,
    overview,
    resolve_range,
)
from tests.property.strategies_hd import dashboard_data, filter_states

# Cột của ``days``: date_key, order_count, executed_order_count, order_qty, exec_qty, cancel_qty,
# trade_row_count, match_qty. Cột của ``group_days``: date_key, group_idx, order_count, executed, exec_qty.


def _num(v: Any) -> float:
    return 0.0 if v is None else float(v)


def _selected(r: Range, k: int) -> bool:
    """Oracle độc lập của việc chọn dòng theo khoảng."""
    if k == -1:
        return r.include_unknown
    return (r.lo is None or k >= r.lo) and (r.hi is None or k <= r.hi)


def _key_date(k: int) -> date:
    return date(k // 10000, k // 100 % 100, k % 100)


def _key(d: date) -> int:
    return d.year * 10000 + d.month * 100 + d.day


@st.composite
def _case(draw: st.DrawFn) -> tuple[dict[str, Any], Range, list[int]]:
    data = draw(dashboard_data())
    fs = draw(filter_states(data))
    r = resolve_range(data["anchor_date_key"], fs["preset"], fs["start"], fs["end"])
    assume(r != INVALID)
    n_groups = len(data["groups"])
    chosen = draw(st.sets(st.integers(min_value=0, max_value=max(n_groups - 1, 0)), max_size=n_groups))
    return data, r, sorted(chosen)


# Feature: dwh-html-dashboard, Property 7: Tổng hợp theo khoảng bảo toàn tổng
@settings(max_examples=100, deadline=None)
@given(case=_case())
def test_aggregate_by_range_preserves_totals(case: tuple[dict[str, Any], Range, list[int]]) -> None:
    data, r, chosen = case
    days, group_days, groups = data["days"], data["group_days"], data["groups"]
    in_days = [row for row in days if _selected(r, row[0])]

    # overview = tổng trực tiếp theo thứ tự dòng; ratio = round6(order_count / executed) hoặc None.
    ov = overview(days, r)
    exp = {"order_count": 0.0, "executed_order_count": 0.0, "trade_row_count": 0.0, "match_qty": 0.0, "exec_qty": 0.0}
    for row in in_days:
        exp["order_count"] += _num(row[1])
        exp["executed_order_count"] += _num(row[2])
        exp["exec_qty"] += _num(row[4])
        exp["trade_row_count"] += _num(row[6])
        exp["match_qty"] += _num(row[7])
    for k, v in exp.items():
        assert ov[k] == v, k
    ex = exp["executed_order_count"]
    exp_ratio = None if ex == 0 else math.floor(exp["order_count"] / ex * 1e6 + 0.5) / 1e6
    assert ov["ratio"] == exp_ratio

    # daily_series: đúng một điểm mỗi ngày lịch của khoảng, tăng dần; tổng = tổng match_qty khác -1.
    series = daily_series(days, r)
    known = [row for row in in_days if row[0] != -1]
    lo = r.lo if r.lo is not None else min((row[0] for row in known), default=None)
    hi = r.hi if r.hi is not None else max((row[0] for row in known), default=None)
    if lo is None or hi is None:
        assert series == []
    else:
        n = (_key_date(hi) - _key_date(lo)).days + 1
        expected_keys = [_key(_key_date(lo) + timedelta(days=i)) for i in range(n)]
        assert [k for k, _ in series] == expected_keys
    by_key: dict[int, float] = {}
    for row in known:
        by_key[row[0]] = by_key.get(row[0], 0.0) + _num(row[7])
    for k, v in series:
        assert v == by_key.get(k, 0.0)
    total_series = 0.0
    for _, v in series:
        total_series += v
    total_rows = 0.0
    for row in known:
        total_rows += _num(row[7])
    assert math.isclose(total_series, total_rows, rel_tol=1e-12, abs_tol=1e-6)

    # group_slices không lọc: đúng các nhóm có dòng trong khoảng, giá trị theo nhóm, tổng exec_qty bảo toàn.
    slices = group_slices(group_days, groups, r, None)
    acc: dict[int, list[float]] = {}
    for row in group_days:
        if _selected(r, row[0]):
            a = acc.setdefault(row[1], [0.0, 0.0, 0.0])
            a[0] += _num(row[4])
            a[1] += _num(row[2])
            a[2] += _num(row[3])
    assert sorted(s[0] for s in slices) == sorted(acc)
    for gi, eq, oc, exq in slices:
        assert (eq, oc, exq) == tuple(acc[gi])
    order = [(groups[s[0]] is None, (groups[s[0]] or "").encode("utf-16-be"), s[0]) for s in slices]
    assert order == sorted(order)
    total_slices = math.fsum(s[1] for s in slices)
    total_groups = math.fsum(_num(row[4]) for row in group_days if _selected(r, row[0]))
    assert math.isclose(total_slices, total_groups, rel_tol=1e-12, abs_tol=1e-6)

    # Lọc nhóm: tập con giữ đúng nhóm đã chọn với cùng giá trị; overview không đổi.
    filtered = group_slices(group_days, groups, r, frozenset(chosen))
    assert filtered == [s for s in slices if s[0] in set(chosen)]
    assert overview(days, r) == ov
