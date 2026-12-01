"""Checkpoint_Report_P5 ``ops/local/checkpoint_report_p5.md`` (Req 17).

``build_checkpoint_p5`` là hàm thuần: nhận ``CheckpointInputs`` đã thu thập bởi CLI (bản ghi Run_History
cuối, số dòng DWH sau chuỗi, Source_Reconciliation_File, Health_File, Promotion_Check_File,
Test_Results_Marker, đường dẫn Scheduler_Definition/Registration_Helper/Local_Operation_Guide, kết quả
hygiene, danh sách Phase5_Committable_File) và trả Markdown đã qua ``mask_output``. Module không đọc
hay ghi file, không kết nối database và không chạy lệnh nào.

``checkpoint_exit_code`` trả 0 khi đủ điều kiện Req 17.3 (Chain_Run gần nhất ``SUCCEEDED``, mọi bảng
đối soát ``PASS``, không có kiểm tra health ``FAIL``, Promotion_Check ``READY``, hygiene sạch), ngược
lại 12 (``CHECKPOINT_INCOMPLETE``). Báo cáo luôn được sinh, kể cả khi chưa đủ điều kiện.

Văn bản chỉ dùng tên bảng DWH và đường dẫn tương đối Git_Repo; không nêu tên nguồn, host, cổng hay
Secret. Báo cáo là Local_Only_Artifact.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .exit_codes import EXIT_CHECKPOINT, EXIT_OK
from .masking_ops import mask_output
from .models import HygieneResult

__all__ = [
    "BASELINE_EV5_1",
    "CheckpointCondition",
    "CheckpointInputs",
    "FINAL_LINE",
    "KNOWN_LIMITATIONS",
    "PA5_DECISIONS",
    "SUPABASE_SPEC",
    "SUPABASE_STATUS",
    "build_checkpoint_p5",
    "checkpoint_conditions",
    "checkpoint_exit_code",
]

FINAL_LINE = "Phase 5 dừng tại đây. Data_Engineer tự quyết định commit, push và việc đăng ký Task Scheduler."

_DASH = "-"

STATUS_SOURCE_DELETED = "SOURCE_DELETED"
# Recon_Status chấp nhận cho CK_SOURCE_RECON: SOURCE_DELETED là cảnh báo không chặn (PA5-20).
ACCEPTED_RECON_STATUSES: frozenset[str] = frozenset({"PASS", STATUS_SOURCE_DELETED})

# Số dòng DWH ghi nhận khi lập spec (EV5-1), theo tên bảng DWH (không có tên schema).
BASELINE_EV5_1: Mapping[str, int] = {
    "dim_commodity": 86,
    "dim_contract": 256,
    "dim_member": 71,
    "dim_account": 111939,
    "fact_orders": 207,
    "fact_order_events": 589,
    "fact_trades": 39,
    "fact_daily_trading_summary": 92,
}

PA5_DECISIONS: tuple[tuple[str, str], ...] = (
    ("PA5-01", "Orchestration bằng package Python `dwh_ops`, không Airflow; mỗi Step là subprocess `uv run` đã ghim."),
    ("PA5-02", "Không tạo DAG Airflow; Operation_Guide mô tả cách ánh xạ Job_Definition sang Airflow."),
    ("PA5-03", "Job_Definition, Health_Thresholds, Recon_Manifest là JSON đọc bằng thư viện chuẩn."),
    ("PA5-04", "Command_Allow_List giới hạn module, lệnh con và gói `--with`; `backfill` không được lập lịch."),
    ("PA5-05", "Retry chỉ cho mã thoát 6 của Step đọc CCP_DB, tối đa 3 lần, backoff 60/120/240 s, trần 600 s."),
    ("PA5-06", "Bước đầu `dwh-ensure` khởi chạy/dùng lại Persistent_DWH (xử lý START_TIMEOUT và AssertionError"
               " khi server đang khôi phục, chờ tới 180 s); không dừng server."),
    ("PA5-07", "Chuỗi `dwh-ensure` → `etl` → `analytics` → `reconcile-source` → `health`; `health` luôn chạy."),
    ("PA5-08", "`run`, `dwh-ensure`, `reconcile-source`, `health` từ chối khi đặt `DWH_DB_*` (EXTERNAL_TARGET_REFUSED)."),
    ("PA5-09", "Tên nguồn dựng lúc chạy từ Extract_Plan và RowMappings của Phase 3; Recon_Manifest chỉ có tên DWH."),
    ("PA5-10", "Đối soát theo Recon_Window, dung sai 0; trạng thái NOT_LOADED → DRIFT → PASS/SOURCE_DELETED/FAIL."),
    ("PA5-11", "ORPHAN_LOOKUP không loại dòng; khóa trùng, khóa rỗng, dòng trước Load_Start_Date là Documented_Exclusion."),
    ("PA5-12", "Dòng bị xóa cứng ở nguồn vẫn còn trong DWH (ETL không xóa); số dòng cho chiều DWH_GREATER."),
    ("PA5-13", "Ngưỡng độ trễ watermark mặc định tắt trên DEV; độ tươi đo bằng tuổi Job_Run SUCCEEDED (26 giờ)."),
    ("PA5-14", "Scheduler_Definition hằng ngày, InteractiveToken, LeastPrivilege, IgnoreNew, PT8H; không mật khẩu."),
    ("PA5-15", "Run_Lock tạo độc quyền, kiểm tiến trình bằng psutil, không dùng os.kill."),
    ("PA5-16", "Step quá timeout: kết thúc cây tiến trình trừ `postgres`, trạng thái TIMEOUT, không retry."),
    ("PA5-17", "Promotion_Check không kết nối database; bằng chứng test gắn Committable_Fingerprint."),
    ("PA5-18", "Run_History giữ mọi dòng, không tự xóa Step_Log; health báo dung lượng `ops/local/`."),
    ("PA5-19", "psutil được cài kèm `pgserver==0.1.4`, không ghim riêng."),
    ("PA5-20", "Bảng DWH_GREATER được kiểm mức khóa: mọi khóa nguồn có trong DWH, số khóa DWH không còn ở nguồn"
               " bằng chênh lệch và tổng số đo trên khóa chung khớp nguồn → SOURCE_DELETED (cảnh báo, không chặn);"
               " ngược lại FAIL. Chỉ ghi số đếm, không ghi giá trị khóa."
               " Data_Engineer xác nhận giữ nguyên (2026-11-30)."),
)

KNOWN_LIMITATIONS: tuple[str, ...] = (
    "PA5-12/PA5-20: ETL theo watermark không phát hiện dòng bị xóa cứng ở nguồn; các dòng đó vẫn còn trong"
    " DWH. `reconcile-source` kiểm mức khóa và báo SOURCE_DELETED (cảnh báo, kèm `source_deleted_keys`) khi"
    " chênh lệch chỉ do xóa ở nguồn; bảng vượt 500000 khóa không được kiểm (KEY_CHECK_SKIPPED, giữ FAIL).",
    "PA5-13: dữ liệu DEV có ngày tương lai nên độ trễ watermark không có ý nghĩa; ngưỡng"
    " `max_watermark_lag_hours` để `null`.",
    "Watermark NUMERIC trên bảng không có Fact_Grain_Date: khung SQL đối soát nguồn (cùng quy ước Phase 3)"
    " đặt cột watermark vào vị trí cột ngày và so với Load_Start_Date ép kiểu `date`. PostgreSQL kiểm kiểu"
    " khi phân tích câu lệnh, nên watermark NUMERIC gây lỗi kiểu (QUERY_ERROR, mã thoát 1) dù giá trị"
    " Load_Start_Date là NULL. Các bảng như vậy hiện dùng watermark TIMESTAMP; nguồn đổi sang NUMERIC thì"
    " phải sửa khung SQL.",
    "Run_Lock và `IgnoreNew` chỉ chống chạy chồng trên cùng một máy.",
)

SUPABASE_SPEC = "dwh-supabase-target"
SUPABASE_STATUS = (
    "ĐÃ HỦY (2026-11-30). Mạng hiện tại chặn cổng PostgreSQL đi ra ngoài; Data_Engineer quyết định không"
    " dùng Supabase. Mã của spec đã được gỡ khỏi Phase 3 (spec dwh-cleanup-start-fix). DWH là"
    " Persistent_DWH cục bộ; Phase 4/5 vẫn từ chối `DWH_DB_*` (PA5-08)."
)


# ---------------------------------------------------------------------------
# Đầu vào
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CheckpointInputs:
    """Dữ liệu đã thu thập cho Checkpoint_Report_P5 (CLI đọc file cục bộ, không kết nối database).

    - ``last_run``: bản ghi Run_History cuối (``history.chain_record``) hoặc ``None``;
      ``history_skipped``: số dòng Run_History không đọc được.
    - ``dwh_counts``: số dòng theo bảng ``<schema>.<bảng>`` sau chuỗi (``counts_after`` của Phase 4
      ``mart-apply``), ``dwh_counts_at``: thời điểm đếm; ``None`` khi chưa có.
    - ``source_recon``, ``health``, ``promotion``, ``test_results``: nội dung JSON của
      Source_Reconciliation_File, Health_File, Promotion_Check_File, Test_Results_Marker.
    - ``scheduler_xml``, ``register_script``, ``local_guide``: đường dẫn tương đối Git_Repo khi file đã
      có, ``None`` khi chưa sinh; ``schedule_time``: giờ ``HH:MM`` trong Scheduler_Definition.
    - ``hygiene``: kết quả ``hygiene`` ở chế độ không append; ``hygiene_error``: tên lỗi khi không chạy
      được.
    - ``committable_files``: Phase5_Committable_File (đường dẫn POSIX tương đối).
    - ``secrets``: giá trị cần che (chỉ trong bộ nhớ).
    """

    generated_at: str
    last_run: Mapping[str, Any] | None = None
    history_skipped: int = 0
    dwh_counts: Mapping[str, int] | None = None
    dwh_counts_at: str | None = None
    source_recon: Mapping[str, Any] | None = None
    health: Mapping[str, Any] | None = None
    promotion: Mapping[str, Any] | None = None
    test_results: Mapping[str, Any] | None = None
    scheduler_xml: str | None = None
    register_script: str | None = None
    schedule_time: str | None = None
    local_guide: str | None = None
    hygiene: HygieneResult | None = None
    hygiene_error: str | None = None
    committable_files: tuple[str, ...] = ()
    secrets: tuple[str, ...] = field(default=(), repr=False)


@dataclass(frozen=True)
class CheckpointCondition:
    """Một điều kiện của Req 17.3."""

    code: str
    ok: bool
    reason: str


# ---------------------------------------------------------------------------
# Tiện ích
# ---------------------------------------------------------------------------


def _map(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _list(value: Any) -> list[Any]:
    return list(value) if isinstance(value, (list, tuple)) else []


def _cell(value: Any) -> str:
    if value is None:
        return _DASH
    if isinstance(value, bool):
        text = "true" if value else "false"
    elif isinstance(value, float):
        text = f"{value:.1f}" if math.isfinite(value) else _DASH
    else:
        text = str(value)
    text = " ".join(text.split())
    return text.replace("|", "\\|") if text else _DASH


def _table(header: Sequence[str], rows: Sequence[Sequence[Any]]) -> list[str]:
    out = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    out += ["| " + " | ".join(_cell(c) for c in row) + " |" for row in rows]
    return out


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(float(value)) else None


def _short_table(name: str) -> str:
    return name.rsplit(".", 1)[-1]


# ---------------------------------------------------------------------------
# Điều kiện Req 17.3
# ---------------------------------------------------------------------------


def _chain_condition(run: Mapping[str, Any] | None) -> CheckpointCondition:
    if not isinstance(run, Mapping):
        return CheckpointCondition("CK_CHAIN", False, "NO_RUN_HISTORY")
    status = run.get("status")
    if status == "SUCCEEDED":
        return CheckpointCondition("CK_CHAIN", True, "")
    return CheckpointCondition("CK_CHAIN", False, f"STATUS {_cell(status)}")


def _recon_condition(recon: Mapping[str, Any] | None) -> CheckpointCondition:
    if not isinstance(recon, Mapping):
        return CheckpointCondition("CK_SOURCE_RECON", False, "NO_SOURCE_RECONCILIATION_FILE")
    tables = [_map(t) for t in _list(recon.get("tables"))]
    if not tables:
        return CheckpointCondition("CK_SOURCE_RECON", False, "NO_TABLES")
    bad = [f"{_cell(t.get('dwh_table'))} {_cell(t.get('status'))}" for t in tables
           if t.get("status") not in ACCEPTED_RECON_STATUSES]
    if bad:
        return CheckpointCondition("CK_SOURCE_RECON", False, "; ".join(bad))
    deleted = [_cell(t.get("dwh_table")) for t in tables if t.get("status") == STATUS_SOURCE_DELETED]
    return CheckpointCondition("CK_SOURCE_RECON", True,
                               f"cảnh báo SOURCE_DELETED: {', '.join(deleted)}" if deleted else "")


def _health_condition(health: Mapping[str, Any] | None) -> CheckpointCondition:
    if not isinstance(health, Mapping):
        return CheckpointCondition("CK_HEALTH", False, "NO_HEALTH_FILE")
    checks = [_map(c) for c in _list(health.get("checks"))]
    if not checks:
        return CheckpointCondition("CK_HEALTH", False, "NO_CHECKS")
    failed = sorted({str(c.get("code")) for c in checks if c.get("severity") == "FAIL"})
    if failed or health.get("overall") == "FAIL":
        return CheckpointCondition("CK_HEALTH", False, "FAIL " + (", ".join(failed) or "overall"))
    return CheckpointCondition("CK_HEALTH", True, "")


def _promotion_condition(promotion: Mapping[str, Any] | None) -> CheckpointCondition:
    if not isinstance(promotion, Mapping):
        return CheckpointCondition("CK_PROMOTION", False, "NO_PROMOTION_CHECK_FILE")
    if promotion.get("status") == "READY":
        return CheckpointCondition("CK_PROMOTION", True, "")
    failed = [str(_map(c).get("code")) for c in _list(promotion.get("checks")) if _map(c).get("status") != "PASS"]
    return CheckpointCondition("CK_PROMOTION", False, f"STATUS {_cell(promotion.get('status'))}"
                               + (f" ({', '.join(failed)})" if failed else ""))


def _hygiene_condition(result: HygieneResult | None, error: str | None) -> CheckpointCondition:
    if result is None:
        return CheckpointCondition("CK_HYGIENE", False, f"NOT_RUN {error}" if error else "NOT_RUN")
    if result.clean:
        return CheckpointCondition("CK_HYGIENE", True, "")
    reason = f"{len(result.findings)} finding"
    if not result.ignored_ok:
        reason += "; check-ignore chưa đạt"
    return CheckpointCondition("CK_HYGIENE", False, reason)


def checkpoint_conditions(inputs: CheckpointInputs) -> list[CheckpointCondition]:
    """Năm điều kiện của Req 17.3 theo thứ tự cố định (thuần)."""
    return [
        _chain_condition(inputs.last_run),
        _recon_condition(inputs.source_recon),
        _health_condition(inputs.health),
        _promotion_condition(inputs.promotion),
        _hygiene_condition(inputs.hygiene, inputs.hygiene_error),
    ]


def checkpoint_exit_code(inputs: CheckpointInputs) -> int:
    """0 khi mọi điều kiện Req 17.3 đạt, ngược lại 12 (thuần)."""
    return EXIT_OK if all(c.ok for c in checkpoint_conditions(inputs)) else EXIT_CHECKPOINT


# ---------------------------------------------------------------------------
# Các mục báo cáo
# ---------------------------------------------------------------------------


def _attempt_duration(attempts: list[Any]) -> float | None:
    values = [_num(_map(a).get("duration_s")) for a in attempts]
    known = [v for v in values if v is not None]
    return round(sum(known), 1) if known else None


def _chain_section(run: Mapping[str, Any] | None, skipped: int) -> list[str]:
    lines = ["## Chain_Run gần nhất", ""]
    if skipped:
        lines += [f"Run_History có {skipped} dòng không đọc được (đã bỏ qua).", ""]
    if not isinstance(run, Mapping):
        return lines + ["Chưa có Chain_Run nào trong Run_History.", ""]
    lines += [
        f"- `run_id`: {_cell(run.get('run_id'))}",
        f"- Job: {_cell(run.get('job'))}",
        f"- Trạng thái: **{_cell(run.get('status'))}**",
        f"- Kích hoạt: {_cell(run.get('trigger'))}",
        f"- Bắt đầu: {_cell(run.get('started_at'))}",
        f"- Kết thúc: {_cell(run.get('finished_at'))}",
    ]
    if run.get("detail"):
        lines.append(f"- Chi tiết: {_cell(run.get('detail'))}")
    lines.append("")
    rows = []
    for s in _list(run.get("steps")):
        s = _map(s)
        attempts = _list(s.get("attempts"))
        waited = sum(int(_num(_map(a).get("waited_s")) or 0) for a in attempts)
        timeouts = sum(1 for a in attempts if _map(a).get("timed_out") is True)
        rows.append([s.get("id"), s.get("status"), len(attempts), s.get("final_exit_code"),
                     _attempt_duration(attempts), waited, timeouts])
    if rows:
        lines += _table(["Step", "Ops_Status", "Attempt", "Mã thoát cuối", "Thời lượng (s)", "Chờ backoff (s)",
                         "Attempt timeout"], rows)
        logs = [str(_map(a).get("log")) for s in _list(run.get("steps")) for a in _list(_map(s).get("attempts"))
                if _map(a).get("log")]
        if logs:
            lines += ["", "Step_Log (đã che):", ""] + [f"- `{_cell(p)}`" for p in logs]
    else:
        lines.append("Không có Step nào được chạy.")
    return lines + [""]


def _counts_section(counts: Mapping[str, int] | None, counted_at: str | None) -> list[str]:
    lines = ["## Số dòng DWH sau chuỗi", ""]
    if not isinstance(counts, Mapping) or not counts:
        return lines + ["Chưa có số đếm (cần bước `analytics` chạy `mart-apply` thành công).", ""]
    lines += [f"Nguồn số đếm: `counts_after` của Phase 4 `mart-apply`, đếm lúc {_cell(counted_at)}.", ""]
    rows = []
    for name in sorted(counts):
        n = counts[name]
        base = BASELINE_EV5_1.get(_short_table(name))
        note = None
        if base is not None and isinstance(n, int) and not isinstance(n, bool):
            note = "đạt" if n >= base else "THẤP HƠN"
        rows.append([_short_table(name), n, base, note])
    lines += _table(["Bảng", "Số dòng", "Mốc EV5-1", "So với mốc"], rows)
    return lines + [""]


def _recon_section(recon: Mapping[str, Any] | None) -> list[str]:
    lines = ["## Đối soát nguồn (Source_Reconciliation_File)", ""]
    if not isinstance(recon, Mapping):
        return lines + ["Chưa có Source_Reconciliation_File.", ""]
    lines += [
        f"- Kết quả chung: **{_cell(recon.get('overall'))}**",
        f"- Sinh lúc: {_cell(recon.get('generated_at'))}",
        f"- Load_Start_Date: {_cell(recon.get('load_start_date'))}",
        f"- Job_Run dùng cho data_quality_log: {_cell(recon.get('dq_job_id'))}",
        "",
    ]
    rows = []
    for t in _list(recon.get("tables")):
        t = _map(t)
        src = _map(t.get("source"))
        exc = _map(t.get("exclusions"))
        excl = ", ".join(f"{k} {v}" for k, v in sorted(exc.items())) or None
        rows.append([t.get("dwh_table"), src.get("scope_rows"), excl, t.get("expected_rows"), t.get("dwh_rows"),
                     t.get("difference"), t.get("measure_check"), t.get("status"), t.get("source_deleted_keys"),
                     t.get("reason") or None])
    if rows:
        lines += _table(["Bảng", "Nguồn trong Recon_Window", "Documented_Exclusion", "Kỳ vọng", "DWH",
                         "Chênh lệch", "Số đo", "Recon_Status", "Khóa đã xóa ở nguồn", "Lý do"], rows)
        lines.append("")
    deleted = [_cell(_map(t).get("dwh_table")) for t in _list(recon.get("tables"))
               if _map(t).get("status") == STATUS_SOURCE_DELETED]
    if deleted:
        lines += [f"Cảnh báo (PA5-20): {', '.join(deleted)} có dòng đã bị xóa cứng ở nguồn nhưng vẫn còn trong DWH"
                  " (`SOURCE_DELETED`, không chặn).", ""]
    measure_rows = []
    for t in _list(recon.get("tables")):
        t = _map(t)
        for col, pair in sorted(_map(t.get("measures")).items()):
            pair = _map(pair)
            measure_rows.append([t.get("dwh_table"), col, pair.get("source"), pair.get("dwh")])
    if measure_rows:
        lines += ["Tổng số đo:", ""] + _table(["Bảng", "Cột", "Nguồn", "DWH"], measure_rows) + [""]
    checks = [_map(c) for c in _list(recon.get("internal_checks"))]
    if checks:
        rows = [[c.get("code"), c.get("left"), c.get("right"), "đạt" if c.get("ok") is True else "không đạt"]
                for c in checks]
        lines += ["DWH_Internal_Check:", ""] + _table(["Kiểm tra", "Trái", "Phải", "Kết quả"], rows) + [""]
    return lines


def _health_section(health: Mapping[str, Any] | None) -> list[str]:
    lines = ["## Sức khỏe (Health_File)", ""]
    if not isinstance(health, Mapping):
        return lines + ["Chưa có Health_File.", ""]
    checks = [_map(c) for c in _list(health.get("checks"))]
    counts = {sev: sum(1 for c in checks if c.get("severity") == sev) for sev in ("OK", "WARN", "FAIL")}
    lines += [
        f"- Kết quả chung: **{_cell(health.get('overall'))}**",
        f"- Sinh lúc: {_cell(health.get('generated_at'))}",
        f"- Số kiểm tra: OK {counts['OK']}, WARN {counts['WARN']}, FAIL {counts['FAIL']}",
        "",
    ]
    flagged = [c for c in checks if c.get("severity") in ("WARN", "FAIL")]
    if flagged:
        flagged.sort(key=lambda c: (0 if c.get("severity") == "FAIL" else 1, str(c.get("code"))))
        rows = [[c.get("code"), c.get("severity"), c.get("observed"), c.get("threshold")] for c in flagged]
        lines += _table(["Kiểm tra", "Mức", "Quan sát", "Ngưỡng"], rows) + [""]
    else:
        lines += ["Không có kiểm tra `WARN` hay `FAIL`.", ""]
    return lines


def _promotion_section(promotion: Mapping[str, Any] | None) -> list[str]:
    lines = ["## Promotion_Check", ""]
    if not isinstance(promotion, Mapping):
        return lines + ["Chưa có Promotion_Check_File.", ""]
    lines += [f"- Trạng thái: **{_cell(promotion.get('status'))}**",
              f"- Sinh lúc: {_cell(promotion.get('generated_at'))}", ""]
    rows = [[_map(c).get("code"), _map(c).get("status"), _map(c).get("reason") or None]
            for c in _list(promotion.get("checks"))]
    if rows:
        lines += _table(["Kiểm tra", "Kết quả", "Lý do"], rows) + [""]
    return lines


def _tests_section(marker: Mapping[str, Any] | None) -> list[str]:
    lines = ["## Test_Results_Marker", ""]
    if not isinstance(marker, Mapping):
        return lines + ["Chưa có Test_Results_Marker (chạy `dwh_ops test-all`).", ""]
    lines += [f"- Sinh lúc: {_cell(marker.get('generated_at'))}",
              f"- Committable_Fingerprint: `{_cell(marker.get('fingerprint'))}`",
              "- Fingerprint có khớp mã hiện tại hay không: xem kiểm tra `PC_TESTS` của Promotion_Check.", ""]
    rows = []
    for s in _list(marker.get("suites")):
        s = _map(s)
        rows.append([s.get("phase"), s.get("cwd"), s.get("exit_code"), s.get("timed_out"), s.get("duration_s"),
                     s.get("log")])
    if rows:
        lines += _table(["Bộ test", "Thư mục", "Mã thoát", "Timeout", "Thời lượng (s)", "Log"], rows) + [""]
    return lines


def _scheduler_section(inputs: CheckpointInputs) -> list[str]:
    lines = ["## Scheduler_Definition và Local_Operation_Guide", ""]
    if inputs.scheduler_xml:
        lines.append(f"- Scheduler_Definition: `{_cell(inputs.scheduler_xml)}`"
                     f" (giờ chạy {_cell(inputs.schedule_time)})")
    else:
        lines.append("- Scheduler_Definition: chưa sinh (chạy `dwh_ops scheduler --time 06:00`).")
    if inputs.register_script:
        lines.append(f"- Registration_Helper: `{_cell(inputs.register_script)}`")
    else:
        lines.append("- Registration_Helper: chưa sinh.")
    lines.append("- Tác vụ Task Scheduler **chưa được đăng ký**. Ops_Tool không đăng ký; Data_Engineer tự chạy"
                 " Registration_Helper với `-Register` khi sẵn sàng.")
    if inputs.local_guide:
        lines.append(f"- Local_Operation_Guide: `{_cell(inputs.local_guide)}`")
    else:
        lines.append("- Local_Operation_Guide: chưa sinh (chạy `dwh_ops guide`).")
    return lines + [""]


def _hygiene_section(result: HygieneResult | None, error: str | None) -> list[str]:
    lines = ["## Vệ sinh công bố (hygiene, không append)", ""]
    if result is None:
        return lines + [f"Không chạy được hygiene ({_cell(error)})." if error else "Chưa chạy hygiene.", ""]
    lines += [f"- Kết quả: **{'sạch' if result.clean else 'có vi phạm'}**",
              f"- `git check-ignore` cho Local_Only_Artifact bắt buộc: {'đạt' if result.ignored_ok else 'chưa đạt'}",
              f"- Số finding: {len(result.findings)}", ""]
    if result.findings:
        lines += ["Finding (`file:dòng:loại`, không kèm giá trị):", ""]
        lines += [f"- `{_cell(f.render())}`" for f in result.findings] + [""]
    return lines


def _decisions_section() -> list[str]:
    return ["## Quyết định PA5", ""] + _table(["Mã", "Nội dung"], PA5_DECISIONS) + [""]


def _limitations_section() -> list[str]:
    return ["## Giới hạn đã biết", ""] + [f"- {item}" for item in KNOWN_LIMITATIONS] + [""]


def _supabase_section() -> list[str]:
    return [
        f"## Spec `{SUPABASE_SPEC}` (đích DWH Supabase)",
        "",
        f"Trạng thái: {SUPABASE_STATUS}",
        "",
    ]


def _committable_section(files: Sequence[str]) -> list[str]:
    lines = [
        "## Phase5_Committable_File",
        "",
        "Phạm vi: `ops/**` trừ `ops/local/**`, cùng phần append của `README.md` và `.gitignore`."
        " Data_Engineer tự review, commit và push.",
        "",
    ]
    if not files:
        return lines + ["Không lấy được danh sách từ `git ls-files`.", ""]
    return lines + [f"- `{_cell(p)}`" for p in files] + [""]


def _conditions_section(conditions: Sequence[CheckpointCondition], code: int) -> list[str]:
    rows = [[c.code, "đạt" if c.ok else "chưa đạt", c.reason or None] for c in conditions]
    return [
        "## Kết luận (Req 17.3)",
        "",
        *_table(["Điều kiện", "Kết quả", "Lý do"], rows),
        "",
        f"Mã thoát `checkpoint`: {code}" + (" (đủ điều kiện)." if code == EXIT_OK else " (CHECKPOINT_INCOMPLETE)."),
        "",
    ]


def build_checkpoint_p5(inputs: CheckpointInputs) -> str:
    """Markdown của Checkpoint_Report_P5 (thuần, Req 17.1, 17.2); kết thúc bằng ``FINAL_LINE``."""
    conditions = checkpoint_conditions(inputs)
    code = EXIT_OK if all(c.ok for c in conditions) else EXIT_CHECKPOINT
    lines: list[str] = [
        "# Checkpoint_Report_P5 – Vận hành DWH (chỉ lưu cục bộ)",
        "",
        f"Sinh lúc {_cell(inputs.generated_at)}.",
        "",
        *_conditions_section(conditions, code),
        *_chain_section(inputs.last_run, inputs.history_skipped),
        *_counts_section(inputs.dwh_counts, inputs.dwh_counts_at),
        *_recon_section(inputs.source_recon),
        *_health_section(inputs.health),
        *_promotion_section(inputs.promotion),
        *_tests_section(inputs.test_results),
        *_scheduler_section(inputs),
        *_hygiene_section(inputs.hygiene, inputs.hygiene_error),
        *_decisions_section(),
        *_limitations_section(),
        *_supabase_section(),
        *_committable_section(inputs.committable_files),
    ]
    body = mask_output("\n".join(lines), [s for s in inputs.secrets if s])
    return body.rstrip("\n") + "\n\n" + FINAL_LINE + "\n"
