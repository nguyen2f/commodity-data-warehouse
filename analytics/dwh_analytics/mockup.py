"""Mockup_Generator: Dashboard_Mockup tĩnh 3 trang từ KPI_Results_File (Req 12).

Chỉ dùng thư viện chuẩn Python (``datetime``, ``decimal``, ``math``, ``re``, ``xml.sax.saxutils``); SVG nội tuyến trong một file HTML mở bằng trình duyệt (D14). Mọi chuỗi đưa
vào SVG/HTML đi qua ``escape`` (nội dung) hoặc ``quoteattr`` (thuộc tính) (Req 12.5).

Quy ước phần tử ``<text>`` của SVG (để kiểm round trip nhãn, Property 11):

- ``class="label"``: nhãn dữ liệu đầu vào (trục x của ``svg_line``/``svg_bars``, chú giải của
  ``svg_donut``, điểm của ``svg_scatter``), mỗi nhãn đúng một phần tử, theo thứ tự đầu vào.
- ``class="title"``: tiêu đề biểu đồ; ``class="series"``: tên chuỗi số liệu; ``class="axis"``:
  tên trục; ``class="tick"``: giá trị trên trục; ``class="value"``: giá trị/tỷ lệ;
  ``class="empty"``: chữ "Không có dữ liệu".

Ký tự không hợp lệ trong XML 1.0 (ký tự điều khiển, surrogate) được thay bằng U+FFFD vì XML không
biểu diễn được chúng; ``\\r`` được ghi bằng tham chiếu ký tự để parser không chuẩn hóa thành ``\\n``.

Nhãn Mua/Bán (Req 12.6) lấy lúc chạy qua ``side_codes_from_meanings`` của Phase 3 từ
Confirmed_Meanings_File (Local_Only_Artifact); không có mã nào được viết cứng trong file này.
Dashboard_Mockup chỉ được ghi vào thư mục truyền cho ``write_mockup`` (mặc định ``MOCKUP_DIR``,
Req 12.7).
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as _xml_escape
from xml.sax.saxutils import quoteattr as _xml_quoteattr

from .kpi_reference import anchor_date, ratio, window_30
from .paths import MOCKUP_DIR

__all__ = [
    "COLUMN_SIDE_LABELS",
    "EMPTY_TEXT",
    "MOCKUP_FILE_NAME",
    "PAGE_TITLES",
    "SIDE_LABELS",
    "build_pages",
    "html_table",
    "kpi_cards",
    "side_labels",
    "svg_bars",
    "svg_donut",
    "svg_line",
    "svg_scatter",
    "write_mockup",
]

MOCKUP_FILE_NAME = "index.html"
EMPTY_TEXT = "Không có dữ liệu"
SIDE_LABELS: tuple[str, str] = ("Mua", "Bán")
COLUMN_SIDE_LABELS: tuple[str, str] = ("buy_match_qty", "sell_match_qty")
# (id phần tử HTML, tiêu đề trang) theo thứ tự Req 12.1
PAGE_TITLES: tuple[tuple[str, str], ...] = (
    ("page-overview", "Tổng quan thị trường"),
    ("page-members", "Phân tích thành viên"),
    ("page-contracts", "Chi tiết hợp đồng"),
)

_UNKNOWN_TEXT = "(không xác định)"
_NULL_GROUP_TEXT = "(chưa phân loại)"
_DASH = "—"
_WINDOW_DAYS = 30
_TOP_N = 10
_FONT = "Segoe UI, Arial, sans-serif"
_PALETTE = ("#1f77b4", "#ff7f0e", "#2ca02c", "#d62728", "#9467bd", "#8c564b", "#e377c2", "#7f7f7f",
            "#bcbd22", "#17becf")

_XML_INVALID = re.compile("[^\u0009\u000a\u000d\u0020-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


# ---------------------------------------------------------------------------
# Escape và định dạng
# ---------------------------------------------------------------------------

def _clean(value: object) -> str:
    return _XML_INVALID.sub("\ufffd", "" if value is None else str(value))


def _esc(value: object) -> str:
    """Escape nội dung phần tử; ``\\r`` ghi bằng tham chiếu ký tự để giữ nguyên khi phân tích."""
    return _xml_escape(_clean(value), {"\r": "&#13;"})


def _attr(value: object) -> str:
    """Giá trị thuộc tính kèm dấu nháy (``quoteattr``)."""
    return _xml_quoteattr(_clean(value))


def _num(value: Any) -> Decimal:
    """Số từ KPI_Results_File (int, Decimal dạng chuỗi, None) thành ``Decimal``; NULL/không hợp lệ là 0."""
    if value is None or isinstance(value, bool):
        return Decimal(0)
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return Decimal(0)
    return d if d.is_finite() else Decimal(0)


def _float(value: Any) -> float:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return 0.0
    return f if math.isfinite(f) and f > 0 else 0.0


def _fmt_number(value: Any) -> str:
    """Định dạng số kiểu Việt Nam: ``.`` ngăn cách hàng nghìn, ``,`` thập phân; NULL là ``—``."""
    if value is None:
        return _DASH
    d = _num(value)
    sign = "-" if d < 0 else ""
    d = abs(d)
    if d == d.to_integral_value():
        return sign + f"{int(d):,}".replace(",", ".")
    text = format(d.normalize(), "f")
    whole, _, frac = text.partition(".")
    return sign + f"{int(whole):,}".replace(",", ".") + "," + frac


def _fmt(x: float) -> str:
    return f"{x:.2f}"


def _date_from_key(date_key: Any) -> date | None:
    try:
        k = int(date_key)
    except (TypeError, ValueError):
        return None
    if k < 0:
        return None
    try:
        return date(k // 10000, (k // 100) % 100, k % 100)
    except ValueError:
        return None


def _date_text(date_key: Any) -> str:
    d = _date_from_key(date_key)
    return d.isoformat() if d is not None else _UNKNOWN_TEXT


def _as_date(value: Any) -> date | None:
    if isinstance(value, date):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return date.fromisoformat(value.strip()[:10])
        except ValueError:
            return None
    return None


def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("true", "t", "1")
    return bool(value)


def _code_text(code: Any, unknown: bool = False) -> str:
    if unknown or code is None or str(code) == "":
        return _UNKNOWN_TEXT
    return str(code)


# ---------------------------------------------------------------------------
# SVG
# ---------------------------------------------------------------------------

def _svg_open(width: int, height: int, title: str) -> list[str]:
    return [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" font-family={_attr(_FONT)} role="img">',
        f'<rect x="0" y="0" width="{width}" height="{height}" fill="#ffffff" stroke="#d0d7de"/>',
        f'<text class="title" x="{width / 2:.2f}" y="20" text-anchor="middle" font-size="14" '
        f'font-weight="bold">{_esc(title)}</text>',
    ]


def _empty_text(width: int, height: int) -> str:
    return (f'<text class="empty" x="{width / 2:.2f}" y="{height / 2:.2f}" text-anchor="middle" '
            f'font-size="13" fill="#6e7781">{_esc(EMPTY_TEXT)}</text>')


def _y_axis(left: float, top: float, plot_h: float, plot_w: float, max_v: float) -> list[str]:
    parts = [
        f'<line x1="{_fmt(left)}" y1="{_fmt(top)}" x2="{_fmt(left)}" y2="{_fmt(top + plot_h)}" stroke="#57606a"/>',
        f'<line x1="{_fmt(left)}" y1="{_fmt(top + plot_h)}" x2="{_fmt(left + plot_w)}" '
        f'y2="{_fmt(top + plot_h)}" stroke="#57606a"/>',
    ]
    for frac in (0.0, 0.5, 1.0):
        y = top + plot_h * (1 - frac)
        parts.append(f'<text class="tick" x="{_fmt(left - 6)}" y="{_fmt(y + 4)}" text-anchor="end" '
                     f'font-size="10" fill="#57606a">{_esc(_fmt_number(_tick_value(max_v * frac)))}</text>')
        if frac > 0:
            parts.append(f'<line x1="{_fmt(left)}" y1="{_fmt(y)}" x2="{_fmt(left + plot_w)}" y2="{_fmt(y)}" '
                         f'stroke="#eaeef2"/>')
    return parts


def _tick_value(v: float) -> Decimal:
    return Decimal(str(round(v, 2))).normalize()


def _x_label(x: float, y: float, label: str, *, rotate: bool) -> str:
    if rotate:
        return (f'<text class="label" x="{_fmt(x)}" y="{_fmt(y)}" text-anchor="end" font-size="10" '
                f'transform="rotate(-45 {_fmt(x)} {_fmt(y)})">{_esc(label)}</text>')
    return f'<text class="label" x="{_fmt(x)}" y="{_fmt(y)}" text-anchor="middle" font-size="10">{_esc(label)}</text>'


def svg_line(points: Sequence[tuple[str, float]], *, title: str) -> str:
    """Biểu đồ đường; mỗi điểm ``(nhãn trục x, giá trị không âm)``. Thuần."""
    width, height = 760, 300
    left, right, top, bottom = 64.0, 20.0, 36.0, 84.0
    plot_w, plot_h = width - left - right, height - top - bottom
    parts = _svg_open(width, height, title)
    values = [_float(v) for _, v in points]
    if not points:
        parts.append(_empty_text(width, height))
        parts.append("</svg>")
        return "".join(parts)
    max_v = max(values) or 1.0
    parts.extend(_y_axis(left, top, plot_h, plot_w, max_v))
    n = len(points)
    step = plot_w / n
    coords = [(left + step * (i + 0.5), top + plot_h * (1 - v / max_v)) for i, v in enumerate(values)]
    parts.append('<polyline fill="none" stroke="#1f77b4" stroke-width="2" points='
                 + _attr(" ".join(f"{_fmt(x)},{_fmt(y)}" for x, y in coords)) + "/>")
    for x, y in coords:
        parts.append(f'<circle cx="{_fmt(x)}" cy="{_fmt(y)}" r="3" fill="#1f77b4"/>')
    for (label, _), (x, _) in zip(points, coords):
        parts.append(_x_label(x, top + plot_h + 12, label, rotate=True))
    if not any(values):
        parts.append(_empty_text(width, height))
    parts.append("</svg>")
    return "".join(parts)


def svg_donut(slices: Sequence[tuple[str, float]], *, title: str) -> str:
    """Biểu đồ donut; mỗi lát ``(nhãn, giá trị không âm)``; chú giải gồm mọi nhãn theo thứ tự. Thuần."""
    width = 520
    legend_top = 48
    height = max(280, legend_top + 22 * len(slices) + 20)
    cx, cy, r, stroke = 140.0, 160.0, 90.0, 36.0
    parts = _svg_open(width, height, title)
    if not slices:
        parts.append(_empty_text(width, height))
        parts.append("</svg>")
        return "".join(parts)
    values = [_float(v) for _, v in slices]
    total = sum(values)
    circumference = 2 * math.pi * r
    if total > 0:
        offset = 0.0
        for i, v in enumerate(values):
            if v <= 0:
                continue
            length = circumference * v / total
            parts.append(
                f'<circle cx="{_fmt(cx)}" cy="{_fmt(cy)}" r="{_fmt(r)}" fill="none" '
                f'stroke="{_PALETTE[i % len(_PALETTE)]}" stroke-width="{_fmt(stroke)}" '
                f'stroke-dasharray="{length:.4f} {circumference - length:.4f}" '
                f'stroke-dashoffset="{-offset:.4f}" transform="rotate(-90 {_fmt(cx)} {_fmt(cy)})"/>'
            )
            offset += length
    else:
        parts.append(f'<circle cx="{_fmt(cx)}" cy="{_fmt(cy)}" r="{_fmt(r)}" fill="none" stroke="#eaeef2" '
                     f'stroke-width="{_fmt(stroke)}"/>')
        parts.append(f'<text class="empty" x="{_fmt(cx)}" y="{_fmt(cy + 4)}" text-anchor="middle" '
                     f'font-size="12" fill="#6e7781">{_esc(EMPTY_TEXT)}</text>')
    lx = 280.0
    for i, ((label, _), v) in enumerate(zip(slices, values)):
        y = legend_top + 22 * i
        pct = f"{v / total * 100:.1f}%".replace(".", ",") if total > 0 else _DASH
        parts.append(f'<rect x="{_fmt(lx)}" y="{_fmt(y)}" width="12" height="12" '
                     f'fill="{_PALETTE[i % len(_PALETTE)]}"/>')
        parts.append(f'<text class="label" x="{_fmt(lx + 18)}" y="{_fmt(y + 10)}" font-size="11">{_esc(label)}</text>')
        parts.append(f'<text class="value" x="{width - 12}" y="{_fmt(y + 10)}" text-anchor="end" '
                     f'font-size="11">{_esc(pct)}</text>')
    parts.append("</svg>")
    return "".join(parts)


def svg_bars(bars: Sequence[tuple[str, Sequence[float]]], series: Sequence[str], *, title: str) -> str:
    """Biểu đồ cột nhóm; mỗi nhóm ``(nhãn, [giá trị theo chuỗi])``, ``series`` là tên chuỗi. Thuần."""
    width, height = 760, 320
    left, right, top, bottom = 64.0, 20.0, 56.0, 84.0
    plot_w, plot_h = width - left - right, height - top - bottom
    parts = _svg_open(width, height, title)
    n_series = max(1, len(series), max((len(vs) for _, vs in bars), default=0))
    for j, name in enumerate(series):
        x = left + 150 * j
        parts.append(f'<rect x="{_fmt(x)}" y="30" width="12" height="12" fill="{_PALETTE[j % len(_PALETTE)]}"/>')
        parts.append(f'<text class="series" x="{_fmt(x + 18)}" y="40" font-size="11">{_esc(name)}</text>')
    if not bars:
        parts.append(_empty_text(width, height))
        parts.append("</svg>")
        return "".join(parts)
    values = [[_float(v) for v in vs] for _, vs in bars]
    max_v = max((v for vs in values for v in vs), default=0.0) or 1.0
    parts.extend(_y_axis(left, top, plot_h, plot_w, max_v))
    group_w = plot_w / len(bars)
    bar_w = group_w * 0.8 / n_series
    for i, vs in enumerate(values):
        gx = left + group_w * i + group_w * 0.1
        for j, v in enumerate(vs):
            h = plot_h * v / max_v
            parts.append(f'<rect x="{_fmt(gx + bar_w * j)}" y="{_fmt(top + plot_h - h)}" width="{_fmt(bar_w)}" '
                         f'height="{_fmt(h)}" fill="{_PALETTE[j % len(_PALETTE)]}"/>')
    for i, (label, _) in enumerate(bars):
        parts.append(_x_label(left + group_w * (i + 0.5), top + plot_h + 12, label, rotate=True))
    if not any(v for vs in values for v in vs):
        parts.append(_empty_text(width, height))
    parts.append("</svg>")
    return "".join(parts)


def svg_scatter(points: Sequence[tuple[str, float, float]], *, title: str, x_label: str, y_label: str) -> str:
    """Biểu đồ phân tán; mỗi điểm ``(nhãn, x, y)`` không âm. Thuần."""
    width, height = 760, 340
    left, right, top, bottom = 72.0, 30.0, 36.0, 56.0
    plot_w, plot_h = width - left - right, height - top - bottom
    parts = _svg_open(width, height, title)
    parts.append(f'<text class="axis" x="{_fmt(left + plot_w / 2)}" y="{height - 12}" text-anchor="middle" '
                 f'font-size="11">{_esc(x_label)}</text>')
    parts.append(f'<text class="axis" x="16" y="{_fmt(top + plot_h / 2)}" text-anchor="middle" font-size="11" '
                 f'transform="rotate(-90 16 {_fmt(top + plot_h / 2)})">{_esc(y_label)}</text>')
    if not points:
        parts.append(_empty_text(width, height))
        parts.append("</svg>")
        return "".join(parts)
    xs = [_float(x) for _, x, _ in points]
    ys = [_float(y) for _, _, y in points]
    max_x, max_y = max(xs) or 1.0, max(ys) or 1.0
    parts.extend(_y_axis(left, top, plot_h, plot_w, max_y))
    for frac in (0.0, 0.5, 1.0):
        x = left + plot_w * frac
        parts.append(f'<text class="tick" x="{_fmt(x)}" y="{_fmt(top + plot_h + 14)}" text-anchor="middle" '
                     f'font-size="10" fill="#57606a">{_esc(_fmt_number(_tick_value(max_x * frac)))}</text>')
    for i, ((label, _, _), x, y) in enumerate(zip(points, xs, ys)):
        px, py = left + plot_w * x / max_x, top + plot_h * (1 - y / max_y)
        parts.append(f'<circle cx="{_fmt(px)}" cy="{_fmt(py)}" r="5" fill="{_PALETTE[i % len(_PALETTE)]}" '
                     f'fill-opacity="0.8"/>')
        parts.append(f'<text class="label" x="{_fmt(px + 7)}" y="{_fmt(py - 7)}" font-size="10">{_esc(label)}</text>')
    parts.append("</svg>")
    return "".join(parts)


# ---------------------------------------------------------------------------
# HTML
# ---------------------------------------------------------------------------

def html_table(headers: Sequence[str], rows: Sequence[Sequence[object]]) -> str:
    """Bảng HTML; ô ``None`` hiển thị ``—``; không có dòng thì một dòng "Không có dữ liệu". Thuần."""
    head = "".join(f"<th>{_esc(h)}</th>" for h in headers)
    if rows:
        body = "".join(
            "<tr>" + "".join(f"<td>{_esc(_DASH if c is None else c)}</td>" for c in row) + "</tr>" for row in rows
        )
    else:
        body = f'<tr><td class="empty" colspan="{max(1, len(headers))}">{_esc(EMPTY_TEXT)}</td></tr>'
    return f'<table class="data"><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>'


def kpi_cards(cards: Sequence[tuple[str, str]]) -> str:
    """Thẻ KPI ``(tiêu đề, giá trị đã định dạng)``. Thuần."""
    items = "".join(
        f'<div class="kpi-card"><div class="kpi-title">{_esc(t)}</div><div class="kpi-value">{_esc(v)}</div></div>'
        for t, v in cards
    )
    return f'<div class="kpi-cards">{items}</div>'


_CSS = """
body { font-family: Segoe UI, Arial, sans-serif; margin: 0; background: #f6f8fa; color: #1f2328; }
header { background: #0b3d91; color: #ffffff; padding: 12px 24px; }
header h1 { margin: 0; font-size: 20px; }
header p { margin: 4px 0 0 0; font-size: 12px; }
header .env-badge { display: inline-block; margin-top: 4px; padding: 1px 8px; border-radius: 4px; background: #ffffff; color: #0b3d91; font-size: 12px; font-weight: bold; }
nav { background: #ffffff; border-bottom: 1px solid #d0d7de; padding: 8px 24px; }
nav a { margin-right: 18px; color: #0b3d91; text-decoration: none; font-weight: bold; }
section.page { background: #ffffff; margin: 16px 24px; padding: 16px 20px; border: 1px solid #d0d7de; }
section.page h2 { margin-top: 0; }
.kpi-cards { display: flex; flex-wrap: wrap; gap: 12px; margin-bottom: 16px; }
.kpi-card { border: 1px solid #d0d7de; border-radius: 6px; padding: 10px 14px; min-width: 180px; }
.kpi-title { font-size: 12px; color: #57606a; }
.kpi-value { font-size: 22px; font-weight: bold; }
.charts { display: flex; flex-wrap: wrap; gap: 16px; margin-bottom: 16px; }
table.data { border-collapse: collapse; font-size: 12px; width: 100%; }
table.data th, table.data td { border: 1px solid #d0d7de; padding: 4px 8px; text-align: left; }
table.data th { background: #f6f8fa; }
p.note { font-size: 12px; color: #57606a; }
"""


def _views(kpi_results: Mapping[str, Any]) -> Mapping[str, Sequence[Mapping[str, Any]]]:
    views = kpi_results.get("views") if isinstance(kpi_results, Mapping) else None
    return views if isinstance(views, Mapping) else {}


def _rows(views: Mapping[str, Any], name: str) -> list[Mapping[str, Any]]:
    rows = views.get(name)
    return [r for r in rows if isinstance(r, Mapping)] if isinstance(rows, Sequence) else []


def _anchor_key(kpi_results: Mapping[str, Any], overview: Sequence[Mapping[str, Any]]) -> int | None:
    raw = kpi_results.get("anchor_date_key") if isinstance(kpi_results, Mapping) else None
    if raw is not None:
        try:
            return int(raw)
        except (TypeError, ValueError):
            pass
    return anchor_date([_normalize_day_row(r) for r in overview])


def _normalize_day_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """Dòng theo ngày của KPI_Results_File (ngày ISO, số dạng chuỗi) về dạng của KPI_Reference."""
    out = dict(row)
    try:
        out["date_key"] = int(row.get("date_key"))
    except (TypeError, ValueError):
        out["date_key"] = -1
    out["full_date"] = _as_date(row.get("full_date"))
    for col in ("order_count", "executed_order_count", "trade_row_count"):
        if col in out:
            out[col] = int(_num(out[col]))
    for col in ("order_qty", "exec_qty", "cancel_qty", "match_qty"):
        if col in out:
            out[col] = _num(out[col])
    return out


def _page_overview(views: Mapping[str, Any], anchor: int | None) -> str:
    overview = _rows(views, "v_powerbi_trading_overview")
    total_match = sum((_num(r.get("match_qty")) for r in overview), Decimal(0))
    orders = sum((int(_num(r.get("order_count"))) for r in overview), 0)
    executed = sum((int(_num(r.get("executed_order_count"))) for r in overview), 0)
    otr = ratio(orders, executed)
    cards = kpi_cards([
        ("Tổng khối lượng khớp", _fmt_number(total_match)),
        ("Số lệnh", _fmt_number(orders)),
        ("Số lệnh khớp", _fmt_number(executed)),
        ("Order-to-Trade Ratio", _fmt_number(otr)),
    ])

    points: list[tuple[str, float]] = []
    anchor_day = _date_from_key(anchor)
    if anchor_day is not None:
        day_rows = [_normalize_day_row(r) for r in overview]
        window = window_30([r for r in day_rows if r["date_key"] != -1], anchor)
        by_day: dict[date, Decimal] = {}
        for r in window:
            d = r.get("full_date") or _date_from_key(r.get("date_key"))
            if isinstance(d, date):
                by_day[d] = by_day.get(d, Decimal(0)) + _num(r.get("match_qty"))
        for i in range(_WINDOW_DAYS - 1, -1, -1):
            d = anchor_day - timedelta(days=i)
            points.append((d.isoformat(), float(by_day.get(d, Decimal(0)))))
    line = svg_line(points, title=f"Khối lượng khớp {_WINDOW_DAYS} ngày đến Anchor_Date")

    groups: dict[str | None, Decimal] = {}
    for r in _rows(views, "v_commodity_group_activity"):
        code = r.get("commodity_group_code")
        key = None if code is None else str(code)
        groups[key] = groups.get(key, Decimal(0)) + _num(r.get("exec_qty"))
    ordered = sorted(groups.items(), key=lambda kv: (kv[0] is None, (kv[0] or "").encode("utf-8")))
    slices = [(_NULL_GROUP_TEXT if k is None else (k or _UNKNOWN_TEXT), float(v)) for k, v in ordered]
    donut = svg_donut(slices, title="Phân bổ khối lượng khớp của lệnh theo nhóm hàng hóa")

    anchor_text = anchor_day.isoformat() if anchor_day is not None else _DASH
    return (
        f"{cards}"
        f'<p class="note">Anchor_Date: {_esc(anchor_text)}. Thẻ KPI tính trên toàn bộ thời gian; '
        f"khối lượng khớp theo dòng khớp (Trade_Basis), số lệnh theo lệnh (Order_Basis).</p>"
        f'<div class="charts">{line}{donut}</div>'
    )


def _page_members(views: Mapping[str, Any], labels: tuple[str, str]) -> str:
    activity: dict[str, dict[str, Decimal]] = {}
    unknown_codes: set[str] = set()
    for r in _rows(views, "v_member_activity"):
        code = "" if r.get("member_code") is None else str(r.get("member_code"))
        if _truthy(r.get("is_unknown_member")):
            unknown_codes.add(code)
        acc = activity.setdefault(code, {k: Decimal(0) for k in
                                         ("order_count", "executed_order_count", "buy", "sell")})
        acc["order_count"] += _num(r.get("order_count"))
        acc["executed_order_count"] += _num(r.get("executed_order_count"))
        acc["buy"] += _num(r.get("buy_match_qty"))
        acc["sell"] += _num(r.get("sell_match_qty"))

    share = _rows(views, "v_member_market_share")
    top = sorted((r for r in share if _truthy(r.get("is_top10")) and r.get("rank_no") is not None),
                 key=lambda r: int(_num(r.get("rank_no"))))[:_TOP_N]
    bars = []
    table_rows = []
    for r in top:
        code = "" if r.get("member_code") is None else str(r.get("member_code"))
        acc = activity.get(code, {})
        bars.append((_code_text(code), [float(_num(r.get("exec_qty"))), float(acc.get("buy", 0)),
                                        float(acc.get("sell", 0))]))
        table_rows.append([_fmt_number(r.get("rank_no")), _code_text(code), r.get("member_name"),
                           _fmt_number(r.get("exec_qty")), _fmt_number(r.get("share_ratio")),
                           _fmt_number(acc.get("buy", 0)), _fmt_number(acc.get("sell", 0))])
    chart = svg_bars(bars, ["Khối lượng khớp của lệnh", f"Khối lượng khớp {labels[0]}",
                            f"Khối lượng khớp {labels[1]}"],
                     title=f"Top {_TOP_N} thành viên theo khối lượng khớp của lệnh")
    table = html_table(["Hạng", "Mã thành viên", "Tên thành viên", "Khối lượng khớp của lệnh", "Thị phần",
                        f"Khối lượng khớp {labels[0]}", f"Khối lượng khớp {labels[1]}"], table_rows)

    points = [
        (_code_text(code, code in unknown_codes), float(acc["order_count"]), float(acc["executed_order_count"]))
        for code, acc in sorted(activity.items(), key=lambda kv: kv[0].encode("utf-8"))
        if acc["order_count"] > 0 or acc["executed_order_count"] > 0
    ]
    scatter = svg_scatter(points, title="Số lệnh so với Số lệnh khớp theo thành viên",
                          x_label="Số lệnh", y_label="Số lệnh khớp")
    return (
        f'<div class="charts">{chart}{scatter}</div>{table}'
        f'<p class="note">Thị phần và xếp hạng gộp theo mã thành viên trên toàn bộ thời gian; '
        f"khối lượng {_esc(labels[0])}/{_esc(labels[1])} lấy từ bảng tổng hợp ngày.</p>"
    )


def _page_contracts(views: Mapping[str, Any]) -> str:
    rows = _rows(views, "v_contract_daily_ohlc")

    def sort_key(r: Mapping[str, Any]) -> tuple[int, bytes]:
        return (-int(_num(r.get("date_key"))), str(r.get("contract_code") or "").encode("utf-8"))

    table_rows = [
        [_date_text(r.get("date_key")), _code_text(r.get("contract_code")), r.get("contract_name"),
         _code_text(r.get("commodity_code")), _fmt_number(r.get("open_price")), _fmt_number(r.get("high_price")),
         _fmt_number(r.get("low_price")), _fmt_number(r.get("close_price")), _fmt_number(r.get("match_qty")),
         _fmt_number(r.get("trade_row_count"))]
        for r in sorted(rows, key=sort_key)
    ]
    table = html_table(["Ngày", "Mã hợp đồng", "Tên hợp đồng", "Mã hàng hóa", "Giá mở cửa", "Giá cao nhất",
                        "Giá thấp nhất", "Giá đóng cửa", "Khối lượng khớp", "Số dòng khớp"], table_rows)
    return f"{table}<p class=\"note\">OHLC theo (ngày, hợp đồng) từ dòng khớp (Trade_Basis).</p>"


def build_pages(
    kpi_results: Mapping[str, Any], side_labels: tuple[str, str], *, env_label: str | None = None
) -> str:
    """HTML đầy đủ của Dashboard_Mockup gồm 3 trang (Req 12.1–12.4, 12.6). Thuần.

    ``kpi_results`` theo định dạng KPI_Results_File (``views`` → dòng của từng Analytics_View);
    ``side_labels`` là nhãn chiều Mua/Bán (``("Mua", "Bán")`` hoặc tên cột). ``env_label``
    (dwh-env-config Req 9.2): chuỗi khác rỗng → thêm vào ``<title>`` và Env_Badge
    ``<span id="hdr-env">`` trong header; ``None``/rỗng → không có nhãn.
    """
    views = _views(kpi_results)
    labels = (str(side_labels[0]), str(side_labels[1]))
    anchor = _anchor_key(kpi_results, _rows(views, "v_powerbi_trading_overview"))
    bodies = (_page_overview(views, anchor), _page_members(views, labels), _page_contracts(views))
    nav = "".join(f"<a href={_attr('#' + pid)}>{_esc(t)}</a>" for pid, t in PAGE_TITLES)
    sections = "".join(
        f'<section class="page" id={_attr(pid)}><h2>{_esc(t)}</h2>{body}</section>'
        for (pid, t), body in zip(PAGE_TITLES, bodies)
    )
    generated = kpi_results.get("generated_at") if isinstance(kpi_results, Mapping) else None
    sub = f"Sinh từ KPI_Results_File lúc {_esc(generated)}." if generated else "Sinh từ KPI_Results_File."
    label = env_label.strip() if isinstance(env_label, str) else ""
    title_env = f" [{_esc(label)}]" if label else ""
    badge = f'<span id="hdr-env" class="env-badge">{_esc(label)}</span>' if label else ""
    return (
        '<!DOCTYPE html>\n<html lang="vi"><head><meta charset="utf-8"/>'
        f"<title>Dashboard_Mockup – Commodity Exchange &amp; CCP DWH{title_env}</title>"
        f"<style>{_esc(_CSS)}</style></head><body>"
        f"<header><h1>Dashboard_Mockup – Commodity Exchange &amp; CCP DWH</h1>{badge}<p>{sub}</p></header>"
        f"<nav>{nav}</nav>{sections}</body></html>\n"
    )


# ---------------------------------------------------------------------------
# Nhãn Mua/Bán và ghi file
# ---------------------------------------------------------------------------

def side_labels(meanings: Any, source_mapping: Any, manifest: Any) -> tuple[str, str]:
    """``("Mua", "Bán")`` khi Confirmed_Meanings_File cho đúng một mã mỗi chiều; ngược lại tên cột (Req 12.6).

    Dùng ``side_codes_from_meanings`` và ``build_row_mappings`` của Phase 3 qua ``reuse``; mã đọc lúc
    chạy chỉ dùng để xác nhận, không được đưa vào Dashboard_Mockup.
    """
    if not isinstance(meanings, Mapping) or not isinstance(source_mapping, Mapping) or not isinstance(
        manifest, Mapping
    ):
        return COLUMN_SIDE_LABELS
    try:
        from .reuse import reused

        r = reused()
        buy, sell = r.side_codes_from_meanings(meanings, r.build_row_mappings(source_mapping, manifest))
    except Exception:  # noqa: BLE001 - mọi lỗi diễn giải đều quay về tên cột
        return COLUMN_SIDE_LABELS
    if not buy or not sell or buy == sell:
        return COLUMN_SIDE_LABELS
    return SIDE_LABELS


def write_mockup(html: str, out_dir: Path = MOCKUP_DIR) -> Path:
    """Ghi Dashboard_Mockup vào ``out_dir/index.html`` (UTF-8) và trả đường dẫn; chỉ ghi trong ``out_dir``."""
    target_dir = Path(out_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    path = target_dir / MOCKUP_FILE_NAME
    path.write_text(html, encoding="utf-8", newline="\n")
    return path
