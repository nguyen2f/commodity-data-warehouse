"""Dashboard_Data: dựng đối tượng JSON nhúng vào Dashboard_HTML (dwh-html-dashboard, Req 4, 5, 7, 12).

Mọi hàm trong module là hàm thuần: không đọc file, không mở kết nối, không đọc đồng hồ. CLI đọc
KPI_Results_File, Reconciliation_File, Source_Reconciliation_File và tính nhãn Mua/Bán bằng
``mockup.side_labels`` rồi truyền kết quả vào ``build_dashboard_data``.

- Số đo đọc qua ``Decimal(str(v))``; NULL là ``0`` (giá OHLC NULL giữ ``None``). Số không đọc được hoặc
  có giá trị tuyệt đối từ ``PRECISION_LIMIT`` trở lên thêm cảnh báo ``PRECISION_LIMIT`` (Req 4.6).
- Thành viên, nhóm hàng hóa, hợp đồng mã hóa bằng chỉ số vào từ điển (D8): ``members`` sắp theo
  ``member_code`` (đơn vị mã UTF-16), ``groups`` theo mã với ``None`` cuối, ``contracts`` theo
  ``contract_key``.
- Giá trị "Tất cả" (``all``) tính bằng ``Decimal`` trên toàn bộ dòng view, trước khi cắt theo Data_Cap
  (D6, Req 4.3, 4.4); thẻ KPI định dạng bằng cùng quy tắc với Dashboard_Mockup.
- Data_Cap giữ các ``date_key`` mới nhất và mọi dòng ``date_key = -1`` (D9, Req 12.1, 12.2).
- Nhãn Mua/Bán nhận dạng đã tính; giá trị mã Mua/Bán không bao giờ đi vào module này (Req 7.8).
- Từ Source_Reconciliation_File chỉ chép số đếm, trạng thái tổng và thời điểm (Req 5.6, PA-HD-10).
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone, tzinfo
from decimal import Decimal, InvalidOperation
from typing import Any

from .kpi_reference import UNKNOWN_KEY, anchor_date, ratio
from .mockup import COLUMN_SIDE_LABELS, SIDE_LABELS
from .mockup import _fmt_number as _fmt_card

__all__ = [
    "DATA_FORMAT",
    "DATA_VERSION",
    "DEFAULT_CAPS",
    "PRECISION_LIMIT",
    "WARNING_CODES",
    "Caps",
    "build_dashboard_data",
    "cap_rows",
    "local_time_text",
    "summarize_source_recon",
    "summarize_view_recon",
]

DATA_FORMAT = "dwh-dashboard-data"
DATA_VERSION = 1
PRECISION_LIMIT = Decimal("1e15")

W_VIEW_RECON_MISMATCHED = "VIEW_RECON_MISMATCHED"
W_VIEW_RECON_UNAVAILABLE = "VIEW_RECON_UNAVAILABLE"
W_SOURCE_RECON_ATTENTION = "SOURCE_RECON_ATTENTION"
W_SOURCE_RECON_UNREADABLE = "SOURCE_RECON_UNREADABLE"
W_TRUNCATED = "TRUNCATED"
W_PRECISION_LIMIT = "PRECISION_LIMIT"
W_SIDE_LABELS_FALLBACK = "SIDE_LABELS_FALLBACK"
WARNING_CODES: tuple[str, ...] = (
    W_VIEW_RECON_MISMATCHED,
    W_VIEW_RECON_UNAVAILABLE,
    W_SOURCE_RECON_ATTENTION,
    W_SOURCE_RECON_UNREADABLE,
    W_TRUNCATED,
    W_PRECISION_LIMIT,
    W_SIDE_LABELS_FALLBACK,
)

V_OVERVIEW = "v_powerbi_trading_overview"
V_MEMBER_ACTIVITY = "v_member_activity"
V_MARKET_SHARE = "v_member_market_share"
V_GROUP_ACTIVITY = "v_commodity_group_activity"
V_OHLC = "v_contract_daily_ohlc"

_RECON_MATCHED = "MATCHED"
_RECON_MISMATCHED = "MISMATCHED"
_RECON_UNAVAILABLE = "UNAVAILABLE"
_SRC_PASS = "PASS"
_SRC_SOURCE_DELETED = "SOURCE_DELETED"


@dataclass(frozen=True)
class Caps:
    """Data_Cap của mỗi tập dữ liệu nhúng (PA-HD-11)."""

    days: int = 4000
    member_days: int = 20000
    group_days: int = 10000
    ohlc: int = 5000
    members: int = 5000
    contracts: int = 5000


DEFAULT_CAPS = Caps()


# ---------------------------------------------------------------------------
# Đọc giá trị
# ---------------------------------------------------------------------------


class _Numbers:
    """Bộ đọc số đo; ghi nhận khi có số không đọc được hoặc vượt ``PRECISION_LIMIT``."""

    def __init__(self) -> None:
        self.precision_issue = False

    def dec(self, value: Any) -> Decimal | None:
        """``None`` cho NULL; ``Decimal(0)`` cho số không đọc được (kèm cảnh báo); ngược lại giá trị."""
        if value is None:
            return None
        if isinstance(value, bool):
            self.precision_issue = True
            return Decimal(0)
        try:
            d = Decimal(str(value))
        except (InvalidOperation, ValueError, TypeError):
            self.precision_issue = True
            return Decimal(0)
        if not d.is_finite():
            self.precision_issue = True
            return Decimal(0)
        if abs(d) >= PRECISION_LIMIT:
            self.precision_issue = True
        return d

    def qty(self, value: Any) -> Decimal:
        """Số đo cộng được: NULL là 0."""
        d = self.dec(value)
        return Decimal(0) if d is None else d

    def num(self, value: Any) -> int | float:
        """Số JSON hữu hạn của số đo (NULL là 0); số nguyên nhỏ giữ dạng ``int``."""
        return _json_number(self.qty(value))

    def price(self, value: Any) -> int | float | None:
        """Giá OHLC: NULL giữ ``None``."""
        d = self.dec(value)
        return None if d is None else _json_number(d)

    def ratio(self, value: Any) -> int | float | None:
        d = self.dec(value)
        return None if d is None else _json_float(d)


def _json_float(d: Decimal) -> float:
    f = float(d)
    return f if math.isfinite(f) else 0.0


def _json_number(d: Decimal) -> int | float:
    if d == d.to_integral_value() and abs(d) < PRECISION_LIMIT:
        return int(d)
    return _json_float(d)


def _int_or(value: Any, default: int) -> int:
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return default
    if not d.is_finite() or d != d.to_integral_value():
        return default
    return int(d)


def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("true", "t", "1")
    return bool(value)


def _text(value: Any) -> str | None:
    return None if value is None else str(value)


def _utf16(s: str) -> bytes:
    return s.encode("utf-16-be", "surrogatepass")


def _views(kpi: Mapping[str, Any]) -> Mapping[str, Any]:
    views = kpi.get("views") if isinstance(kpi, Mapping) else None
    return views if isinstance(views, Mapping) else {}


def _rows(views: Mapping[str, Any], name: str) -> list[Mapping[str, Any]]:
    rows = views.get(name)
    if isinstance(rows, (str, bytes)) or not isinstance(rows, Sequence):
        return []
    return [r for r in rows if isinstance(r, Mapping)]


def _date_key(row: Mapping[str, Any]) -> int:
    return _int_or(row.get("date_key"), UNKNOWN_KEY)


def _member_code(row: Mapping[str, Any]) -> str:
    code = row.get("member_code")
    return "" if code is None else str(code)


# ---------------------------------------------------------------------------
# Thời gian
# ---------------------------------------------------------------------------


def local_time_text(iso: str | None, tz: tzinfo | None) -> str | None:
    """Thời điểm ISO -> ``YYYY-MM-DD HH:MM`` theo ``tz`` (``None``: múi giờ của máy). Thuần khi có ``tz``.

    Chuỗi không có múi giờ được coi là UTC (``generated_at`` của Phase 4/5 luôn có múi giờ). Chuỗi
    không đọc được trả ``None``.
    """
    if not isinstance(iso, str) or not iso.strip():
        return None
    text = iso.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        local = dt.astimezone(tz) if tz is not None else dt.astimezone()
    except (OverflowError, ValueError, OSError):
        return None
    return local.strftime("%Y-%m-%d %H:%M")


# ---------------------------------------------------------------------------
# Đối soát
# ---------------------------------------------------------------------------


def summarize_view_recon(doc: Mapping[str, Any] | None) -> dict[str, Any]:
    """Tóm tắt Reconciliation_File: ``state``, ``mismatched_views``, ``generated_at``. Thuần (Req 5.3)."""
    if not isinstance(doc, Mapping) or not isinstance(doc.get("status"), str) or not doc.get("status"):
        return {"state": _RECON_UNAVAILABLE, "mismatched_views": 0, "generated_at": None}
    views = doc.get("views")
    mismatched = 0
    if isinstance(views, list):
        for v in views:
            status = v.get("status") if isinstance(v, Mapping) else None
            if status != _RECON_MATCHED:
                mismatched += 1
    generated = doc.get("generated_at")
    return {
        "state": doc["status"],
        "mismatched_views": mismatched,
        "generated_at": generated if isinstance(generated, str) else None,
    }


def summarize_source_recon(doc: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Tóm tắt Source_Reconciliation_File chỉ bằng số đếm (Req 5.4, 5.6). Thuần.

    ``None`` khi không có file; ``{"state": "UNREADABLE"}`` khi sai định dạng. Không chép tên bảng,
    khóa hay số đo của file.
    """
    if doc is None:
        return None
    if not isinstance(doc, Mapping) or not isinstance(doc.get("tables"), list):
        return {"state": "UNREADABLE"}
    deleted_tables = 0
    deleted_keys = 0
    non_pass = 0
    for t in doc["tables"]:
        status = t.get("status") if isinstance(t, Mapping) else None
        if status == _SRC_SOURCE_DELETED:
            deleted_tables += 1
        elif status != _SRC_PASS:
            non_pass += 1
        keys = t.get("source_deleted_keys") if isinstance(t, Mapping) else None
        if isinstance(keys, int) and not isinstance(keys, bool) and keys >= 0:
            deleted_keys += keys
    generated = doc.get("generated_at")
    overall = doc.get("overall")
    return {
        "state": "OK",
        "generated_at": generated if isinstance(generated, str) else None,
        "overall": overall if isinstance(overall, str) else None,
        "source_deleted_tables": deleted_tables,
        "source_deleted_keys": deleted_keys,
        "non_pass_tables": non_pass,
    }


# ---------------------------------------------------------------------------
# Data_Cap
# ---------------------------------------------------------------------------


def cap_rows(rows: list[list[Any]], cap: int) -> tuple[list[list[Any]], int]:
    """Giữ mọi dòng ``date_key = -1`` và tối đa ``cap`` dòng có ``date_key`` lớn nhất (D9). Thuần.

    Cột 0 của mỗi dòng là ``date_key``. Thứ tự tương đối của dòng được giữ. Trả ``(dòng giữ lại,
    tổng số dòng ban đầu)``.
    """
    total = len(rows)
    known = [i for i, r in enumerate(rows) if r[0] != UNKNOWN_KEY]
    if len(known) <= cap:
        return list(rows), total
    ranked = sorted(known, key=lambda i: -rows[i][0])  # sorted ổn định: hòa giữ dòng xuất hiện trước
    keep = set(ranked[: max(cap, 0)])
    return [r for i, r in enumerate(rows) if r[0] == UNKNOWN_KEY or i in keep], total


def _latest_keys(rows: Iterable[tuple[int, Any]]) -> dict[Any, int]:
    out: dict[Any, int] = {}
    for dk, key in rows:
        if key not in out or dk > out[key]:
            out[key] = dk
    return out


def _cap_dictionary(size: int, cap: int, latest: Mapping[int, int], always: Iterable[int]) -> set[int] | None:
    """Chỉ số từ điển giữ lại khi vượt Data_Cap: phần tử bắt buộc, rồi phần tử có ngày gần nhất."""
    if size <= cap:
        return None
    keep = {i for i in always if 0 <= i < size}
    rest = sorted((i for i in range(size) if i not in keep), key=lambda i: (-latest.get(i, UNKNOWN_KEY), i))
    keep.update(rest[: max(cap - len(keep), 0)])
    return keep


def _reindex(items: list[Any], keep: set[int] | None) -> tuple[list[Any], dict[int, int]]:
    if keep is None:
        return items, {i: i for i in range(len(items))}
    mapping: dict[int, int] = {}
    out: list[Any] = []
    for i, item in enumerate(items):
        if i in keep:
            mapping[i] = len(out)
            out.append(item)
    return out, mapping


def _remap(rows: list[list[Any]], col: int, mapping: Mapping[int, int]) -> list[list[Any]]:
    out = []
    for r in rows:
        new = mapping.get(r[col])
        if new is not None:
            r = list(r)
            r[col] = new
            out.append(r)
    return out


# ---------------------------------------------------------------------------
# Dashboard_Data
# ---------------------------------------------------------------------------


def _sort_rows(rows: list[list[Any]], with_idx: bool) -> list[list[Any]]:
    if with_idx:
        return sorted(rows, key=lambda r: (r[0], r[1]))
    return sorted(rows, key=lambda r: r[0])


def build_dashboard_data(
    kpi: Mapping[str, Any],
    side_labels: tuple[str, str],
    view_recon: Mapping[str, Any] | None,
    source_recon: Mapping[str, Any] | None,
    *,
    generated_at: datetime,
    caps: Caps = DEFAULT_CAPS,
    environment: str | None = None,
) -> dict[str, Any]:
    """Dashboard_Data từ KPI_Results_File và các file trạng thái (Req 4, 5, 7.3, 7.4, 12). Thuần.

    ``side_labels`` là kết quả ``mockup.side_labels`` (``("Mua", "Bán")`` hoặc tên cột); giá trị khác
    hai cặp đó được thay bằng tên cột. ``generated_at`` là thời điểm sinh có múi giờ của máy.
    ``environment`` là Active_Environment (dwh-env-config Req 9.1): chuỗi khác rỗng → khóa tùy chọn
    ``environment`` của Dashboard_Data (``dashboard_ui.js`` điền Env_Badge ``#hdr-env``); khác → không có khóa.
    """
    kpi = kpi if isinstance(kpi, Mapping) else {}
    views = _views(kpi)
    nums = _Numbers()
    warnings: set[str] = set()

    overview_src = _rows(views, V_OVERVIEW)
    activity_src = _rows(views, V_MEMBER_ACTIVITY)
    share_src = _rows(views, V_MARKET_SHARE)
    group_src = _rows(views, V_GROUP_ACTIVITY)
    ohlc_src = _rows(views, V_OHLC)

    # --- Từ điển thành viên: gộp theo member_code từ v_member_market_share rồi v_member_activity
    member_info: dict[str, list[Any]] = {}
    for r in list(share_src) + list(activity_src):
        code = _member_code(r)
        info = member_info.setdefault(code, [code, None, False])
        if info[1] is None and r.get("member_name") is not None:
            info[1] = str(r.get("member_name"))
        if _truthy(r.get("is_unknown_member")):
            info[2] = True
    members = sorted(member_info.values(), key=lambda m: _utf16(m[0]))
    member_idx = {m[0]: i for i, m in enumerate(members)}

    # --- Từ điển nhóm hàng hóa: mã UTF-16 tăng dần, NULL cuối
    group_codes = {_text(r.get("commodity_group_code")) for r in group_src}
    groups: list[str | None] = sorted((g for g in group_codes if g is not None), key=_utf16)
    if None in group_codes:
        groups.append(None)
    group_idx = {g: i for i, g in enumerate(groups)}

    # --- Từ điển hợp đồng: theo contract_key, lấy dòng đầu tiên của mỗi khóa
    contract_info: dict[int, list[Any]] = {}
    for r in ohlc_src:
        ck = _int_or(r.get("contract_key"), UNKNOWN_KEY)
        if ck not in contract_info:
            contract_info[ck] = [ck, _text(r.get("contract_code")), _text(r.get("contract_name")),
                                 _text(r.get("commodity_code"))]
    contracts = [contract_info[k] for k in sorted(contract_info)]
    contract_idx = {c[0]: i for i, c in enumerate(contracts)}

    # --- Tập dòng (D8)
    days = _sort_rows([
        [_date_key(r), nums.num(r.get("order_count")), nums.num(r.get("executed_order_count")),
         nums.num(r.get("order_qty")), nums.num(r.get("exec_qty")), nums.num(r.get("cancel_qty")),
         nums.num(r.get("trade_row_count")), nums.num(r.get("match_qty"))]
        for r in overview_src
    ], with_idx=False)
    member_days = _sort_rows([
        [_date_key(r), member_idx[_member_code(r)], nums.num(r.get("order_count")),
         nums.num(r.get("executed_order_count")), nums.num(r.get("order_qty")), nums.num(r.get("exec_qty")),
         nums.num(r.get("buy_match_qty")), nums.num(r.get("sell_match_qty"))]
        for r in activity_src
    ], with_idx=True)
    group_days = _sort_rows([
        [_date_key(r), group_idx[_text(r.get("commodity_group_code"))], nums.num(r.get("order_count")),
         nums.num(r.get("executed_order_count")), nums.num(r.get("exec_qty"))]
        for r in group_src
    ], with_idx=True)
    ohlc = _sort_rows([
        [_date_key(r), contract_idx[_int_or(r.get("contract_key"), UNKNOWN_KEY)], nums.price(r.get("open_price")),
         nums.price(r.get("high_price")), nums.price(r.get("low_price")), nums.price(r.get("close_price")),
         nums.num(r.get("match_qty")), nums.num(r.get("trade_row_count"))]
        for r in ohlc_src
    ], with_idx=True)

    # --- Giá trị "Tất cả" bằng Decimal trên toàn bộ dòng (D6, Req 4.3, 4.4)
    match_total = sum((nums.qty(r.get("match_qty")) for r in overview_src), Decimal(0))
    trade_rows_total = sum((nums.qty(r.get("trade_row_count")) for r in overview_src), Decimal(0))
    orders_total = sum((nums.qty(r.get("order_count")) for r in overview_src), Decimal(0))
    executed_total = sum((nums.qty(r.get("executed_order_count")) for r in overview_src), Decimal(0))
    cards = {
        "match_qty": _fmt_card(match_total),
        "trade_row_count": _fmt_card(trade_rows_total),
        "order_count": _fmt_card(orders_total),
        "executed_order_count": _fmt_card(executed_total),
        "order_to_trade_ratio": _fmt_card(ratio(orders_total, executed_total)),
    }

    act_totals: dict[str, list[Decimal]] = {}
    for r in activity_src:
        acc = act_totals.setdefault(_member_code(r), [Decimal(0)] * 4)
        acc[0] += nums.qty(r.get("order_count"))
        acc[1] += nums.qty(r.get("executed_order_count"))
        acc[2] += nums.qty(r.get("buy_match_qty"))
        acc[3] += nums.qty(r.get("sell_match_qty"))
    all_members = []
    seen_share: set[str] = set()
    for r in share_src:
        code = _member_code(r)
        if code in seen_share:
            continue
        seen_share.add(code)
        acc = act_totals.get(code, [Decimal(0)] * 4)
        rank = r.get("rank_no")
        all_members.append([
            None if rank is None else _int_or(rank, 0), member_idx[code], nums.num(r.get("exec_qty")),
            nums.ratio(r.get("share_ratio")), *(_json_number(v) for v in acc),
        ])
    all_members.sort(key=lambda m: (m[0] is None, m[0] if m[0] is not None else 0, m[1]))

    grp_totals: dict[int, list[Decimal]] = {}
    for r in group_src:
        acc = grp_totals.setdefault(group_idx[_text(r.get("commodity_group_code"))], [Decimal(0)] * 3)
        acc[0] += nums.qty(r.get("exec_qty"))
        acc[1] += nums.qty(r.get("order_count"))
        acc[2] += nums.qty(r.get("executed_order_count"))
    all_groups = [[gi, *(_json_number(v) for v in grp_totals[gi])] for gi in sorted(grp_totals)]

    # --- Data_Cap (D9, Req 12.1, 12.2)
    truncation: list[dict[str, Any]] = []

    def note(dataset: str, embedded: int, total: int) -> None:
        if embedded < total:
            truncation.append({"dataset": dataset, "embedded": embedded, "total": total})

    total_members = len(members)
    keep_m = _cap_dictionary(
        total_members, caps.members, _latest_keys((r[0], r[1]) for r in member_days),
        [i for i, m in enumerate(members) if m[2]],
    )
    members, m_map = _reindex(members, keep_m)
    if keep_m is not None:
        member_days = _remap(member_days, 1, m_map)
        all_members = _remap(all_members, 1, m_map)
    note("members", len(members), total_members)

    total_contracts = len(contracts)
    keep_c = _cap_dictionary(
        total_contracts, caps.contracts, _latest_keys((r[0], r[1]) for r in ohlc),
        [i for i, c in enumerate(contracts) if c[0] == UNKNOWN_KEY],
    )
    contracts, c_map = _reindex(contracts, keep_c)
    if keep_c is not None:
        ohlc = _remap(ohlc, 1, c_map)
    note("contracts", len(contracts), total_contracts)

    capped: dict[str, list[list[Any]]] = {}
    for name, rows, cap in (("days", days, caps.days), ("member_days", member_days, caps.member_days),
                            ("group_days", group_days, caps.group_days), ("ohlc", ohlc, caps.ohlc)):
        kept, total = cap_rows(rows, cap)
        capped[name] = kept
        note(name, len(kept), total)
    if truncation:
        warnings.add(W_TRUNCATED)

    # --- Trạng thái và cảnh báo
    view_status = summarize_view_recon(view_recon)
    if view_status["state"] == _RECON_MISMATCHED:
        warnings.add(W_VIEW_RECON_MISMATCHED)
    elif view_status["state"] == _RECON_UNAVAILABLE:
        warnings.add(W_VIEW_RECON_UNAVAILABLE)
    source_status = summarize_source_recon(source_recon)
    if source_status is not None:
        if source_status["state"] == "UNREADABLE":
            warnings.add(W_SOURCE_RECON_UNREADABLE)
        elif source_status["source_deleted_tables"] > 0 or source_status["non_pass_tables"] > 0:
            warnings.add(W_SOURCE_RECON_ATTENTION)

    labels = (side_labels[0], side_labels[1]) if isinstance(side_labels, Sequence) and len(side_labels) == 2 else None
    if labels != SIDE_LABELS:
        labels = COLUMN_SIDE_LABELS
        warnings.add(W_SIDE_LABELS_FALLBACK)

    if nums.precision_issue:
        warnings.add(W_PRECISION_LIMIT)

    anchor_raw = kpi.get("anchor_date_key")
    anchor = None if anchor_raw is None else _int_or(anchor_raw, UNKNOWN_KEY)
    if anchor is None or anchor == UNKNOWN_KEY:
        anchor = anchor_date(overview_src)

    tz = generated_at.tzinfo
    kpi_generated = kpi.get("generated_at")
    kpi_generated = kpi_generated if isinstance(kpi_generated, str) else None
    data: dict[str, Any] = {
        "format": DATA_FORMAT,
        "version": DATA_VERSION,
        "generated_at": generated_at.isoformat(timespec="seconds"),
        "generated_local": generated_at.strftime("%Y-%m-%d %H:%M"),
        "kpi_generated_at": kpi_generated,
        "kpi_generated_local": local_time_text(kpi_generated, tz),
        "anchor_date_key": anchor,
        "side_labels": list(labels),
        "members": members,
        "groups": groups,
        "contracts": contracts,
        "days": capped["days"],
        "member_days": capped["member_days"],
        "group_days": capped["group_days"],
        "ohlc": capped["ohlc"],
        "all": {"cards": cards, "members": all_members, "groups": all_groups},
        "status": {"view_recon": view_status, "source_recon": source_status},
        "truncation": truncation,
        "warnings": sorted(warnings),
    }
    if isinstance(environment, str) and environment:
        data["environment"] = environment
    return data
