"""Generator Hypothesis dùng chung của property test Phase 4.

- ``dwh_data()``: ``DwhData`` hợp lệ theo khóa ngoại của ``002``/``003``. Dòng ``-1`` của mọi
  Dimension luôn có và trùng giá trị với ``004_seed_unknown_members.sql``; ``dim_member`` có nhiều
  phiên bản SCD_Type_2 cùng mã (có mã không còn phiên bản hiện hành); ``commodity_group_code`` có thể
  NULL; số đo của ``fact_orders``/``fact_trades`` có thể NULL; Fact dùng chung ít ngày (ngày trùng)
  và ít thời điểm khớp (giá trùng thời điểm, phân xử bằng ``trade_id``). Dòng có đủ cột NOT NULL
  để Property 5 chèn trực tiếp vào Throwaway_PG (dòng ``-1`` đã được ``004`` seed, không chèn lại);
  ``dim_date`` chỉ gồm dòng ``-1`` và các ngày được dùng (``full_calendar()`` trả đủ lịch).
- ``daily_rows()``: dòng theo ngày cho Anchor_Date và cửa sổ 30 ngày (ngày không liên tục, có thể
  có ``date_key = -1``, ngày có thể ở dạng ``date`` hoặc chuỗi ISO như KPI_Results_File).

Mọi mã, tên và định danh được sinh lúc chạy; file không chứa tên nguồn, giá trị mã hay host.
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from functools import lru_cache
from typing import Any

from hypothesis import strategies as st

from dwh_analytics.kpi_reference import UNKNOWN_KEY, DwhData

__all__ = [
    "UNKNOWN_COMMODITY_ROW",
    "UNKNOWN_CONTRACT_ROW",
    "UNKNOWN_MEMBER_ROW",
    "UNKNOWN_NAME",
    "calendar_row",
    "daily_rows",
    "dwh_data",
    "full_calendar",
    "unknown_date_row",
]

UNKNOWN_NAME = "Không xác định"

# Dòng -1 trùng giá trị seed của 004 (cột không seed là NULL).
UNKNOWN_MEMBER_ROW: dict[str, Any] = {
    "member_key": UNKNOWN_KEY,
    "member_code": "",
    "member_name": UNKNOWN_NAME,
    "effective_from": datetime(1900, 1, 1),
    "effective_to": None,
    "is_current": True,
}
UNKNOWN_COMMODITY_ROW: dict[str, Any] = {
    "commodity_key": UNKNOWN_KEY,
    "commodity_code": "",
    "commodity_group_code": None,
}
UNKNOWN_CONTRACT_ROW: dict[str, Any] = {
    "contract_key": UNKNOWN_KEY,
    "contract_code": "",
    "contract_name": UNKNOWN_NAME,
    "commodity_code": None,
    "commodity_key": UNKNOWN_KEY,
}

# Bảng chữ cho mã: chữ hoa/thường, số, ký tự không ASCII (thứ tự byte UTF-8 khác thứ tự locale).
_CODE_ALPHABET = "ABMZabmz019_-ĐÉéßД"
_NAME_ALPHABET = _CODE_ALPHABET + " <>&'\"ầ"

_codes10 = st.text(alphabet=_CODE_ALPHABET, min_size=1, max_size=10)
_codes20 = st.text(alphabet=_CODE_ALPHABET, min_size=1, max_size=20)
_names = st.one_of(st.none(), st.text(alphabet=_NAME_ALPHABET, max_size=30))
_qty = st.one_of(
    st.none(),
    st.sampled_from([0, 1, 2, 5]).map(Decimal),
    st.integers(min_value=0, max_value=10**6).map(Decimal),
)
_qty_not_null = st.integers(min_value=0, max_value=10**6).map(Decimal)
_price = st.decimals(min_value=0, max_value=10**7, places=6, allow_nan=False, allow_infinity=False)


@lru_cache(maxsize=1)
def _calendar() -> Any:
    from dwh_analytics.reuse import reused

    return reused().calendar_model


def calendar_row(d: date) -> dict[str, Any]:
    """Dòng ``dim_date`` của ngày ``d`` theo ``calendar_model`` của Phase 2."""
    return asdict(_calendar().expected_date_row(d))


def unknown_date_row() -> dict[str, Any]:
    return asdict(_calendar().UNKNOWN_DATE_ROW)


def full_calendar() -> list[dict[str, Any]]:
    """Mọi dòng ``dwh.dim_date`` mà ``004``/``005`` seed (dòng ``-1`` và Date_Range)."""
    cal = _calendar()
    return [unknown_date_row()] + [asdict(r) for r in cal.expected_date_rows()]


def _date_range() -> tuple[date, int]:
    cal = _calendar()
    return cal.DATE_RANGE_START, cal.EXPECTED_DAY_COUNT


@st.composite
def _date_pool(draw: st.DrawFn, max_dates: int = 6, span_days: int = 45) -> list[date]:
    start, day_count = _date_range()
    base = draw(st.integers(min_value=0, max_value=day_count - span_days - 1))
    offsets = draw(st.lists(st.integers(min_value=0, max_value=span_days), min_size=1, max_size=max_dates, unique=True))
    return [start + timedelta(days=base + o) for o in sorted(offsets)]


@st.composite
def _members(draw: st.DrawFn) -> list[dict[str, Any]]:
    """Phiên bản ``dim_member`` (không gồm dòng -1), khóa thay thế dương duy nhất."""
    codes = draw(st.lists(_codes10, min_size=0, max_size=6, unique=True))
    versions: list[tuple[str, int, bool]] = []
    for code in codes:
        n = draw(st.integers(min_value=1, max_value=3))
        has_current = draw(st.booleans()) or draw(st.booleans())  # thường có phiên bản hiện hành
        versions.append((code, n, has_current))
    total = sum(n for _, n, _ in versions)
    keys = draw(st.permutations(list(range(1, total + 1)))) if total else []

    rows: list[dict[str, Any]] = []
    k = 0
    base = datetime(2026, 1, 1)
    for code, n, has_current in versions:
        froms = [base + timedelta(days=10 * i, microseconds=draw(st.integers(0, 999_999))) for i in range(n)]
        for i in range(n):
            last = i == n - 1
            if not last:
                eff_to = froms[i + 1]
            elif has_current:
                eff_to = None
            else:
                eff_to = froms[i] + timedelta(days=1)
            rows.append({
                "member_key": keys[k],
                "member_code": code,
                "member_name": draw(_names),
                "effective_from": froms[i],
                "effective_to": eff_to,
                "is_current": eff_to is None,
            })
            k += 1
    return rows


@st.composite
def dwh_data(draw: st.DrawFn, max_orders: int = 25, max_trades: int = 20, max_summary: int = 15) -> DwhData:
    """``DwhData`` tổng hợp hợp lệ theo khóa ngoại (xem docstring module)."""
    dates = draw(_date_pool())
    date_keys = [_calendar().date_key_of(d) for d in dates]
    fact_date = st.one_of(st.sampled_from(date_keys), st.just(UNKNOWN_KEY)) if draw(st.booleans()) \
        else st.sampled_from(date_keys)

    # dim_commodity
    commodity_codes = draw(st.lists(_codes20, min_size=0, max_size=4, unique=True))
    group_pool = draw(st.lists(_codes20, min_size=1, max_size=3, unique=True))
    commodities = [dict(UNKNOWN_COMMODITY_ROW)] + [
        {
            "commodity_key": i,
            "commodity_code": code,
            "commodity_group_code": draw(st.one_of(st.none(), st.sampled_from(group_pool))),
        }
        for i, code in enumerate(commodity_codes, start=1)
    ]
    commodity_by_key = {c["commodity_key"]: c for c in commodities}

    # dim_contract
    contract_codes = draw(st.lists(_codes20, min_size=0, max_size=5, unique=True))
    contracts = [dict(UNKNOWN_CONTRACT_ROW)]
    for i, code in enumerate(contract_codes, start=1):
        ck = draw(st.sampled_from(sorted(commodity_by_key)))
        cc = commodity_by_key[ck]["commodity_code"] if ck != UNKNOWN_KEY and draw(st.booleans()) else None
        contracts.append({
            "contract_key": i,
            "contract_code": code,
            "contract_name": draw(_names),
            "commodity_code": cc,
            "commodity_key": ck,
        })
    contract_commodity = {c["contract_key"]: c["commodity_key"] for c in contracts}

    # dim_member
    members = [dict(UNKNOWN_MEMBER_ROW)] + draw(_members())

    member_key = st.sampled_from([m["member_key"] for m in members])
    contract_key = st.sampled_from(sorted(contract_commodity))

    # fact_orders
    n_orders = draw(st.integers(min_value=0, max_value=max_orders))
    order_rows = []
    for i in range(n_orders):
        order_rows.append({
            "order_id": f"{i:06d}",
            "trade_date_key": draw(fact_date),
            "created_date_key": UNKNOWN_KEY,
            "created_time_key": UNKNOWN_KEY,
            "contract_key": draw(contract_key),
            "account_key": UNKNOWN_KEY,
            "member_key": draw(member_key),
            "order_qty": draw(_qty),
            "exec_qty": draw(_qty),
            "cancel_qty": draw(_qty),
        })

    # fact_trades: ít thời điểm khớp để có thời điểm trùng
    time_pool = draw(st.lists(
        st.datetimes(min_value=datetime(2026, 1, 1), max_value=datetime(2035, 12, 31)),
        min_size=1, max_size=4, unique=True,
    ))
    trade_ids = draw(st.lists(_codes20, min_size=0, max_size=max_trades, unique=True))
    trades = []
    for tid in trade_ids:
        ck = draw(contract_key)
        trades.append({
            "trade_id": tid,
            "trade_date_key": draw(fact_date),
            "exec_time_key": UNKNOWN_KEY,
            "contract_key": ck,
            "commodity_key": contract_commodity[ck],
            "account_key": UNKNOWN_KEY,
            "member_key": draw(member_key),
            "match_price": draw(st.one_of(st.none(), _price)),
            "match_qty": draw(_qty),
            "exec_time": draw(st.one_of(st.none(), st.sampled_from(time_pool))),
        })

    # fact_daily_trading_summary: khóa (ngày, hợp đồng, thành viên) duy nhất; số đo NOT NULL
    summary_keys = draw(st.lists(
        st.tuples(fact_date, contract_key, member_key), max_size=max_summary, unique=True,
    ))
    summary = [
        {
            "summary_date_key": dk,
            "contract_key": ck,
            "member_key": mk,
            "order_count": draw(st.integers(min_value=0, max_value=50)),
            "trade_row_count": draw(st.integers(min_value=0, max_value=50)),
            "buy_match_qty": draw(_qty_not_null),
            "sell_match_qty": draw(_qty_not_null),
        }
        for dk, ck, mk in summary_keys
    ]

    dim_date = [unknown_date_row()] + [calendar_row(d) for d in dates]
    return DwhData(
        dim_date=dim_date,
        dim_member=members,
        dim_contract=contracts,
        dim_commodity=commodities,
        fact_orders=order_rows,
        fact_trades=trades,
        summary=summary,
    )


@st.composite
def daily_rows(draw: st.DrawFn, max_rows: int = 40, span_days: int = 90) -> list[dict[str, Any]]:
    """Dòng theo ngày (grain ``date_key``) cho ``anchor_date``/``window_30``.

    Ngày không liên tục trong khoảng ``span_days``; số đếm có thể bằng 0 (ngày không hoạt động);
    có thể kèm dòng ``date_key = -1`` (``full_date`` NULL); ngày ở dạng ``date`` hoặc chuỗi ISO.
    """
    start, day_count = _date_range()
    base = draw(st.integers(min_value=0, max_value=day_count - span_days - 1))
    offsets = draw(st.lists(st.integers(min_value=0, max_value=span_days), max_size=max_rows, unique=True))
    json_like = draw(st.booleans())
    rows: list[dict[str, Any]] = []
    for off in offsets:
        d = start + timedelta(days=base + off)
        qty = draw(_qty_not_null)
        rows.append({
            "date_key": _calendar().date_key_of(d),
            "full_date": d.isoformat() if json_like else d,
            "order_count": draw(st.integers(min_value=0, max_value=5)),
            "trade_row_count": draw(st.integers(min_value=0, max_value=5)),
            "match_qty": str(qty) if json_like else qty,
        })
    if draw(st.booleans()):
        rows.append({
            "date_key": UNKNOWN_KEY,
            "full_date": None,
            "order_count": draw(st.integers(min_value=0, max_value=5)),
            "trade_row_count": draw(st.integers(min_value=0, max_value=5)),
            "match_qty": "0" if json_like else Decimal(0),
        })
    return list(draw(st.permutations(rows)))
