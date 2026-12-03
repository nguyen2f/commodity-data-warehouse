"""Generator Hypothesis dùng chung của property test tính năng dwh-html-dashboard.

- ``kpi_results()``: KPI_Results_File hợp lệ (dạng JSON như ``reconcile.kpi_results_document``): dòng
  của 5 view dùng cho Dashboard_Data theo cột View_Manifest (``kpi_reference.VIEW_COLUMNS``), gồm view
  thiếu, view rỗng, dòng ``date_key = -1``, số đo NULL, ``commodity_group_code`` NULL, Unknown_Member
  (mã rỗng, ``is_unknown_member = true``), hợp đồng không xác định (khóa ``-1``), tên Unicode.
  ``v_member_market_share`` được suy từ ``v_member_activity`` (thị phần, hạng) để nhất quán.
- ``dashboard_data()``: Dashboard_Data hợp lệ theo mục Data Models của design (từ điển đã sắp, mảng
  cột, chỉ số hợp lệ, số JSON hữu hạn, ``all``, ``status``, ``truncation``, ``warnings``).
- ``filter_states(data)``: Filter_State cho một Dashboard_Data (preset, khoảng tự chọn hợp lệ/sai,
  nhóm, chuỗi tìm, hợp đồng, mã hàng hóa, cột sắp xếp).
- ``hostile_text()``: chuỗi chứa ``</script>``, ``<!--``, U+2028, U+2029, ``&``, ký tự điều khiển.
- ``csv_cells()``: ô bảng (chuỗi có ``,``, ``"``, CR, LF, ký tự kích hoạt công thức; số; NULL).
- ``search_alphabet``: bảng chữ được hỗ trợ cho tìm kiếm (ASCII, chữ Việt NFC, khoảng trắng).
- ``finite_floats()``: số thực hữu hạn trong ``[-1e12, 1e12]``, tối đa 6 chữ số thập phân.

Mọi mã, tên và định danh được sinh lúc chạy; file không chứa tên nguồn, giá trị mã, host hay IP.
"""

from __future__ import annotations

import string
import unicodedata
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any

from hypothesis import strategies as st

from dwh_analytics.kpi_reference import UNKNOWN_KEY, VIEW_COLUMNS, anchor_date, ratio
from dwh_analytics.reconcile import to_json_value

__all__ = [
    "DASHBOARD_VIEWS",
    "csv_cells",
    "dashboard_data",
    "date_key_of",
    "filter_states",
    "finite_floats",
    "hostile_text",
    "kpi_results",
    "search_alphabet",
    "search_text",
]

#: 5 Analytics_View mà Dashboard_Data đọc (design, Data Models).
DASHBOARD_VIEWS: tuple[str, ...] = (
    "v_powerbi_trading_overview",
    "v_member_activity",
    "v_member_market_share",
    "v_commodity_group_activity",
    "v_contract_daily_ohlc",
)

# ---------------------------------------------------------------------------
# Bảng chữ và chuỗi
# ---------------------------------------------------------------------------

_VI_LOWER = (
    "àáảãạăằắẳẵặâầấẩẫậđèéẻẽẹêềếểễệìíỉĩịòóỏõọôồốổỗộơờớởỡợùúủũụưừứửữựỳýỷỹỵ"
)
_VI_LETTERS = unicodedata.normalize("NFC", _VI_LOWER + _VI_LOWER.upper())

#: ASCII (chữ, số, dấu câu thường gặp), chữ Latin có dấu tiếng Việt dạng NFC, khoảng trắng (D7).
search_alphabet: str = string.ascii_letters + string.digits + "_-." + _VI_LETTERS + " "

# Mã: chữ hoa/thường, số, vài chữ Việt (thứ tự UTF-16 khác thứ tự locale); không có ký tự ngoài BMP.
_CODE_ALPHABET = "ABMZabmz019_-" + "ĐÉéầ"
_NAME_ALPHABET = search_alphabet + "<>&'\""

_codes = st.text(alphabet=_CODE_ALPHABET, min_size=1, max_size=10)
_names = st.one_of(st.none(), st.text(alphabet=_NAME_ALPHABET, max_size=30))

_HOSTILE_FRAGMENTS: tuple[str, ...] = (
    "</script>", "</SCRIPT", "<!--", "-->", "<script>", "</style>",
    "\u2028", "\u2029", "&", "&amp;", "<", ">", '"', "'", "\\", "/",
    "\x00", "\x01", "\x1f", "\x7f", "\t", "\r", "\n",
)


def hostile_text(max_parts: int = 6) -> st.SearchStrategy[str]:
    """Chuỗi Unicode ghép từ đoạn nguy hiểm cho HTML/JSON và chữ ngẫu nhiên (không có surrogate)."""
    part = st.one_of(st.sampled_from(_HOSTILE_FRAGMENTS), st.text(max_size=5))
    return st.lists(part, max_size=max_parts).map("".join)


def search_text(max_size: int = 6) -> st.SearchStrategy[str]:
    """Chuỗi tìm thành viên trên ``search_alphabet`` (có thể rỗng hoặc chỉ khoảng trắng)."""
    return st.text(alphabet=search_alphabet, max_size=max_size)


# ---------------------------------------------------------------------------
# Số
# ---------------------------------------------------------------------------

_FLOAT_LIMIT = 10**12


def finite_floats(min_value: float = -_FLOAT_LIMIT, max_value: float = _FLOAT_LIMIT) -> st.SearchStrategy[float]:
    """Số thực hữu hạn trong ``[min_value, max_value]`` (mặc định ``[-1e12, 1e12]``), ≤ 6 chữ số thập phân."""
    lo, hi = Decimal(str(min_value)), Decimal(str(max_value))
    return st.one_of(
        st.integers(min_value=int(lo), max_value=int(hi)).map(float),
        st.decimals(min_value=lo, max_value=hi, places=6, allow_nan=False, allow_infinity=False).map(float),
        st.sampled_from([0.0, 0.5, 1.5, 2.5, 0.0078125, 0.1, 0.000001, 0.0000005]).filter(
            lambda x: min_value <= x <= max_value
        ),
    )


_qty_float = finite_floats(0, 10**9)
_count = st.integers(min_value=0, max_value=1000)
_qty_decimal = st.one_of(
    st.sampled_from([0, 1, 2, 5]).map(Decimal),
    st.integers(min_value=0, max_value=10**9).map(Decimal),
    st.decimals(min_value=0, max_value=10**9, places=3, allow_nan=False, allow_infinity=False),
)
_qty_nullable = st.one_of(st.none(), _qty_decimal)
_price_decimal = st.decimals(min_value=0, max_value=10**7, places=6, allow_nan=False, allow_infinity=False)

_CSV_TRIGGERS: tuple[str, ...] = ("=", "+", "-", "@", "\t", "\r")


def csv_cells() -> st.SearchStrategy[Any]:
    """Ô của bảng: NULL, số hữu hạn (|x| < 1e15), chuỗi có ``,``, ``"``, CR, LF hoặc ký tự kích hoạt."""
    special = st.sampled_from((",", '"', "\r", "\n", "\r\n", " ", "'") + _CSV_TRIGGERS)
    text = st.lists(st.one_of(special, st.text(max_size=4)), max_size=5).map("".join)
    triggered = st.tuples(st.sampled_from(_CSV_TRIGGERS), text).map("".join)
    return st.one_of(st.none(), finite_floats(), text, triggered)


# ---------------------------------------------------------------------------
# Ngày
# ---------------------------------------------------------------------------

_ANCHOR_MIN = date(2026, 1, 1)
_ANCHOR_MAX = date(2034, 12, 31)


def date_key_of(d: date) -> int:
    """``date`` -> khóa ``YYYYMMDD``."""
    return d.year * 10000 + d.month * 100 + d.day


@st.composite
def _date_pool(draw: st.DrawFn, max_dates: int = 8, span_days: int = 120) -> list[date]:
    """Ngày không liên tục trong ``span_days`` ngày trước một ngày neo ngẫu nhiên (tăng dần, duy nhất)."""
    end = draw(st.dates(min_value=_ANCHOR_MIN, max_value=_ANCHOR_MAX))
    offsets = draw(st.lists(st.integers(min_value=0, max_value=span_days), min_size=1, max_size=max_dates, unique=True))
    return sorted(end - timedelta(days=o) for o in offsets)


def _utf16_key(s: str) -> bytes:
    return s.encode("utf-16-be")


def _json_row(view: str, values: dict[str, Any]) -> dict[str, Any]:
    return {c: to_json_value(values[c]) for c in VIEW_COLUMNS[view]}


def _qty0(v: Decimal | None) -> Decimal:
    return Decimal(0) if v is None else v


# ---------------------------------------------------------------------------
# KPI_Results_File
# ---------------------------------------------------------------------------


@st.composite
def kpi_results(draw: st.DrawFn, max_rows: int = 12) -> dict[str, Any]:
    """KPI_Results_File hợp lệ (xem docstring module); ``anchor_date_key`` theo ``kpi_reference.anchor_date``."""
    dates = draw(_date_pool())
    date_keys = [date_key_of(d) for d in dates]
    date_of = dict(zip(date_keys, dates))
    with_unknown_date = draw(st.booleans())
    key_pool = date_keys + ([UNKNOWN_KEY] if with_unknown_date else [])
    fact_key = st.sampled_from(key_pool)

    def date_cols(dk: int) -> dict[str, Any]:
        d = date_of.get(dk)
        if d is None:
            return {"full_date": None, "year": None, "quarter": None, "month": None}
        return {"full_date": d, "year": d.year, "quarter": (d.month - 1) // 3 + 1, "month": d.month}

    # Thành viên: Unknown_Member (mã rỗng) và mã sinh lúc chạy; tên NULL hoặc Unicode.
    codes = draw(st.lists(_codes, max_size=6, unique=True))
    members: list[tuple[str, Any, bool]] = [("", draw(_names), True)] + [(c, draw(_names), False) for c in codes]
    groups = draw(st.lists(_codes, min_size=1, max_size=3, unique=True)) + [None]
    commodity_codes = draw(st.lists(_codes, min_size=1, max_size=3, unique=True))
    contract_codes = draw(st.lists(_codes, max_size=4, unique=True))
    contracts: list[tuple[int, str, Any, Any]] = [(UNKNOWN_KEY, "", draw(_names), None)] + [
        (i, c, draw(_names), draw(st.one_of(st.none(), st.sampled_from(commodity_codes))))
        for i, c in enumerate(contract_codes, start=1)
    ]

    views: dict[str, list[dict[str, Any]]] = {}

    # v_powerbi_trading_overview: một dòng mỗi date_key
    overview_keys = draw(st.lists(fact_key, max_size=max_rows, unique=True))
    overview = []
    for dk in sorted(overview_keys):
        oc = draw(_count)
        ex = draw(st.integers(min_value=0, max_value=oc))
        overview.append(_json_row("v_powerbi_trading_overview", {
            "date_key": dk, **date_cols(dk),
            "order_count": oc, "executed_order_count": ex,
            "order_qty": draw(_qty_nullable), "exec_qty": draw(_qty_nullable), "cancel_qty": draw(_qty_nullable),
            "trade_row_count": draw(_count), "match_qty": draw(_qty_nullable),
            "order_to_trade_ratio": ratio(oc, ex),
        }))
    views["v_powerbi_trading_overview"] = overview

    # v_member_activity: một dòng mỗi (date_key, member_code)
    activity_keys = draw(st.lists(
        st.tuples(fact_key, st.integers(min_value=0, max_value=len(members) - 1)), max_size=max_rows, unique=True,
    ))
    activity = []
    exec_by_code: dict[str, Decimal] = {}
    orders_by_code: dict[str, int] = {}
    for dk, mi in sorted(activity_keys, key=lambda t: (t[0], _utf16_key(members[t[1]][0]))):
        code, name, unknown = members[mi]
        oc = draw(_count)
        ex = draw(st.integers(min_value=0, max_value=oc))
        eq = draw(_qty_nullable)
        exec_by_code[code] = exec_by_code.get(code, Decimal(0)) + _qty0(eq)
        orders_by_code[code] = orders_by_code.get(code, 0) + oc
        activity.append(_json_row("v_member_activity", {
            "date_key": dk, "member_code": code, "member_name": name, "is_unknown_member": unknown,
            "order_count": oc, "executed_order_count": ex,
            "order_qty": draw(_qty_nullable), "exec_qty": eq,
            "buy_match_qty": draw(_qty_nullable), "sell_match_qty": draw(_qty_nullable),
            "order_to_trade_ratio": ratio(oc, ex),
        }))
    views["v_member_activity"] = activity

    # v_member_market_share: suy từ hoạt động (mã có lệnh), Unknown_Member trong mẫu số, không xếp hạng.
    share_codes = [c for c in exec_by_code if orders_by_code.get(c, 0) > 0]
    total_exec = sum((exec_by_code[c] for c in share_codes), Decimal(0))
    info = {c: (n, u) for c, n, u in members}
    ranked = sorted((c for c in share_codes if not info[c][1]), key=lambda c: (-exec_by_code[c], _utf16_key(c)))
    rank_of = {c: i for i, c in enumerate(ranked, start=1)}
    views["v_member_market_share"] = [
        _json_row("v_member_market_share", {
            "member_code": c, "member_name": info[c][0], "is_unknown_member": info[c][1],
            "exec_qty": exec_by_code[c], "share_ratio": ratio(exec_by_code[c], total_exec),
            "rank_no": rank_of.get(c), "is_top10": rank_of.get(c) is not None and rank_of[c] <= 10,
        })
        for c in sorted(share_codes, key=_utf16_key)
    ]

    # v_commodity_group_activity: một dòng mỗi (date_key, commodity_group_code)
    group_keys = draw(st.lists(
        st.tuples(fact_key, st.integers(min_value=0, max_value=len(groups) - 1)), max_size=max_rows, unique=True,
    ))
    group_rows = []
    for dk, gi in sorted(group_keys):
        oc = draw(_count)
        group_rows.append(_json_row("v_commodity_group_activity", {
            "date_key": dk, "commodity_group_code": groups[gi],
            "order_count": oc, "executed_order_count": draw(st.integers(min_value=0, max_value=oc)),
            "exec_qty": draw(_qty_nullable),
        }))
    views["v_commodity_group_activity"] = group_rows

    # v_contract_daily_ohlc: một dòng mỗi (date_key, contract_key)
    ohlc_keys = draw(st.lists(
        st.tuples(fact_key, st.integers(min_value=0, max_value=len(contracts) - 1)), max_size=max_rows, unique=True,
    ))
    ohlc = []
    for dk, ci in sorted(ohlc_keys, key=lambda t: (t[0], contracts[t[1]][0])):
        ck, cc, cn, com = contracts[ci]
        prices = draw(st.lists(_price_decimal, min_size=1, max_size=4)) if draw(st.booleans()) else []
        first = last = None
        if prices:
            d = date_of.get(dk, _ANCHOR_MIN)
            first = datetime.combine(d, time(9, 0))
            last = first + timedelta(minutes=draw(st.integers(min_value=0, max_value=300)))
        ohlc.append(_json_row("v_contract_daily_ohlc", {
            "date_key": dk, "contract_key": ck, "contract_code": cc, "contract_name": cn, "commodity_code": com,
            "open_price": prices[0] if prices else None, "close_price": prices[-1] if prices else None,
            "high_price": max(prices) if prices else None, "low_price": min(prices) if prices else None,
            "match_qty": draw(_qty_nullable), "trade_row_count": draw(_count),
            "first_exec_time": first, "last_exec_time": last,
        }))
    views["v_contract_daily_ohlc"] = ohlc

    # View thiếu hoặc rỗng
    for name in DASHBOARD_VIEWS:
        mode = draw(st.sampled_from(("keep", "keep", "keep", "keep", "empty", "missing")))
        if mode == "empty":
            views[name] = []
        elif mode == "missing":
            del views[name]

    generated = draw(st.datetimes(
        min_value=datetime(2026, 1, 1), max_value=datetime(2035, 12, 31), timezones=st.just(timezone.utc),
    ))
    return {
        "generated_at": generated.isoformat(),
        "anchor_date_key": anchor_date(views.get("v_powerbi_trading_overview", [])),
        "views": views,
    }


# ---------------------------------------------------------------------------
# Dashboard_Data
# ---------------------------------------------------------------------------


@st.composite
def dashboard_data(draw: st.DrawFn, max_rows: int = 15, text: st.SearchStrategy[str] | None = None) -> dict[str, Any]:
    """Dashboard_Data hợp lệ theo Data Models; ``text`` thay chuỗi tên (ví dụ ``hostile_text()``)."""
    names = _names if text is None else st.one_of(st.none(), text)
    dates = draw(_date_pool())
    date_keys = [date_key_of(d) for d in dates]
    key_pool = date_keys + ([UNKNOWN_KEY] if draw(st.booleans()) else [])
    fact_key = st.sampled_from(key_pool)

    codes = draw(st.lists(_codes if text is None else st.one_of(_codes, text), max_size=6, unique=True))
    members = [["", draw(names), True]] + [[c, draw(names), False] for c in codes if c != ""]
    members = sorted(members, key=lambda m: _utf16_key(m[0]))
    group_codes = sorted(draw(st.lists(_codes, max_size=3, unique=True)), key=_utf16_key)
    groups: list[Any] = group_codes + ([None] if draw(st.booleans()) or not group_codes else [])
    commodity_codes = draw(st.lists(_codes, min_size=1, max_size=3, unique=True))
    contract_codes = draw(st.lists(_codes, max_size=4, unique=True))
    contracts = [[UNKNOWN_KEY, "", draw(names), None]] + [
        [i, c, draw(names), draw(st.one_of(st.none(), st.sampled_from(commodity_codes)))]
        for i, c in enumerate(contract_codes, start=1)
    ]

    def rows(n_idx: int, make: Any, with_idx: bool = True) -> list[list[Any]]:
        if with_idx:
            keys = draw(st.lists(
                st.tuples(fact_key, st.integers(min_value=0, max_value=n_idx - 1)), max_size=max_rows, unique=True,
            ))
            return [[dk, i, *make()] for dk, i in sorted(keys)]
        keys = draw(st.lists(fact_key, max_size=max_rows, unique=True))
        return [[dk, *make()] for dk in sorted(keys)]

    def day_vals() -> list[Any]:
        oc = draw(_count)
        return [oc, draw(st.integers(min_value=0, max_value=oc)), draw(_qty_float), draw(_qty_float),
                draw(_qty_float), draw(_count), draw(_qty_float)]

    def member_vals() -> list[Any]:
        oc = draw(_count)
        return [oc, draw(st.integers(min_value=0, max_value=oc)), draw(_qty_float), draw(_qty_float),
                draw(_qty_float), draw(_qty_float)]

    def group_vals() -> list[Any]:
        oc = draw(_count)
        return [oc, draw(st.integers(min_value=0, max_value=oc)), draw(_qty_float)]

    price = st.one_of(st.none(), finite_floats(0, 10**7))

    def ohlc_vals() -> list[Any]:
        return [draw(price), draw(price), draw(price), draw(price), draw(_qty_float), draw(_count)]

    days = rows(0, day_vals, with_idx=False)
    member_days = rows(len(members), member_vals)
    group_days = rows(len(groups), group_vals)
    ohlc = rows(len(contracts), ohlc_vals)

    # all.members: một dòng mỗi thành viên có lệnh; hạng 1..n cho thành viên khác Unknown_Member.
    share_idx = sorted(draw(st.lists(st.sampled_from(range(len(members))), unique=True, max_size=len(members))))
    ranks = iter(range(1, len(share_idx) + 1))
    all_members = [
        [None if members[i][2] else next(ranks), i, draw(_qty_float), draw(st.one_of(st.none(), finite_floats(0, 1))),
         *member_vals()]
        for i in share_idx
    ]
    all_groups = [[i, draw(_qty_float), *group_vals()[:2]] for i in range(len(groups)) if draw(st.booleans())]

    cards_text = st.text(alphabet=string.digits + ".,—", min_size=1, max_size=12)
    # Anchor_Date: thường là ngày lớn nhất; có thể null (Req 9.6) hoặc một ngày bất kỳ của dữ liệu.
    anchor = draw(st.one_of(st.just(max(date_keys)), st.none(), st.sampled_from(date_keys)))
    source_recon = draw(st.one_of(
        st.none(),
        st.just({"state": "UNREADABLE"}),
        st.fixed_dictionaries({
            "state": st.just("OK"),
            "generated_at": st.just("2026-01-02T03:04:05+00:00"),
            "overall": st.sampled_from(("PASS", "WARN", "FAIL")),
            "source_deleted_tables": st.integers(min_value=0, max_value=5),
            "source_deleted_keys": st.integers(min_value=0, max_value=100),
            "non_pass_tables": st.integers(min_value=0, max_value=5),
        }),
    ))
    view_state = draw(st.sampled_from(("MATCHED", "MISMATCHED", "UNAVAILABLE")))
    return {
        "format": "dwh-dashboard-data",
        "version": 1,
        "generated_at": "2026-12-01T06:12:05+07:00",
        "generated_local": "2026-12-01 06:12",
        "kpi_generated_at": draw(st.one_of(st.none(), st.just("2026-11-30T23:10:00+00:00"))),
        "kpi_generated_local": draw(st.one_of(st.none(), st.just("2026-12-01 06:10"))),
        "anchor_date_key": anchor,
        "side_labels": list(draw(st.sampled_from((("Mua", "Bán"), ("buy_match_qty", "sell_match_qty"))))),
        "members": members,
        "groups": groups,
        "contracts": contracts,
        "days": days,
        "member_days": member_days,
        "group_days": group_days,
        "ohlc": ohlc,
        "all": {
            "cards": {
                k: draw(cards_text)
                for k in ("match_qty", "trade_row_count", "order_count", "executed_order_count", "order_to_trade_ratio")
            },
            "members": all_members,
            "groups": all_groups,
        },
        "status": {
            "view_recon": {
                "state": view_state,
                "mismatched_views": draw(st.integers(min_value=1, max_value=6)) if view_state == "MISMATCHED" else 0,
                "generated_at": None if view_state == "UNAVAILABLE" else "2026-11-30T23:10:00+00:00",
            },
            "source_recon": source_recon,
        },
        "truncation": [],
        "warnings": sorted(draw(st.sets(st.sampled_from((
            "VIEW_RECON_MISMATCHED", "VIEW_RECON_UNAVAILABLE", "SOURCE_RECON_ATTENTION",
            "SOURCE_RECON_UNREADABLE", "PRECISION_LIMIT", "SIDE_LABELS_FALLBACK",
        ))))),
    }


# ---------------------------------------------------------------------------
# Filter_State
# ---------------------------------------------------------------------------

_bad_dates = st.sampled_from(("", "2026-02-30", "2026-13-01", "20260101", "2026-1-1", "abcd-ef-gh", "2026-00-10"))


def _iso(d: date) -> str:
    return d.isoformat()


@st.composite
def filter_states(draw: st.DrawFn, data: dict[str, Any]) -> dict[str, Any]:
    """Filter_State cho ``data``: preset, ``start``/``end`` (hợp lệ, đảo ngược hoặc sai), nhóm, tìm, hợp đồng."""
    keys = sorted({r[0] for name in ("days", "member_days", "group_days", "ohlc") for r in data[name] if r[0] != -1})
    near = [date(k // 10000, k // 100 % 100, k % 100) for k in keys] or [_ANCHOR_MIN]
    any_date = st.one_of(
        st.sampled_from(near).flatmap(lambda d: st.integers(min_value=-3, max_value=3).map(lambda o: d + timedelta(days=o))),
        st.dates(min_value=_ANCHOR_MIN - timedelta(days=200), max_value=_ANCHOR_MAX + timedelta(days=200)),
    )
    preset = draw(st.sampled_from(("7", "30", "90", "all", "custom")))
    start = end = ""
    if preset == "custom":
        kind = draw(st.sampled_from(("valid", "valid", "reversed", "bad")))
        a, b = sorted((draw(any_date), draw(any_date)))
        if kind == "valid":
            start, end = _iso(a), _iso(b)
        elif kind == "reversed":
            start, end = _iso(b + timedelta(days=1)), _iso(a)
        else:
            start = draw(st.one_of(_bad_dates, st.just(_iso(a))))
            end = draw(_bad_dates)
    n_groups = len(data["groups"])
    groups = draw(st.one_of(
        st.none(),
        st.sets(st.integers(min_value=0, max_value=max(n_groups - 1, 0)), max_size=n_groups).map(sorted)
        if n_groups else st.just([]),
    ))
    contracts = data["contracts"]
    contract = draw(st.one_of(st.none(), st.integers(min_value=0, max_value=len(contracts) - 1))) if contracts else None
    commodity_pool = sorted({c[3] for c in contracts if c[3] is not None})
    commodity = draw(st.one_of(st.none(), st.sampled_from(commodity_pool))) if commodity_pool else None
    member_text = [m[0] for m in data["members"]] + [m[1] for m in data["members"] if m[1]]
    search = draw(st.one_of(
        search_text(),
        st.sampled_from(member_text).flatmap(
            lambda s: st.tuples(st.integers(0, len(s)), st.integers(0, len(s))).map(
                lambda t: s[min(t):max(t)]
            )
        ) if member_text else search_text(),
    ))
    return {
        "preset": preset,
        "start": start,
        "end": end,
        "groups": groups,
        "search": search,
        "contract": contract,
        "commodity": commodity,
        "sort": {"col": draw(st.integers(min_value=0, max_value=7)), "desc": draw(st.booleans())},
    }
