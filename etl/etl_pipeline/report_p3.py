"""Checkpoint_Report_P3 (Req 21.3, 21.4, 21.5, 21.6).

- ``compare_runs(first, second)``: thuần. So ``row_counts`` của hai Job_Run trên hợp các bảng; kết quả
  ``idempotent`` khi cả hai ``SUCCEEDED`` và mọi bảng có cùng số dòng (Req 21.2).
- ``build_checkpoint_p3(first_run, second_run, target_info, ...)``: thuần. Sinh Markdown gồm số dòng mỗi
  Dimension/Fact, ``rows_extracted``/``rows_loaded``/``rows_excluded`` (loại theo Load_Start_Date), số
  dòng ``etl.data_quality_log`` theo ``rule_code``, watermark mỗi bảng (trước/sau), số dòng
  inserted/updated (khi có), phiên bản DWH_Target, so sánh idempotent, Job_Run và vệ sinh công bố.
  Dòng cuối là ``FINAL_LINE`` (Req 21.5, 21.6).
- ``write_checkpoint_p3(text, ...)``: hàm I/O duy nhất. Ghi đè ``etl/local/checkpoint_report_p3.md``
  (mặc định của ``paths.py``) nguyên khối; từ chối mọi đích nằm ngoài ``etl/local/`` (Req 21.4).

Checkpoint_Report_P3 là Local_Only_Artifact nên được phép nêu tên bảng nguồn logical (khóa của
``JobResult.watermarks``, lấy từ Extract_Plan) và giá trị watermark. Báo cáo không chứa mật khẩu,
host, cổng, URI kết nối hay giá trị dữ liệu nguồn:

- ``TargetInfo`` không có trường host/cổng/mật khẩu; ``listen_addresses`` không phải loopback được thay
  bằng ``NON_LOOPBACK``; đường dẫn tuyệt đối rút về đường dẫn tương đối Git_Repo;
- toàn văn bản đi qua ``scrub_text``: ``mask`` của Phase 1 che các giá trị trong ``mask_values`` (ví dụ
  mật khẩu/host mà pipeline đang giữ), URI ``<scheme>://...`` → ``<uri>``, IPv4 không phải loopback →
  ``<ip>`` (cổng ``:NNNN`` đi kèm IPv4 → ``:***``), cặp khóa–giá trị nối bằng dấu bằng với khóa ``host``,
  ``port``, ``password`` hoặc ``user`` → ``<khóa>=***``.

Module không đọc file môi trường hay biến môi trường, không mở kết nối database, không gọi git.
Chỉ import ``dwh_discovery.masking`` của Phase 1 (thuần, không kéo ``psycopg2``) với
``sys.dont_write_bytecode = True`` (Req 22.1).
"""

from __future__ import annotations

import importlib
import ipaddress
import json
import os
import re
import sys
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from typing import Any, Callable

from .models import JOB_STATUSES, RULE_CODES, JobResult, UpsertCounts
from .paths import CHECKPOINT_P3_PATH, DISCOVERY_DIR, ETL_LOCAL_DIR, EXTRACT_PLAN_PATH, REPO_ROOT

__all__ = [
    "DIMENSION_TABLES",
    "DWH_TABLE_ORDER",
    "FACT_TABLES",
    "FINAL_LINE",
    "NON_LOOPBACK",
    "IdempotencyResult",
    "TableDiff",
    "TargetInfo",
    "build_checkpoint_p3",
    "compare_runs",
    "display_path",
    "scrub_text",
    "write_checkpoint_p3",
]

FINAL_LINE = "Phase 3 dừng tại đây. Data_Engineer tự quyết định chạy lên database thật, commit và push."

DIMENSION_TABLES: tuple[str, ...] = (
    "dim_date", "dim_time", "dim_commodity", "dim_contract", "dim_member", "dim_account",
)
FACT_TABLES: tuple[str, ...] = (
    "fact_orders", "fact_order_events", "fact_trades", "fact_daily_trading_summary",
)
DWH_TABLE_ORDER: tuple[str, ...] = DIMENSION_TABLES + FACT_TABLES

NON_LOOPBACK = "NON_LOOPBACK"
_MASK = "***"
_DWH_SCHEMA_PREFIX = "dwh."
_URI_RE = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^\s\"'<>|`]+")
_IPV4_RE = re.compile(r"(?<![\d.])((?:\d{1,3}\.){3}\d{1,3})(:\d{1,5})?(?![\d.])")
_KV_SECRET_RE = re.compile(r"(?i)\b(host|hostaddr|port|password|passwd|pwd|user)\s*=\s*('[^']*'|\"[^\"]*\"|[^\s,;|]+)")


# ---------------------------------------------------------------------------
# Đầu vào
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TargetInfo:
    """Thông tin DWH_Target hiển thị trong báo cáo. Không có host, cổng, user hay mật khẩu.

    ``kind``: ``EMBEDDED`` (Embedded_PG bền) hoặc ``EXTERNAL`` (``DWH_DB_*``).
    ``data_dir``: Persistent_DWH_Dir (chỉ với ``EMBEDDED``), hiển thị tương đối Git_Repo.
    ``migrations_applied``: tên Migration_File đã áp dụng (idempotent) trước khi nạp.
    ``schema_matches_manifest``: kết quả ``verify_schema`` (``None`` khi chưa kiểm).
    """

    kind: str
    server_version: str | None = None
    server_version_num: int | None = None
    package: str | None = None
    python_version: str | None = None
    listen_addresses: tuple[str, ...] = ()
    data_dir: str | None = None
    migrations_applied: tuple[str, ...] = ()
    schema_matches_manifest: bool | None = None

    @property
    def major(self) -> int | None:
        return self.server_version_num // 10000 if self.server_version_num else None


@dataclass(frozen=True)
class TableDiff:
    table: str
    first: int | None
    second: int | None


@dataclass(frozen=True)
class IdempotencyResult:
    """Kết quả so sánh hai Job_Run. ``idempotent`` chỉ đúng khi cả hai ``SUCCEEDED`` và không lệch."""

    idempotent: bool
    both_succeeded: bool
    tables_compared: tuple[str, ...] = ()
    differences: tuple[TableDiff, ...] = ()
    reasons: tuple[str, ...] = field(default_factory=tuple)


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


def _is_loopback(value: str | None) -> bool:
    if not value:
        return False
    v = value.strip().strip("[]").split("%", 1)[0]
    if v.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(v).is_loopback
    except ValueError:
        return False


def _ipv4_sub(m: re.Match[str]) -> str:
    """IPv4 ngoài loopback → ``<ip>``; cổng đi kèm (``:5432``) luôn bị che."""
    text, port = m.group(1), m.group(2)
    try:
        addr = ipaddress.IPv4Address(text)
    except ValueError:
        return m.group(0)
    shown = text if addr.is_loopback else "<ip>"
    return shown + (f":{_MASK}" if port else "")


_mask_fn: Callable[[str, Iterable[str | None]], str] | None = None


def _phase1_mask() -> Callable[[str, Iterable[str | None]], str]:
    """``dwh_discovery.masking.mask`` của Phase 1; import không sinh bytecode (Req 22.1, 22.4)."""
    global _mask_fn
    if _mask_fn is None:
        sys.dont_write_bytecode = True
        entry = str(Path(DISCOVERY_DIR).resolve())
        if entry not in sys.path:
            sys.path.append(entry)
        _mask_fn = importlib.import_module("dwh_discovery.masking").mask
    return _mask_fn


def scrub_text(text: str, mask_values: Iterable[str | None] = ()) -> str:
    """Thuần (ngoài import lười ``mask`` Phase 1): che Secret, URI, IPv4 ngoài loopback, ``host=``/``port=``..."""
    if not text:
        return text
    values = [v for v in mask_values if v]
    out = _phase1_mask()(text, values) if values else text
    out = _URI_RE.sub("<uri>", out)
    out = _KV_SECRET_RE.sub(lambda m: f"{m.group(1)}={_MASK}", out)
    return _IPV4_RE.sub(_ipv4_sub, out)


def _short_table(name: str) -> str:
    return name[len(_DWH_SCHEMA_PREFIX):] if name.startswith(_DWH_SCHEMA_PREFIX) else name


def _table_sort_key(name: str) -> tuple[int, str]:
    short = _short_table(name)
    return (DWH_TABLE_ORDER.index(short), name) if short in DWH_TABLE_ORDER else (len(DWH_TABLE_ORDER), name)


def _ordered_tables(*counts: Mapping[str, Any] | None) -> list[str]:
    names: set[str] = set()
    for c in counts:
        if c:
            names.update(str(k) for k in c)
    return sorted(names, key=_table_sort_key)


def compare_runs(first: JobResult, second: JobResult) -> IdempotencyResult:
    """Thuần: so số dòng mỗi bảng giữa hai Job_Run (Req 21.2)."""
    both_ok = first.status == "SUCCEEDED" and second.status == "SUCCEEDED"
    tables = tuple(_ordered_tables(first.row_counts, second.row_counts))
    diffs = tuple(
        TableDiff(t, first.row_counts.get(t), second.row_counts.get(t))
        for t in tables
        if first.row_counts.get(t) != second.row_counts.get(t)
    )
    reasons: list[str] = []
    if not both_ok:
        reasons.append(f"trạng thái Job_Run: lần 1 {first.status}, lần 2 {second.status}")
    if not tables:
        reasons.append("không có số dòng để so sánh")
    if diffs:
        reasons.append(f"{len(diffs)} bảng lệch số dòng")
    return IdempotencyResult(
        idempotent=both_ok and bool(tables) and not diffs,
        both_succeeded=both_ok,
        tables_compared=tables,
        differences=diffs,
        reasons=tuple(reasons),
    )


# ---------------------------------------------------------------------------
# Markdown
# ---------------------------------------------------------------------------


def _cell(v: Any) -> str:
    """Ô bảng Markdown: ``|`` → ``\\|``, xuống dòng → ``<br>``; ``None``/rỗng → ``—``."""
    if v is None:
        return "—"
    if isinstance(v, bool):
        text = "true" if v else "false"
    elif isinstance(v, str):
        text = v
    elif isinstance(v, (int, float)):
        text = str(v)
    else:
        text = json.dumps(v, ensure_ascii=False, sort_keys=True, default=str)
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("|", "\\|").replace("\n", "<br>")
    return text if text else "—"


def _table(headers: Sequence[str], rows: Iterable[Sequence[Any]]) -> list[str]:
    out = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    body = ["| " + " | ".join(_cell(v) for v in row) + " |" for row in rows]
    return out + body if body else out + ["| " + " | ".join("—" for _ in headers) + " |"]


def _status_label(status: str | None) -> str:
    return {
        "SUCCEEDED": "ĐẠT", "PASSED": "ĐẠT", "FAILED": "CHƯA ĐẠT", "RUNNING": "ĐANG CHẠY", "SKIPPED": "BỎ QUA",
    }.get(status or "", status or "—")


def _delta(a: int | None, b: int | None) -> int | None:
    return None if a is None or b is None else b - a


def _section_runs(runs: Sequence[JobResult]) -> list[str]:
    lines = ["## 1. Job_Run (`etl.etl_job_log`)", ""]
    lines += _table(
        ("Hạng mục", "Lần 1", "Lần 2"),
        (
            ("job_id", runs[0].job_id, runs[1].job_id),
            ("Trạng thái", runs[0].status, runs[1].status),
            ("rows_extracted", runs[0].rows_extracted, runs[1].rows_extracted),
            ("rows_loaded", runs[0].rows_loaded, runs[1].rows_loaded),
            ("rows_excluded (loại theo Load_Start_Date)", runs[0].rows_excluded, runs[1].rows_excluded),
            ("Lỗi", runs[0].error_message, runs[1].error_message),
        ),
    )
    unknown = sorted({r.status for r in runs if r.status not in JOB_STATUSES})
    if unknown:
        lines += ["", f"Trạng thái ngoài danh mục: {', '.join(unknown)}"]
    lines.append("")
    return lines


def _section_row_counts(runs: Sequence[JobResult]) -> list[str]:
    lines = ["## 2. Số dòng mỗi Dimension và Fact", ""]
    tables = _ordered_tables(runs[0].row_counts, runs[1].row_counts)
    lines += _table(
        ("Bảng", "Loại", "Lần 1", "Lần 2", "Chênh lệch"),
        (
            (
                f"`{t}`",
                "Dimension" if _short_table(t) in DIMENSION_TABLES else ("Fact" if _short_table(t) in FACT_TABLES else "Khác"),
                runs[0].row_counts.get(t),
                runs[1].row_counts.get(t),
                _delta(runs[0].row_counts.get(t), runs[1].row_counts.get(t)),
            )
            for t in tables
        ),
    )
    lines.append("")
    return lines


def _section_upserts(upserts: Sequence[Mapping[str, UpsertCounts] | None]) -> list[str]:
    lines = ["## 3. Số dòng inserted/updated mỗi bảng", ""]
    if not any(upserts):
        return lines + ["Không có số liệu inserted/updated (pipeline không cung cấp).", ""]
    first = upserts[0] or {}
    second = upserts[1] or {}
    rows = []
    for t in _ordered_tables(first, second):
        a, b = first.get(t), second.get(t)
        rows.append((f"`{t}`", a.inserted if a else None, a.updated if a else None,
                     b.inserted if b else None, b.updated if b else None))
    lines += _table(("Bảng", "Lần 1 inserted", "Lần 1 updated", "Lần 2 inserted", "Lần 2 updated"), rows)
    lines.append("")
    return lines


def _section_dq(runs: Sequence[JobResult]) -> list[str]:
    lines = ["## 4. `etl.data_quality_log` theo `rule_code`", ""]
    extra = sorted({k for r in runs for k in r.dq_counts} - set(RULE_CODES))
    codes = list(RULE_CODES) + extra
    lines += _table(
        ("rule_code", "Lần 1", "Lần 2"),
        ((f"`{c}`", runs[0].dq_counts.get(c, 0), runs[1].dq_counts.get(c, 0)) for c in codes),
    )
    lines += ["", f"- Tổng lần 1: {sum(runs[0].dq_counts.values())}; tổng lần 2: {sum(runs[1].dq_counts.values())}",
              "- Fact_Grain_Date null (L2a) và khóa tra cứu null/rỗng (L4) không ghi `data_quality_log`.", ""]
    return lines


def _section_watermarks(runs: Sequence[JobResult], before: Mapping[str, str | None] | None) -> list[str]:
    lines = ["## 5. Watermark mỗi bảng (`etl.etl_watermark`)", ""]
    before = before or {}
    tables = sorted({*before, *runs[0].watermarks, *runs[1].watermarks})
    rows = []
    for t in tables:
        w0 = before.get(t)
        w1 = runs[0].watermarks.get(t)
        w2 = runs[1].watermarks.get(t)
        rows.append((f"`{t}`", w0, w1, w2, "không đổi" if w1 == w2 else "thay đổi"))
    lines += _table(("Bảng nguồn", "Trước lần 1", "Sau lần 1", "Sau lần 2", "Lần 2 so với lần 1"), rows)
    lines += ["", "Watermark chỉ cập nhật khi bảng nạp xong trong Job_Run `SUCCEEDED`; backfill không lùi watermark.", ""]
    lines += _section_capture(runs)
    return lines


def _section_capture(runs: Sequence[JobResult]) -> list[str]:
    """Capture_Policy, chế độ trích xuất đã dùng và Change_Watermark mỗi bảng (dwh-etl-update-capture)."""
    tables = sorted({
        *runs[0].capture_policies, *runs[1].capture_policies,
        *runs[0].capture_modes, *runs[1].capture_modes,
        *runs[0].change_watermarks, *runs[1].change_watermarks,
    })
    lines = ["### Bắt cập nhật muộn (Capture_Policy, `etl.etl_change_watermark`)", ""]
    if not tables:
        return lines + ["- Không có dữ liệu Capture_Policy.", ""]
    rows = []
    for t in tables:
        policy = runs[0].capture_policies.get(t) or runs[1].capture_policies.get(t)
        rows.append((
            f"`{t}`", policy,
            runs[0].capture_modes.get(t), runs[1].capture_modes.get(t),
            runs[0].change_watermarks.get(t), runs[1].change_watermarks.get(t),
        ))
    lines += _table(
        ("Bảng nguồn", "Capture_Policy", "Chế độ lần 1", "Chế độ lần 2",
         "Change_Watermark sau lần 1", "Change_Watermark sau lần 2"),
        rows,
    )
    lines += ["", "Change_Watermark chỉ tiến, ghi cùng transaction với watermark chính; backfill không ghi.", ""]
    return lines


def _section_target(t: TargetInfo) -> list[str]:
    listen = [a if _is_loopback(a) else NON_LOOPBACK for a in t.listen_addresses]
    lines = ["## 6. DWH_Target", ""]
    lines += _table(("Hạng mục", "Giá trị"), (
        ("Loại", {"EMBEDDED": "Embedded_PG bền", "EXTERNAL": "PostgreSQL cấu hình (`DWH_DB_*`)"}.get(t.kind, t.kind)),
        ("Gói", t.package),
        ("Python", t.python_version),
        ("`server_version`", t.server_version),
        ("`server_version_num`", t.server_version_num),
        ("Major (mong đợi 16)", t.major),
        ("`listen_addresses`", ", ".join(listen) or None),
        ("Persistent_DWH_Dir", display_path(t.data_dir) if t.data_dir else None),
        ("Catalog khớp Schema_Manifest", t.schema_matches_manifest),
        ("Migration_File đã áp dụng", ", ".join(t.migrations_applied) or None),
    ))
    lines += ["", "Host, cổng, user và mật khẩu của DWH_Target không được ghi vào báo cáo.", ""]
    return lines


def _section_idempotency(cmp: IdempotencyResult) -> list[str]:
    verdict = "**IDEMPOTENT**" if cmp.idempotent else "**KHÔNG IDEMPOTENT**"
    lines = ["## 7. So sánh idempotent giữa hai lần chạy", "",
             f"- Kết quả: {verdict}",
             f"- Cả hai Job_Run `SUCCEEDED`: {_cell(cmp.both_succeeded)}",
             f"- Số bảng đã so: {len(cmp.tables_compared)}", ""]
    if cmp.reasons:
        lines += ["Lý do:", ""] + [f"- {r}" for r in cmp.reasons] + [""]
    if cmp.differences:
        lines += _table(("Bảng", "Lần 1", "Lần 2", "Chênh lệch"),
                        ((f"`{d.table}`", d.first, d.second, _delta(d.first, d.second)) for d in cmp.differences))
        lines.append("")
    return lines


def _hyg_findings(h: Any) -> list[Any]:
    for attr in ("errors", "findings"):
        value = getattr(h, attr, None)
        if value is not None:
            return list(value)
    return []


def _hygiene_passed(h: Any) -> bool:
    passed = getattr(h, "passed", None)
    if isinstance(passed, bool):
        return passed
    return not _hyg_findings(h)


def _section_hygiene(h: Any | None) -> list[str]:
    lines = ["## 8. Vệ sinh công bố", ""]
    if h is None:
        return lines + ["- Trạng thái: BỎ QUA (chưa chạy `python -B -m etl_pipeline hygiene`).", ""]
    findings = _hyg_findings(h)
    lines += [f"- Trạng thái: {'ĐẠT' if _hygiene_passed(h) else 'CHƯA ĐẠT'}",
              f"- Số vi phạm: {len(findings)}", "",
              "Vi phạm (chỉ kind, file, dòng; không hiển thị giá trị):", ""]
    lines += _table(("Kind", "File", "Dòng"),
                    ((getattr(f, "kind", None), display_path(getattr(f, "file", None)), getattr(f, "line", None))
                     for f in findings))
    lines.append("")
    return lines


def build_checkpoint_p3(
    first_run: JobResult,
    second_run: JobResult,
    target_info: TargetInfo,
    *,
    watermarks_before: Mapping[str, str | None] | None = None,
    upsert_counts: Sequence[Mapping[str, UpsertCounts] | None] = (None, None),
    hygiene: Any | None = None,
    started_at: str | None = None,
    finished_at: str | None = None,
    mask_values: Iterable[str | None] = (),
) -> str:
    """Thuần: Markdown Checkpoint_Report_P3 (Req 21.3). Dòng cuối là ``FINAL_LINE``.

    ``watermarks_before``: watermark trước lần chạy 1 (``None`` khi chưa có). ``upsert_counts``: cặp
    (lần 1, lần 2) ánh xạ bảng → ``UpsertCounts``. ``hygiene``: kết quả vệ sinh công bố có ``passed`` và
    ``errors``/``findings`` (mỗi finding có ``file``, ``line``, ``kind``). ``mask_values``: giá trị cần che
    (mật khẩu, host) mà pipeline đang giữ.
    """
    runs = (first_run, second_run)
    upserts = tuple(upsert_counts) + (None, None)
    cmp = compare_runs(first_run, second_run)
    hyg_ok = hygiene is None or _hygiene_passed(hygiene)
    overall = "PASSED" if cmp.idempotent and hyg_ok and target_info.schema_matches_manifest is not False else "FAILED"
    lines = [
        "# Checkpoint_Report_P3 – DWH Phase 3 (ETL)",
        "",
        f"- Trạng thái tổng: **{_status_label(overall)}** ({overall})",
        f"- Idempotent: {'có' if cmp.idempotent else 'không'}",
        f"- Bắt đầu: {started_at or '—'}; kết thúc: {finished_at or '—'}",
        f"- Extract_Plan: `{display_path(EXTRACT_PLAN_PATH)}`",
        "- Báo cáo là Local_Only_Artifact trong `etl/local/` (bị `.gitignore` bỏ qua).",
        "",
    ]
    for section in (
        _section_runs(runs), _section_row_counts(runs), _section_upserts(upserts[:2]), _section_dq(runs),
        _section_watermarks(runs, watermarks_before), _section_target(target_info), _section_idempotency(cmp),
        _section_hygiene(hygiene),
    ):
        lines += section
    body = scrub_text("\n".join(lines) + "\n", mask_values)
    return body + "---\n\n" + FINAL_LINE + "\n"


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


def write_checkpoint_p3(
    text: str,
    *,
    local_dir: Path = ETL_LOCAL_DIR,
    path: Path | None = None,
) -> Path:
    """Ghi đè Checkpoint_Report_P3 nguyên khối; mặc định ``etl/local/checkpoint_report_p3.md``.

    Đích nằm ngoài ``local_dir`` → ``ValueError``, không ghi gì. Trả đường dẫn đã ghi.
    """
    local = Path(local_dir)
    target = Path(path) if path is not None else local / CHECKPOINT_P3_PATH.name
    if not _inside(target, local):
        raise ValueError(f"đích báo cáo nằm ngoài Local_Work_Dir: {target.name}")
    target.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(target, text)
    return target
