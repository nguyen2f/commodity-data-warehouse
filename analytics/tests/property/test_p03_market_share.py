"""Property 3: Xếp hạng và thị phần thành viên.

**Validates: Requirements 6.3, 6.4, 6.5, 6.6**
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_analytics.kpi_reference import UNKNOWN_KEY, DwhData, ref_member_market_share
from tests.property.strategies_p4 import UNKNOWN_MEMBER_ROW, dwh_data

_HALF_UNIT = Decimal("0.0000005")

# Mã có ký tự không ASCII để thứ tự byte UTF-8 khác thứ tự locale.
_CODE_ALPHABET = "ABZabz09_ĐéßД"


@st.composite
def _many_members(draw: st.DrawFn) -> DwhData:
    """Nhiều thành viên (vượt 10), nhiều phiên bản cùng mã và khối lượng nhỏ để có hạng bằng nhau.

    Chỉ sinh ``dim_member`` và ``fact_orders``, đủ cho ``ref_member_market_share``.
    """
    codes = draw(st.lists(st.text(alphabet=_CODE_ALPHABET, min_size=1, max_size=4),
                          min_size=0, max_size=15, unique=True))
    member_rows: list[dict[str, Any]] = [dict(UNKNOWN_MEMBER_ROW)]
    key = 0
    for code in codes:
        n_versions = draw(st.integers(min_value=1, max_value=2))
        has_current = draw(st.booleans())
        for i in range(n_versions):
            key += 1
            member_rows.append({
                "member_key": key,
                "member_code": code,
                "member_name": draw(st.one_of(st.none(), st.text(max_size=8))),
                "is_current": has_current and i == n_versions - 1,
            })
    keys = [m["member_key"] for m in member_rows]
    qty = st.one_of(st.none(), st.sampled_from([0, 1, 2, 3]).map(Decimal))
    orders = [
        {"trade_date_key": UNKNOWN_KEY, "member_key": draw(st.sampled_from(keys)),
         "contract_key": UNKNOWN_KEY, "order_qty": None, "exec_qty": draw(qty), "cancel_qty": None}
        for _ in range(draw(st.integers(min_value=0, max_value=40)))
    ]
    return DwhData(dim_member=member_rows, fact_orders=orders)


def _expected_per_code(data: DwhData) -> dict[str, Decimal]:
    """Tổng ``exec_qty`` (NULL là 0) theo ``member_code`` của phiên bản được Fact tham chiếu."""
    code_of = {m["member_key"]: m["member_code"] for m in data.dim_member}
    out: dict[str, Decimal] = {}
    for o in data.fact_orders:
        code = code_of[o["member_key"]]
        v = o.get("exec_qty")
        out[code] = out.get(code, Decimal(0)) + (Decimal(0) if v is None else Decimal(v))
    return out


# Feature: dwh-phase4-analytics, Property 3: Xếp hạng và thị phần thành viên
@settings(max_examples=300, deadline=None)
@given(data=st.one_of(dwh_data(), _many_members()))
def test_member_ranking_and_market_share(data: DwhData) -> None:
    rows = ref_member_market_share(data)
    expected = _expected_per_code(data)
    unknown = {m["member_code"] for m in data.dim_member if m["member_key"] == UNKNOWN_KEY}

    # Đúng một dòng cho mỗi member_code xuất hiện trong fact_orders, khối lượng đúng.
    codes = [r["member_code"] for r in rows]
    assert len(codes) == len(set(codes))
    assert set(codes) == set(expected)
    by_code = {r["member_code"]: r for r in rows}
    for code, qty in expected.items():
        assert by_code[code]["exec_qty"] == qty
        assert by_code[code]["is_unknown_member"] is (code in unknown)

    # Unknown_Member: không có hạng, không thuộc Top 10.
    for code in unknown & set(expected):
        assert by_code[code]["rank_no"] is None
        assert by_code[code]["is_top10"] is False

    # Thành viên khác: hạng 1..n liên tiếp theo (exec_qty giảm dần, member_code tăng theo byte UTF-8).
    known = sorted((c for c in expected if c not in unknown),
                   key=lambda c: (-expected[c], c.encode("utf-8")))
    assert [by_code[c]["rank_no"] for c in known] == list(range(1, len(known) + 1))

    # is_top10 đúng khi và chỉ khi rank_no <= 10.
    for r in rows:
        assert r["is_top10"] is (r["rank_no"] is not None and r["rank_no"] <= 10)

    # Thị phần.
    total = sum(expected.values(), Decimal(0))
    shares = [r["share_ratio"] for r in rows]
    if total > 0:
        assert all(s is not None and Decimal(0) <= s <= Decimal(1) for s in shares)
        assert abs(sum(shares, Decimal(0)) - Decimal(1)) <= len(rows) * _HALF_UNIT
    else:
        assert all(s is None for s in shares)
