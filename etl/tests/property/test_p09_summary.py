"""Property 9: Tổng hợp ngày đúng và ổn định khi tính lại.

*Với mọi* tập dòng ``fact_orders`` và ``fact_trades`` đã nạp, với mỗi tổ hợp (``summary_date_key``,
``contract_key``, ``member_key``): ``order_count`` bằng số dòng ``fact_orders``, ``trade_row_count``
bằng số dòng ``fact_trades``, ``buy_match_qty`` bằng tổng ``match_qty`` của dòng có ``side_code`` = mã
Mua, ``sell_match_qty`` bằng tổng của dòng có ``side_code`` = mã Bán; và tính tổng hợp hai lần trên
cùng dữ liệu cho kết quả bằng nhau.

**Validates: Requirements 13.1, 13.2, 13.3**

Mã Mua/Bán là chuỗi tổng hợp sinh lúc chạy (không phải giá trị Allcode thật, Req 18).
"""

# Feature: dwh-phase3-etl, Property 9: Tổng hợp ngày đúng và ổn định khi tính lại

from __future__ import annotations

from decimal import Decimal
from typing import Any

from hypothesis import assume, given, settings
from hypothesis import strategies as st

from etl_pipeline.load.summary import FACT_ORDERS, FACT_TRADES, SummaryRow, aggregate_summary
from etl_pipeline.models import FactRow

# Khóa nhỏ để nhiều dòng rơi vào cùng tổ hợp; -1 là khóa "không xác định" (L4).
date_keys = st.sampled_from([20260101, 20260102, -1])
dim_keys = st.sampled_from([-1, 1, 2])
codes = st.text(alphabet="ABCXYZ019", min_size=1, max_size=3)
quantities = st.one_of(
    st.none(),
    st.decimals(min_value=0, max_value=10**6, places=4, allow_nan=False, allow_infinity=False),
    st.integers(min_value=0, max_value=10**6),
)


@st.composite
def scenario(draw: st.DrawFn) -> tuple[str, str, list[Any]]:
    """Mã Mua/Bán tổng hợp khác nhau và danh sách dòng Fact (FactRow hoặc cặp (bảng, giá trị))."""
    buy = draw(codes, label="buy_code")
    sell = draw(codes.filter(lambda c: c != buy), label="sell_code")
    other = codes.filter(lambda c: c not in (buy, sell))
    sides = st.one_of(st.just(buy), st.just(sell), st.none(), other)

    rows: list[Any] = []
    for i in range(draw(st.integers(min_value=0, max_value=20))):
        table = draw(st.sampled_from([FACT_ORDERS, FACT_TRADES]))
        values: dict[str, Any] = {
            "trade_date_key": draw(date_keys),
            "contract_key": draw(dim_keys),
            "member_key": draw(dim_keys),
        }
        if table == FACT_TRADES:
            values["trade_id"] = f"T{i}"
            values["side_code"] = draw(sides)
            values["match_qty"] = draw(quantities)
        else:
            values["order_id"] = f"O{i}"
            # Cột trùng tên trên fact_orders không được góp vào khối lượng khớp.
            values["side_code"] = draw(sides)
            values["match_qty"] = draw(quantities)
        bk = values.get("trade_id") or values["order_id"]
        if draw(st.booleans()):
            rows.append(FactRow(table, bk, values))
        else:
            rows.append((table, values))
    return buy, sell, rows


def _parts(item: Any) -> tuple[str, dict[str, Any]]:
    if isinstance(item, FactRow):
        return item.fact_table, item.values
    return item[0], item[1]


def _key(item: Any) -> tuple[int, int, int]:
    v = _parts(item)[1]
    return v["trade_date_key"], v["contract_key"], v["member_key"]


def _oracle(rows: list[Any], buy: str, sell: str) -> dict[tuple[int, int, int], SummaryRow]:
    """Tính trực tiếp theo định nghĩa Req 13.1, 13.2 (độc lập với cài đặt)."""
    out: dict[tuple[int, int, int], SummaryRow] = {}
    for key in {_key(r) for r in rows}:
        in_key = [_parts(r) for r in rows if _key(r) == key]
        trades = [v for t, v in in_key if t == FACT_TRADES]

        def side_sum(code: str) -> Decimal:
            return sum(
                (Decimal(str(v["match_qty"])) for v in trades if v["side_code"] == code and v["match_qty"] is not None),
                Decimal(0),
            )

        out[key] = SummaryRow(
            order_count=sum(1 for t, _ in in_key if t == FACT_ORDERS),
            trade_row_count=len(trades),
            buy_match_qty=side_sum(buy),
            sell_match_qty=side_sum(sell),
        )
    return out


@settings(max_examples=300, deadline=None)
@given(sc=scenario(), data=st.data())
def test_daily_summary_matches_definition_and_is_stable(sc: tuple[str, str, list[Any]], data: st.DataObject) -> None:
    buy, sell, rows = sc
    assume(buy != sell)

    result = aggregate_summary(rows, buy_code=buy, sell_code=sell)
    expected = _oracle(rows, buy, sell)

    # Chỉ tổ hợp có ít nhất một dòng Fact xuất hiện; mỗi chỉ số đúng định nghĩa.
    assert set(result) == set(expected)
    for key, row in result.items():
        assert row == expected[key], key
        assert row.buy_match_qty >= 0 and row.sell_match_qty >= 0

    # Tổng toàn cục được bảo toàn: mọi dòng Fact rơi vào đúng một tổ hợp.
    assert sum(r.order_count for r in result.values()) == sum(1 for t, _ in map(_parts, rows) if t == FACT_ORDERS)
    assert sum(r.trade_row_count for r in result.values()) == sum(1 for t, _ in map(_parts, rows) if t == FACT_TRADES)

    # Tính lại trên cùng dữ liệu (kể cả thứ tự khác) cho kết quả bằng nhau (Req 13.3).
    assert aggregate_summary(rows, buy_code=buy, sell_code=sell) == result
    shuffled = data.draw(st.permutations(rows), label="shuffled")
    assert aggregate_summary(shuffled, buy_code=buy, sell_code=sell) == result

    # Tính lại chỉ các tổ hợp bị ảnh hưởng (xóa + chèn lại) cho cùng giá trị như tính toàn bộ.
    affected = data.draw(st.sets(st.sampled_from(sorted(result))) if result else st.just(set()), label="affected")
    partial = aggregate_summary([r for r in rows if _key(r) in affected], buy_code=buy, sell_code=sell)
    assert partial == {k: result[k] for k in affected}
