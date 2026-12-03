"""Property 8: Xếp hạng theo khoảng khớp mô hình thị phần Phase 4.

KPI_Results_File được dựng từ ``ref_member_activity`` và ``ref_member_market_share`` của KPI_Reference
(qua ``reconcile.to_json_value`` như file thật), rồi ``build_dashboard_data``; ``member_rows`` trên Range
bao mọi ngày (gồm ``date_key = -1``) phải cho cùng hạng với ``rank_no`` của Phase 4.

Ghi chú thứ tự mã: KPI_Reference xếp theo byte UTF-8, Dashboard_Model theo đơn vị mã UTF-16. Hai thứ tự
trùng nhau trên ký tự BMP; bảng chữ mã của ``strategies_p4`` và của generator dưới đây chỉ có ký tự BMP
(được kiểm ở đầu test), nên property so sánh được bằng nhau tuyệt đối.

**Validates: Requirements 7.1, 7.2, 7.5**
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_analytics.dashboard_data import build_dashboard_data
from dwh_analytics.dashboard_model import _utf16, member_rows, resolve_range, scatter, top10
from dwh_analytics.kpi_reference import (
    UNKNOWN_KEY,
    DwhData,
    ref_member_activity,
    ref_member_market_share,
)
from dwh_analytics.mockup import SIDE_LABELS
from dwh_analytics.reconcile import to_json_value
from tests.property.strategies_p4 import UNKNOWN_MEMBER_ROW, dwh_data

_GENERATED_AT = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone(timedelta(hours=7)))
_SCALE = Decimal(10**6)

# Mã có chữ hoa/thường, số và ký tự không ASCII (BMP) để thứ tự byte khác thứ tự locale.
_CODE_ALPHABET = "ABZabz09_ĐéßД"


@st.composite
def _many_members(draw: st.DrawFn) -> DwhData:
    """Nhiều thành viên (vượt 10), khối lượng nhỏ để có hòa ``exec_qty``, có thành viên chỉ có Mua/Bán.

    Sinh ``dim_member``, ``fact_orders`` và ``summary`` (đủ cho hai hàm KPI_Reference của thành viên).
    """
    codes = draw(st.lists(st.text(alphabet=_CODE_ALPHABET, min_size=1, max_size=4),
                          min_size=0, max_size=15, unique=True))
    dim_rows: list[dict[str, Any]] = [dict(UNKNOWN_MEMBER_ROW)]
    for key, code in enumerate(codes, start=1):
        dim_rows.append({"member_key": key, "member_code": code,
                         "member_name": draw(st.one_of(st.none(), st.text(max_size=8))), "is_current": True})
    keys = [m["member_key"] for m in dim_rows]
    day = st.sampled_from([UNKNOWN_KEY, 20270101, 20270102, 20270115])
    qty = st.one_of(st.none(), st.sampled_from([0, 1, 2, 3]).map(Decimal))
    orders = [
        {"trade_date_key": draw(day), "member_key": draw(st.sampled_from(keys)), "contract_key": UNKNOWN_KEY,
         "order_qty": None, "exec_qty": draw(qty), "cancel_qty": None}
        for _ in range(draw(st.integers(min_value=0, max_value=40)))
    ]
    summary_keys = draw(st.lists(st.tuples(day, st.sampled_from(keys)), max_size=10, unique=True))
    summary = [
        {"summary_date_key": dk, "member_key": mk,
         "buy_match_qty": draw(st.integers(0, 5).map(Decimal)), "sell_match_qty": draw(st.integers(0, 5).map(Decimal))}
        for dk, mk in summary_keys
    ]
    return DwhData(dim_member=dim_rows, fact_orders=orders, summary=summary)


def _json_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: to_json_value(v) for k, v in r.items()} for r in rows]


# Feature: dwh-html-dashboard, Property 8: Xếp hạng theo khoảng khớp mô hình thị phần Phase 4
@settings(max_examples=100, deadline=None)
@given(dwh=st.one_of(dwh_data(), _many_members()))
def test_member_ranking_matches_phase4(dwh: DwhData) -> None:
    # Tiền điều kiện của phép so bằng nhau: mã chỉ có ký tự BMP (UTF-8 và UTF-16 cùng thứ tự).
    assert all(ord(ch) <= 0xFFFF for m in dwh.dim_member for ch in m["member_code"])

    activity = ref_member_activity(dwh)
    share = ref_member_market_share(dwh)
    kpi = {
        "generated_at": "2026-01-01T00:00:00+00:00",
        "anchor_date_key": None,
        "views": {"v_member_activity": _json_rows(activity), "v_member_market_share": _json_rows(share)},
    }
    data = build_dashboard_data(kpi, SIDE_LABELS, None, None, generated_at=_GENERATED_AT)
    members = data["members"]
    code_of = {i: m[0] for i, m in enumerate(members)}

    r = resolve_range(data["anchor_date_key"], "all")
    rows = member_rows(data["member_days"], members, r)

    # Thành viên khác Unknown_Member có order_count > 0 trên toàn kỳ.
    orders_per_code: dict[str, int] = {}
    for a in activity:
        orders_per_code[a["member_code"]] = orders_per_code.get(a["member_code"], 0) + a["order_count"]
    unknown = {a["member_code"] for a in activity if a["is_unknown_member"]}
    rankable = {c for c, n in orders_per_code.items() if n > 0 and c not in unknown}

    ranked = [x for x in rows if x["rank"] is not None]
    assert {code_of[x["idx"]] for x in ranked} == rankable
    assert [x["rank"] for x in ranked] == list(range(1, len(ranked) + 1))
    assert rows[: len(ranked)] == ranked  # dòng có hạng đứng trước, theo hạng

    # Thứ tự hạng theo (exec_qty giảm dần, member_code UTF-16 tăng dần).
    keys = [(-x["exec_qty"], _utf16(code_of[x["idx"]])) for x in ranked]
    assert keys == sorted(keys)

    # Hạng và thị phần khớp v_member_market_share.
    by_code = {s["member_code"]: s for s in share}
    for x in rows:
        code = code_of[x["idx"]]
        ref = by_code.get(code)
        if x["rank"] is not None:
            assert ref is not None and x["rank"] == ref["rank_no"]
        elif ref is not None:
            assert ref["rank_no"] is None
        if ref is not None:
            if ref["share_ratio"] is None:
                assert x["share"] is None
            else:
                assert x["share"] is not None
                # Lệch không quá 0.000001: so theo đơn vị 1e-6 (tránh sai số nhị phân của float).
                got_units = (Decimal(x["share"]) * _SCALE).to_integral_value()
                assert abs(got_units - ref["share_ratio"] * _SCALE) <= 1
    for s in share:
        if s["rank_no"] is not None:
            assert any(code_of[x["idx"]] == s["member_code"] and x["rank"] == s["rank_no"] for x in rows)

    # Top 10: đúng 10 dòng hạng đầu (hoặc ít hơn), khớp is_top10 của Phase 4.
    t = top10(rows)
    assert t == ranked[:10]
    assert {code_of[x["idx"]] for x in t} == {s["member_code"] for s in share if s["is_top10"]}

    # Phân tán: một điểm mỗi dòng, tọa độ (order_count, executed_order_count).
    pts = scatter(rows)
    assert len(pts) == len(rows)
    assert pts == [(x["idx"], x["order_count"], x["executed"]) for x in rows]
    executed_per_code: dict[str, int] = {}
    for a in activity:
        executed_per_code[a["member_code"]] = executed_per_code.get(a["member_code"], 0) + a["executed_order_count"]
    for idx, oc, ex in pts:
        assert oc == orders_per_code[code_of[idx]]
        assert ex == executed_per_code[code_of[idx]]
