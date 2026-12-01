"""Health_Checker: trạng thái Persistent_DWH, độ tươi Job_Run, watermark, chất lượng dữ liệu, dung lượng
(Req 11; design mục 13, D15).

- ``parse_thresholds`` và ``evaluate_health`` là hàm thuần (đối tượng của Property 10).
- ``collect`` làm I/O: ghi trạng thái Persistent_DWH **trước** khi kiểm (``status()`` không khởi chạy),
  rồi khởi chạy/dùng lại Persistent_DWH qua ``dwh_session.dwh_read_only`` (Phase 4 ``open_target`` có
  xử lý ``START_TIMEOUT``) và đọc ``etl.etl_job_log``, ``etl.etl_watermark``, ``etl.data_quality_log``
  trong phiên ``transaction_read_only = on``. Không có câu lệnh ghi nào.
- ``run_health``: ``refuse_external`` trước mọi việc (mã 3), thu thập, đánh giá, ghi Health_File
  ``ops/local/health.json``; mã thoát 0 (không ``FAIL``), 8 (có ``FAIL``), 7 (Persistent_DWH không khởi
  chạy được; kết quả dung lượng vẫn được ghi), 3 (bị từ chối).

Khi Persistent_DWH không dùng được (``dwh_started = False`` hoặc đọc lỗi), các kiểm tra dựa trên dữ
liệu ``etl.*`` không được tính (không có quan sát); ``H_DWH_STATE`` là ``FAIL`` và các kiểm tra dung
lượng vẫn có mặt.

Tên bảng nguồn logic (``etl.etl_watermark.table_name``) chỉ xuất hiện trong Health_File
(Local_Only_Artifact), không có trong file Committable này.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import shutil
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from .exit_codes import EXIT_DWH_UNAVAILABLE, EXIT_GUARD, EXIT_HEALTH, EXIT_OK
from .masking_ops import mask_output
from .models import Watermark
from .paths import (
    ANALYSIS_PATH,
    HEALTH_PATH,
    HEALTH_THRESHOLDS_PATH,
    OPS_LOCAL_DIR,
    PERSISTENT_DWH_DIR,
    REPO_ROOT,
    SNAPSHOT_PATH,
    SOURCE_MAPPING_PATH,
)

__all__ = [
    "H_DQ",
    "H_DWH_DIR_SIZE",
    "H_DWH_STATE",
    "H_FREE_DISK",
    "H_LAST_JOB_STATUS",
    "H_LAST_SUCCESS_AGE",
    "H_OPS_LOCAL_SIZE",
    "H_WATERMARK_LAG",
    "H_WATERMARK_PRESENT",
    "HealthCheck",
    "HealthDeps",
    "HealthObservations",
    "HealthThresholds",
    "collect",
    "dir_size_bytes",
    "evaluate_health",
    "health_exit_code",
    "health_to_dict",
    "overall_severity",
    "parse_thresholds",
    "run_health",
]

THRESHOLDS_FORMAT = "dwh-ops-health-thresholds"
THRESHOLDS_VERSION = 1

H_DWH_STATE = "H_DWH_STATE"
H_LAST_SUCCESS_AGE = "H_LAST_SUCCESS_AGE"
H_LAST_JOB_STATUS = "H_LAST_JOB_STATUS"
H_WATERMARK_PRESENT = "H_WATERMARK_PRESENT"
H_WATERMARK_LAG = "H_WATERMARK_LAG"
H_DQ = "H_DQ"
H_DWH_DIR_SIZE = "H_DWH_DIR_SIZE"
H_OPS_LOCAL_SIZE = "H_OPS_LOCAL_SIZE"
H_FREE_DISK = "H_FREE_DISK"

Severity = Literal["OK", "WARN", "FAIL"]
_RANK: Mapping[str, int] = {"OK": 0, "WARN": 1, "FAIL": 2}
_DWH_STATES = ("RUNNING", "STOPPED", "UNKNOWN")
_MB = 1024 * 1024
_GB = 1024 * 1024 * 1024


# ---------------------------------------------------------------------------
# Kiểu dữ liệu
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HealthThresholds:
    """Health_Thresholds (``ops/health_thresholds.json``).

    Cặp ``(warn, fail)``: ``dwh_dir_mb``/``ops_local_mb`` tính bằng MiB (lớn hơn là xấu, ``warn ≤ fail``);
    ``free_disk_gb`` tính bằng GiB (nhỏ hơn là xấu, ``warn ≥ fail``).
    """

    max_success_age_hours: float
    stale_running_hours: float
    max_watermark_lag_hours: float | None
    dq_warn_per_job: Mapping[str, int]
    dwh_dir_mb: tuple[float, float]
    ops_local_mb: tuple[float, float]
    free_disk_gb: tuple[float, float]
    max_evidence_age_days: float

    def dq_threshold(self, rule_code: str) -> int:
        """Ngưỡng của ``rule_code``; ``rule_code`` không khai báo dùng ngưỡng 0."""
        return int(self.dq_warn_per_job.get(rule_code, 0))


@dataclass(frozen=True)
class HealthObservations:
    """Quan sát của một lần ``health``.

    - ``dwh_state_before``: ``RUNNING``/``STOPPED``/``UNKNOWN`` trước khi khởi chạy.
    - ``dwh_started``: Persistent_DWH đã chạy và phiên read-only đã mở.
    - ``last_success_end``: ``end_time`` của Job_Run ``SUCCEEDED`` gần nhất (``None`` khi không có).
    - ``last_job``: ``(status, start_time)`` của Job_Run gần nhất theo ``start_time``.
    - ``expected_tables``: ``TablePlan.logical`` của Extract_Plan.
    - ``watermarks``: theo ``table_name``.
    - ``dq_last_success``: số dòng ``etl.data_quality_log`` theo ``rule_code`` của Job_Run ``SUCCEEDED``
      gần nhất (cộng mọi bảng).
    - ``dwh_error``: lý do ngắn (đã che) khi không khởi chạy được hoặc đọc lỗi.
    - ``plan_error``: tên lỗi khi không dựng được Extract_Plan (mọi bảng kỳ vọng coi như không kiểm được).
    """

    dwh_state_before: str
    dwh_started: bool
    last_success_end: datetime | None
    last_job: tuple[str, datetime] | None
    expected_tables: tuple[str, ...]
    watermarks: Mapping[str, Watermark]
    dq_last_success: Mapping[str, int]
    dwh_dir_bytes: int
    ops_local_bytes: int
    free_disk_bytes: int
    dwh_error: str | None = None
    plan_error: str | None = None


@dataclass(frozen=True)
class HealthCheck:
    """Một kiểm tra: mã ``H_*``, mức nghiêm trọng, giá trị quan sát, ngưỡng; ``subject`` là bảng hoặc
    ``rule_code`` khi kiểm tra theo từng đối tượng."""

    code: str
    severity: Severity
    observed: str
    threshold: str
    subject: str | None = None


# ---------------------------------------------------------------------------
# Health_Thresholds
# ---------------------------------------------------------------------------


def _number(raw: Any, where: str, *, allow_null: bool = False) -> float | None:
    if raw is None and allow_null:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw) or raw < 0:
        raise ValueError(f"Health_Thresholds: {where} phải là số không âm")
    return float(raw)


def _pair(raw: Any, where: str, *, lower_is_worse: bool) -> tuple[float, float]:
    if not isinstance(raw, Mapping):
        raise ValueError(f"Health_Thresholds: {where} phải có warn và fail")
    warn = _number(raw.get("warn"), f"{where}.warn")
    fail = _number(raw.get("fail"), f"{where}.fail")
    assert warn is not None and fail is not None
    if (lower_is_worse and warn < fail) or (not lower_is_worse and warn > fail):
        raise ValueError(f"Health_Thresholds: {where} có warn và fail sai thứ tự")
    return warn, fail


def parse_thresholds(text: str) -> HealthThresholds:
    """Đọc và kiểm Health_Thresholds (thuần); ``ValueError`` khi JSON hay khung sai."""
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Health_Thresholds: JSON sai ({exc.msg})") from None
    if not isinstance(raw, Mapping):
        raise ValueError("Health_Thresholds: gốc phải là object")
    if raw.get("format") != THRESHOLDS_FORMAT or raw.get("version") != THRESHOLDS_VERSION:
        raise ValueError("Health_Thresholds: format/version không hỗ trợ")
    dq_raw = raw.get("dq_warn_per_job")
    if not isinstance(dq_raw, Mapping):
        raise ValueError("Health_Thresholds: dq_warn_per_job phải là object")
    dq: dict[str, int] = {}
    for rule, value in dq_raw.items():
        if not isinstance(rule, str) or not rule or isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("Health_Thresholds: dq_warn_per_job chỉ gồm rule_code -> số nguyên không âm")
        dq[rule] = value
    promotion = raw.get("promotion")
    if not isinstance(promotion, Mapping):
        raise ValueError("Health_Thresholds: promotion phải là object")
    return HealthThresholds(
        max_success_age_hours=_number(raw.get("max_success_age_hours"), "max_success_age_hours"),  # type: ignore[arg-type]
        stale_running_hours=_number(raw.get("stale_running_hours"), "stale_running_hours"),  # type: ignore[arg-type]
        max_watermark_lag_hours=_number(
            raw.get("max_watermark_lag_hours"), "max_watermark_lag_hours", allow_null=True
        ),
        dq_warn_per_job=dq,
        dwh_dir_mb=_pair(raw.get("dwh_dir_mb"), "dwh_dir_mb", lower_is_worse=False),
        ops_local_mb=_pair(raw.get("ops_local_mb"), "ops_local_mb", lower_is_worse=False),
        free_disk_gb=_pair(raw.get("free_disk_gb"), "free_disk_gb", lower_is_worse=True),
        max_evidence_age_days=_number(promotion.get("max_evidence_age_days"), "promotion.max_evidence_age_days"),  # type: ignore[arg-type]
    )


# ---------------------------------------------------------------------------
# evaluate_health (thuần)
# ---------------------------------------------------------------------------


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _hours_since(then: datetime, now: datetime) -> float:
    return (_utc(now) - _utc(then)).total_seconds() / 3600.0


def _fmt(value: float) -> str:
    return f"{value:.2f}"


def _parse_timestamp(text: str | None) -> datetime | None:
    if text is None:
        return None
    try:
        return datetime.fromisoformat(str(text).strip().replace(" ", "T", 1))
    except ValueError:
        return None


def _above(value: float, warn: float, fail: float) -> Severity:
    if value > fail:
        return "FAIL"
    if value > warn:
        return "WARN"
    return "OK"


def _below(value: float, warn: float, fail: float) -> Severity:
    if value < fail:
        return "FAIL"
    if value < warn:
        return "WARN"
    return "OK"


def _size_checks(obs: HealthObservations, th: HealthThresholds) -> list[HealthCheck]:
    dwh_mb = obs.dwh_dir_bytes / _MB
    ops_mb = obs.ops_local_bytes / _MB
    free_gb = obs.free_disk_bytes / _GB
    return [
        HealthCheck(
            H_DWH_DIR_SIZE,
            _above(dwh_mb, *th.dwh_dir_mb),
            f"{_fmt(dwh_mb)} MB",
            f"warn > {_fmt(th.dwh_dir_mb[0])} MB, fail > {_fmt(th.dwh_dir_mb[1])} MB",
        ),
        HealthCheck(
            H_OPS_LOCAL_SIZE,
            _above(ops_mb, *th.ops_local_mb),
            f"{_fmt(ops_mb)} MB",
            f"warn > {_fmt(th.ops_local_mb[0])} MB, fail > {_fmt(th.ops_local_mb[1])} MB",
        ),
        HealthCheck(
            H_FREE_DISK,
            _below(free_gb, *th.free_disk_gb),
            f"{_fmt(free_gb)} GB",
            f"warn < {_fmt(th.free_disk_gb[0])} GB, fail < {_fmt(th.free_disk_gb[1])} GB",
        ),
    ]


def _data_checks(obs: HealthObservations, th: HealthThresholds, now: datetime) -> list[HealthCheck]:
    checks: list[HealthCheck] = []

    # Req 11.2: tuổi Job_Run SUCCEEDED gần nhất
    age_th = f"<= {_fmt(th.max_success_age_hours)} h"
    if obs.last_success_end is None:
        checks.append(HealthCheck(H_LAST_SUCCESS_AGE, "FAIL", "NONE", age_th))
    else:
        age = _hours_since(obs.last_success_end, now)
        sev: Severity = "FAIL" if age > th.max_success_age_hours else "OK"
        checks.append(HealthCheck(H_LAST_SUCCESS_AGE, sev, f"{_fmt(age)} h", age_th))

    # Req 11.3: Job_Run gần nhất FAILED hoặc RUNNING quá lâu
    run_th = f"status != FAILED; RUNNING <= {_fmt(th.stale_running_hours)} h"
    if obs.last_job is None:
        checks.append(HealthCheck(H_LAST_JOB_STATUS, "OK", "NONE", run_th))
    else:
        status, started = obs.last_job
        status_u = str(status).upper()
        if status_u == "FAILED":
            checks.append(HealthCheck(H_LAST_JOB_STATUS, "WARN", "FAILED", run_th))
        elif status_u == "RUNNING":
            running_h = _hours_since(started, now)
            sev = "WARN" if running_h > th.stale_running_hours else "OK"
            checks.append(HealthCheck(H_LAST_JOB_STATUS, sev, f"RUNNING {_fmt(running_h)} h", run_th))
        else:
            checks.append(HealthCheck(H_LAST_JOB_STATUS, "OK", status_u, run_th))

    # Req 11.4: watermark có mặt cho mỗi bảng của Extract_Plan
    if obs.plan_error is not None:
        checks.append(
            HealthCheck(H_WATERMARK_PRESENT, "FAIL", f"EXTRACT_PLAN_UNAVAILABLE {obs.plan_error}", "present")
        )
    for table in sorted(dict.fromkeys(obs.expected_tables)):
        wm = obs.watermarks.get(table)
        if wm is None:
            checks.append(HealthCheck(H_WATERMARK_PRESENT, "FAIL", "MISSING", "present", table))
            continue
        checks.append(HealthCheck(H_WATERMARK_PRESENT, "OK", "PRESENT", "present", table))
        # Req 11.5: độ trễ watermark TIMESTAMP (chỉ khi ngưỡng khác null)
        if th.max_watermark_lag_hours is None or str(wm.wm_type).upper() != "TIMESTAMP":
            continue
        lag_th = f"<= {_fmt(th.max_watermark_lag_hours)} h"
        value = _parse_timestamp(wm.value)
        if value is None:
            checks.append(HealthCheck(H_WATERMARK_LAG, "WARN", "UNPARSEABLE", lag_th, table))
            continue
        lag = _hours_since(value, now)
        sev = "WARN" if lag > th.max_watermark_lag_hours else "OK"
        checks.append(HealthCheck(H_WATERMARK_LAG, sev, f"{_fmt(lag)} h", lag_th, table))

    # Req 11.6: data_quality_log theo rule_code của Job_Run SUCCEEDED gần nhất
    for rule in sorted(set(obs.dq_last_success) | set(th.dq_warn_per_job)):
        count = int(obs.dq_last_success.get(rule, 0))
        limit = th.dq_threshold(rule)
        sev = "WARN" if count > limit else "OK"
        checks.append(HealthCheck(H_DQ, sev, str(count), f"<= {limit}", rule))
    return checks


def evaluate_health(obs: HealthObservations, th: HealthThresholds, now: datetime) -> list[HealthCheck]:
    """Mọi kiểm tra ``H_*`` của quan sát ``obs`` theo ngưỡng ``th`` tại thời điểm ``now`` (thuần).

    Thứ tự: ``H_DWH_STATE``, các kiểm tra dữ liệu (chỉ khi Persistent_DWH dùng được), rồi dung lượng.
    """
    usable = obs.dwh_started and obs.dwh_error is None
    state_obs = f"before={obs.dwh_state_before}; after={'RUNNING' if obs.dwh_started else 'UNAVAILABLE'}"
    if obs.dwh_error:
        state_obs += f"; {obs.dwh_error}"
    checks = [HealthCheck(H_DWH_STATE, "OK" if usable else "FAIL", state_obs, "RUNNING, read-only")]
    if usable:
        checks += _data_checks(obs, th, now)
    checks += _size_checks(obs, th)
    return checks


def overall_severity(checks: Sequence[HealthCheck]) -> Severity:
    """Mức nghiêm trọng cao nhất (``OK`` khi rỗng)."""
    worst: Severity = "OK"
    for c in checks:
        if _RANK[c.severity] > _RANK[worst]:
            worst = c.severity
    return worst


def health_exit_code(checks: Sequence[HealthCheck], *, dwh_started: bool) -> int:
    """7 khi Persistent_DWH không khởi chạy được; 8 khi có ``FAIL``; 0 trong trường hợp còn lại (thuần)."""
    if not dwh_started:
        return EXIT_DWH_UNAVAILABLE
    return EXIT_HEALTH if any(c.severity == "FAIL" for c in checks) else EXIT_OK


def health_to_dict(
    obs: HealthObservations,
    checks: Sequence[HealthCheck],
    *,
    generated_at: str,
    exit_code: int,
    secrets: Sequence[str] = (),
) -> dict[str, Any]:
    """Nội dung Health_File (khung ``ops_report.render_ops_report`` đọc); chuỗi đã qua ``mask_output``."""

    def m(text: str | None) -> str | None:
        return None if text is None else mask_output(text, [s for s in secrets if s])

    return {
        "generated_at": generated_at,
        "overall": overall_severity(checks),
        "exit_code": exit_code,
        "dwh_state_before": obs.dwh_state_before,
        "checks": [
            {
                "code": c.code,
                "severity": c.severity,
                "observed": m(c.observed),
                "threshold": m(c.threshold),
                "subject": m(c.subject),
            }
            for c in checks
        ],
    }


# ---------------------------------------------------------------------------
# I/O
# ---------------------------------------------------------------------------


def _is_link(entry: os.DirEntry) -> bool:
    if entry.is_symlink():
        return True
    is_junction = getattr(entry, "is_junction", None)
    if is_junction is not None:
        with contextlib.suppress(OSError):
            return bool(is_junction())
    return False


def dir_size_bytes(path: Path) -> int:
    """Tổng kích thước file dưới ``path`` (``os.scandir`` đệ quy); không theo symlink hay junction.

    Thư mục không tồn tại → 0. Mục không đọc được (đang bị xóa, không có quyền) bị bỏ qua.
    """
    total = 0
    stack = [Path(path)]
    while stack:
        current = stack.pop()
        try:
            it = os.scandir(current)
        except OSError:
            continue
        with it:
            for entry in it:
                try:
                    if _is_link(entry):
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_size
                except OSError:
                    continue
    return total


def _default_reused() -> Any:
    from .reuse import reused  # import trễ

    return reused()


def _recon_dwh(name: str) -> Callable[..., Any]:
    """Hàm đọc DWH của ``recon_dwh`` (import trễ theo tên design)."""

    def call(*args: Any, **kwargs: Any) -> Any:
        from . import recon_dwh

        return getattr(recon_dwh, name)(*args, **kwargs)

    return call


def _default_plan_tables() -> tuple[str, ...]:
    r = _default_reused()
    snapshot, mapping, analysis = r.load_plan_inputs(SNAPSHOT_PATH, SOURCE_MAPPING_PATH, ANALYSIS_PATH)
    plan = r.build_extract_plan(snapshot, mapping, analysis)
    return tuple(tp.logical for tp in plan.tables)


def _default_write_text(path: Path, text: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


@dataclass
class HealthDeps:
    """Phụ thuộc I/O của Health_Checker; test thay bằng fake.

    ``local_deps`` là ``LocalDwhDeps`` của Phase 4 (``None`` → mặc định, Persistent_DWH thật).
    ``read_*``/``last_*``/``dq_counts`` là hàm đọc của ``recon_dwh`` trên kết nối read-only.
    """

    local_deps: Any | None = None
    reused_ns: Any | None = None
    thresholds_path: Path = HEALTH_THRESHOLDS_PATH
    health_path: Path = HEALTH_PATH
    dwh_dir: Path = PERSISTENT_DWH_DIR
    ops_local_dir: Path = OPS_LOCAL_DIR
    disk_path: Path = REPO_ROOT
    plan_tables: Callable[[], tuple[str, ...]] = _default_plan_tables
    last_succeeded_job: Callable[[Any], Any] = field(default_factory=lambda: _recon_dwh("last_succeeded_job"))
    last_job: Callable[[Any], Any] = field(default_factory=lambda: _recon_dwh("last_job"))
    read_watermarks: Callable[[Any], Mapping[str, Watermark]] = field(
        default_factory=lambda: _recon_dwh("read_watermarks")
    )
    dq_counts: Callable[[Any, int], Mapping[str, Mapping[str, int]]] = field(
        default_factory=lambda: _recon_dwh("dq_counts")
    )
    dir_size: Callable[[Path], int] = dir_size_bytes
    disk_free: Callable[[Path], int] = lambda p: shutil.disk_usage(p).free
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)
    write_text: Callable[[Path, str], None] = _default_write_text
    out: Callable[[str], None] = print

    def r(self) -> Any:
        return self.reused_ns if self.reused_ns is not None else _default_reused()

    def local(self) -> Any:
        if self.local_deps is None:
            self.local_deps = self.r().default_local_deps()
        return self.local_deps

    def secrets(self) -> tuple[str, ...]:
        return tuple(getattr(self.local(), "secrets", ()) or ())


def _state_before(local_deps: Any) -> str:
    """Trạng thái Persistent_DWH trước khi kiểm; ``status()`` không khởi chạy server."""
    try:
        state = str(local_deps.target_factory().status().state).upper()
    except Exception:  # noqa: BLE001 - postmaster.pid đang ghi dở, gói thiếu...
        return "UNKNOWN"
    return state if state in _DWH_STATES else "UNKNOWN"


def _job_id_end(row: Any) -> tuple[Any, datetime | None] | None:
    """``last_succeeded_job`` → ``(job_id, end_time)``."""
    if row is None:
        return None
    if isinstance(row, Mapping):
        return row.get("job_id"), row.get("end_time")
    if hasattr(row, "job_id"):
        return row.job_id, getattr(row, "end_time", None)
    return row[0], row[1]


def _status_start(row: Any) -> tuple[str, datetime] | None:
    """``last_job`` → ``(status, start_time)``; chấp nhận ``(status, start)`` hoặc ``(job_id, status, start)``."""
    if row is None:
        return None
    if isinstance(row, Mapping):
        status, start = row.get("status"), row.get("start_time")
    elif hasattr(row, "status"):
        status, start = row.status, getattr(row, "start_time", None)
    elif len(row) >= 3:
        status, start = row[1], row[2]
    else:
        status, start = row[0], row[1]
    if status is None or not isinstance(start, datetime):
        return None
    return str(status), start


def _sum_by_rule(counts: Mapping[str, Mapping[str, int]]) -> dict[str, int]:
    out: dict[str, int] = {}
    for per_rule in counts.values():
        for rule, n in per_rule.items():
            out[rule] = out.get(rule, 0) + int(n)
    return out


def _reason(exc: BaseException) -> str:
    for attr in ("reason", "cause"):
        value = getattr(exc, attr, None)
        if isinstance(value, str) and value:
            return value
    return type(exc).__name__


def collect(deps: HealthDeps) -> HealthObservations:
    """Thu thập quan sát. ``Refused`` (đích External, không loopback, không read-only) được raise lại;
    ``DwhStartFailed`` và lỗi đọc được ghi vào ``dwh_error``."""
    from .dwh_session import close_quietly, dwh_read_only

    r = deps.r()
    local = deps.local()
    secrets = deps.secrets()
    state_before = _state_before(local)

    expected: tuple[str, ...] = ()
    plan_error: str | None = None
    try:
        expected = tuple(deps.plan_tables())
    except Exception as exc:  # noqa: BLE001 - thiếu đầu vào, ExtractPlanError...
        plan_error = type(exc).__name__

    started = False
    dwh_error: str | None = None
    last_success_end: datetime | None = None
    last_job: tuple[str, datetime] | None = None
    watermarks: Mapping[str, Watermark] = {}
    dq: dict[str, int] = {}
    conn = None
    try:
        try:
            _target, conn = dwh_read_only(local, reused_ns=r)
            started = True
        except r.DwhStartFailed as exc:
            dwh_error = mask_output(f"DWH_UNAVAILABLE {_reason(exc)}", secrets)
        if started:
            try:
                succeeded = _job_id_end(deps.last_succeeded_job(conn))
                last_job = _status_start(deps.last_job(conn))
                watermarks = dict(deps.read_watermarks(conn))
                if succeeded is not None:
                    job_id, end_time = succeeded
                    last_success_end = end_time if isinstance(end_time, datetime) else None
                    if job_id is not None:
                        dq = _sum_by_rule(deps.dq_counts(conn, int(job_id)))
            except Exception as exc:  # noqa: BLE001 - lỗi PostgreSQL khi đọc etl.*
                dwh_error = f"READ_FAILED {type(exc).__name__}"
    finally:
        close_quietly(conn)

    return HealthObservations(
        dwh_state_before=state_before,
        dwh_started=started,
        last_success_end=last_success_end,
        last_job=last_job,
        expected_tables=expected,
        watermarks=watermarks,
        dq_last_success=dq,
        dwh_dir_bytes=deps.dir_size(deps.dwh_dir),
        ops_local_bytes=deps.dir_size(deps.ops_local_dir),
        free_disk_bytes=int(deps.disk_free(deps.disk_path)),
        dwh_error=dwh_error,
        plan_error=plan_error,
    )


def _disk_only(deps: HealthDeps, state_before: str, dwh_error: str) -> HealthObservations:
    return HealthObservations(
        dwh_state_before=state_before,
        dwh_started=False,
        last_success_end=None,
        last_job=None,
        expected_tables=(),
        watermarks={},
        dq_last_success={},
        dwh_dir_bytes=deps.dir_size(deps.dwh_dir),
        ops_local_bytes=deps.dir_size(deps.ops_local_dir),
        free_disk_bytes=int(deps.disk_free(deps.disk_path)),
        dwh_error=dwh_error,
    )


def run_health(deps: HealthDeps | None = None) -> int:
    """Lệnh ``health``: 0 / 8 (có ``FAIL``) / 7 (Persistent_DWH không khởi chạy được) / 3 (bị từ chối).

    ``DWH_DB_*`` đặt → 3 trước khi tạo target hay mở kết nối, không ghi Health_File. Từ chối muộn hơn
    (``NOT_LOOPBACK``, ``NOT_READ_ONLY``) → 3, Health_File vẫn ghi với ``H_DWH_STATE`` ``FAIL``.
    """
    deps = deps or HealthDeps()
    r = deps.r()
    local = deps.local()
    secrets = deps.secrets()

    def say(text: str) -> None:
        deps.out(mask_output(text, secrets))

    try:
        r.refuse_external(local.load_env())
    except r.Refused as exc:
        say(f"health: REFUSED {_reason(exc)}")
        return EXIT_GUARD

    # Ngưỡng đọc trước khi chạm Persistent_DWH: file sai là lỗi đầu vào.
    th = parse_thresholds(Path(deps.thresholds_path).read_text(encoding="utf-8-sig"))

    refused: str | None = None
    try:
        obs = collect(deps)
    except r.Refused as exc:
        refused = _reason(exc)
        obs = _disk_only(deps, "UNKNOWN", mask_output(f"REFUSED {refused}", secrets))

    now = deps.now()
    checks = evaluate_health(obs, th, now)
    code = EXIT_GUARD if refused is not None else health_exit_code(checks, dwh_started=obs.dwh_started)
    payload = health_to_dict(
        obs, checks, generated_at=_utc(now).isoformat(timespec="seconds"), exit_code=code, secrets=secrets
    )
    deps.write_text(deps.health_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    counts = {sev: sum(1 for c in checks if c.severity == sev) for sev in ("OK", "WARN", "FAIL")}
    say(
        f"health: {payload['overall']} (OK {counts['OK']}, WARN {counts['WARN']}, FAIL {counts['FAIL']})"
        f" exit {code}"
    )
    return code
