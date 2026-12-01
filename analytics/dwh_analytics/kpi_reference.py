"""KPI_Reference: mô hình Python thuần tính kết quả mong đợi của mỗi Analytics_View (Design mục 5).

Mô hình viết độc lập với SQL của View_Migration và là đặc tả cho SQL đó (D9). Mọi hàm ``ref_*``,
``round6``, ``ratio``, ``anchor_date``, ``window_30`` đều thuần, không làm I/O.

Quy tắc tính chung:

- NULL trong tổng tính là 0 (``coalesce(sum(x), 0)``); số đo trả về dạng ``Decimal``, số đếm dạng ``int``.
- Executed_Order: dòng ``fact_orders`` có ``exec_qty > 0`` (NULL không phải lệnh khớp).
- Fact nối Dimension theo phép nối trong (như ``JOIN`` của view); với DWH hợp lệ khóa ngoại luôn có đích.
- ``member_code`` lấy từ phiên bản ``dim_member`` mà ``member_key`` của Fact trỏ tới; ``member_name``
  lấy từ phiên bản ``is_current`` cùng ``member_code`` (NULL khi mã không có phiên bản hiện hành).
- Unknown_Member của thành viên: mã trùng mã của dòng ``dim_member`` có ``member_key = -1``.
- Xếp hạng theo ``(-exec_qty, member_code.encode("utf-8"))`` (khớp ``COLLATE "C"`` trên UTF-8).
- Open/Close theo ``(exec_time, trade_id.encode("utf-8"))`` trên dòng có ``exec_time`` và
  ``match_price`` khác NULL; High/Low trên mọi ``match_price`` khác NULL.
- Tỷ số: thương chính xác (``Fraction``) làm tròn nửa xa số 0 tới 6 chữ số thập phân; NULL khi mẫu
  số bằng 0. Phép tính chính xác bao hàm kết quả của "Decimal độ chính xác 50 rồi ``round6``" trong
  design và không có lỗi làm tròn kép ở trường hợp biên.

Mỗi dòng kết quả là ``dict`` có đúng cột và thứ tự cột của View_Manifest (``VIEW_COLUMNS``); các
hàm trả dòng sắp theo khóa grain (NULL đứng cuối).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Context, Decimal
from fractions import Fraction
from typing import Any

__all__ = [
    "DWH_COLUMNS",
    "DWH_TABLES",
    "DwhData",
    "REFERENCES",
    "UNKNOWN_KEY",
    "VIEW_COLUMNS",
    "WINDOW_DAYS",
    "anchor_date",
    "date_of_key",
    "ratio",
    "ref_calendar",
    "ref_commodity_group_activity",
    "ref_contract_daily_ohlc",
    "ref_member_activity",
    "ref_member_market_share",
    "ref_trading_overview",
    "round6",
    "window_30",
]

UNKNOWN_KEY = -1
WINDOW_DAYS = 30
_SCALE = 10**6
_ZERO = Decimal(0)
_CTX = Context(prec=200)

#: Trường của ``DwhData`` -> bảng DWH (schema ``dwh``).
DWH_TABLES: Mapping[str, str] = {
    "dim_date": "dim_date",
    "dim_member": "dim_member",
    "dim_contract": "dim_contract",
    "dim_commodity": "dim_commodity",
    "fact_orders": "fact_orders",
    "fact_trades": "fact_trades",
    "summary": "fact_daily_trading_summary",
}

#: Cột KPI_Reference đọc của mỗi trường ``DwhData`` (tên cột theo Schema_Manifest).
DWH_COLUMNS: Mapping[str, tuple[str, ...]] = {
    "dim_date": ("date_key", "full_date", "year", "quarter", "month", "day_of_month", "day_of_week", "is_weekend"),
    "dim_member": ("member_key", "member_code", "member_name", "is_current"),
    "dim_contract": ("contract_key", "contract_code", "contract_name", "commodity_code", "commodity_key"),
    "dim_commodity": ("commodity_key", "commodity_group_code"),
    "fact_orders": ("trade_date_key", "member_key", "contract_key", "order_qty", "exec_qty", "cancel_qty"),
    "fact_trades": ("trade_id", "trade_date_key", "contract_key", "match_price", "match_qty", "exec_time"),
    "summary": ("summary_date_key", "member_key", "buy_match_qty", "sell_match_qty"),
}

#: Cột đầu ra của mỗi Analytics_View theo thứ tự View_Manifest.
VIEW_COLUMNS: Mapping[str, tuple[str, ...]] = {
    "v_calendar": ("date_key", "full_date", "year", "quarter", "month", "day_of_month", "day_of_week", "is_weekend"),
    "v_powerbi_trading_overview": (
        "date_key", "full_date", "year", "quarter", "month",
        "order_count", "executed_order_count", "order_qty", "exec_qty", "cancel_qty",
        "trade_row_count", "match_qty", "order_to_trade_ratio",
    ),
    "v_member_activity": (
        "date_key", "member_code", "member_name", "is_unknown_member",
        "order_count", "executed_order_count", "order_qty", "exec_qty",
        "buy_match_qty", "sell_match_qty", "order_to_trade_ratio",
    ),
    "v_member_market_share": (
        "member_code", "member_name", "is_unknown_member", "exec_qty", "share_ratio", "rank_no", "is_top10",
    ),
    "v_commodity_group_activity": (
        "date_key", "commodity_group_code", "order_count", "executed_order_count", "exec_qty",
    ),
    "v_contract_daily_ohlc": (
        "date_key", "contract_key", "contract_code", "contract_name", "commodity_code",
        "open_price", "close_price", "high_price", "low_price",
        "match_qty", "trade_row_count", "first_exec_time", "last_exec_time",
    ),
}


@dataclass(frozen=True)
class DwhData:
    """Dòng Dimension và Fact (mỗi dòng là ``Mapping`` tên cột -> giá trị, NULL là ``None``)."""

    dim_date: Sequence[Mapping[str, Any]] = ()
    dim_member: Sequence[Mapping[str, Any]] = ()
    dim_contract: Sequence[Mapping[str, Any]] = ()
    dim_commodity: Sequence[Mapping[str, Any]] = ()
    fact_orders: Sequence[Mapping[str, Any]] = ()
    fact_trades: Sequence[Mapping[str, Any]] = ()
    summary: Sequence[Mapping[str, Any]] = ()


# ---------------------------------------------------------------------------
# Số học
# ---------------------------------------------------------------------------


def _fraction(x: int | Decimal | Fraction) -> Fraction:
    if isinstance(x, bool) or not isinstance(x, (int, Decimal, Fraction)):
        raise TypeError(f"cần int hoặc Decimal, nhận {type(x).__name__}")
    if isinstance(x, Decimal) and not x.is_finite():
        raise ValueError("giá trị Decimal không hữu hạn")
    return Fraction(x)


def _round_half_away6(q: Fraction) -> Decimal:
    """Làm tròn chính xác ``q`` tới 6 chữ số thập phân, nửa xa số 0; kết quả có scale 6."""
    scaled = abs(q) * _SCALE
    whole, rem = divmod(scaled.numerator, scaled.denominator)
    if 2 * rem >= scaled.denominator:
        whole += 1
    return Decimal(-whole if q < 0 else whole).scaleb(-6)


def round6(x: int | Decimal) -> Decimal:
    """Làm tròn nửa xa số 0 (``ROUND_HALF_UP`` của ``decimal``) tới 6 chữ số thập phân."""
    return _round_half_away6(_fraction(x))


def ratio(num: int | Decimal, den: int | Decimal) -> Decimal | None:
    """``num / den`` làm tròn 6 chữ số (nửa xa số 0); ``None`` khi ``den == 0``."""
    d = _fraction(den)
    if d == 0:
        return None
    return _round_half_away6(_fraction(num) / d)


def _qty(value: Any) -> Decimal:
    """Số đo cho phép cộng: NULL là 0; ``int``/``Decimal`` giữ nguyên giá trị."""
    if value is None:
        return _ZERO
    if isinstance(value, bool):
        raise TypeError("số đo không được là bool")
    if isinstance(value, Decimal):
        return value
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, str):
        return Decimal(value)
    raise TypeError(f"số đo không hỗ trợ kiểu {type(value).__name__}")


def _add(a: Decimal, b: Decimal) -> Decimal:
    """Cộng chính xác (độ chính xác đủ lớn để không làm tròn tổng của cột ``numeric``)."""
    return _CTX.add(a, b)


def _sum(values: Iterable[Any]) -> Decimal:
    total = _ZERO
    for v in values:
        total = _add(total, _qty(v))
    return total


def _is_executed(order: Mapping[str, Any]) -> bool:
    v = order.get("exec_qty")
    return v is not None and _qty(v) > 0


# ---------------------------------------------------------------------------
# Tiện ích nối và sắp xếp
# ---------------------------------------------------------------------------


def _index(rows: Iterable[Mapping[str, Any]], key: str) -> dict[Any, Mapping[str, Any]]:
    out: dict[Any, Mapping[str, Any]] = {}
    for r in rows:
        out.setdefault(r[key], r)
    return out


def _sort_part(value: Any) -> tuple:
    """Khóa sắp xếp một cột grain: NULL đứng cuối, chuỗi theo byte UTF-8."""
    if value is None:
        return (1,)
    if isinstance(value, str):
        return (0, value.encode("utf-8"))
    return (0, value)


def _sorted(rows: list[dict[str, Any]], grain: Sequence[str]) -> list[dict[str, Any]]:
    return sorted(rows, key=lambda r: tuple(_sort_part(r[g]) for g in grain))


def _row(view: str, values: Mapping[str, Any]) -> dict[str, Any]:
    return {c: values[c] for c in VIEW_COLUMNS[view]}


def _current_names(dim_member: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """``member_code`` -> ``member_name`` của phiên bản ``is_current``."""
    out: dict[str, Any] = {}
    for m in dim_member:
        if m.get("is_current") is True:
            out.setdefault(m["member_code"], m.get("member_name"))
    return out


def _unknown_codes(dim_member: Iterable[Mapping[str, Any]]) -> frozenset[str]:
    return frozenset(m["member_code"] for m in dim_member if m["member_key"] == UNKNOWN_KEY)


def _member_code_of(member_by_key: Mapping[Any, Mapping[str, Any]], member_key: Any) -> tuple[bool, Any]:
    m = member_by_key.get(member_key)
    return (False, None) if m is None else (True, m["member_code"])


# ---------------------------------------------------------------------------
# Tham chiếu của từng Analytics_View
# ---------------------------------------------------------------------------


def ref_calendar(d: DwhData) -> list[dict[str, Any]]:
    """``mart.v_calendar``: một dòng cho mỗi dòng ``dim_date`` (Req 4.4)."""
    rows = [_row("v_calendar", r) for r in d.dim_date]
    return _sorted(rows, ("date_key",))


def ref_trading_overview(d: DwhData) -> list[dict[str, Any]]:
    """``mart.v_powerbi_trading_overview``: tổng quan theo ngày (Req 4.1–4.3, 5.1, 5.2)."""
    dates = _index(d.dim_date, "date_key")
    orders_by_day: dict[Any, list[Mapping[str, Any]]] = {}
    trades_by_day: dict[Any, list[Mapping[str, Any]]] = {}
    for o in d.fact_orders:
        orders_by_day.setdefault(o["trade_date_key"], []).append(o)
    for t in d.fact_trades:
        trades_by_day.setdefault(t["trade_date_key"], []).append(t)

    rows: list[dict[str, Any]] = []
    for key in set(orders_by_day) | set(trades_by_day):
        dd = dates.get(key)
        if dd is None:  # JOIN dwh.dim_date (khóa ngoại bảo đảm có đích)
            continue
        os_, ts = orders_by_day.get(key, []), trades_by_day.get(key, [])
        order_count = len(os_)
        executed = sum(1 for o in os_ if _is_executed(o))
        rows.append(_row("v_powerbi_trading_overview", {
            "date_key": key,
            "full_date": dd.get("full_date"),
            "year": dd.get("year"),
            "quarter": dd.get("quarter"),
            "month": dd.get("month"),
            "order_count": order_count,
            "executed_order_count": executed,
            "order_qty": _sum(o.get("order_qty") for o in os_),
            "exec_qty": _sum(o.get("exec_qty") for o in os_),
            "cancel_qty": _sum(o.get("cancel_qty") for o in os_),
            "trade_row_count": len(ts),
            "match_qty": _sum(t.get("match_qty") for t in ts),
            "order_to_trade_ratio": ratio(order_count, executed),
        }))
    return _sorted(rows, ("date_key",))


def ref_member_activity(d: DwhData) -> list[dict[str, Any]]:
    """``mart.v_member_activity``: theo (ngày, mã thành viên) (Req 5.3, 6.1, 6.2, 6.7)."""
    member_by_key = _index(d.dim_member, "member_key")
    names = _current_names(d.dim_member)
    unknown = _unknown_codes(d.dim_member)

    orders_by_key: dict[tuple[Any, Any], list[Mapping[str, Any]]] = {}
    for o in d.fact_orders:
        found, code = _member_code_of(member_by_key, o["member_key"])
        if found:
            orders_by_key.setdefault((o["trade_date_key"], code), []).append(o)
    summaries: dict[tuple[Any, Any], list[Mapping[str, Any]]] = {}
    for s in d.summary:
        found, code = _member_code_of(member_by_key, s["member_key"])
        if found:
            summaries.setdefault((s["summary_date_key"], code), []).append(s)

    rows: list[dict[str, Any]] = []
    for key in set(orders_by_key) | set(summaries):
        date_key, code = key
        os_, ss = orders_by_key.get(key, []), summaries.get(key, [])
        order_count = len(os_)
        executed = sum(1 for o in os_ if _is_executed(o))
        rows.append(_row("v_member_activity", {
            "date_key": date_key,
            "member_code": code,
            "member_name": names.get(code),
            "is_unknown_member": code in unknown,
            "order_count": order_count,
            "executed_order_count": executed,
            "order_qty": _sum(o.get("order_qty") for o in os_),
            "exec_qty": _sum(o.get("exec_qty") for o in os_),
            "buy_match_qty": _sum(s.get("buy_match_qty") for s in ss),
            "sell_match_qty": _sum(s.get("sell_match_qty") for s in ss),
            "order_to_trade_ratio": ratio(order_count, executed),
        }))
    return _sorted(rows, ("date_key", "member_code"))


def ref_member_market_share(d: DwhData) -> list[dict[str, Any]]:
    """``mart.v_member_market_share``: thị phần và hạng theo mã thành viên (Req 6.3–6.7).

    Mẫu số là tổng ``exec_qty`` của mọi dòng ``fact_orders`` (gồm Unknown_Member, PA4-03).
    """
    member_by_key = _index(d.dim_member, "member_key")
    names = _current_names(d.dim_member)
    unknown = _unknown_codes(d.dim_member)

    per_code: dict[Any, Decimal] = {}
    for o in d.fact_orders:
        found, code = _member_code_of(member_by_key, o["member_key"])
        if found:
            per_code[code] = _add(per_code.get(code, _ZERO), _qty(o.get("exec_qty")))
    total = _sum(o.get("exec_qty") for o in d.fact_orders)

    ranked = sorted(
        (c for c in per_code if c not in unknown),
        key=lambda c: (_CTX.minus(per_code[c]), c.encode("utf-8")),
    )
    ranks = {c: i for i, c in enumerate(ranked, start=1)}

    rows: list[dict[str, Any]] = []
    for code, qty in per_code.items():
        rank_no = ranks.get(code)
        rows.append(_row("v_member_market_share", {
            "member_code": code,
            "member_name": names.get(code),
            "is_unknown_member": code in unknown,
            "exec_qty": qty,
            "share_ratio": ratio(qty, total),
            "rank_no": rank_no,
            "is_top10": rank_no is not None and rank_no <= 10,
        }))
    return _sorted(rows, ("member_code",))


def ref_commodity_group_activity(d: DwhData) -> list[dict[str, Any]]:
    """``mart.v_commodity_group_activity``: theo (ngày, nhóm hàng hóa); NULL là một nhóm (Req 7.1, 7.2)."""
    contracts = _index(d.dim_contract, "contract_key")
    commodities = _index(d.dim_commodity, "commodity_key")

    groups: dict[tuple[Any, Any], list[Mapping[str, Any]]] = {}
    for o in d.fact_orders:
        ct = contracts.get(o["contract_key"])
        if ct is None:
            continue
        dc = commodities.get(ct["commodity_key"])
        if dc is None:
            continue
        groups.setdefault((o["trade_date_key"], dc.get("commodity_group_code")), []).append(o)

    rows = [
        _row("v_commodity_group_activity", {
            "date_key": date_key,
            "commodity_group_code": group,
            "order_count": len(os_),
            "executed_order_count": sum(1 for o in os_ if _is_executed(o)),
            "exec_qty": _sum(o.get("exec_qty") for o in os_),
        })
        for (date_key, group), os_ in groups.items()
    ]
    return _sorted(rows, ("date_key", "commodity_group_code"))


def ref_contract_daily_ohlc(d: DwhData) -> list[dict[str, Any]]:
    """``mart.v_contract_daily_ohlc``: OHLC theo (ngày, hợp đồng) (Req 8.1–8.5)."""
    contracts = _index(d.dim_contract, "contract_key")
    groups: dict[tuple[Any, Any], list[Mapping[str, Any]]] = {}
    for t in d.fact_trades:
        if t["contract_key"] in contracts:
            groups.setdefault((t["trade_date_key"], t["contract_key"]), []).append(t)

    rows: list[dict[str, Any]] = []
    for (date_key, contract_key), ts in groups.items():
        ct = contracts[contract_key]
        priced = [t for t in ts if t.get("exec_time") is not None and t.get("match_price") is not None]
        ordered = sorted(priced, key=lambda t: (t["exec_time"], t["trade_id"].encode("utf-8")))
        prices = [_qty(t["match_price"]) for t in ts if t.get("match_price") is not None]
        times = [t["exec_time"] for t in ts if t.get("exec_time") is not None]
        rows.append(_row("v_contract_daily_ohlc", {
            "date_key": date_key,
            "contract_key": contract_key,
            "contract_code": ct.get("contract_code"),
            "contract_name": ct.get("contract_name"),
            "commodity_code": ct.get("commodity_code"),
            "open_price": _qty(ordered[0]["match_price"]) if ordered else None,
            "close_price": _qty(ordered[-1]["match_price"]) if ordered else None,
            "high_price": max(prices) if prices else None,
            "low_price": min(prices) if prices else None,
            "match_qty": _sum(t.get("match_qty") for t in ts),
            "trade_row_count": len(ts),
            "first_exec_time": min(times) if times else None,
            "last_exec_time": max(times) if times else None,
        }))
    return _sorted(rows, ("date_key", "contract_key"))


#: Tên Analytics_View -> hàm KPI_Reference, theo thứ tự View_Manifest.
REFERENCES: Mapping[str, Callable[[DwhData], list[dict[str, Any]]]] = {
    "v_calendar": ref_calendar,
    "v_powerbi_trading_overview": ref_trading_overview,
    "v_member_activity": ref_member_activity,
    "v_member_market_share": ref_member_market_share,
    "v_commodity_group_activity": ref_commodity_group_activity,
    "v_contract_daily_ohlc": ref_contract_daily_ohlc,
}


# ---------------------------------------------------------------------------
# Anchor_Date và cửa sổ 30 ngày (PA4-04, Req 12.2)
# ---------------------------------------------------------------------------


def date_of_key(date_key: int) -> date | None:
    """``YYYYMMDD`` -> ``date``; ``None`` với ``-1`` hoặc khóa không là ngày hợp lệ."""
    if isinstance(date_key, bool) or not isinstance(date_key, int) or date_key <= 0:
        return None
    year, rem = divmod(date_key, 10000)
    month, day = divmod(rem, 100)
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _as_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        return int(Decimal(str(value)))
    except (ArithmeticError, ValueError):
        return None


def _row_date(row: Mapping[str, Any]) -> date | None:
    """Ngày của dòng: ``full_date`` (``date`` hoặc chuỗi ISO), không có thì suy từ ``date_key``."""
    full = row.get("full_date")
    if isinstance(full, datetime):
        return full.date()
    if isinstance(full, date):
        return full
    if isinstance(full, str) and full:
        try:
            return date.fromisoformat(full[:10])
        except ValueError:
            pass
    key = _as_int(row.get("date_key"))
    return None if key is None else date_of_key(key)


def _has_activity(row: Mapping[str, Any]) -> bool:
    """Dòng có hoạt động: ``order_count > 0`` hoặc ``trade_row_count > 0``.

    Dòng không có cả hai cột (ví dụ dòng lịch) được coi là có hoạt động.
    """
    present = [c for c in ("order_count", "trade_row_count") if c in row]
    if not present:
        return True
    for c in present:
        v = row.get(c)
        if v is None:
            continue
        try:
            if Decimal(str(v)) > 0:
                return True
        except ArithmeticError:
            continue
    return False


def anchor_date(overview_rows: Iterable[Mapping[str, Any]]) -> int | None:
    """Anchor_Date: ``date_key`` lớn nhất khác ``-1`` của dòng có hoạt động; ``None`` khi không có."""
    best: int | None = None
    for r in overview_rows:
        key = _as_int(r.get("date_key"))
        if key is None or key == UNKNOWN_KEY or not _has_activity(r):
            continue
        if best is None or key > best:
            best = key
    return best


def window_30(rows: Iterable[Mapping[str, Any]], anchor: int | None) -> list[Mapping[str, Any]]:
    """Dòng có ngày trong ``[Anchor_Date - 29 ngày, Anchor_Date]``, bỏ ``date_key = -1``, ngày tăng dần.

    ``anchor`` là ``date_key`` dạng ``YYYYMMDD`` (kết quả của ``anchor_date``); ``None`` cho danh sách rỗng.
    """
    end = None if anchor is None else date_of_key(anchor)
    if end is None:
        return []
    start = end - timedelta(days=WINDOW_DAYS - 1)
    picked: list[tuple[date, Mapping[str, Any]]] = []
    for r in rows:
        if _as_int(r.get("date_key")) == UNKNOWN_KEY:
            continue
        day = _row_date(r)
        if day is not None and start <= day <= end:
            picked.append((day, r))
    picked.sort(key=lambda item: item[0])
    return [r for _, r in picked]
