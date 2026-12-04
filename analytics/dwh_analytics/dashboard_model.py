"""Dashboard_Model: đặc tả Python thuần của lõi JavaScript ``assets/dashboard_core.js``.

Mỗi hàm ở đây có hàm JS cùng tên kiểu camelCase (``resolve_range`` -> ``resolveRange``) với cùng ngữ
nghĩa; differential test (Property 13) so kết quả hai bên bằng nhau tuyệt đối qua JSON. Vì vậy mã
Python mô phỏng đúng hành vi JS (design D7):

- Cộng số đo bằng ``float`` (double) theo đúng thứ tự dòng, bắt đầu từ ``0.0``.
- ``round6(x) = floor(x * 1e6 + 0.5) / 1e6``; bản JS PHẢI viết ``Math.floor(x * 1e6 + 0.5) / 1e6``
  (không dùng ``Math.round``, vốn khác ``floor(x + 0.5)`` ở vài giá trị biên).
- ``fmt_number``/``csv_number`` làm tròn như ``Number.prototype.toFixed(6)``: trên giá trị nhị phân
  chính xác, nửa xa số 0 (``Decimal(x).quantize(1e-6, ROUND_HALF_UP)``).
- So sánh chuỗi theo thứ tự đơn vị mã UTF-16 (toán tử ``<`` của JS): so byte ``utf-16-be``.
- Tìm kiếm không phân biệt hoa thường bằng ``str.strip().lower()`` (JS: ``trim().toLowerCase()``);
  tương đương JS–Python được bảo đảm trên bảng chữ hỗ trợ: ASCII, chữ Latin có dấu tiếng Việt dạng
  NFC, khoảng trắng.

Cột của các mảng dòng Dashboard_Data (design, Data Models):

- ``days``: ``date_key, order_count, executed_order_count, order_qty, exec_qty, cancel_qty,
  trade_row_count, match_qty``
- ``member_days``: ``date_key, member_idx, order_count, executed_order_count, order_qty, exec_qty,
  buy_match_qty, sell_match_qty``
- ``group_days``: ``date_key, group_idx, order_count, executed_order_count, exec_qty``
- ``ohlc``: ``date_key, contract_idx, open, high, low, close, match_qty, trade_row_count``
- ``members``: ``[member_code, member_name, is_unknown_member]``; ``groups``: ``commodity_group_code``
  hoặc ``None``; ``contracts``: ``[contract_key, contract_code, contract_name, commodity_code]``.

Mọi hàm thuần: không I/O, không thời gian hiện tại, chỉ thư viện chuẩn.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Context, Decimal
from functools import cmp_to_key
from typing import Any, Iterable, Sequence

__all__ = [
    "INVALID",
    "NULL_TEXT",
    "PRESET_DAYS",
    "Range",
    "close_series",
    "compare_utf16",
    "csv_number",
    "daily_series",
    "date_to_key",
    "fmt_number",
    "fmt_percent",
    "group_slices",
    "in_range",
    "key_to_date",
    "matches_search",
    "member_rows",
    "nice_ticks",
    "ohlc_direction",
    "ohlc_rows",
    "overview",
    "pct_change",
    "prev_range",
    "resolve_range",
    "round6",
    "scatter",
    "shares",
    "sort_rows",
    "tick_indices",
    "to_csv",
    "top10",
]

#: Kết quả của ``resolve_range`` khi khoảng tự chọn sai (Req 9.5).
INVALID = "INVALID"
#: Hiển thị NULL (PA-HD-15).
NULL_TEXT = "—"
#: Date_Preset dạng số -> số ngày lịch kết thúc tại Anchor_Date (PA-HD-09).
PRESET_DAYS: dict[str, int] = {"7": 7, "30": 30, "90": 90}

UNKNOWN_DATE_KEY = -1
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_CSV_TRIGGERS = ("=", "+", "-", "@", "\t", "\r")
_QUANT = Decimal("0.000001")
_DEC_CTX = Context(prec=80)


@dataclass(frozen=True)
class Range:
    """Khoảng ``date_key`` ``[lo, hi]`` (``None`` = không giới hạn); ``include_unknown`` giữ dòng ``-1``."""

    lo: int | None
    hi: int | None
    include_unknown: bool


# ---------------------------------------------------------------------------
# Ngày và khoảng ngày (Req 9)
# ---------------------------------------------------------------------------


def key_to_date(k: int) -> date | None:
    """``YYYYMMDD`` -> ``date``; ``None`` với ``-1`` hoặc khóa không phải ngày hợp lệ."""
    if isinstance(k, bool) or not isinstance(k, int) or k < 10000101:
        return None
    try:
        return date(k // 10000, k // 100 % 100, k % 100)
    except ValueError:
        return None


def date_to_key(d: date) -> int:
    """``date`` -> ``YYYYMMDD``."""
    return d.year * 10000 + d.month * 100 + d.day


def _parse_iso(s: str | None) -> date | None:
    """Chuỗi ``YYYY-MM-DD`` (chữ số ASCII, ngày lịch có thật, năm 0001..9999) -> ``date``; sai -> ``None``."""
    if not isinstance(s, str) or not _ISO_DATE.fullmatch(s):
        return None
    try:
        return date(int(s[0:4]), int(s[5:7]), int(s[8:10]))
    except ValueError:
        return None


def resolve_range(anchor: int | None, preset: str, start: str | None = None, end: str | None = None) -> Range | str:
    """Filter_State ngày -> ``Range`` hoặc ``INVALID``.

    - ``"7"``/``"30"``/``"90"`` có Anchor_Date: ``[anchor − (n − 1) ngày, anchor]``, loại ``-1``.
    - ``"7"``/``"30"``/``"90"`` không có Anchor_Date hợp lệ, hoặc ``"all"``: mọi dòng gồm ``-1``.
    - ``"custom"``: ``start``/``end`` hợp lệ và ``start <= end`` -> ``[start, end]`` loại ``-1``;
      ngược lại ``INVALID``.
    - Preset khác: ``ValueError``.
    """
    if preset == "all":
        return Range(None, None, True)
    if preset in PRESET_DAYS:
        a = key_to_date(anchor) if anchor is not None else None
        if a is None:
            return Range(None, None, True)
        return Range(date_to_key(a - timedelta(days=PRESET_DAYS[preset] - 1)), date_to_key(a), False)
    if preset == "custom":
        s, e = _parse_iso(start), _parse_iso(end)
        if s is None or e is None or s > e:
            return INVALID
        return Range(date_to_key(s), date_to_key(e), False)
    raise ValueError("preset không hợp lệ")


def in_range(date_key: int, r: Range) -> bool:
    """Dòng có ``date_key`` thuộc ``r`` hay không (``-1`` theo ``include_unknown``)."""
    if date_key == UNKNOWN_DATE_KEY:
        return r.include_unknown
    return (r.lo is None or date_key >= r.lo) and (r.hi is None or date_key <= r.hi)


# ---------------------------------------------------------------------------
# Tổng hợp (Req 6, 7, 8, 12.4)
# ---------------------------------------------------------------------------


def _num(v: Any) -> float:
    """Số đo của dòng -> ``float``; ``None`` là ``0`` (JS: ``v === null ? 0 : v``)."""
    return 0.0 if v is None else float(v)


def round6(x: float) -> float:
    """Làm tròn 6 chữ số: ``floor(x * 1e6 + 0.5) / 1e6`` (JS: ``Math.floor(x * 1e6 + 0.5) / 1e6``)."""
    return math.floor(x * 1e6 + 0.5) / 1e6


def _ratio(num: float, den: float) -> float | None:
    return None if den == 0 else round6(num / den)


def overview(days: Sequence[Sequence[Any]], r: Range) -> dict[str, Any]:
    """Thẻ KPI của khoảng: tổng các cột ``days`` thuộc ``r`` và Order_To_Trade_Ratio (Req 6.2)."""
    oc = ex = trc = mq = eq = 0.0
    for row in days:
        if not in_range(row[0], r):
            continue
        oc += _num(row[1])
        ex += _num(row[2])
        eq += _num(row[4])
        trc += _num(row[6])
        mq += _num(row[7])
    return {
        "order_count": oc,
        "executed_order_count": ex,
        "trade_row_count": trc,
        "match_qty": mq,
        "exec_qty": eq,
        "ratio": _ratio(oc, ex),
    }


def daily_series(days: Sequence[Sequence[Any]], r: Range) -> list[tuple[int, float]]:
    """Khối lượng khớp theo ngày: một điểm mỗi ngày lịch của khoảng, ngày thiếu là ``0`` (Req 6.3).

    Biên ``None`` của ``r`` lấy ``date_key`` nhỏ nhất/lớn nhất khác ``-1`` của ``days``; dòng ``-1``
    không có điểm. Không có biên xác định được -> ``[]``.
    """
    per_day: dict[int, float] = {}
    lo_data: int | None = None
    hi_data: int | None = None
    for row in days:
        k = row[0]
        if k == UNKNOWN_DATE_KEY or not in_range(k, r):
            continue
        per_day[k] = per_day.get(k, 0.0) + _num(row[7])
        lo_data = k if lo_data is None or k < lo_data else lo_data
        hi_data = k if hi_data is None or k > hi_data else hi_data
    lo = r.lo if r.lo is not None else lo_data
    hi = r.hi if r.hi is not None else hi_data
    d, last = (key_to_date(lo) if lo is not None else None), (key_to_date(hi) if hi is not None else None)
    if d is None or last is None:
        return []
    out: list[tuple[int, float]] = []
    while d <= last:
        k = date_to_key(d)
        out.append((k, per_day.get(k, 0.0)))
        d += timedelta(days=1)
    return out


def compare_utf16(a: str, b: str) -> int:
    """So sánh theo thứ tự đơn vị mã UTF-16 (như ``<`` của JS): ``-1``, ``0`` hoặc ``1``."""
    ka, kb = _utf16(a), _utf16(b)
    return -1 if ka < kb else (1 if ka > kb else 0)


def _utf16(s: str) -> bytes:
    return s.encode("utf-16-be", "surrogatepass")


def group_slices(
    group_days: Sequence[Sequence[Any]],
    groups: Sequence[str | None],
    r: Range,
    selected: Iterable[int] | None,
) -> list[tuple[int, float, float, float]]:
    """Lát donut/bảng theo nhóm: ``(group_idx, exec_qty, order_count, executed)`` (Req 6.4, 6.5).

    Chỉ nhóm có dòng trong khoảng; sắp theo mã nhóm UTF-16 tăng dần, nhóm ``None`` cuối, rồi chỉ số.
    ``selected`` khác ``None`` chỉ giữ chỉ số trong tập.
    """
    keep = None if selected is None else set(selected)
    acc: dict[int, list[float]] = {}
    for row in group_days:
        if not in_range(row[0], r):
            continue
        gi = row[1]
        if keep is not None and gi not in keep:
            continue
        a = acc.setdefault(gi, [0.0, 0.0, 0.0])
        a[0] += _num(row[4])
        a[1] += _num(row[2])
        a[2] += _num(row[3])

    def key(gi: int) -> tuple[bool, bytes, int]:
        code = groups[gi]
        return (code is None, _utf16(code or ""), gi)

    return [(gi, acc[gi][0], acc[gi][1], acc[gi][2]) for gi in sorted(acc, key=key)]


def matches_search(code: str | None, name: str | None, needle: str) -> bool:
    """Mã hoặc tên chứa ``needle.strip()`` không phân biệt hoa thường; chuỗi rỗng khớp mọi dòng (Req 7.7)."""
    n = (needle or "").strip().lower()
    if not n:
        return True
    return n in (code or "").lower() or n in (name or "").lower()


def member_rows(
    member_days: Sequence[Sequence[Any]],
    members: Sequence[Sequence[Any]],
    r: Range,
    search: str = "",
) -> list[dict[str, Any]]:
    """Bảng thành viên của khoảng, đã xếp hạng (Req 7.1, 7.2, 7.6, 7.7).

    - Cộng theo chỉ số thành viên các dòng thuộc khoảng; giữ thành viên có ``order_count > 0`` hoặc
      ``buy + sell > 0``.
    - Mẫu số thị phần là tổng ``exec_qty`` mọi dòng thuộc khoảng (gồm Unknown_Member);
      ``share = round6(exec / total)`` hoặc ``None`` khi tổng bằng 0.
    - ``rank`` 1..n cho thành viên không Unknown_Member có ``order_count > 0`` theo
      (``exec_qty`` giảm dần, ``member_code`` UTF-16 tăng dần, chỉ số); còn lại ``rank = None``.
    - Thứ tự trả về: dòng có hạng theo hạng, rồi dòng không hạng theo cùng khóa.
    - ``search`` lọc sau khi xếp hạng (hạng, thị phần không đổi).

    Mỗi dòng: ``rank, idx, order_count, executed, exec_qty, share, buy, sell``.
    """
    acc: dict[int, list[float]] = {}
    total_exec = 0.0
    for row in member_days:
        if not in_range(row[0], r):
            continue
        a = acc.setdefault(row[1], [0.0, 0.0, 0.0, 0.0, 0.0])
        a[0] += _num(row[2])
        a[1] += _num(row[3])
        a[2] += _num(row[5])
        a[3] += _num(row[6])
        a[4] += _num(row[7])
        total_exec += _num(row[5])

    def code_of(i: int) -> str:
        return members[i][0] or ""

    kept = [i for i, a in acc.items() if a[0] > 0 or a[3] + a[4] > 0]
    order_key = lambda i: (-acc[i][2], _utf16(code_of(i)), i)  # noqa: E731
    rankable = sorted((i for i in kept if not members[i][2] and acc[i][0] > 0), key=order_key)
    rank_of = {i: n for n, i in enumerate(rankable, start=1)}
    rest = sorted((i for i in kept if i not in rank_of), key=order_key)

    out: list[dict[str, Any]] = []
    for i in rankable + rest:
        if not matches_search(members[i][0], members[i][1], search):
            continue
        a = acc[i]
        out.append({
            "rank": rank_of.get(i),
            "idx": i,
            "order_count": a[0],
            "executed": a[1],
            "exec_qty": a[2],
            "share": _ratio(a[2], total_exec),
            "buy": a[3],
            "sell": a[4],
        })
    return out


def top10(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Dòng có hạng 1..10, theo hạng (Req 7.1)."""
    ranked = [x for x in rows if x["rank"] is not None and x["rank"] <= 10]
    return sorted(ranked, key=lambda x: x["rank"])


def scatter(rows: Sequence[dict[str, Any]]) -> list[tuple[int, float, float]]:
    """Điểm phân tán ``(idx, order_count, executed)``, một điểm mỗi dòng theo thứ tự (Req 7.5)."""
    return [(x["idx"], x["order_count"], x["executed"]) for x in rows]


def ohlc_rows(
    ohlc: Sequence[Sequence[Any]],
    contracts: Sequence[Sequence[Any]],
    r: Range,
    contract_idx: int | None,
    commodity: str | None,
) -> list[list[Any]]:
    """Dòng OHLC thuộc khoảng, khớp hợp đồng và mã hàng hóa đã chọn (nếu có) (Req 8.1, 8.2).

    Sắp ``date_key`` giảm dần, rồi ``contract_code`` UTF-16 tăng dần, rồi chỉ số hợp đồng.
    """
    out = [
        list(row) for row in ohlc
        if in_range(row[0], r)
        and (contract_idx is None or row[1] == contract_idx)
        and (commodity is None or contracts[row[1]][3] == commodity)
    ]
    out.sort(key=lambda row: (-row[0], _utf16(contracts[row[1]][1] or ""), row[1]))
    return out


# ---------------------------------------------------------------------------
# Sắp xếp bảng (Req 10.1)
# ---------------------------------------------------------------------------


def _is_number(v: Any) -> bool:
    """Số hữu hạn (JS: ``typeof v === "number" && isFinite(v)``)."""
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _kind(v: Any) -> int:
    """0 = số, 1 = chuỗi, 2 = NULL (mọi giá trị khác: ``None``, NaN, ∞, kiểu khác)."""
    if _is_number(v):
        return 0
    if isinstance(v, str):
        return 1
    return 2


def _cmp_values(a: Any, b: Any) -> int:
    ka, kb = _kind(a), _kind(b)
    if ka != kb:
        return -1 if ka < kb else 1
    if ka == 0:
        return -1 if a < b else (1 if a > b else 0)
    if ka == 1:
        return compare_utf16(a, b)
    return 0


def sort_rows(rows: Sequence[Sequence[Any]], col: int, desc: bool) -> list[Any]:
    """Sắp ổn định theo cột ``col``: số trước chuỗi, số theo giá trị, chuỗi theo UTF-16, NULL luôn cuối.

    ``desc`` đảo thứ tự các giá trị khác NULL; phần tử bằng nhau giữ thứ tự ban đầu ở cả hai chiều.
    """
    sign = -1 if desc else 1

    def cmp(ra: Sequence[Any], rb: Sequence[Any]) -> int:
        a, b = ra[col], rb[col]
        na, nb = _kind(a) == 2, _kind(b) == 2
        if na or nb:
            return 0 if na and nb else (1 if na else -1)
        return sign * _cmp_values(a, b)

    return sorted(rows, key=cmp_to_key(cmp))


# ---------------------------------------------------------------------------
# Định dạng số và CSV (Req 10.3, 10.4, 10.8; PA-HD-13, PA-HD-15)
# ---------------------------------------------------------------------------


def _fixed6(x: float) -> tuple[str, str, str]:
    """Như ``x.toFixed(6)`` rồi bỏ số 0 cuối: ``(dấu, phần nguyên, phần thập phân)``; ``-0`` không dấu."""
    d = Decimal(x).quantize(_QUANT, ROUND_HALF_UP, _DEC_CTX)
    text = format(d, "f")
    sign = ""
    if text.startswith("-"):
        sign, text = "-", text[1:]
    whole, _, frac = text.partition(".")
    frac = frac.rstrip("0")
    if whole.strip("0") == "" and frac == "":
        sign, whole = "", "0"
    return sign, whole, frac


def _group3(whole: str) -> str:
    head = len(whole) % 3 or 3
    parts = [whole[:head]] + [whole[i:i + 3] for i in range(head, len(whole), 3)]
    return ".".join(parts)


def fmt_number(x: float | None) -> str:
    """Số kiểu Việt Nam: ``.`` nhóm nghìn, ``,`` thập phân, tối đa 6 chữ số, NULL/không hữu hạn -> ``—``."""
    if not _is_number(x):
        return NULL_TEXT
    sign, whole, frac = _fixed6(float(x))
    return sign + _group3(whole) + ("," + frac if frac else "")


def csv_number(x: float | None) -> str:
    """Số dạng máy đọc cho CSV: không nhóm nghìn, ``.`` thập phân; NULL/không hữu hạn -> ``""``."""
    if not _is_number(x):
        return ""
    sign, whole, frac = _fixed6(float(x))
    return sign + whole + ("." + frac if frac else "")


def _csv_cell(v: Any) -> str:
    if _is_number(v):
        return csv_number(v)
    if isinstance(v, str):
        if v.startswith(_CSV_TRIGGERS):
            v = "'" + v
        return '"' + v.replace('"', '""') + '"'
    return ""


def _csv_line(cells: Sequence[Any]) -> str:
    # Dòng một ô NULL ghi ``""`` để bộ đọc CSV không coi là dòng trống (vẫn là ô rỗng).
    if len(cells) == 1 and _csv_cell(cells[0]) == "":
        return '""'
    return ",".join(_csv_cell(v) for v in cells)


def to_csv(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    """CSV_Export: BOM, ``,``, quote RFC 4180 cho mọi ô chuỗi, số dạng máy đọc, NULL rỗng, CRLF.

    Ô chuỗi bắt đầu bằng ``=``, ``+``, ``-``, ``@``, tab hoặc CR được thêm tiền tố ``'`` (PA-HD-13).
    """
    lines = [_csv_line(headers)] + [_csv_line(row) for row in rows]
    return "\ufeff" + "".join(line + "\r\n" for line in lines)


# ---------------------------------------------------------------------------
# Display_Function (dwh-dashboard-ui, Req 16; PA-UI-07)
#
# Hàm thuần phục vụ hiển thị; bản JS cùng tên camelCase trong ``dashboard_core.js`` dùng cùng thứ
# tự phép tính (double IEEE 754) để differential test (Property 9) so bằng tuyệt đối qua JSON.
# ---------------------------------------------------------------------------


def prev_range(r: Range | str | None) -> Range | None:
    """Previous_Range: khoảng liền trước ``r`` cùng số ngày lịch, kết thúc ngay trước ``r.lo``.

    ``None`` khi ``r`` không phải ``Range`` (gồm ``INVALID``), có biên ``None``, ``lo > hi``, biên
    không phải ngày hợp lệ, hoặc kết quả ra ngoài năm 1..9999 (JS: ``addDays`` ném ``RangeError``).
    """
    if not isinstance(r, Range) or r.lo is None or r.hi is None:
        return None
    lo, hi = key_to_date(r.lo), key_to_date(r.hi)
    if lo is None or hi is None or hi < lo:
        return None
    n = (hi - lo).days + 1
    try:
        return Range(date_to_key(lo - timedelta(days=n)), date_to_key(lo - timedelta(days=1)), False)
    except OverflowError:
        return None


def pct_change(cur: float | None, prev: float | None) -> float | None:
    """Thay đổi tương đối ``round6((cur − prev) / |prev|)``; ``None`` khi có NULL/không hữu hạn hoặc ``prev = 0``.

    Tỷ số không hữu hạn hoặc ``|tỷ số| ≥ 1e302`` (``round6`` tràn số) cũng cho ``None``, kiểm trước
    ``round6`` (JS ``pctChange`` cùng quy tắc).
    """
    if not _is_number(cur) or not _is_number(prev):
        return None
    c, p = float(cur), float(prev)
    if not (math.isfinite(c) and math.isfinite(p)) or p == 0:
        return None
    q = (c - p) / abs(p)
    if not math.isfinite(q) or abs(q) >= 1e302:
        return None
    v = round6(q)
    return v if math.isfinite(v) else None


def fmt_percent(x: float | None) -> str:
    """Tỷ lệ -> phần trăm kiểu Việt Nam, 1 chữ số thập phân, có dấu (``+12,5%``, ``-3%``, ``0%``).

    Làm tròn như ``Math.abs(v).toFixed(1)`` (nửa xa 0 trên giá trị nhị phân chính xác); NULL, không
    hữu hạn hoặc ``|x · 100| ≥ 1e15`` -> ``—``.
    """
    if not _is_number(x):
        return NULL_TEXT
    v = float(x) * 100
    if not math.isfinite(v) or abs(v) >= 1e15:
        return NULL_TEXT
    d = Decimal(abs(v)).quantize(Decimal("0.1"), ROUND_HALF_UP, _DEC_CTX)
    if d == 0:
        return "0%"
    whole, _, frac = format(d, "f").partition(".")
    return ("+" if v > 0 else "-") + _group3(whole) + ("" if frac == "0" else "," + frac) + "%"


def nice_ticks(m: float, count: int = 4) -> list[float]:
    """Vạch trục ``[0, step, …, n·step]`` với ``step = d · 10^k`` (``d`` thuộc 1, 2, 2,5, 5), phủ ``m``.

    ``count`` cắt về số nguyên (như ``Math.trunc``) rồi kẹp vào 1..20; ``m`` không dương hoặc không
    hữu hạn -> ``[0, 1]``.
    """
    count = min(max(int(count), 1), 20)
    if not _is_number(m) or not math.isfinite(m) or m <= 0:
        return [0.0, 1.0]
    raw = m / count
    mag = 1.0
    while mag * 10 <= raw:
        mag *= 10
    while mag > raw:
        mag /= 10
    step = 10 * mag
    for d in (1, 2, 2.5, 5):
        if d * mag >= raw:
            step = d * mag
            break
    n = math.ceil(m / step)
    if n * step < m:
        n += 1
    return [i * step for i in range(n + 1)]


def tick_indices(n: int, k: int) -> list[int]:
    """Tối đa ``k`` chỉ số trải đều trên ``[0, n)``, gồm ``0`` và ``n − 1`` (làm tròn nửa lên, số nguyên)."""
    if n <= 0 or k <= 0:
        return []
    if n == 1 or k == 1:
        return [0]
    kk = min(k, n)
    return [(i * (n - 1) * 2 + (kk - 1)) // (2 * (kk - 1)) for i in range(kk)]


def close_series(ohlc: Sequence[Sequence[Any]], r: Range | str, contract_idx: int | None) -> list[list[Any]]:
    """``[date_key, close]`` của hợp đồng ``contract_idx`` trong ``r`` (bỏ ``-1``, bỏ ``close`` NULL), ngày tăng dần ổn định."""
    if contract_idx is None or not isinstance(r, Range):
        return []
    out = [
        [row[0], row[5]] for row in ohlc
        if row[1] == contract_idx and row[0] != UNKNOWN_DATE_KEY and in_range(row[0], r) and _is_number(row[5])
    ]
    return sorted(out, key=lambda p: p[0])


def ohlc_direction(open_: float | None, close: float | None) -> str | None:
    """Chiều giá: ``up`` khi ``close > open``, ``down`` khi ``close < open``, ``flat`` khi bằng, ``None`` khi có NULL."""
    if not _is_number(open_) or not _is_number(close):
        return None
    return "up" if close > open_ else "down" if close < open_ else "flat"


def shares(values: Sequence[Any]) -> list[float | None]:
    """Tỷ trọng ``round6(max(v, 0) / tổng phần dương)`` (cộng theo thứ tự); tổng không dương -> toàn ``None``.

    Giá trị không phải số hữu hạn tính là ``0``.
    """
    pos = [max(float(v), 0.0) if _is_number(v) else 0.0 for v in values]
    total = 0.0
    for p in pos:
        total += p
    if not total > 0:
        return [None] * len(pos)
    return [round6(p / total) for p in pos]
