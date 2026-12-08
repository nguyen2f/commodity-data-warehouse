"""Promotion_Check: kiểm điều kiện cục bộ trước khi promote DWH (Req 12.3–12.5; design mục 16, D18).

Lệnh ``promotion-check`` chỉ đọc file cục bộ và gọi hàm thuần/hygiene; **không mở kết nối database
nào** (Req 12.4). Lệnh git duy nhất là lệnh chỉ đọc qua ``GitRunner`` của Phase 1 (``ls-files`` cho
Committable_Fingerprint, ``ls-files``/``status``/``check-ignore`` bên trong hygiene từng phase).

Kiểm tra (mỗi kiểm tra ``PASS`` hoặc ``FAIL`` kèm lý do ngắn, không có Secret, host hay giá trị):

==================  ==========================================================================
Mã                  Điều kiện
==================  ==========================================================================
``PC_ENVIRONMENT``  Env_Guard đạt (chỉ kiểm, không ghi marker) và Env_Marker của Ops_Local_Root,
                    Warehouse_Local_Root, Persistent_DWH_Dir bằng Active_Environment (dwh-env-config
                    Req 9.6)
``PC_TESTS``        Test_Results_Marker có đúng bốn bộ ``phase2``..``phase5`` exit 0, không timeout,
                    fingerprint bằng Committable_Fingerprint hiện tại
``PC_MIGRATIONS``   Migration_Set đọc được, số thứ tự liên tiếp từ ``001``, ``migrations.lint`` (Phase
                    2) không có finding trên mọi file, ``lint_views`` (Phase 4) không có finding trên
                    View_Migration
``PC_HYGIENE_P2``   ``run_hygiene`` Phase 2 (chỉ quét) không có finding ``ERROR``
``PC_HYGIENE_P3``   ``run_hygiene`` Phase 3 (chỉ quét) không có finding ``ERROR``
``PC_HYGIENE_P4``   ``run_hygiene`` Phase 4 với ``apply_append=False`` sạch
``PC_HYGIENE_P5``   ``run_hygiene`` Phase 5 với ``apply_append=False`` sạch
``PC_CHAIN_EVIDENCE``  Chain_Run ``SUCCEEDED`` gần nhất kết thúc không quá ``max_evidence_age_days``
``PC_SOURCE_RECON``    Source_Reconciliation_File: mọi bảng ``PASS`` hoặc ``SOURCE_DELETED`` (PA5-20,
                       cảnh báo) và mọi DWH_Internal_Check đạt
``PC_ANALYTICS_RECON`` Reconciliation_File Phase 4: mọi view ``MATCHED``
``PC_CHECKLIST``    Promotion_Checklist có đủ ``REQUIRED_CHECKLIST_HEADINGS``
==================  ==========================================================================

Kết quả ghi vào Promotion_Check_File (kèm khóa ``environment`` = Active_Environment, dwh-env-config
Req 9.5); mã thoát 0 khi mọi kiểm tra ``PASS``, ``EXIT_NOT_READY`` (11)
trong trường hợp còn lại (Req 12.5). Lỗi không mong đợi của một kiểm tra chỉ làm kiểm tra đó ``FAIL``
với tên lớp ngoại lệ làm lý do.
"""

from __future__ import annotations

import json
import math
import os
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from . import paths as _paths
from .exit_codes import EXIT_NOT_READY, EXIT_OK
from .paths import (
    ENV_PATH,
    ENV_RESOLUTION,
    HEALTH_THRESHOLDS_PATH,
    HISTORY_PATH,
    MANIFEST_PATH,
    MIGRATIONS_DIR,
    OPS_LOCAL_DIR,
    PERSISTENT_DWH_DIR,
    PHASE4_RECONCILIATION_PATH,
    PROMOTION_CHECK_PATH,
    PROMOTION_CHECKLIST_PATH,
    REPO_ROOT,
    SNAPSHOT_PATH,
    SOURCE_RECON_PATH,
    TEST_RESULTS_PATH,
    VIEW_MANIFEST_PATH,
    WAREHOUSE_LOCAL_DIR,
)

__all__ = [
    "CHECK_CODES",
    "ENVIRONMENT_ROOTS",
    "DEFAULT_MAX_EVIDENCE_AGE_DAYS",
    "HYGIENE_CODES",
    "REQUIRED_CHECKLIST_HEADINGS",
    "REQUIRED_SUITES",
    "PromotionCheck",
    "PromotionDeps",
    "SnapshotMissing",
    "check_checklist",
    "check_environment",
    "check_evidence",
    "check_migrations",
    "check_tests",
    "hygiene_check",
    "promotion_payload",
    "read_max_evidence_age_days",
    "run_promotion_check",
]

PASS: Literal["PASS"] = "PASS"
FAIL: Literal["FAIL"] = "FAIL"

REQUIRED_SUITES: tuple[str, ...] = ("phase2", "phase3", "phase4", "phase5")
# Recon_Status chấp nhận cho PC_SOURCE_RECON: SOURCE_DELETED là cảnh báo không chặn (PA5-20).
ACCEPTED_RECON_STATUSES: frozenset[str] = frozenset({"PASS", "SOURCE_DELETED"})
HYGIENE_CODES: tuple[str, ...] = ("PC_HYGIENE_P2", "PC_HYGIENE_P3", "PC_HYGIENE_P4", "PC_HYGIENE_P5")
CHECK_CODES: tuple[str, ...] = (
    "PC_ENVIRONMENT",
    "PC_TESTS",
    "PC_MIGRATIONS",
    *HYGIENE_CODES,
    "PC_CHAIN_EVIDENCE",
    "PC_SOURCE_RECON",
    "PC_ANALYTICS_RECON",
    "PC_CHECKLIST",
)

# Tiêu đề mục bắt buộc của Promotion_Checklist (Req 12.1), so khớp sau khi bỏ dấu ``#`` và số thứ tự.
REQUIRED_CHECKLIST_HEADINGS: tuple[str, ...] = (
    "Đích PostgreSQL được quản lý",
    "Cấu hình `DWH_DB_*`",
    "Role read-only riêng trên nguồn",
    "Secret trong vault hoặc biến môi trường",
    "Sao lưu trước khi áp dụng migration",
    "Thứ tự áp dụng Migration_Set",
    "Kiểm idempotent sau khi áp dụng",
    "Rollback",
    "Thay đổi cần có ở Analytics_Tool và Ops_Tool",
    "Lập lịch trên server",
    "Môi trường theo nhánh",
)

# Root có Env_Marker phải bằng Active_Environment cho PC_ENVIRONMENT (dwh-env-config Req 9.6).
ENVIRONMENT_ROOTS: tuple[str, ...] = ("ops_local", "warehouse_local", "persistent_dwh")

DEFAULT_MAX_EVIDENCE_AGE_DAYS = 7.0
_SECONDS_PER_DAY = 86400.0
_MIGRATION_NAME_RE = re.compile(r"^([0-9]{3})_")
_HEADING_RE = re.compile(r"^#{1,6}\s+(.*?)\s*#*\s*$")
_HEADING_NUMBER_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)*[.)]?\s+")
_MAX_KINDS_IN_REASON = 8


@dataclass(frozen=True)
class PromotionCheck:
    """Một kiểm tra của Promotion_Check. ``reason`` ngắn, không chứa Secret, host hay giá trị."""

    code: str
    status: Literal["PASS", "FAIL"]
    reason: str

    @property
    def passed(self) -> bool:
        return self.status == PASS


def _pass(code: str, reason: str = "") -> PromotionCheck:
    return PromotionCheck(code, PASS, reason)


def _fail(code: str, reason: str) -> PromotionCheck:
    return PromotionCheck(code, FAIL, reason)


# ---------------------------------------------------------------------------
# PC_ENVIRONMENT (thuần)
# ---------------------------------------------------------------------------

# Giá trị ``owners`` khi Env_Marker có nhưng không hợp lệ (vắng marker là ``None``).
MARKER_INVALID_OWNER = "?"


def check_environment(
    resolution: Any,
    guard: Any,
    owners: Mapping[str, str | None],
) -> PromotionCheck:
    """``PC_ENVIRONMENT`` (thuần; dwh-env-config Req 9.6).

    Đạt khi ``resolution`` không có lỗi, ``guard`` (``GuardResult``) không từ chối và mọi root trong
    ``ENVIRONMENT_ROOTS`` có Env_Marker (``owners[root]``) bằng Active_Environment. ``owners`` ánh xạ
    tên root → Environment_Name trong marker, ``None`` khi vắng, ``MARKER_INVALID_OWNER`` khi hỏng.
    Lý do chỉ gồm mã, tên root và Environment_Name.
    """
    code = "PC_ENVIRONMENT"
    env = getattr(resolution, "environment", None)
    error = getattr(resolution, "error", None)
    if resolution is None or error is not None or env is None:
        return _fail(code, f"ENV_UNRESOLVED: {error or 'ENV_HEAD_INVALID'}")
    if guard is None:
        return _fail(code, "GUARD_NOT_RUN")
    if getattr(guard, "refused", True):
        return _fail(code, f"GUARD_REFUSED: {getattr(guard, 'code', None) or 'ENV_MARKER_INVALID'}")
    missing = [r for r in ENVIRONMENT_ROOTS if owners.get(r) is None]
    invalid = [r for r in ENVIRONMENT_ROOTS if owners.get(r) == MARKER_INVALID_OWNER]
    other = [
        f"{r}={owners[r]}"
        for r in ENVIRONMENT_ROOTS
        if owners.get(r) not in (None, MARKER_INVALID_OWNER, env)
    ]
    problems: list[str] = []
    if missing:
        problems.append("ENV_MARKER_MISSING: " + ", ".join(missing))
    if invalid:
        problems.append("ENV_MARKER_INVALID: " + ", ".join(invalid))
    if other:
        problems.append(f"ENV_MARKER_MISMATCH: {', '.join(other)} active={env}")
    if problems:
        return _fail(code, "; ".join(problems))
    label = getattr(resolution, "label", None) or env
    return _pass(code, f"{label}: Env_Marker {', '.join(ENVIRONMENT_ROOTS)} = {env}")


# ---------------------------------------------------------------------------
# PC_TESTS (thuần)
# ---------------------------------------------------------------------------


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def check_tests(marker: Mapping[str, Any] | None, current_fp: str | None) -> PromotionCheck:
    """Test_Results_Marker có bốn bộ exit 0 và fingerprint khớp ``current_fp`` (thuần)."""
    code = "PC_TESTS"
    if marker is None:
        return _fail(code, "MARKER_MISSING: chạy test-all")
    if not isinstance(marker, Mapping):
        return _fail(code, "MARKER_INVALID")
    if not current_fp:
        return _fail(code, "FINGERPRINT_UNAVAILABLE")
    if marker.get("fingerprint") != current_fp:
        return _fail(code, "FINGERPRINT_MISMATCH: mã đã đổi sau lần test-all cuối, chạy lại test-all")
    suites = marker.get("suites")
    if not isinstance(suites, list):
        return _fail(code, "MARKER_INVALID: thiếu suites")
    by_phase: dict[str, list[Mapping[str, Any]]] = {}
    for suite in suites:
        if not isinstance(suite, Mapping) or not isinstance(suite.get("phase"), str):
            return _fail(code, "MARKER_INVALID: suite sai khung")
        by_phase.setdefault(suite["phase"], []).append(suite)
    missing = [p for p in REQUIRED_SUITES if p not in by_phase]
    if missing:
        return _fail(code, "SUITE_MISSING: " + ", ".join(missing))
    extra = sorted(p for p in by_phase if p not in REQUIRED_SUITES)
    if extra:
        return _fail(code, "SUITE_UNKNOWN: " + ", ".join(extra))
    duplicated = [p for p in REQUIRED_SUITES if len(by_phase[p]) > 1]
    if duplicated:
        return _fail(code, "SUITE_DUPLICATE: " + ", ".join(duplicated))
    failed: list[str] = []
    for phase in REQUIRED_SUITES:
        suite = by_phase[phase][0]
        if suite.get("timed_out") is True:
            failed.append(f"{phase} TIMEOUT")
        elif not _is_int(suite.get("exit_code")) or suite.get("exit_code") != 0:
            failed.append(f"{phase} exit {suite.get('exit_code')}")
    if failed:
        return _fail(code, "SUITE_FAILED: " + ", ".join(failed))
    return _pass(code, "4 bộ test exit 0, fingerprint khớp")


# ---------------------------------------------------------------------------
# PC_MIGRATIONS (thuần trên văn bản)
# ---------------------------------------------------------------------------


def _codes_summary(codes: Iterable[str]) -> str:
    uniq = sorted(set(codes))
    shown = uniq[:_MAX_KINDS_IN_REASON]
    more = "" if len(uniq) <= _MAX_KINDS_IN_REASON else f", +{len(uniq) - _MAX_KINDS_IN_REASON}"
    return ", ".join(shown) + more


def check_migrations(
    files: Sequence[tuple[str, str]],
    lint: Callable[[str, str], Sequence[Any]],
    lint_views: Callable[..., Sequence[Any]],
    vm: Any,
    dwh_tables: frozenset[str],
    *,
    violations: Sequence[Any] = (),
    view_migration_name: str | None = None,
) -> PromotionCheck:
    """Migration_Set liên tiếp và sạch lint (thuần trên văn bản).

    - ``files``: (tên file, nội dung SQL) theo thứ tự áp dụng; ``violations``: vi phạm của
      ``load_migration_set`` (tên/mã hóa).
    - ``lint``: ``migrations.lint`` của Phase 2, áp dụng cho mọi file.
    - ``lint_views``: ``view_lint.lint_views`` của Phase 4, áp dụng cho View_Migration
      (``view_migration_name``, mặc định ``vm.migration``) với View_Manifest ``vm`` và ``dwh_tables``.
    """
    code = "PC_MIGRATIONS"
    if violations:
        kinds = [str(getattr(v, "code", type(v).__name__)) for v in violations]
        return _fail(code, f"MIGRATION_SET_INVALID: {_codes_summary(kinds)}")
    if not files:
        return _fail(code, "MIGRATION_SET_EMPTY")
    numbers: list[int] = []
    for name, _sql in files:
        m = _MIGRATION_NAME_RE.match(name)
        if m is None:
            return _fail(code, f"BAD_NAME: {name}")
        numbers.append(int(m.group(1)))
    expected = list(range(1, len(numbers) + 1))
    if sorted(numbers) != expected:
        return _fail(code, "NOT_CONSECUTIVE: số thứ tự phải liên tiếp từ 001")

    findings: list[str] = []
    for name, sql in files:
        for f in lint(name, sql):
            findings.append(f"{name}:{getattr(f, 'code', 'LINT')}")
    view_name = view_migration_name or getattr(vm, "migration", None)
    by_name = dict(files)
    if not view_name or view_name not in by_name:
        return _fail(code, "VIEW_MIGRATION_MISSING")
    for f in lint_views(view_name, by_name[view_name], vm, dwh_tables):
        findings.append(f"{view_name}:{getattr(f, 'code', 'VIEW_LINT')}")
    if findings:
        return _fail(code, f"LINT {len(findings)} finding: {_codes_summary(findings)}")
    return _pass(code, f"{len(files)} Migration_File liên tiếp, lint sạch")


# ---------------------------------------------------------------------------
# PC_HYGIENE_* (thuần trên kết quả hygiene)
# ---------------------------------------------------------------------------


def hygiene_check(code: str, result: Any) -> PromotionCheck:
    """Đánh giá kết quả hygiene của một phase (thuần).

    Kết quả Phase 2/3 (``hygiene.HygieneResult`` của Phase 2) có ``errors``: đạt khi rỗng (finding
    ``INFO`` như ``NO_SECRET_VALUES`` không chặn). Kết quả Phase 4/5 có ``findings`` và ``clean``.
    Lý do chỉ gồm số finding và loại, không kèm file hay giá trị.
    """
    if hasattr(result, "errors"):
        bad = list(result.errors)
        if not bad:
            return _pass(code, "sạch")
        return _fail(code, f"{len(bad)} finding: {_codes_summary(str(f.kind) for f in bad)}")
    findings = list(getattr(result, "findings", ()))
    if findings:
        return _fail(code, f"{len(findings)} finding: {_codes_summary(str(f.kind) for f in findings)}")
    if not getattr(result, "clean", False):
        return _fail(code, "git check-ignore chưa xác nhận Local_Only_Artifact")
    return _pass(code, "sạch")


# ---------------------------------------------------------------------------
# PC_CHAIN_EVIDENCE, PC_SOURCE_RECON, PC_ANALYTICS_RECON (thuần)
# ---------------------------------------------------------------------------


def _parse_time(text: Any) -> datetime | None:
    if not isinstance(text, str) or not text:
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00") if text.endswith("Z") else text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment


def _check_chain(history: Sequence[Mapping[str, Any]], now: datetime, max_age_days: float | None) -> PromotionCheck:
    code = "PC_CHAIN_EVIDENCE"
    if max_age_days is None:
        return _fail(code, "THRESHOLDS_INVALID: promotion.max_evidence_age_days")
    last = next((r for r in reversed(list(history)) if isinstance(r, Mapping) and r.get("status") == "SUCCEEDED"), None)
    if last is None:
        return _fail(code, "NO_SUCCEEDED_RUN: chưa có Chain_Run SUCCEEDED")
    finished = _parse_time(last.get("finished_at"))
    if finished is None:
        return _fail(code, "FINISHED_AT_INVALID")
    current = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
    age_days = (current - finished).total_seconds() / _SECONDS_PER_DAY
    if age_days > max_age_days:
        return _fail(code, f"EVIDENCE_TOO_OLD: {age_days:.2f} ngày > {max_age_days:g}")
    return _pass(code, f"Chain_Run SUCCEEDED gần nhất {max(age_days, 0.0):.2f} ngày trước")


def _check_source_recon(source_recon: Mapping[str, Any] | None) -> PromotionCheck:
    code = "PC_SOURCE_RECON"
    if source_recon is None:
        return _fail(code, "FILE_MISSING: chạy reconcile-source")
    if not isinstance(source_recon, Mapping):
        return _fail(code, "FILE_INVALID")
    tables = source_recon.get("tables")
    if not isinstance(tables, list) or not tables:
        return _fail(code, "FILE_INVALID: không có bảng")
    not_pass: list[str] = []
    for t in tables:
        if not isinstance(t, Mapping):
            return _fail(code, "FILE_INVALID: bảng sai khung")
        if t.get("status") not in ACCEPTED_RECON_STATUSES:
            not_pass.append(f"{t.get('dwh_table')} {t.get('status')}")
    checks = source_recon.get("internal_checks", [])
    if not isinstance(checks, list):
        return _fail(code, "FILE_INVALID: internal_checks")
    bad_checks = [str(c.get("code")) for c in checks if not (isinstance(c, Mapping) and c.get("ok") is True)]
    problems: list[str] = []
    if not_pass:
        problems.append("TABLE_NOT_PASS: " + ", ".join(not_pass))
    if bad_checks:
        problems.append("INTERNAL_CHECK_FAILED: " + ", ".join(bad_checks))
    if problems:
        return _fail(code, "; ".join(problems))
    deleted = [str(t.get("dwh_table")) for t in tables if t.get("status") == "SOURCE_DELETED"]
    note = f" (cảnh báo SOURCE_DELETED: {', '.join(deleted)})" if deleted else ""
    return _pass(code, f"{len(tables) - len(deleted)} bảng PASS, {len(checks)} DWH_Internal_Check đạt{note}")


def _check_analytics_recon(p4_recon: Mapping[str, Any] | None) -> PromotionCheck:
    code = "PC_ANALYTICS_RECON"
    if p4_recon is None:
        return _fail(code, "FILE_MISSING: chạy dwh_analytics reconcile")
    if not isinstance(p4_recon, Mapping):
        return _fail(code, "FILE_INVALID")
    views = p4_recon.get("views")
    if not isinstance(views, list) or not views:
        return _fail(code, "FILE_INVALID: không có view")
    bad: list[str] = []
    for v in views:
        if not isinstance(v, Mapping):
            return _fail(code, "FILE_INVALID: view sai khung")
        if v.get("status") != "MATCHED":
            bad.append(f"{v.get('view')} {v.get('status')}")
    if bad:
        return _fail(code, "VIEW_NOT_MATCHED: " + ", ".join(bad))
    if "status" in p4_recon and p4_recon.get("status") != "MATCHED":
        return _fail(code, f"STATUS {p4_recon.get('status')}")
    return _pass(code, f"{len(views)} view MATCHED")


def check_evidence(
    history: Sequence[Mapping[str, Any]],
    source_recon: Mapping[str, Any] | None,
    p4_recon: Mapping[str, Any] | None,
    now: datetime,
    max_age_days: float | None,
) -> list[PromotionCheck]:
    """``PC_CHAIN_EVIDENCE``, ``PC_SOURCE_RECON``, ``PC_ANALYTICS_RECON`` (thuần).

    ``max_age_days`` là ``None`` khi Health_Thresholds không hợp lệ (``PC_CHAIN_EVIDENCE`` ``FAIL``).
    """
    return [
        _check_chain(history, now, max_age_days),
        _check_source_recon(source_recon),
        _check_analytics_recon(p4_recon),
    ]


# ---------------------------------------------------------------------------
# PC_CHECKLIST (thuần)
# ---------------------------------------------------------------------------


def _normalize_heading(text: str) -> str:
    return " ".join(_HEADING_NUMBER_RE.sub("", text.strip()).split()).casefold()


def checklist_headings(text: str) -> list[str]:
    """Tiêu đề Markdown (``#``..``######``) ngoài khối code, đã bỏ số thứ tự và chuẩn hóa (thuần)."""
    out: list[str] = []
    in_fence = False
    for raw in text.lstrip("\ufeff").splitlines():
        line = raw.rstrip()
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = _HEADING_RE.match(line)
        if m:
            out.append(_normalize_heading(m.group(1)))
    return out


def check_checklist(text: str | None) -> PromotionCheck:
    """Promotion_Checklist có đủ ``REQUIRED_CHECKLIST_HEADINGS`` (thuần)."""
    code = "PC_CHECKLIST"
    if text is None:
        return _fail(code, "FILE_MISSING")
    present = set(checklist_headings(text))
    missing = [h for h in REQUIRED_CHECKLIST_HEADINGS if _normalize_heading(h) not in present]
    if missing:
        return _fail(code, "HEADING_MISSING: " + "; ".join(missing))
    return _pass(code, f"đủ {len(REQUIRED_CHECKLIST_HEADINGS)} mục bắt buộc")


# ---------------------------------------------------------------------------
# Đọc file cục bộ
# ---------------------------------------------------------------------------


def _read_json(path: Path) -> Any | None:
    """JSON của ``path``; ``None`` khi thiếu; JSON hỏng → ``[]`` (không phải Mapping, kiểm tra báo không hợp lệ)."""
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return []  # không phải Mapping → các kiểm tra báo FILE_INVALID/MARKER_INVALID


def _read_text(path: Path) -> str | None:
    try:
        return Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def read_max_evidence_age_days(path: Path) -> float | None:
    """``promotion.max_evidence_age_days`` của Health_Thresholds.

    File chưa có → ``DEFAULT_MAX_EVIDENCE_AGE_DAYS``; file hoặc giá trị không hợp lệ → ``None``.
    """
    data = _read_json(path)
    if data is None:
        return DEFAULT_MAX_EVIDENCE_AGE_DAYS
    if not isinstance(data, Mapping):
        return None
    promo = data.get("promotion", {})
    if not isinstance(promo, Mapping):
        return None
    value = promo.get("max_evidence_age_days", DEFAULT_MAX_EVIDENCE_AGE_DAYS)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    if not math.isfinite(value) or value <= 0:
        return None
    return value


# ---------------------------------------------------------------------------
# run_promotion_check
# ---------------------------------------------------------------------------


class SnapshotMissing(RuntimeError):
    """Phase1_Snapshot không có; hygiene Phase 2/3 cần snapshot để có tên nguồn."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class PromotionDeps:
    """I/O của Promotion_Check, thay được trong test. Không có trường nào mở kết nối database.

    ``environment_check``, ``current_fingerprint``, ``migration_check`` và ``hygiene_runners`` để
    ``None`` thì dùng bản thật (Env_Guard chỉ đọc + Env_Marker của ``ENVIRONMENT_ROOTS``, ``git
    ls-files`` qua ``GitRunner``, đọc Migration_Set từ đĩa, ``run_hygiene`` từng phase ở chế độ không
    append).
    """

    repo_root: Path = REPO_ROOT
    marker_path: Path = TEST_RESULTS_PATH
    history_path: Path = HISTORY_PATH
    source_recon_path: Path = SOURCE_RECON_PATH
    p4_recon_path: Path = PHASE4_RECONCILIATION_PATH
    checklist_path: Path = PROMOTION_CHECKLIST_PATH
    thresholds_path: Path = HEALTH_THRESHOLDS_PATH
    output_path: Path = PROMOTION_CHECK_PATH
    migrations_dir: Path = MIGRATIONS_DIR
    view_manifest_path: Path = VIEW_MANIFEST_PATH
    schema_manifest_path: Path = MANIFEST_PATH
    snapshot_path: Path = SNAPSHOT_PATH
    env_path: Path = ENV_PATH
    env_resolution: Any = ENV_RESOLUTION
    ops_local_dir: Path = OPS_LOCAL_DIR
    warehouse_local_dir: Path = WAREHOUSE_LOCAL_DIR
    persistent_dwh_dir: Path = PERSISTENT_DWH_DIR
    environment_check: Callable[[], PromotionCheck] | None = None
    current_fingerprint: Callable[[], str] | None = None
    migration_check: Callable[[], PromotionCheck] | None = None
    hygiene_runners: Mapping[str, Callable[[], Any]] | None = None
    now: Callable[[], datetime] = _utc_now
    log: Callable[[str], None] = field(default=print)


def _reused() -> Any:
    from .reuse import reused  # noqa: PLC0415

    return reused()


def _marker_owner(env_mod: Any, root: Path) -> str | None:
    """Environment_Name trong Env_Marker của ``root`` (chỉ đọc); ``None`` khi vắng."""
    state = env_mod.read_root_state(Path(root))
    if state.marker is None:
        return None
    if not state.marker.is_regular_file:
        return MARKER_INVALID_OWNER
    return env_mod.parse_marker(state.marker.content) or MARKER_INVALID_OWNER


def _real_environment_check(deps: PromotionDeps) -> Callable[[], PromotionCheck]:
    def run() -> PromotionCheck:
        env_mod = _paths.environment
        resolution = deps.env_resolution
        roots = {
            "ops_local": Path(deps.ops_local_dir),
            "warehouse_local": Path(deps.warehouse_local_dir),
            "persistent_dwh": Path(deps.persistent_dwh_dir),
        }
        if getattr(resolution, "error", None) is not None or getattr(resolution, "environment", None) is None:
            return check_environment(resolution, None, {})
        # Env_Guard chỉ kiểm: mọi root ở roots_to_read nên không ghi marker nào.
        guard = env_mod.run_guard(resolution, (), tuple(roots[r] for r in ENVIRONMENT_ROOTS))
        owners = {name: _marker_owner(env_mod, root) for name, root in roots.items()}
        return check_environment(resolution, guard, owners)

    return run


def _real_fingerprint(deps: PromotionDeps) -> Callable[[], str]:
    def run() -> str:
        from .fingerprint import committable_entries, fingerprint  # noqa: PLC0415

        r = _reused()
        root = Path(deps.repo_root)
        return fingerprint(committable_entries(root, r.GitRunner(root)))

    return run


def _real_migration_check(deps: PromotionDeps) -> Callable[[], PromotionCheck]:
    def run() -> PromotionCheck:
        r = _reused()
        mset = r.load_migration_set(Path(deps.migrations_dir))
        files = [(f.name, f.sql) for f in mset.files]
        vm = r.load_view_manifest(Path(deps.view_manifest_path))
        schema_manifest = json.loads(Path(deps.schema_manifest_path).read_text(encoding="utf-8"))
        return check_migrations(
            files,
            r.lint,
            r.lint_views,
            vm,
            r.dwh_tables_from_manifest(schema_manifest),
            violations=mset.violations,
            view_migration_name=getattr(vm, "migration", None),
        )

    return run


def _real_hygiene_runners(deps: PromotionDeps) -> dict[str, Callable[[], Any]]:
    root = Path(deps.repo_root)
    env_path = Path(deps.env_path)

    def snapshot(required: bool) -> Any:
        data = _read_json(Path(deps.snapshot_path))
        if data is None or not isinstance(data, Mapping):
            if required:
                raise SnapshotMissing("SNAPSHOT_MISSING")
            return None
        return data

    def p2() -> Any:
        r = _reused()
        return r.run_hygiene_p2(
            root, snapshot(True), r.load_phase1_modules(), git=r.GitRunner(root), env_path=env_path
        )

    def p3() -> Any:
        r = _reused()
        # Phase 3 run_hygiene chỉ quét (phần append nằm ở lệnh CLI riêng của Phase 3).
        return r.run_hygiene_p3(root, snapshot(True), env_path, r.GitRunner(root))

    def p4() -> Any:
        r = _reused()
        return r.run_hygiene_p4(root, snapshot(False), env_path, r.GitRunner(root), apply_append=False)

    def p5() -> Any:
        from .hygiene_p5 import run_hygiene  # noqa: PLC0415

        r = _reused()
        return run_hygiene(root, snapshot(False), env_path, r.GitRunner(root), apply_append=False, reused=r)

    return {"PC_HYGIENE_P2": p2, "PC_HYGIENE_P3": p3, "PC_HYGIENE_P4": p4, "PC_HYGIENE_P5": p5}


def _guarded(code: str, fn: Callable[[], PromotionCheck]) -> PromotionCheck:
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001 - lỗi một kiểm tra chỉ làm kiểm tra đó FAIL
        return _fail(code, f"ERROR {type(exc).__name__}")


def promotion_payload(
    generated_at: str, checks: Sequence[PromotionCheck], environment: str | None = None
) -> dict[str, Any]:
    """Nội dung Promotion_Check_File (thuần); ``environment`` là Active_Environment (``None`` khi chưa xác định)."""
    ready = bool(checks) and all(c.passed for c in checks)
    return {
        "environment": environment,
        "generated_at": generated_at,
        "status": "READY" if ready else "NOT_READY",
        "checks": [{"code": c.code, "status": c.status, "reason": c.reason} for c in checks],
    }


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=True)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def run_promotion_check(deps: PromotionDeps | None = None) -> int:
    """Chạy mọi kiểm tra, ghi Promotion_Check_File, trả 0 (sẵn sàng) hoặc 11 (Req 12.3–12.5).

    Không mở kết nối database (Req 12.4): chỉ đọc file cục bộ, lệnh git chỉ đọc và hàm lint/hygiene.
    """
    from .history import read_history  # noqa: PLC0415

    d = deps if deps is not None else PromotionDeps()
    fp_fn = d.current_fingerprint or _real_fingerprint(d)
    mig_fn = d.migration_check or _real_migration_check(d)
    hygiene = dict(d.hygiene_runners) if d.hygiene_runners is not None else _real_hygiene_runners(d)
    env_fn = d.environment_check or _real_environment_check(d)

    checks: list[PromotionCheck] = [_guarded("PC_ENVIRONMENT", env_fn)]

    def tests() -> PromotionCheck:
        marker = _read_json(Path(d.marker_path))
        try:
            fp = fp_fn()
        except Exception as exc:  # noqa: BLE001
            return _fail("PC_TESTS", f"FINGERPRINT_FAILED {getattr(exc, 'code', type(exc).__name__)}")
        return check_tests(marker, fp)

    checks.append(_guarded("PC_TESTS", tests))
    checks.append(_guarded("PC_MIGRATIONS", mig_fn))
    for code in HYGIENE_CODES:
        runner = hygiene.get(code)
        if runner is None:
            checks.append(_fail(code, "NOT_CONFIGURED"))
            continue
        checks.append(_guarded(code, lambda c=code, r=runner: hygiene_check(c, r())))

    def evidence() -> list[PromotionCheck]:
        records, _skipped = read_history(Path(d.history_path))
        return check_evidence(
            records,
            _read_json(Path(d.source_recon_path)),
            _read_json(Path(d.p4_recon_path)),
            d.now(),
            read_max_evidence_age_days(Path(d.thresholds_path)),
        )

    try:
        checks.extend(evidence())
    except Exception as exc:  # noqa: BLE001
        reason = f"ERROR {type(exc).__name__}"
        checks.extend(_fail(c, reason) for c in ("PC_CHAIN_EVIDENCE", "PC_SOURCE_RECON", "PC_ANALYTICS_RECON"))
    checks.append(_guarded("PC_CHECKLIST", lambda: check_checklist(_read_text(Path(d.checklist_path)))))

    payload = promotion_payload(
        d.now().isoformat(timespec="seconds"),
        checks,
        getattr(d.env_resolution, "environment", None),
    )
    _write_json(Path(d.output_path), payload)
    for c in checks:
        d.log(f"promotion-check: {c.code} {c.status}" + (f" - {c.reason}" if c.reason else ""))
    d.log(f"promotion-check: {payload['status']}")
    return EXIT_OK if payload["status"] == "READY" else EXIT_NOT_READY
