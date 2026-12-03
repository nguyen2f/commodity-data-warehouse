"""Property 3: Dashboard_Data giải mã về dòng view và bảo toàn tổng.

KPI_Results_File sinh bởi ``strategies_hd.kpi_results`` (đi qua JSON như file thật), có thể được chèn
thêm số đo biên: không đọc được (chuỗi rác, ``NaN``, ``Infinity``), đúng ``1e15``, trên ``1e15`` và
ngay dưới ``1e15``. Oracle độc lập đọc lại từng dòng view, so với Dashboard_Data đã giải mã qua từ điển.

**Validates: Requirements 4.1, 4.2, 4.3, 4.4, 4.5, 4.6, 4.7, 4.8, 7.3**
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_analytics.dashboard_data import build_dashboard_data
from dwh_analytics.kpi_reference import ratio
from dwh_analytics.mockup import SIDE_LABELS
from dwh_analytics.mockup import _fmt_number as fmt_card
from tests.property.strategies_hd import kpi_results

_GENERATED_AT = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone(timedelta(hours=7)))
_LIMIT = Decimal("1e15")

_REQUIRED_KEYS = {
    "format", "version", "generated_at", "generated_local", "kpi_generated_at", "kpi_generated_local",
    "anchor_date_key", "side_labels", "members", "groups", "contracts", "days", "member_days",
    "group_days", "ohlc", "all", "status", "truncation", "warnings",
}

# Cột số đo mà Dashboard_Data đọc từ mỗi view.
_MEASURES: dict[str, tuple[str, ...]] = {
    "v_powerbi_trading_overview": ("order_count", "executed_order_count", "order_qty", "exec_qty", "cancel_qty",
                                   "trade_row_count", "match_qty"),
    "v_member_activity": ("order_count", "executed_order_count", "order_qty", "exec_qty", "buy_match_qty",
                          "sell_match_qty"),
    "v_member_market_share": ("exec_qty", "share_ratio"),
    "v_commodity_group_activity": ("order_count", "executed_order_count", "exec_qty"),
    "v_contract_daily_ohlc": ("open_price", "high_price", "low_price", "close_price", "match_qty",
                              "trade_row_count"),
}

# Giá trị biên: (giá trị JSON) — đọc được nhỏ hơn 1e15, đúng 1e15, lớn hơn, không đọc được.
_EDGE_VALUES = st.sampled_from([
    "999999999999999.5", "1000000000000000", "1000000000000000.25", 1e16, "-1000000000000000",
    "abc", "", "NaN", "Infinity", "1,5",
])


@st.composite
def _kpi_with_edges(draw: st.DrawFn) -> dict[str, Any]:
    kpi = json.loads(json.dumps(draw(kpi_results()), ensure_ascii=False))
    slots = [(v, i, c) for v, rows in kpi["views"].items() if v in _MEASURES
             for i in range(len(rows)) for c in _MEASURES[v]]
    if slots and draw(st.booleans()):
        for v, i, c in draw(st.lists(st.sampled_from(slots), min_size=1, max_size=3, unique=True)):
            kpi["views"][v][i][c] = draw(_EDGE_VALUES)
    return kpi


def _read(value: Any) -> tuple[Decimal | None, bool]:
    """Oracle đọc số đo: (giá trị, có vấn đề độ chính xác). NULL -> None; không đọc được -> 0."""
    if value is None:
        return None, False
    if isinstance(value, bool):
        return Decimal(0), True
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal(0), True
    if not d.is_finite():
        return Decimal(0), True
    return d, abs(d) >= _LIMIT


def _q(value: Any) -> Decimal:
    d, _ = _read(value)
    return Decimal(0) if d is None else d


def _f(value: Any) -> float:
    return float(_q(value))


def _price(value: Any) -> float | None:
    d, _ = _read(value)
    return None if d is None else float(d)


def _u16(s: str) -> bytes:
    return s.encode("utf-16-be")


def _code(row: dict[str, Any]) -> str:
    return "" if row.get("member_code") is None else str(row["member_code"])


# Feature: dwh-html-dashboard, Property 3: Dashboard_Data giải mã về dòng view và bảo toàn tổng
@settings(max_examples=100, deadline=None)
@given(kpi=_kpi_with_edges())
def test_dashboard_data_decodes_to_view_rows_and_preserves_totals(kpi: dict[str, Any]) -> None:
    views = kpi["views"]
    rows_of = {name: views.get(name, []) for name in _MEASURES}
    data = build_dashboard_data(kpi, SIDE_LABELS, None, None, generated_at=_GENERATED_AT)

    # Trường bắt buộc; không vượt Data_Cap nên không cắt bớt.
    assert _REQUIRED_KEYS <= set(data)
    assert set(data["all"]) >= {"cards", "members", "groups"}
    assert data["truncation"] == []

    members, groups, contracts = data["members"], data["groups"], data["contracts"]

    # Từ điển: sắp đúng thứ tự, không trùng.
    assert [m[0] for m in members] == sorted((m[0] for m in members), key=_u16)
    assert len({m[0] for m in members}) == len(members)
    named_groups = [g for g in groups if g is not None]
    assert groups == sorted(named_groups, key=_u16) + [None] * (len(groups) - len(named_groups))
    assert len(set(groups)) == len(groups)
    assert [c[0] for c in contracts] == sorted({c[0] for c in contracts})

    def idx_ok(i: Any, n: int) -> bool:
        return isinstance(i, int) and not isinstance(i, bool) and 0 <= i < n

    # Thành viên trong từ điển: đúng tập mã của hai view, tên và cờ Unknown_Member theo dòng nguồn.
    src_members = rows_of["v_member_market_share"] + rows_of["v_member_activity"]
    assert {m[0] for m in members} == {_code(r) for r in src_members}
    for m in members:
        src = [r for r in src_members if _code(r) == m[0]]
        names = [r["member_name"] for r in src if r.get("member_name") is not None]
        assert m[1] == (str(names[0]) if names else None)
        assert m[2] == any(r.get("is_unknown_member") is True for r in src)

    # days = phép chiếu v_powerbi_trading_overview.
    exp_days = sorted(
        ([r["date_key"], *(_f(r[c]) for c in _MEASURES["v_powerbi_trading_overview"])]
         for r in rows_of["v_powerbi_trading_overview"]),
        key=lambda r: r[0],
    )
    assert data["days"] == exp_days

    # member_days giải mã qua từ điển thành viên.
    for r in data["member_days"]:
        assert idx_ok(r[1], len(members))
    got_md = [[r[0], members[r[1]][0], *r[2:]] for r in data["member_days"]]
    exp_md = sorted(
        ([r["date_key"], _code(r), *(_f(r[c]) for c in _MEASURES["v_member_activity"])]
         for r in rows_of["v_member_activity"]),
        key=lambda r: (r[0], _u16(r[1])),
    )
    assert got_md == exp_md

    # group_days giải mã qua từ điển nhóm (NULL giữ NULL, đứng cuối trong từ điển).
    for r in data["group_days"]:
        assert idx_ok(r[1], len(groups))
    got_gd = [[r[0], groups[r[1]], *r[2:]] for r in data["group_days"]]
    exp_gd = sorted(
        ([r["date_key"], r["commodity_group_code"], *(_f(r[c]) for c in _MEASURES["v_commodity_group_activity"])]
         for r in rows_of["v_commodity_group_activity"]),
        key=lambda r: (r[0], r[1] is None, _u16(r[1] or "")),
    )
    assert got_gd == exp_gd
    assert set(groups) == {r["commodity_group_code"] for r in rows_of["v_commodity_group_activity"]}

    # ohlc giải mã qua từ điển hợp đồng; giá NULL giữ NULL, số đo NULL là 0.
    for r in data["ohlc"]:
        assert idx_ok(r[1], len(contracts))
    got_oh = [[r[0], contracts[r[1]][0], *r[2:]] for r in data["ohlc"]]
    exp_oh = sorted(
        ([r["date_key"], r["contract_key"], _price(r["open_price"]), _price(r["high_price"]),
          _price(r["low_price"]), _price(r["close_price"]), _f(r["match_qty"]), _f(r["trade_row_count"])]
         for r in rows_of["v_contract_daily_ohlc"]),
        key=lambda r: (r[0], r[1]),
    )
    assert got_oh == exp_oh
    src_contracts = {}
    for r in rows_of["v_contract_daily_ohlc"]:
        src_contracts.setdefault(r["contract_key"], [r["contract_key"], r["contract_code"], r["contract_name"],
                                                     r["commodity_code"]])
    assert contracts == [src_contracts[k] for k in sorted(src_contracts)]

    # all.members = dòng v_member_market_share theo member_code, kèm tổng v_member_activity.
    for r in data["all"]["members"]:
        assert idx_ok(r[1], len(members))
    got_all = {members[r[1]][0]: r for r in data["all"]["members"]}
    share_rows = rows_of["v_member_market_share"]
    assert len(got_all) == len(data["all"]["members"]) == len(share_rows)
    for s in share_rows:
        code = _code(s)
        g = got_all[code]
        act = [r for r in rows_of["v_member_activity"] if _code(r) == code]
        share_d, _ = _read(s["share_ratio"])
        assert g[0] == s["rank_no"]
        assert g[2] == _f(s["exec_qty"])
        assert g[3] == (None if share_d is None else float(share_d))
        assert g[4:] == [
            float(sum((_q(r[c]) for r in act), Decimal(0)))
            for c in ("order_count", "executed_order_count", "buy_match_qty", "sell_match_qty")
        ]

    # all.groups: tổng toàn kỳ theo nhóm.
    for r in data["all"]["groups"]:
        assert idx_ok(r[0], len(groups))
    got_groups = {groups[r[0]]: r[1:] for r in data["all"]["groups"]}
    exp_groups: dict[Any, list[Decimal]] = {}
    for r in rows_of["v_commodity_group_activity"]:
        acc = exp_groups.setdefault(r["commodity_group_code"], [Decimal(0)] * 3)
        acc[0] += _q(r["exec_qty"])
        acc[1] += _q(r["order_count"])
        acc[2] += _q(r["executed_order_count"])
    assert got_groups == {g: [float(v) for v in acc] for g, acc in exp_groups.items()}

    # all.cards = định dạng tổng Decimal trên mọi dòng v_powerbi_trading_overview và ratio của Phase 4.
    ov = rows_of["v_powerbi_trading_overview"]
    totals = {c: sum((_q(r[c]) for r in ov), Decimal(0))
              for c in ("match_qty", "trade_row_count", "order_count", "executed_order_count")}
    expected_cards = {c: fmt_card(v) for c, v in totals.items()}
    expected_cards["order_to_trade_ratio"] = fmt_card(ratio(totals["order_count"], totals["executed_order_count"]))
    assert data["all"]["cards"] == expected_cards

    # PRECISION_LIMIT có mặt khi và chỉ khi có số đo không đọc được hoặc |x| >= 1e15.
    issue = any(_read(r.get(c))[1] for name, rows in rows_of.items() for r in rows for c in _MEASURES[name])
    assert ("PRECISION_LIMIT" in data["warnings"]) == issue
