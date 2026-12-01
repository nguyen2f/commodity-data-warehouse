"""Verification_Report và Checkpoint_Report_P2 (Req 17.4, 19.10, 19.11, 24.1–24.4).

- ``build_report(run)``: thuần. Gom ``RunResult`` (kết quả từng bước của ``verify``) thành
  ``VerificationReport`` chỉ gồm giá trị JSON được.
- ``render_report_json(r)``: thuần. JSON UTF-8, ``sort_keys``, thụt 2.
- ``render_checkpoint(r, pa_status, open_questions)``: thuần. Markdown Checkpoint_Report_P2; dòng cuối
  là câu dừng chờ nghiệm thu (``FINAL_LINE``).
- ``overall_status(r)``: ``PASSED`` khi và chỉ khi mọi check có trạng thái ``PASSED`` hoặc ``INFO``.
- ``exit_code(r)``: 0 khi đạt; ngược lại theo thứ tự ưu tiên 6, 3, 2, 5, 4 (rồi 1) của nhóm check
  không đạt (``exit_category``).
- ``write_reports(...)``: hàm I/O duy nhất. Ghi hai file vào Local_Work_Dir (mặc định đường dẫn của
  ``paths.py``), từ chối mọi đích nằm ngoài thư mục đó.

Báo cáo nằm trong Local_Work_Dir (Local_Only_Artifact), được phép nêu check id, mã, số đếm, tên
bảng/cột DWH, ``file:dòng`` và diễn giải finding của Mapping_Checker. Báo cáo không chứa mật khẩu,
host, cổng, URI kết nối, token, giá trị dữ liệu nguồn, nội dung file môi trường hay log postgres:

- ``RunResult`` không có trường nào mang các giá trị đó (không có ``EmbeddedTarget``, URI, log tail);
- ``listen_addresses`` không phải loopback được thay bằng ``NON_LOOPBACK``;
- đường dẫn tuyệt đối được rút về đường dẫn tương đối Git_Repo;
- mọi chuỗi đi qua ``_scrub``: URI dạng ``<scheme>://...`` bị thay bằng ``<uri>``, và các giá trị trong
  ``mask_values`` (ví dụ giá trị mật khẩu/host mà pipeline đang giữ để che log) bị thay bằng ``***``.

Module không đọc file môi trường, không đọc biến môi trường, không mở kết nối database.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time
from pathlib import Path, PurePath
from typing import TYPE_CHECKING, Any, Literal

from .calendar_model import (
    DATE_RANGE_END,
    DATE_RANGE_START,
    EXPECTED_DATE_TABLE_ROWS,
    EXPECTED_TIME_TABLE_ROWS,
)
from .embedded_pg import is_loopback_address
from .models import CatalogSnapshot, CheckResult, MigrationFile, ServerInfo
from .paths import (
    CHECKPOINT_REPORT_PATH,
    DESIGN_DOC_PATH,
    LOCAL_WORK_DIR,
    REPO_ROOT,
    SOURCE_MAPPING_PATH,
    VERIFICATION_REPORT_PATH,
)

if TYPE_CHECKING:  # chỉ dùng cho chú thích kiểu; không kéo psycopg2/Phase 1 vào lúc import
    from .checks import ProbeResult
    from .design_doc import DocUpdateResult
    from .embedded_pg import DeleteResult, StopResult
    from .hygiene import HygieneResult
    from .mapping import DroppedAttribute, MappingFinding, OpenQuestion, PaStatus
    from .runner import ApplyResult

__all__ = [
    "CHECK_IDS",
    "EMBEDDED_PG_PACKAGE",
    "EXIT_PRIORITY",
    "EXPECTED_PA_CODES",
    "FINAL_LINE",
    "GUARD_CHECK_ID",
    "OK_STATUSES",
    "REPORT_FORMAT",
    "REPORT_VERSION",
    "UNEXPECTED_CHECK_ID",
    "RunResult",
    "VerificationReport",
    "build_report",
    "display_path",
    "exit_category",
    "exit_code",
    "overall_status",
    "render_checkpoint",
    "render_report_json",
    "write_reports",
]

REPORT_FORMAT = "dwh-verification-report"
REPORT_VERSION = 1
EMBEDDED_PG_PACKAGE = "pgserver==0.1.4"

OK_STATUSES = frozenset({"PASSED", "INFO"})

# Danh sách check_id của design (mục Verification_Report), cộng hai check của pipeline:
# ``G01_GUARD`` (guard kết nối hoặc Git guard từ chối, exit 3) và ``X01_UNEXPECTED_ERROR`` (exit 1).
GUARD_CHECK_ID = "G01_GUARD"
UNEXPECTED_CHECK_ID = "X01_UNEXPECTED_ERROR"
CHECK_IDS: tuple[str, ...] = (
    "S01_MIGRATION_FILENAMES", "S02_MIGRATION_LINT", "S03_MAPPING_OFFLINE", "S04_INPUT_FILES",
    "V01_EMBEDDED_PG_START", "V02_PG_MAJOR_16", "V03_LOOPBACK_ONLY",
    "V04_APPLY_FIRST", "V05_SCHEMA_MANIFEST", "V06_CONVENTIONS", "V07_ROW_COUNTS", "V08_UNKNOWN_MEMBERS",
    "V09_DIM_DATE_CONTENT", "V10_DIM_TIME_CONTENT", "V11_CONSTRAINT_PROBES", "V12_MAPPING_CATALOG",
    "V13_REAPPLY_IDEMPOTENT",
    "V14_STOP", "V15_DELETE",
    "V16_DESIGN_DOC", "V17_COMPOSE_FILE", "V18_APPENDS",
    "H01_SECRET_IP_HOST", "H02_SOURCE_REFERENCES", "H03_CODE_LITERALS", "H04_CHECK_IGNORE",
    "H05_GIT_TRACKED_STATUS",
    GUARD_CHECK_ID, UNEXPECTED_CHECK_ID,
)

# Bảng exit code của design: 6 Embedded_PG, 3 guard, 2 lỗi đầu vào, 5 kiểm chứng, 4 hygiene.
_EXIT_BY_CHECK: dict[str, int] = {
    "V01_EMBEDDED_PG_START": 6,
    "V02_PG_MAJOR_16": 6,
    "V03_LOOPBACK_ONLY": 6,
    GUARD_CHECK_ID: 3,
    "S01_MIGRATION_FILENAMES": 2,
    "S02_MIGRATION_LINT": 2,
    "S04_INPUT_FILES": 2,
    "V18_APPENDS": 2,
    UNEXPECTED_CHECK_ID: 1,
}
# Thứ tự ưu tiên khi nhiều nhóm cùng không đạt (mã đứng trước thắng). Exit 1 (lỗi không lường trước)
# đứng cuối để không che nguyên nhân đã xác định.
EXIT_PRIORITY: tuple[int, ...] = (6, 3, 2, 5, 4, 1)

EXPECTED_PA_CODES: tuple[str, ...] = tuple(f"PA-{i:02d}" for i in range(1, 15))

FINAL_LINE = (
    "Phase 2 dừng tại đây. Chờ Data_Engineer nghiệm thu trước khi bắt đầu Phase 3. "
    "Data_Engineer tự quyết định commit và push."
)

# Probe của Req 25.8 (Load_Start_Date) trong ``checks.run_constraint_probes``.
_LOAD_START_PROBES = ("P_DIM_DATE_MIN_REJECT", "P_FACT_DATE_FK_REJECT")
_DIM_DATE_TABLE = "dwh.dim_date"
_DIM_TIME_TABLE = "dwh.dim_time"
_MAX_FAILED_DETAILS = 20
_MASK = "***"
_URI_RE = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^\s\"'<>|`]+")
_NON_LOOPBACK = "NON_LOOPBACK"

ReportStatus = Literal["PASSED", "FAILED"]


# ---------------------------------------------------------------------------
# Đầu vào: kết quả một lần chạy verify
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RunResult:
    """Kết quả các bước của ``verify`` do pipeline gom lại. Không chứa Secret, URI, cổng hay log.

    ``checks`` là danh sách check chính thức (S*, V*, G01, X01 và có thể cả H*). Khi ``hygiene`` khác
    ``None``, ``HygieneResult.check_results()`` (H01..H05) được thêm cho các check_id chưa có trong
    ``checks``. ``migration_files`` dùng để liệt kê Migration_File ``NOT_RUN`` khi chưa áp dụng.
    ``embedded_pg_error``: mã nguyên nhân Embedded_PG không dùng được (``EmbeddedPgUnavailable.cause``,
    có thể kèm ``detail`` ngắn), không chứa URI, cổng hay log.
    """

    run_id: str
    started_at: str
    finished_at: str
    checks: tuple[CheckResult, ...] = ()
    python_version: str | None = None
    package: str = EMBEDDED_PG_PACKAGE
    server_info: ServerInfo | None = None
    embedded_pg_error: str | None = None
    migration_files: tuple[MigrationFile, ...] = ()
    first_apply: ApplyResult | None = None
    reapply: ApplyResult | None = None
    reapply_catalog_equal: bool | None = None
    reapply_row_counts_equal: bool | None = None
    row_counts: Mapping[str, int] = field(default_factory=dict)
    catalog: CatalogSnapshot | None = None
    probes: tuple[ProbeResult, ...] = ()
    mapping_ran: bool = False
    mapping_findings: tuple[MappingFinding, ...] = ()
    hygiene: HygieneResult | None = None
    design_doc: DocUpdateResult | None = None
    design_doc_path: str = ""
    dropped_attributes: tuple[DroppedAttribute, ...] = ()
    stop: StopResult | None = None
    delete: DeleteResult | None = None
    keep_data_dir: bool = False
    run_dir: str | None = None


# ---------------------------------------------------------------------------
# Báo cáo
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VerificationReport:
    """Verification_Report đã chuẩn hóa. Mọi trường ngoài ``checks`` là giá trị JSON được."""

    run_id: str
    started_at: str
    finished_at: str
    checks: tuple[CheckResult, ...]
    embedded_pg: dict[str, Any]
    migrations: tuple[dict[str, Any], ...]
    reapply: dict[str, Any]
    row_counts: dict[str, int]
    catalog_summary: dict[str, Any] | None
    probes: tuple[dict[str, Any], ...]
    mapping: dict[str, Any]
    hygiene: dict[str, Any]
    design_doc: dict[str, Any]
    dropped_attributes: tuple[dict[str, Any], ...]

    @property
    def status(self) -> ReportStatus:
        return overall_status(self)

    @property
    def exit_code(self) -> int:
        return exit_code(self)

    @property
    def failed_checks(self) -> tuple[CheckResult, ...]:
        return tuple(c for c in self.checks if c.status not in OK_STATUSES)

    def check(self, check_id: str) -> CheckResult | None:
        """Check đầu tiên có ``check_id`` (``None`` khi không có)."""
        return next((c for c in self.checks if c.check_id == check_id), None)

    def to_dict(self) -> dict[str, Any]:
        return {
            "format": REPORT_FORMAT,
            "version": REPORT_VERSION,
            "run_id": self.run_id,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "status": self.status,
            "exit_code": self.exit_code,
            "embedded_pg": self.embedded_pg,
            "migrations": list(self.migrations),
            "reapply": self.reapply,
            "row_counts": self.row_counts,
            "catalog_summary": self.catalog_summary,
            "checks": [_check_dict(c) for c in self.checks],
            "failed_checks": [c.check_id for c in self.failed_checks],
            "probes": list(self.probes),
            "mapping": self.mapping,
            "hygiene": self.hygiene,
            "design_doc": self.design_doc,
            "dropped_attributes": list(self.dropped_attributes),
        }


def overall_status(r: VerificationReport) -> ReportStatus:
    """``PASSED`` khi và chỉ khi mọi check có trạng thái ``PASSED`` hoặc ``INFO``."""
    return "PASSED" if all(c.status in OK_STATUSES for c in r.checks) else "FAILED"


def exit_category(check_id: str) -> int:
    """Exit code của nhóm chứa ``check_id``: check H* là hygiene (4), check chưa liệt kê là kiểm chứng (5)."""
    if check_id in _EXIT_BY_CHECK:
        return _EXIT_BY_CHECK[check_id]
    return 4 if check_id.startswith("H") else 5


def exit_code(r: VerificationReport) -> int:
    """0 khi đạt; ngược lại mã có ưu tiên cao nhất (6, 3, 2, 5, 4, 1) trong các check không đạt."""
    if overall_status(r) == "PASSED":
        return 0
    categories = {exit_category(c.check_id) for c in r.checks if c.status not in OK_STATUSES}
    for code in EXIT_PRIORITY:
        if code in categories:
            return code
    return 1


# ---------------------------------------------------------------------------
# Tiện ích thuần
# ---------------------------------------------------------------------------


def display_path(path: str | PurePath | None, repo_root: PurePath = REPO_ROOT) -> str | None:
    """Đường dẫn tương đối Git_Repo dạng POSIX; đường dẫn tuyệt đối ngoài repo chỉ giữ tên cuối."""
    if path is None:
        return None
    p = PurePath(str(path))
    if not p.is_absolute():
        return p.as_posix()
    try:
        return p.relative_to(PurePath(str(repo_root))).as_posix()
    except ValueError:
        return p.name


def _jsonable(v: Any) -> Any:
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    if isinstance(v, (datetime, date, time)):
        return v.isoformat()
    if isinstance(v, PurePath):
        return display_path(v)
    if isinstance(v, Mapping):
        return {str(k): _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple, set, frozenset)):
        items = [_jsonable(x) for x in v]
        return sorted(items, key=repr) if isinstance(v, (set, frozenset)) else items
    as_detail = getattr(v, "as_detail", None)
    if callable(as_detail):
        return _jsonable(as_detail())
    return repr(v)


def _check_dict(c: CheckResult) -> dict[str, Any]:
    return {
        "check_id": c.check_id,
        "status": c.status,
        "expected": _jsonable(c.expected),
        "observed": _jsonable(c.observed),
        "details": [_jsonable(d) for d in c.details],
    }


def _scrub_str(text: str, masks: Sequence[str]) -> str:
    out = _URI_RE.sub("<uri>", text)
    for m in masks:
        out = out.replace(m, _MASK)
    return out


def _masks(values: Iterable[str]) -> tuple[str, ...]:
    """Giá trị cần che, dài trước ngắn sau (để giá trị chứa giá trị khác bị che trọn)."""
    uniq = {v for v in values if isinstance(v, str) and v}
    return tuple(sorted(uniq, key=lambda s: (-len(s), s)))


def _scrub(obj: Any, masks: Sequence[str]) -> Any:
    """Che URI và ``masks`` trong mọi chuỗi (cả khóa dict) của một cấu trúc JSON."""
    if isinstance(obj, str):
        return _scrub_str(obj, masks)
    if isinstance(obj, dict):
        return {_scrub_str(str(k), masks): _scrub(v, masks) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_scrub(x, masks) for x in obj]
    return obj


def _merged_checks(run: RunResult) -> tuple[CheckResult, ...]:
    checks = list(run.checks)
    if run.hygiene is not None:
        present = {c.check_id for c in checks}
        checks.extend(c for c in run.hygiene.check_results() if c.check_id not in present)
    return tuple(checks)


def _listen_display(addresses: Iterable[str]) -> list[str]:
    return [a if is_loopback_address(a) else _NON_LOOPBACK for a in addresses]


def _embedded_section(run: RunResult) -> dict[str, Any]:
    info = run.server_info
    stop = run.stop
    delete = run.delete
    kept = bool(run.keep_data_dir and (delete is None or not delete.deleted))
    return {
        "package": run.package,
        "python": run.python_version,
        "version": info.version if info else None,
        "server_version": info.server_version if info else None,
        "server_version_num": info.server_version_num if info else None,
        "major": info.server_version_num // 10000 if info else None,
        "listen_addresses": _listen_display(info.listen_addresses) if info else [],
        "error": run.embedded_pg_error,
        "stop": None if stop is None else {
            "stopped": stop.stopped,
            "method": stop.method,
            "elapsed_s": round(float(stop.elapsed_s), 3),
            "error": stop.error,
        },
        "delete": {
            "deleted": bool(delete.deleted) if delete is not None else False,
            "kept": kept,
            "reason": delete.reason if delete is not None else ("KEEP_DATA_DIR" if run.keep_data_dir else None),
            "path": display_path(delete.path if delete is not None else run.run_dir),
        },
    }


def _applied_dicts(result: ApplyResult | None, files: Sequence[MigrationFile]) -> list[dict[str, Any]]:
    if result is not None:
        return [
            {"name": f.name, "sha256": f.sha256, "status": f.status, "pgcode": f.pgcode, "message": f.message}
            for f in result.files
        ]
    return [
        {"name": f.name, "sha256": f.sha256, "status": "NOT_RUN", "pgcode": None, "message": None}
        for f in sorted(files, key=lambda f: f.number)
    ]


def _catalog_summary(catalog: CatalogSnapshot | None) -> dict[str, Any] | None:
    if catalog is None:
        return None
    per_schema: dict[str, dict[str, int]] = {s: {"tables": 0, "columns": 0} for s in sorted(catalog.schemas)}
    kinds = {"p": 0, "u": 0, "f": 0, "c": 0}
    indexes = 0
    for t in catalog.tables.values():
        entry = per_schema.setdefault(t.schema, {"tables": 0, "columns": 0})
        entry["tables"] += 1
        entry["columns"] += len(t.columns)
        for c in t.constraints:
            if c.kind in kinds:
                kinds[c.kind] += 1
        indexes += len(t.indexes)
    return {
        "schemas": per_schema,
        "tables": sum(s["tables"] for s in per_schema.values()),
        "columns": sum(s["columns"] for s in per_schema.values()),
        "primary_keys": kinds["p"],
        "unique_constraints": kinds["u"],
        "foreign_keys": kinds["f"],
        "checks": kinds["c"],
        "indexes": indexes,
    }


def _probe_dicts(run: RunResult, checks: Sequence[CheckResult]) -> list[dict[str, Any]]:
    if run.probes:
        return [_jsonable(p) for p in run.probes]
    v11 = next((c for c in checks if c.check_id == "V11_CONSTRAINT_PROBES"), None)
    if v11 is None:
        return []
    return [_jsonable(d) for d in v11.details if isinstance(d, Mapping) and "probe_id" in d]


def _mapping_section(run: RunResult) -> dict[str, Any]:
    findings = [
        {"code": f.code, "dwh_table": f.dwh_table, "dwh_column": f.dwh_column, "detail": f.detail}
        for f in sorted(run.mapping_findings)
    ]
    status = "FAILED" if findings else ("PASSED" if run.mapping_ran else "SKIPPED")
    return {"status": status, "ran": run.mapping_ran, "findings": findings}


def _hyg_finding(f: Any) -> dict[str, Any]:
    return {"file": f.file, "line": f.line, "kind": f.kind, "severity": f.severity}


def _hygiene_section(run: RunResult) -> dict[str, Any]:
    h = run.hygiene
    if h is None:
        return {"status": "SKIPPED", "steps": {}, "findings": [], "info": [], "files_scanned": {}}
    steps = {
        cid: {
            "status": "FAILED" if any(f.severity == "ERROR" for f in fs) else "PASSED",
            "findings": [_hyg_finding(f) for f in fs],
        }
        for cid, fs in sorted(h.steps.items())
    }
    return {
        "status": "PASSED" if h.passed else "FAILED",
        "steps": steps,
        "findings": [_hyg_finding(f) for f in h.errors],
        "info": [_hyg_finding(f) for f in h.info],
        "files_scanned": {k: int(v) for k, v in sorted(h.files_scanned.items())},
    }


def _design_doc_section(run: RunResult) -> dict[str, Any]:
    path = display_path(run.design_doc_path) if run.design_doc_path else display_path(DESIGN_DOC_PATH)
    d = run.design_doc
    if d is None:
        return {"path": path, "status": "SKIPPED", "created": False, "written": False, "findings": []}
    return {
        "path": path,
        "status": "PASSED" if d.ok else "FAILED",
        "created": d.created,
        "written": d.written,
        "findings": [{"code": f.code, "line": f.line, "key": f.key, "detail": f.detail} for f in d.findings],
    }


def _reapply_section(run: RunResult, checks: Sequence[CheckResult]) -> dict[str, Any]:
    v13 = next((c for c in checks if c.check_id == "V13_REAPPLY_IDEMPOTENT"), None)
    return {
        "status": v13.status if v13 is not None else ("SKIPPED" if run.reapply is None else None),
        "migrations": _applied_dicts(run.reapply, ()) if run.reapply is not None else [],
        "catalog_equal": run.reapply_catalog_equal,
        "row_counts_equal": run.reapply_row_counts_equal,
    }


def build_report(run: RunResult) -> VerificationReport:
    """Thuần: chuẩn hóa ``RunResult`` thành ``VerificationReport``."""
    checks = _merged_checks(run)
    return VerificationReport(
        run_id=run.run_id,
        started_at=run.started_at,
        finished_at=run.finished_at,
        checks=checks,
        embedded_pg=_embedded_section(run),
        migrations=tuple(_applied_dicts(run.first_apply, run.migration_files)),
        reapply=_reapply_section(run, checks),
        row_counts={str(k): int(v) for k, v in sorted(run.row_counts.items())},
        catalog_summary=_catalog_summary(run.catalog),
        probes=tuple(_probe_dicts(run, checks)),
        mapping=_mapping_section(run),
        hygiene=_hygiene_section(run),
        design_doc=_design_doc_section(run),
        dropped_attributes=tuple(
            {"plan_table": d.plan_table, "attribute": d.attribute, "status": d.status, "evidence": d.evidence}
            for d in run.dropped_attributes
        ),
    )


# ---------------------------------------------------------------------------
# Verification_Report (JSON)
# ---------------------------------------------------------------------------


def render_report_json(r: VerificationReport, *, mask_values: Iterable[str] = ()) -> str:
    """Thuần: JSON có thứ tự khóa xác định (``sort_keys``), kết thúc bằng xuống dòng."""
    doc = _scrub(_jsonable(r.to_dict()), _masks(mask_values))
    return json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


# ---------------------------------------------------------------------------
# Checkpoint_Report_P2 (Markdown)
# ---------------------------------------------------------------------------


def _cell(v: Any) -> str:
    """Ô bảng Markdown: ``|`` → ``\\|``, xuống dòng → ``<br>``; ``None`` → ``—``."""
    if v is None:
        return "—"
    if isinstance(v, bool):
        text = "true" if v else "false"
    elif isinstance(v, str):
        text = v
    else:
        text = json.dumps(_jsonable(v), ensure_ascii=False, sort_keys=True)
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("|", "\\|").replace("\n", "<br>")
    return text if text else "—"


def _table(headers: Sequence[str], rows: Iterable[Sequence[Any]]) -> list[str]:
    out = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    body = ["| " + " | ".join(_cell(v) for v in row) + " |" for row in rows]
    return out + body if body else out + ["| " + " | ".join("—" for _ in headers) + " |"]


def _status_label(status: str | None) -> str:
    return {"PASSED": "ĐẠT", "FAILED": "CHƯA ĐẠT", "SKIPPED": "BỎ QUA", "INFO": "THÔNG TIN"}.get(
        status or "", status or "—")


def _split_questions(questions: Iterable[OpenQuestion]) -> tuple[list[Any], list[Any]]:
    """Cùng quy tắc ``mapping.split_questions``: đã trả lời ⇔ ``answer`` khác rỗng sau khi bỏ khoảng trắng."""
    answered: list[Any] = []
    pending: list[Any] = []
    for q in questions:
        (answered if q.answer is not None and q.answer.strip() else pending).append(q)
    return answered, pending


def _check_status(r: VerificationReport, check_id: str) -> str:
    c = r.check(check_id)
    return _status_label(c.status if c is not None else None) + (f" (`{check_id}`)" if c is not None else
                                                                 f" (`{check_id}` không có kết quả)")


def _detail_line(d: Any) -> str:
    return json.dumps(_jsonable(d), ensure_ascii=False, sort_keys=True)


def _section_failed(r: VerificationReport) -> list[str]:
    lines = ["## 1. Kiểm tra không đạt hoặc bị bỏ qua", ""]
    failed = r.failed_checks
    if not failed:
        return lines + ["Không có. Mọi kiểm tra đạt.", ""]
    lines += _table(("Check", "Trạng thái", "Giá trị mong đợi", "Giá trị quan sát"),
                    ((f"`{c.check_id}`", _status_label(c.status), c.expected, c.observed) for c in failed))
    lines.append("")
    for c in failed:
        if not c.details:
            continue
        lines.append(f"Chi tiết `{c.check_id}` ({len(c.details)} mục):")
        lines.append("")
        lines += [f"- `{_detail_line(d)}`".replace("\n", " ") for d in c.details[:_MAX_FAILED_DETAILS]]
        if len(c.details) > _MAX_FAILED_DETAILS:
            lines.append(f"- … còn {len(c.details) - _MAX_FAILED_DETAILS} mục trong Verification_Report")
        lines.append("")
    return lines


def _section_embedded(r: VerificationReport) -> list[str]:
    e = r.embedded_pg
    lines = ["## 2. Embedded_PG", ""]
    lines += _table(("Hạng mục", "Giá trị"), (
        ("Gói", e.get("package")),
        ("Python", e.get("python")),
        ("`version()`", e.get("version")),
        ("`server_version`", e.get("server_version")),
        ("`server_version_num`", e.get("server_version_num")),
        ("Major (mong đợi 16)", e.get("major")),
        ("`listen_addresses`", ", ".join(e.get("listen_addresses") or []) or None),
        ("Lỗi khởi chạy", e.get("error")),
    ))
    lines += ["", f"- Khởi chạy: {_check_status(r, 'V01_EMBEDDED_PG_START')}",
              f"- Major 16: {_check_status(r, 'V02_PG_MAJOR_16')}",
              f"- Chỉ loopback: {_check_status(r, 'V03_LOOPBACK_ONLY')}", ""]
    return lines


def _section_migrations(r: VerificationReport) -> list[str]:
    lines = ["## 3. Migration_File", "", f"Áp dụng lần 1: {_check_status(r, 'V04_APPLY_FIRST')}", ""]
    lines += _table(("File", "sha256", "Trạng thái", "SQLSTATE", "Thông báo"),
                    ((m["name"], m["sha256"], m["status"], m.get("pgcode"), m.get("message")) for m in r.migrations))
    lines.append("")
    return lines


def _section_catalog(r: VerificationReport) -> list[str]:
    lines = ["## 4. Cấu trúc DWH trên catalog Embedded_PG", "",
             f"- Schema_Manifest: {_check_status(r, 'V05_SCHEMA_MANIFEST')}",
             f"- Quy ước đặt tên và cấu trúc: {_check_status(r, 'V06_CONVENTIONS')}",
             f"- Số dòng: {_check_status(r, 'V07_ROW_COUNTS')}",
             f"- Unknown_Member: {_check_status(r, 'V08_UNKNOWN_MEMBERS')}", ""]
    s = r.catalog_summary
    if s is None:
        lines += ["Không đọc được catalog (bước áp dụng không chạy hoặc lỗi).", ""]
    else:
        lines += _table(("Schema", "Số bảng", "Số cột"),
                        ((name, v["tables"], v["columns"]) for name, v in sorted(s["schemas"].items())))
        lines += [""]
        lines += _table(("Đối tượng", "Số lượng"), (
            ("Bảng", s["tables"]), ("Cột", s["columns"]), ("Primary key", s["primary_keys"]),
            ("Unique constraint", s["unique_constraints"]), ("Foreign key", s["foreign_keys"]),
            ("Index (ngoài constraint)", s["indexes"]), ("CHECK", s["checks"]),
        ))
        lines.append("")
    lines += ["Số dòng mỗi bảng:", ""]
    lines += _table(("Bảng", "Số dòng"), sorted(r.row_counts.items()))
    lines.append("")
    return lines


def _probe_rows(probes: Iterable[Mapping[str, Any]]) -> list[tuple[Any, ...]]:
    rows = []
    for p in probes:
        expected = p.get("expected_sqlstate")
        if p.get("expected_constraint"):
            expected = f"{expected} / {p['expected_constraint']}"
        observed = p.get("observed_sqlstate")
        if p.get("observed_constraint"):
            observed = f"{observed} / {p['observed_constraint']}"
        if expected is None and observed is None and (p.get("expected") is not None or p.get("observed") is not None):
            expected, observed = p.get("expected"), p.get("observed")
        elif expected is None:
            expected = "thành công"
            observed = observed if observed is not None else "thành công"
        rows.append((f"`{p.get('probe_id')}`", expected, observed, "ĐẠT" if p.get("passed") else "CHƯA ĐẠT"))
    return rows


def _section_dim_date(r: VerificationReport) -> list[str]:
    lines = ["## 5. `dim_date`, Date_Range và Load_Start_Date", ""]
    lines += _table(("Hạng mục", "Mong đợi", "Quan sát"), (
        ("Số dòng `dwh.dim_date`", EXPECTED_DATE_TABLE_ROWS, r.row_counts.get(_DIM_DATE_TABLE)),
        ("Date_Range", f"{DATE_RANGE_START.isoformat()}..{DATE_RANGE_END.isoformat()}", None),
        ("Load_Start_Date", DATE_RANGE_START.isoformat(), None),
    ))
    lines += ["", f"- Nội dung `dim_date`: {_check_status(r, 'V09_DIM_DATE_CONTENT')}",
              f"- Probe ràng buộc: {_check_status(r, 'V11_CONSTRAINT_PROBES')}", ""]
    load_start = [p for p in r.probes if p.get("probe_id") in _LOAD_START_PROBES]
    lines += ["Probe Load_Start_Date (Req 25.8, transaction được rollback):", ""]
    lines += _table(("Probe", "Mong đợi", "Quan sát", "Kết quả"), _probe_rows(load_start))
    others = [p for p in r.probes if p.get("probe_id") not in _LOAD_START_PROBES]
    if others:
        lines += ["", "Các probe khác:", ""]
        lines += _table(("Probe", "Mong đợi", "Quan sát", "Kết quả"), _probe_rows(others))
    lines.append("")
    return lines


def _section_dim_time(r: VerificationReport) -> list[str]:
    lines = ["## 6. `dim_time`", ""]
    lines += _table(("Hạng mục", "Mong đợi", "Quan sát"), (
        ("Số dòng `dwh.dim_time`", EXPECTED_TIME_TABLE_ROWS, r.row_counts.get(_DIM_TIME_TABLE)),
    ))
    lines += ["", f"- Nội dung `dim_time`: {_check_status(r, 'V10_DIM_TIME_CONTENT')}", ""]
    return lines


def _section_reapply(r: VerificationReport) -> list[str]:
    a = r.reapply
    lines = ["## 7. Áp dụng lại Migration_Set", "", f"- Kết quả: {_check_status(r, 'V13_REAPPLY_IDEMPOTENT')}",
             f"- Catalog không đổi: {_cell(a.get('catalog_equal'))}",
             f"- Số dòng mỗi bảng không đổi: {_cell(a.get('row_counts_equal'))}", ""]
    if a.get("migrations"):
        lines += _table(("File", "Trạng thái", "SQLSTATE"),
                        ((m["name"], m["status"], m.get("pgcode")) for m in a["migrations"]))
        lines.append("")
    return lines


def _section_cleanup(r: VerificationReport) -> list[str]:
    e = r.embedded_pg
    stop = e.get("stop") or {}
    delete = e.get("delete") or {}
    lines = ["## 8. Dừng và xóa Embedded_PG", ""]
    lines += _table(("Hạng mục", "Giá trị"), (
        ("Đã dừng", stop.get("stopped") if stop else None),
        ("Cách dừng", stop.get("method") if stop else None),
        ("Thời gian dừng (s)", stop.get("elapsed_s") if stop else None),
        ("Lỗi khi dừng", stop.get("error") if stop else None),
        ("Đã xóa data dir", delete.get("deleted")),
        ("Giữ lại data dir (`--keep-data-dir`)", delete.get("kept")),
        ("Lý do không xóa", delete.get("reason")),
        ("Thư mục run", delete.get("path")),
    ))
    lines += ["", f"- Dừng: {_check_status(r, 'V14_STOP')}", f"- Xóa: {_check_status(r, 'V15_DELETE')}", ""]
    return lines


def _section_mapping(r: VerificationReport) -> list[str]:
    m = r.mapping
    lines = ["## 9. Mapping_Checker", "", f"- Trạng thái: {_status_label(m.get('status'))}",
             f"- Kiểm tra offline: {_check_status(r, 'S03_MAPPING_OFFLINE')}",
             f"- Đối chiếu catalog: {_check_status(r, 'V12_MAPPING_CATALOG')}",
             f"- Số finding: {len(m.get('findings') or [])}", ""]
    if m.get("findings"):
        lines += _table(("Mã", "Bảng DWH", "Cột DWH", "Diễn giải"),
                        ((f["code"], f["dwh_table"], f["dwh_column"], f["detail"]) for f in m["findings"]))
        lines.append("")
    return lines


def _section_hygiene(r: VerificationReport) -> list[str]:
    h = r.hygiene
    lines = ["## 10. Vệ sinh công bố (H01–H05)", "", f"- Trạng thái: {_status_label(h.get('status'))}", ""]
    hygiene_ids = [cid for cid in CHECK_IDS if cid.startswith("H")]
    rows = []
    for cid in hygiene_ids:
        c = r.check(cid)
        rows.append((f"`{cid}`", _status_label(c.status) if c else "—", c.observed if c else None,
                     (h.get("files_scanned") or {}).get(cid)))
    lines += _table(("Bước", "Trạng thái", "Số vi phạm", "Số file đã quét"), rows)
    lines.append("")
    errors = h.get("findings") or []
    info = h.get("info") or []
    lines += ["Vi phạm (chỉ kind, file, dòng; không hiển thị giá trị):", ""]
    lines += _table(("Kind", "File", "Dòng"), ((f["kind"], f["file"], f["line"]) for f in errors))
    lines += ["", "Thông tin (không vi phạm):", ""]
    lines += _table(("Kind", "File", "Dòng"), ((f["kind"], f["file"], f["line"]) for f in info))
    lines.append("")
    return lines


def _required_ignored() -> tuple[str, ...]:
    return tuple(display_path(p) or "" for p in (DESIGN_DOC_PATH, SOURCE_MAPPING_PATH, VERIFICATION_REPORT_PATH,
                                                 CHECKPOINT_REPORT_PATH))


def _section_check_ignore(r: VerificationReport) -> list[str]:
    step = (r.hygiene.get("steps") or {}).get("H04_CHECK_IGNORE") or {}
    findings = step.get("findings") or []
    not_ignored = {f["file"] for f in findings if f.get("kind") == "NOT_IGNORED"}
    unavailable = any(f.get("kind") == "GIT_UNAVAILABLE" for f in findings)
    lines = ["## 11. `git check-ignore`", "", f"- Kết quả: {_check_status(r, 'H04_CHECK_IGNORE')}", ""]
    rows = []
    for p in _required_ignored():
        if r.hygiene.get("status") == "SKIPPED" or unavailable:
            state = "không kiểm được"
        else:
            state = "KHÔNG bị ignore" if p in not_ignored else "bị ignore"
        rows.append((p, state))
    lines += _table(("File", "Trạng thái"), rows)
    lines.append("")
    return lines


def _section_design_doc(r: VerificationReport) -> list[str]:
    d = r.design_doc
    lines = ["## 12. Design_Doc", "", f"- Đường dẫn: `{d.get('path')}`",
             f"- Kiểm tra: {_check_status(r, 'V16_DESIGN_DOC')}",
             f"- Khung mới tạo: {_cell(d.get('created'))}; đã ghi khối sinh tự động: {_cell(d.get('written'))}", ""]
    if d.get("findings"):
        lines += _table(("Mã", "Dòng", "Khóa", "Diễn giải"),
                        ((f["code"], f["line"], f["key"], f["detail"]) for f in d["findings"]))
        lines.append("")
    lines += [f"- Compose_File: {_check_status(r, 'V17_COMPOSE_FILE')}",
              f"- Append `.gitignore`/`.env.example`/`README.md`: {_check_status(r, 'V18_APPENDS')}", ""]
    return lines


def _section_dropped(r: VerificationReport) -> list[str]:
    lines = ["## 13. Dropped_Attribute", ""]
    lines += _table(("Bảng plan", "Thuộc tính", "Trạng thái", "Bằng chứng"),
                    ((d["plan_table"], d["attribute"], d["status"], d["evidence"]) for d in r.dropped_attributes))
    lines.append("")
    return lines


def _section_pa(pa_status: Sequence[PaStatus]) -> list[str]:
    lines = ["## 14. Giả định PA-01..PA-14", ""]
    lines += _table(("Mã", "Giả định", "Trạng thái", "Câu trả lời của Data_Engineer"),
                    ((p.code, p.text, p.status, p.answer) for p in pa_status))
    missing = [c for c in EXPECTED_PA_CODES if c not in {p.code for p in pa_status}]
    lines.append("")
    if missing:
        lines += [f"Thiếu trong Source_Mapping_File: {', '.join(missing)}", ""]
    return lines


def _section_questions(open_questions: Sequence[OpenQuestion]) -> list[str]:
    answered, pending = _split_questions(open_questions)
    lines = ["## 15. Câu hỏi Phase 2 đã trả lời", ""]
    lines += _table(("Mã", "Câu hỏi", "Trạng thái", "Câu trả lời của Data_Engineer"),
                    ((q.code, q.text, q.status, q.answer) for q in answered))
    lines += ["", "## 16. Câu hỏi còn mở cần Data_Engineer trả lời trước Phase 3", ""]
    lines += _table(("Mã", "Câu hỏi", "Trạng thái"), ((q.code, q.text, q.status) for q in pending))
    lines.append("")
    return lines


def _section_all_checks(r: VerificationReport) -> list[str]:
    lines = ["## 17. Toàn bộ kiểm tra", ""]
    lines += _table(("Check", "Trạng thái", "Giá trị mong đợi", "Giá trị quan sát"),
                    ((f"`{c.check_id}`", _status_label(c.status), c.expected, c.observed) for c in r.checks))
    lines.append("")
    return lines


def render_checkpoint(
    r: VerificationReport,
    pa_status: Sequence[PaStatus] = (),
    open_questions: Sequence[OpenQuestion] = (),
    *,
    mask_values: Iterable[str] = (),
) -> str:
    """Thuần: Markdown Checkpoint_Report_P2 (Req 24.1–24.4). Dòng cuối là ``FINAL_LINE``.

    ``open_questions`` là mọi câu hỏi Phase 2 (khóa ``open_questions`` của Source_Mapping_File); câu đã
    trả lời và câu còn mở được tách thành hai danh sách riêng.
    """
    status = overall_status(r)
    lines = [
        "# Checkpoint_Report_P2 – DWH Phase 2 (Star Schema)",
        "",
        f"- Trạng thái tổng: **{_status_label(status)}** ({status})",
        f"- Exit code: {exit_code(r)}",
        f"- run_id: `{r.run_id}`",
        f"- Bắt đầu: {r.started_at}; kết thúc: {r.finished_at}",
        f"- Verification_Report: `{display_path(VERIFICATION_REPORT_PATH)}`",
        f"- Design_Doc: `{r.design_doc.get('path')}`",
        "",
    ]
    for section in (
        _section_failed(r), _section_embedded(r), _section_migrations(r), _section_catalog(r),
        _section_dim_date(r), _section_dim_time(r), _section_reapply(r), _section_cleanup(r),
        _section_mapping(r), _section_hygiene(r), _section_check_ignore(r), _section_design_doc(r),
        _section_dropped(r), _section_pa(tuple(pa_status)), _section_questions(tuple(open_questions)),
        _section_all_checks(r),
    ):
        lines += section
    lines += ["---", "", FINAL_LINE]
    text = "\n".join(lines) + "\n"
    return _scrub_str(text, _masks(mask_values))


# ---------------------------------------------------------------------------
# Ghi file (I/O)
# ---------------------------------------------------------------------------


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


def _atomic_write(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_reports(
    report: VerificationReport,
    pa_status: Sequence[PaStatus] = (),
    open_questions: Sequence[OpenQuestion] = (),
    *,
    mask_values: Iterable[str] = (),
    local_dir: Path = LOCAL_WORK_DIR,
    json_path: Path | None = None,
    checkpoint_path: Path | None = None,
) -> tuple[Path, Path]:
    """Ghi Verification_Report và Checkpoint_Report_P2 (ghi đè, thay file nguyên khối).

    Mặc định ghi vào ``warehouse/local/verification_report.json`` và
    ``warehouse/local/checkpoint_report_p2.md``. Đích nằm ngoài ``local_dir`` → ``ValueError``,
    không ghi gì. Trả hai đường dẫn đã ghi.
    """
    local = Path(local_dir)
    jpath = Path(json_path) if json_path is not None else local / VERIFICATION_REPORT_PATH.name
    cpath = Path(checkpoint_path) if checkpoint_path is not None else local / CHECKPOINT_REPORT_PATH.name
    for p in (jpath, cpath):
        if not _inside(p, local):
            raise ValueError(f"đích báo cáo nằm ngoài Local_Work_Dir: {p.name}")
    masks = tuple(mask_values)
    json_text = render_report_json(report, mask_values=masks)
    md_text = render_checkpoint(report, pa_status, open_questions, mask_values=masks)
    local.mkdir(parents=True, exist_ok=True)
    for p in (jpath, cpath):
        p.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(jpath, json_text)
    _atomic_write(cpath, md_text)
    return jpath, cpath
