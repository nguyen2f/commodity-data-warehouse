"""Checkpoint_Report_P4 (``analytics/local/checkpoint_report_p4.md``) và mã thoát cuối (Req 2.3, 15).

- ``DROPPED_KPIS``: bảng Dropped_KPI của design (thành phần kế hoạch gốc không xây vì DWH không có
  nguồn, kèm bằng chứng).
- ``PHASE4_COMMITTABLE``: danh sách Phase4_Committable_File để Data_Engineer tự review, commit, push.
- ``report_summary(kpi_results)``: ``guide.summarize_kpis`` cộng các tổng Order_Basis cần cho quan
  sát PA4-08 và số dòng ``v_calendar``.
- ``build_checkpoint_p4(...)`` thuần: Markdown theo Req 15.1 (kết quả ``mart-apply``, khác biệt
  Schema_Manifest/View_Manifest, đối soát từng view, KPI tóm tắt, cơ sở PA4-01, quan sát PA4-08,
  Dropped_KPI, hygiene, Phase4_Committable_File), kết thúc bằng ``FINAL_LINE`` (Req 15.2).
- ``exit_code(reconciliation, hygiene)`` thuần: 0 khi mọi view ``MATCHED`` và hygiene sạch (Req 15.3).

Báo cáo là Local_Only_Artifact. Báo cáo không chứa host, cổng, URI hay mật khẩu: các đầu vào
(``mart_apply.json``, Reconciliation_File, KPI_Results_File, ``HygieneResult``) không có các giá trị
đó, và endpoint của Persistent_DWH không được truyền vào đây.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any

from .guide import summarize_kpis
from .kpi_reference import date_of_key
from .models import DroppedKpi, HygieneResult, ReconcileResult

__all__ = [
    "CALENDAR_VIEW",
    "DROPPED_KPIS",
    "EXIT_DWH_UNAVAILABLE",
    "EXIT_HYGIENE",
    "EXIT_LINT",
    "EXIT_MART_APPLY",
    "EXIT_MISMATCHED",
    "EXIT_OK",
    "EXIT_OTHER",
    "EXIT_REFUSED",
    "FINAL_LINE",
    "LOCAL_ARTIFACTS",
    "PHASE4_COMMITTABLE",
    "build_checkpoint_p4",
    "exit_code",
    "reconciliation_matched",
    "report_summary",
]

# Mã thoát của Analytics_Tool (design mục 12).
EXIT_OK = 0
EXIT_OTHER = 1  # lỗi không mong đợi (không có trong bảng của design; cùng quy ước Phase 3)
EXIT_LINT = 2
EXIT_REFUSED = 3
EXIT_MART_APPLY = 4
EXIT_MISMATCHED = 5
EXIT_DWH_UNAVAILABLE = 6
EXIT_HYGIENE = 7

FINAL_LINE = "Phase 4 dừng tại đây. Data_Engineer tự quyết định commit, push và dựng file Power BI."

CALENDAR_VIEW = "v_calendar"
_OVERVIEW_VIEW = "v_powerbi_trading_overview"
_DASH = "—"
_NULL_GROUP_TEXT = "(chưa phân loại)"

#: Bảng Dropped_KPI của design (mục Data Models).
DROPPED_KPIS: tuple[DroppedKpi, ...] = (
    DroppedKpi(
        item="Giá trị giao dịch (Turnover) VND/USD, thẻ KPI giá trị",
        status="LOẠI",
        evidence=(
            "Schema_Manifest không có cột giá trị giao dịch hay tỷ giá; Phase 2 loại trading_value_vnd,"
            " trading_value_usd, total_match_value (PA-05). Cột exec_amount của fact_orders không được"
            " dùng thay vì đơn vị tiền tệ chưa được xác nhận."
        ),
    ),
    DroppedKpi(
        item="Donut cơ cấu giá trị giao dịch theo nhóm hàng hóa",
        status="THAY THẾ",
        evidence=(
            "Không có cột giá trị (như trên). Thay bằng exec_qty (khối lượng khớp của lệnh, Order_Basis)"
            " theo commodity_group_code trong mart.v_commodity_group_activity."
        ),
    ),
    DroppedKpi(
        item="Tên nhóm hàng hóa (Nông sản, Kim loại, Năng lượng)",
        status="LOẠI khỏi Committable",
        evidence=(
            "Diễn giải nhóm cần tra Allcode_Table (PA4-05); view, mẫu Power BI và DAX hiển thị"
            " commodity_group_code thô, NULL là một nhóm riêng."
        ),
    ),
    DroppedKpi(
        item="Phân loại thành viên",
        status="LOẠI",
        evidence="member_type là thuộc tính LOẠI ở Phase 2 (Q-11); dim_member không có cột này.",
    ),
    DroppedKpi(
        item="Chỉ số theo ngày giao dịch",
        status="LOẠI",
        evidence="is_trading_day là thuộc tính LOẠI ở Phase 2 (E-1, PA-02); dashboard dùng ngày lịch.",
    ),
)

#: Phase4_Committable_File (đường dẫn tương đối Git_Repo); thư mục kết thúc bằng ``/``.
PHASE4_COMMITTABLE: tuple[str, ...] = (
    "analytics/dwh_analytics/",
    "analytics/tests/",
    "analytics/view_manifest.json",
    "analytics/powerbi/connection_template.pq",
    "analytics/powerbi/measures.dax",
    "analytics/powerbi/README.md",
    "analytics/DASHBOARD.md",
    "warehouse/migrations/007_create_analytics_views.sql",
    "warehouse/tests/unit/test_migration_set.py",
    "warehouse/tests/unit/test_appenders.py",
    "warehouse/tests/integration/test_apply_and_verify.py",
    "warehouse/tests/integration/test_mapping_checker_real.py",
    "warehouse/tests/integration/test_reapply_idempotent.py",
    "README.md (chỉ phần append mục Phase 4)",
    ".gitignore (chỉ phần append analytics/local/)",
)

#: Local_Only_Artifact do Analytics_Tool sinh (đường dẫn tương đối Git_Repo).
LOCAL_ARTIFACTS: tuple[tuple[str, str], ...] = (
    ("Dashboard_Mockup", "analytics/local/mockup/index.html"),
    ("Dashboard_HTML", "analytics/local/dashboard/index.html"),
    ("Local_Power_BI_Guide", "docs/POWER_BI_GUIDE.md"),
    ("KPI_Results_File", "analytics/local/kpi_results.json"),
    ("Reconciliation_File", "analytics/local/reconciliation.json"),
    ("Kết quả mart-apply", "analytics/local/mart_apply.json"),
    ("Nhật ký chạy", "analytics/local/run.log"),
)


# ---------------------------------------------------------------------------
# Tiện ích định dạng
# ---------------------------------------------------------------------------


def _dec(value: Any) -> Decimal:
    if value is None or isinstance(value, bool):
        return Decimal(0)
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return Decimal(0)


def _int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(Decimal(str(value)))
    except (InvalidOperation, ValueError):
        return None


def _num(value: Any) -> str:
    if value is None:
        return _DASH
    text = format(_dec(value), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _ratio_text(value: Any) -> str:
    if value is None:
        return f"{_DASH} (không có lệnh khớp)"
    return format(_dec(value).quantize(Decimal("0.000001")), "f")


def _share_text(value: Any) -> str:
    if value is None:
        return _DASH
    return f"{format((_dec(value) * 100).quantize(Decimal('0.0001')), 'f')} %"


def _cell(value: Any) -> str:
    text = _DASH if value is None else str(value)
    text = " ".join(text.split())
    return text.replace("\\", "\\\\").replace("|", "\\|") or _DASH


def _table(headers: Sequence[str], rows: Iterable[Sequence[Any]]) -> list[str]:
    out = ["| " + " | ".join(_cell(h) for h in headers) + " |", "|" + "---|" * len(headers)]
    out.extend("| " + " | ".join(_cell(c) for c in row) + " |" for row in rows)
    return out


def _bullets(items: Iterable[Any], empty: str = "Không có.") -> list[str]:
    lines = [f"- {_cell(i)}" for i in items]
    return lines or [empty]


def _anchor_text(key: Any) -> str:
    k = _int(key)
    day = None if k is None else date_of_key(k)
    return _DASH if day is None else f"{day.isoformat()} (date_key {k})"


def _rows(kpi_results: Mapping[str, Any], view: str) -> list[Mapping[str, Any]]:
    views = kpi_results.get("views") if isinstance(kpi_results, Mapping) else None
    rows = views.get(view) if isinstance(views, Mapping) else None
    return [r for r in (rows or ()) if isinstance(r, Mapping)]


def _reconciliation_views(reconciliation: Any) -> list[Mapping[str, Any]]:
    if isinstance(reconciliation, ReconcileResult):
        return [d.to_dict() for d in reconciliation.diffs]
    if not isinstance(reconciliation, Mapping):
        return []
    views = reconciliation.get("views")
    return [v for v in (views or ()) if isinstance(v, Mapping)] if isinstance(views, list) else []


# ---------------------------------------------------------------------------
# Tóm tắt KPI và mã thoát
# ---------------------------------------------------------------------------


def report_summary(kpi_results: Mapping[str, Any]) -> dict[str, Any]:
    """``summarize_kpis`` cộng tổng ``order_qty``/``exec_qty``/``cancel_qty`` (Order_Basis) và số dòng
    ``v_calendar`` (thuần). Tổng toàn kỳ gồm cả dòng ``date_key = -1``."""
    summary = summarize_kpis(kpi_results)
    overview = _rows(kpi_results, _OVERVIEW_VIEW)
    for key, col in (("order_qty", "order_qty"), ("order_exec_qty", "exec_qty"), ("order_cancel_qty", "cancel_qty")):
        summary[key] = sum((_dec(r.get(col)) for r in overview), Decimal(0))
    views = kpi_results.get("views") if isinstance(kpi_results, Mapping) else None
    summary["calendar_rows"] = (
        len(views[CALENDAR_VIEW]) if isinstance(views, Mapping) and isinstance(views.get(CALENDAR_VIEW), list) else None
    )
    summary["view_row_counts"] = (
        {name: len(rows) for name, rows in views.items() if isinstance(rows, list)} if isinstance(views, Mapping) else {}
    )
    return summary


def reconciliation_matched(reconciliation: Any) -> bool:
    """``True`` khi Reconciliation_File (hoặc ``ReconcileResult``) có ít nhất một view và mọi view ``MATCHED``."""
    if isinstance(reconciliation, ReconcileResult):
        return reconciliation.all_matched
    if not isinstance(reconciliation, Mapping):
        return False
    views = _reconciliation_views(reconciliation)
    raw = reconciliation.get("views")
    if not views or not isinstance(raw, list) or len(views) != len(raw):
        return False
    if reconciliation.get("status", "MATCHED") != "MATCHED":
        return False
    return all(v.get("status") == "MATCHED" for v in views)


def exit_code(reconciliation: Any, hygiene: HygieneResult | None) -> int:
    """0 khi mọi view ``MATCHED`` và hygiene sạch; 5 khi đối soát chưa đạt; 7 khi hygiene có finding."""
    if not reconciliation_matched(reconciliation):
        return EXIT_MISMATCHED
    if hygiene is None or not hygiene.clean:
        return EXIT_HYGIENE
    return EXIT_OK


# ---------------------------------------------------------------------------
# Các mục của báo cáo
# ---------------------------------------------------------------------------


def _section_mart_apply(mart_apply: Mapping[str, Any] | None) -> list[str]:
    lines = ["## 2. Kết quả mart-apply", ""]
    if not isinstance(mart_apply, Mapping):
        return lines + ["Chưa có `analytics/local/mart_apply.json` (chưa chạy `mart-apply`).", ""]
    status = mart_apply.get("status") or _DASH
    lines.append(f"- Trạng thái: **{_cell(status)}**")
    if mart_apply.get("error"):
        lines.append(f"- Mã lỗi: `{_cell(mart_apply.get('error'))}`")
    if mart_apply.get("generated_at"):
        lines.append(f"- Thời điểm: {_cell(mart_apply.get('generated_at'))}")
    lines += ["", "### File áp dụng (Migration_Set)", ""]
    files = [f for f in (mart_apply.get("files") or ()) if isinstance(f, Mapping)]
    if files:
        lines += _table(("Migration_File", "Trạng thái"), ((f.get("name"), f.get("status")) for f in files))
    else:
        lines.append("Không có file nào được ghi nhận.")
    lines += ["", "### Số dòng trước/sau (mọi bảng Schema_Manifest)", ""]
    before = mart_apply.get("counts_before") or {}
    after = mart_apply.get("counts_after") or {}
    before = before if isinstance(before, Mapping) else {}
    after = after if isinstance(after, Mapping) else {}
    names = list(before) + [n for n in after if n not in before]
    if names:
        lines += _table(
            ("Bảng", "Trước", "Sau", "Không đổi"),
            (
                (n, _num(before.get(n)), _num(after.get(n)), "có" if before.get(n) == after.get(n) else "**KHÔNG**")
                for n in names
            ),
        )
    else:
        lines.append("Không có số đếm.")
    changed = [n for n in names if before.get(n) != after.get(n)]
    lines += ["", f"Số bảng đổi số dòng: {len(changed)}.", ""]
    return lines


def _section_manifest_diff(mart_apply: Mapping[str, Any] | None) -> list[str]:
    lines = ["## 3. Khác biệt Schema_Manifest và View_Manifest", ""]
    if not isinstance(mart_apply, Mapping):
        return lines + ["Chưa có kết quả `mart-apply`.", ""]
    lines += ["Schema_Manifest (`verify_schema`, schema `dwh`/`etl`):", ""]
    lines += _bullets(mart_apply.get("schema_diff") or (), "Không có khác biệt.")
    lines += ["", "View_Manifest (catalog view của schema `mart`):", ""]
    lines += _bullets(mart_apply.get("view_diff") or (), "Không có khác biệt.")
    return lines + [""]


def _section_reconciliation(reconciliation: Any) -> list[str]:
    lines = ["## 4. Đối soát Analytics_View với KPI_Reference", ""]
    views = _reconciliation_views(reconciliation)
    if not views:
        return lines + ["Chưa có Reconciliation_File (chưa chạy `reconcile`).", ""]
    lines += [
        "Số đếm và khối lượng so tuyệt đối; tỷ số (`order_to_trade_ratio`, `share_ratio`) so với dung sai"
        " tuyệt đối 0.000001 (PA4-07). Khóa so là grain của View_Manifest.",
        "",
    ]
    lines += _table(
        ("View", "Dòng view", "Dòng tham chiếu", "Khóa thiếu", "Khóa thừa", "Giá trị lệch", "Trạng thái"),
        (
            (
                f"mart.{v.get('view')}",
                _num(v.get("view_rows")),
                _num(v.get("ref_rows")),
                _num(v.get("missing")),
                _num(v.get("extra")),
                _num(v.get("mismatched")),
                v.get("status"),
            )
            for v in views
        ),
    )
    bad = [v for v in views if v.get("status") != "MATCHED"]
    for v in bad:
        lines += ["", f"Khóa mẫu lệch của `mart.{_cell(v.get('view'))}`:", ""]
        lines += _bullets(v.get("samples") or (), "Không có khóa mẫu.")
    matched = len(views) - len(bad)
    lines += ["", f"Kết quả: {matched}/{len(views)} view MATCHED.", ""]
    return lines


def _section_kpis(summary: Mapping[str, Any]) -> list[str]:
    lines = ["## 5. KPI tóm tắt", ""]
    if not summary:
        return lines + ["Chưa có KPI_Results_File (chưa chạy `reconcile`).", ""]
    lines += _table(
        ("KPI", "Cơ sở", "Giá trị"),
        (
            ("Anchor_Date", "ORDER+TRADE", _anchor_text(summary.get("anchor_date_key"))),
            ("Tổng khối lượng khớp", "Trade_Basis", _num(summary.get("match_qty"))),
            ("Số dòng khớp", "Trade_Basis", _num(summary.get("trade_row_count"))),
            ("Số lệnh", "Order_Basis", _num(summary.get("order_count"))),
            ("Số lệnh khớp", "Order_Basis", _num(summary.get("executed_order_count"))),
            ("Order_To_Trade_Ratio (toàn kỳ)", "Order_Basis", _ratio_text(summary.get("order_to_trade_ratio"))),
            ("Khối lượng đặt", "Order_Basis", _num(summary.get("order_qty"))),
            ("Khối lượng khớp của lệnh", "Order_Basis", _num(summary.get("order_exec_qty"))),
            ("Khối lượng hủy", "Order_Basis", _num(summary.get("order_cancel_qty"))),
        ),
    )
    lines += ["", "### Top 10 thành viên (toàn kỳ, theo khối lượng khớp của lệnh)", ""]
    top10 = [r for r in (summary.get("top10") or ()) if isinstance(r, Mapping)]
    if top10:
        lines += _table(
            ("Hạng", "Mã thành viên", "Tên thành viên", "KL khớp của lệnh", "Thị phần"),
            (
                (r.get("rank_no"), r.get("member_code"), r.get("member_name"), _num(r.get("exec_qty")),
                 _share_text(r.get("share_ratio")))
                for r in top10
            ),
        )
    else:
        lines.append("Không có dữ liệu.")
    lines += ["", "### Phân bổ nhóm hàng hóa (toàn kỳ, khối lượng khớp của lệnh)", ""]
    groups = [r for r in (summary.get("commodity_groups") or ()) if isinstance(r, Mapping)]
    if groups:
        lines += _table(
            ("Mã nhóm hàng hóa", "KL khớp của lệnh"),
            (
                (_NULL_GROUP_TEXT if r.get("commodity_group_code") is None else r.get("commodity_group_code"),
                 _num(r.get("exec_qty")))
                for r in groups
            ),
        )
    else:
        lines.append("Không có dữ liệu.")
    counts = summary.get("view_row_counts") or {}
    if isinstance(counts, Mapping) and counts:
        lines += ["", "### Số dòng mỗi Analytics_View", ""]
        lines += _table(("View", "Số dòng"), ((f"mart.{n}", _num(c)) for n, c in counts.items()))
    return lines + [""]


def _section_basis() -> list[str]:
    return [
        "## 6. Cơ sở tính KPI",
        "",
        "- Trade_Basis (`dwh.fact_trades`): Tổng khối lượng khớp, Số dòng khớp, OHLC theo hợp đồng và ngày.",
        "- Order_Basis (`dwh.fact_orders`): Số lệnh, Số lệnh khớp (`exec_qty > 0`), khối lượng đặt/khớp/hủy"
        " của lệnh, Order_To_Trade_Ratio, thị phần và xếp hạng thành viên, phân bổ nhóm hàng hóa.",
        "- Khối lượng khớp Mua/Bán theo thành viên: `dwh.fact_daily_trading_summary` (cột tổng hợp ETL tính"
        " lúc chạy).",
        "- PA4-01: Tổng khối lượng khớp thị trường bằng tổng `match_qty` của `dwh.fact_trades`, không chia"
        " đôi. Phase 2 ghi nhận mỗi dòng khớp nguồn lưu một chiều (PA-04), nhưng chưa có bằng chứng mỗi lần"
        " khớp sinh đúng hai dòng, nên con số này có thể gồm cả hai chiều của cùng một lần khớp.",
        "",
    ]


def _section_pa4_08(summary: Mapping[str, Any]) -> list[str]:
    lines = ["## 7. Quan sát PA4-08", ""]
    if not summary:
        return lines + ["Chưa có KPI_Results_File.", ""]
    order_exec = _dec(summary.get("order_exec_qty"))
    trade_match = _dec(summary.get("match_qty"))
    lines += _table(
        ("Đại lượng", "Cơ sở", "Giá trị"),
        (
            ("Tổng exec_qty của fact_orders", "Order_Basis", _num(order_exec)),
            ("Tổng match_qty của fact_trades", "Trade_Basis", _num(trade_match)),
            ("Chênh lệch (Order_Basis − Trade_Basis)", _DASH, _num(order_exec - trade_match)),
        ),
    )
    lines += [
        "",
        "Hai cơ sở đến từ hai bảng nguồn khác nhau nên không đối soát chéo; chênh lệch chỉ được ghi nhận là"
        " quan sát. Dashboard ghi rõ cơ sở của từng KPI để không trộn hai con số.",
        "",
    ]
    return lines


def _section_dropped(dropped: Sequence[DroppedKpi]) -> list[str]:
    lines = ["## 8. Dropped_KPI", ""]
    if not dropped:
        return lines + ["Không có.", ""]
    lines += _table(("Thành phần kế hoạch gốc", "Trạng thái", "Bằng chứng"), ((d.item, d.status, d.evidence) for d in dropped))
    return lines + [""]


def _section_hygiene(hygiene: HygieneResult | None) -> list[str]:
    lines = ["## 9. Vệ sinh công bố", ""]
    if hygiene is None:
        return lines + ["Không quét được vệ sinh công bố (xem `analytics/local/run.log`).", ""]
    lines.append(f"- Kết quả: **{'SẠCH' if hygiene.clean else 'CÓ FINDING'}**")
    lines.append(
        "- `git check-ignore` cho Local_Only_Artifact bắt buộc: " + ("đạt" if hygiene.ignored_ok else "**chưa đạt**")
    )
    appended = ", ".join(f"`{a}`" for a in hygiene.appended) if hygiene.appended else "không có (đã đủ)"
    lines += [f"- Đã append: {appended}", "", "Finding (file:dòng:loại, không kèm giá trị):", ""]
    lines += _bullets((f.render() for f in hygiene.findings), "Không có finding.")
    return lines + [""]


def _section_notes(summary: Mapping[str, Any]) -> list[str]:
    calendar = summary.get("calendar_rows") if summary else None
    shown = _num(calendar) if calendar is not None else _DASH
    return [
        "## 10. Ghi chú",
        "",
        f"- `mart.v_calendar` có {shown} dòng (một dòng mỗi dòng `dwh.dim_date`, gồm dòng `-1`)."
        " tasks.md (task 4.3) ghi kỳ vọng 3654, nhưng Migration_Set thật sinh 3653 dòng; test dùng 3653"
        " (xác nhận ở checkpoint 5).",
        "- Persistent_DWH vẫn chạy sau lệnh `run` (cùng quy ước Phase 3); chỉ lệnh `dwh-stop` của Phase 3"
        " dừng server.",
        "",
    ]


def _section_local() -> list[str]:
    lines = ["## 11. Sản phẩm cục bộ (Local_Only_Artifact, không commit)", ""]
    lines += _table(("Sản phẩm", "Đường dẫn"), ((name, f"`{path}`") for name, path in LOCAL_ARTIFACTS))
    return lines + [""]


def _section_committable(committable: Sequence[str]) -> list[str]:
    lines = [
        "## 12. Phase4_Committable_File",
        "",
        "Data_Engineer tự review, commit và push các file sau; Analytics_Tool không chạy lệnh git ghi.",
        "",
    ]
    lines += _bullets((f"`{c}`" if "(" not in c else c for c in committable), "Không có.")
    return lines + [""]


def _summary_section(
    mart_apply: Mapping[str, Any] | None, reconciliation: Any, hygiene: HygieneResult | None
) -> list[str]:
    views = _reconciliation_views(reconciliation)
    matched = sum(1 for v in views if v.get("status") == "MATCHED")
    mart_status = mart_apply.get("status") if isinstance(mart_apply, Mapping) else None
    hyg = _DASH if hygiene is None else ("SẠCH" if hygiene.clean else f"{len(hygiene.findings)} finding")
    code = exit_code(reconciliation, hygiene)
    return [
        "## 1. Tóm tắt",
        "",
        *_table(
            ("Hạng mục", "Kết quả"),
            (
                ("mart-apply", mart_status or "chưa chạy"),
                ("Đối soát", f"{matched}/{len(views)} view MATCHED" if views else "chưa chạy"),
                ("Vệ sinh công bố", hyg),
                ("Mã thoát", f"{code} ({'đạt' if code == EXIT_OK else 'chưa đạt'})"),
            ),
        ),
        "",
    ]


# ---------------------------------------------------------------------------
# Báo cáo
# ---------------------------------------------------------------------------


def build_checkpoint_p4(
    mart_apply: Mapping[str, Any] | None,
    reconciliation: Any,
    kpi_summary: Mapping[str, Any] | None,
    hygiene: HygieneResult | None,
    committable: Sequence[str] = PHASE4_COMMITTABLE,
    dropped: Sequence[DroppedKpi] = DROPPED_KPIS,
    *,
    generated_at: str | None = None,
    env_label: str | None = None,
) -> str:
    """Markdown của Checkpoint_Report_P4 (thuần, Req 15.1, 15.2).

    ``env_label`` (dwh-env-config Req 9.3): chuỗi khác rỗng → dòng ``Môi trường: <Env_Label>`` ngay sau tiêu đề.

    - ``mart_apply``: nội dung ``mart_apply.json`` (``None`` khi chưa chạy).
    - ``reconciliation``: nội dung Reconciliation_File hoặc ``ReconcileResult``.
    - ``kpi_summary``: kết quả ``report_summary`` (hoặc ``guide.summarize_kpis``).
    - ``hygiene``: ``HygieneResult`` (``None`` khi không quét được).

    Dòng cuối là ``FINAL_LINE``.
    """
    summary = kpi_summary if isinstance(kpi_summary, Mapping) else {}
    lines: list[str] = ["# Checkpoint_Report_P4 – Analytics Views & Power BI Dashboard", ""]
    if isinstance(env_label, str) and env_label.strip():
        lines += [f"Môi trường: {_cell(env_label.strip())}", ""]
    if generated_at:
        lines += [f"Sinh lúc {_cell(generated_at)} bởi `python -B -m dwh_analytics report`.", ""]
    lines += _summary_section(mart_apply, reconciliation, hygiene)
    lines += _section_mart_apply(mart_apply)
    lines += _section_manifest_diff(mart_apply)
    lines += _section_reconciliation(reconciliation)
    lines += _section_kpis(summary)
    lines += _section_basis()
    lines += _section_pa4_08(summary)
    lines += _section_dropped(dropped)
    lines += _section_hygiene(hygiene)
    lines += _section_notes(summary)
    lines += _section_local()
    lines += _section_committable(committable)
    lines.append(FINAL_LINE)
    return "\n".join(lines) + "\n"
