"""CLI của Ops_Tool (``python -B -m dwh_ops <lệnh>``; design mục 18).

Lệnh: ``env``, ``plan``, ``run``, ``dwh-ensure``, ``reconcile-source``, ``health``, ``scheduler``,
``test-all``, ``promotion-check``, ``guide``, ``hygiene``, ``report``, ``checkpoint``.

Env_Guard (dwh-env-config Req 7): mọi lệnh trừ ``env`` chạy Env_Guard trước khi đọc đầu vào, mở kết nối
hay ghi file. ``run --expect-env <tên>`` khác Active_Environment → ``ENV_REFUSED ENV_EXPECTED_MISMATCH``,
mã 3, không chạy Step nào và không ghi file nào. Guard từ chối → một dòng ``ENV_REFUSED <mã>``, mã 3.
Đạt → dòng đầu ``ENVIRONMENT <Env_Label> (branch <nhánh>)``. Lệnh ``env`` chỉ đọc: in Active_Environment,
Current_Branch, tên Env_Secret_File, mỗi Env_Local_Root (đường dẫn tương đối) và trạng thái Env_Marker;
không ghi file, không kết nối. ``run`` đặt ``DWH_ENV_EXPECTED=<env>`` cho mọi tiến trình Step.

Luồng ``run`` (Req 2.6, 1.3, 7, 5, 3, 6):

1. Đọc và kiểm Job_Definition (``parse_job`` + ``validate_job``); vi phạm → in ``step_id:mã:chi tiết``,
   mã 2, Run_History ghi ``INVALID_JOB`` (trừ Dry_Run).
2. ``refuse_external`` (Phase 4) với biến ``DWH_DB_*`` → mã 3, Run_History ghi ``REFUSED`` (trừ Dry_Run).
3. Dry_Run (``--dry-run``, hoặc lệnh ``plan``): in kế hoạch rồi thoát 0; không chạy subprocess, không
   tạo Run_Lock, không ghi Run_History, không ghi ``run.log``, không mở kết nối (Req 7.2).
4. ``resolve_uv`` (thiếu → mã 2 ``UV_NOT_FOUND``) → ``acquire`` Run_Lock (bận → mã 9, Run_History ghi
   ``LOCKED``; khóa cũ được thay và lý do ghi vào ``run.log``) → ``execute_chain`` với ``run_attempt``
   → ``append_history`` → Ops_Report → ``release`` trong ``finally``. Mã 0 khi Chain_Run
   ``SUCCEEDED``, 10 khi ``FAILED``.

Chỉ lệnh ``run`` (không Dry_Run) ghi ``ops/local/run.log`` (ghi đè mỗi lần chạy): các lệnh khác chạy
bên trong chuỗi như Step và output của chúng nằm trong Step_Log, nên không được ghi đè ``run.log`` của
Chain_Run đang chạy. Mọi dòng in ra console và ``run.log`` đi qua ``mask_output``. Ngoại lệ không mong
đợi → in tên lớp ngoại lệ, mã 1, không traceback. ``GitGuardViolation`` → mã 3.

``Deps`` gom mọi I/O (đường dẫn, Env_File, ``uv``, runner, Run_Lock, đồng hồ, lệnh con) để test thay
bằng fake. Module không import ``subprocess``; subprocess chỉ chạy trong ``process_runner``.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from .exit_codes import (
    EXIT_CHAIN,
    EXIT_GUARD,
    EXIT_HYGIENE,
    EXIT_INPUT,
    EXIT_LOCKED,
    EXIT_OK,
    EXIT_OTHER,
    STATUS_FAILED,
    STATUS_SUCCEEDED,
)
from .masking_ops import mask_output, secrets_from_env
from .models import ChainResult, HygieneResult, LockInfo
from .paths import environment as _env_mod
from .paths import (
    ANALYTICS_LOCAL_DIR,
    CHECKPOINT_P5_PATH,
    ENV_PATH,
    ENV_RESOLUTION,
    HEALTH_PATH,
    HISTORY_PATH,
    JOBS_DIR,
    LOCAL_GUIDE_PATH,
    LOCK_PATH,
    OPS_DIR,
    OPS_REPORT_PATH,
    PROMOTION_CHECK_PATH,
    REGISTER_SCRIPT_NAME,
    REPO_ROOT,
    RUN_LOG_PATH,
    RUNS_DIR,
    SCHEDULER_DIR,
    SCHEDULER_XML_NAME,
    SNAPSHOT_PATH,
    SOURCE_RECON_PATH,
    TEST_RESULTS_PATH,
)

__all__ = ["DEFAULT_JOB", "Deps", "MART_APPLY_PATH", "build_parser", "main"]

PROG = "dwh_ops"
DEFAULT_JOB = "daily_chain"
TRIGGERS = ("manual", "scheduler")
# Kết quả ``mart-apply`` của Phase 4 (``counts_after`` = số dòng DWH sau chuỗi), Local_Only.
MART_APPLY_PATH: Path = ANALYTICS_LOCAL_DIR / "mart_apply.json"

HISTORY_INVALID_JOB = "INVALID_JOB"
HISTORY_REFUSED = "REFUSED"
HISTORY_LOCKED = "LOCKED"

_RECON_SUBCOMMAND = "reconcile-source"
_HEALTH_SUBCOMMAND = "health"
_TASK_NS = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"


# ---------------------------------------------------------------------------
# Phụ thuộc I/O
# ---------------------------------------------------------------------------


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _new_run_id(moment: datetime) -> str:
    stamp = moment.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{os.urandom(3).hex()}"


def _default_reused() -> Any:
    from .reuse import reused  # import trễ: --help không cần import Phase 1–4

    return reused()


@dataclass
class Deps:
    """I/O của CLI; mặc định là hệ thống thật, test thay từng trường bằng fake.

    - ``load_dwh_env()``: biến ``DWH_DB_*`` (mặc định ``local_dwh.read_env`` của Phase 4).
    - ``load_secrets()``: giá trị cần che, lấy từ Env_File và biến môi trường trong bộ nhớ.
    - ``run_attempt``: cùng chữ ký ``process_runner.run_attempt``.
    - ``acquire``/``release``/``lock_info``: Run_Lock (``lock.py``).
    - ``cmd_*``: lệnh con nhận hàm in đã che và trả mã thoát; ``None`` → bản thật.
    - ``hygiene_runner(apply_append)``: trả ``HygieneResult``; ``git_runner()``: ``GitRunner`` Phase 1.
    """

    repo_root: Path = REPO_ROOT
    ops_dir: Path = OPS_DIR
    jobs_dir: Path = JOBS_DIR
    env_path: Path = ENV_PATH
    history_path: Path = HISTORY_PATH
    lock_path: Path = LOCK_PATH
    runs_dir: Path = RUNS_DIR
    ops_report_path: Path = OPS_REPORT_PATH
    run_log_path: Path = RUN_LOG_PATH
    source_recon_path: Path = SOURCE_RECON_PATH
    health_path: Path = HEALTH_PATH
    test_results_path: Path = TEST_RESULTS_PATH
    promotion_check_path: Path = PROMOTION_CHECK_PATH
    checkpoint_path: Path = CHECKPOINT_P5_PATH
    scheduler_dir: Path = SCHEDULER_DIR
    local_guide_path: Path = LOCAL_GUIDE_PATH
    snapshot_path: Path = SNAPSHOT_PATH
    mart_apply_path: Path = MART_APPLY_PATH
    reused_ns: Any | None = None
    load_dwh_env: Callable[[], Mapping[str, str]] | None = None
    load_secrets: Callable[[], Sequence[str]] | None = None
    which: Callable[[str], str | None] = shutil.which
    run_attempt: Callable[..., Any] | None = None
    acquire: Callable[..., tuple[bool, str | None]] | None = None
    release: Callable[[Path, str], bool] | None = None
    lock_info: Callable[[str, str], LockInfo] | None = None
    sleep: Callable[[float], None] = time.sleep
    now: Callable[[], datetime] = _utc_now
    today: Callable[[], date] = date.today
    new_run_id: Callable[[datetime], str] = _new_run_id
    cmd_dwh_ensure: Callable[[Callable[[str], None]], int] | None = None
    cmd_reconcile: Callable[[Callable[[str], None]], int] | None = None
    cmd_health: Callable[[Callable[[str], None]], int] | None = None
    cmd_test_all: Callable[[str | None, Callable[[str], None]], int] | None = None
    cmd_promotion: Callable[[Callable[[str], None]], int] | None = None
    hygiene_runner: Callable[[bool], HygieneResult] | None = None
    git_runner: Callable[[], Any] | None = None
    dwh_state: Callable[[], str] | None = None
    env_resolution: Any | None = None
    env_guard: Callable[[Any, Sequence[Path], Sequence[Path]], Any] | None = None
    _secrets: tuple[str, ...] | None = field(default=None, init=False, repr=False)

    def resolution(self) -> Any:
        """Env_Resolution (mặc định ``paths.ENV_RESOLUTION``, tính lúc import với ``os.environ``)."""
        return self.env_resolution if self.env_resolution is not None else ENV_RESOLUTION

    def guard(self, resolution: Any, roots_to_write: Sequence[Path], roots_to_read: Sequence[Path]) -> Any:
        """Env_Guard (mặc định ``environment.run_guard``; Env_Secret_File chỉ đọc trong bộ nhớ)."""
        if self.env_guard is not None:
            return self.env_guard(resolution, tuple(roots_to_write), tuple(roots_to_read))
        return _env_mod.run_guard(resolution, tuple(roots_to_write), tuple(roots_to_read))

    def r(self) -> Any:
        if self.reused_ns is None:
            self.reused_ns = _default_reused()
        return self.reused_ns

    def secrets(self) -> tuple[str, ...]:
        """Giá trị cần che (tính một lần). Lỗi đọc Env_File → chỉ dùng biến môi trường."""
        if self._secrets is None:
            if self.load_secrets is not None:
                values = tuple(s for s in self.load_secrets() if s)
            else:
                values = self._default_secrets()
            self._secrets = values
        return self._secrets

    def _default_secrets(self) -> tuple[str, ...]:
        env: dict[str, str] = {}
        try:
            if Path(self.env_path).is_file():
                env.update(self.r().parse_env_file(Path(self.env_path).read_text(encoding="utf-8-sig")))
        except Exception:  # noqa: BLE001 - Env_File hỏng không được làm lộ nội dung
            env = {}
        env.update({k: v for k, v in os.environ.items() if isinstance(v, str)})
        return secrets_from_env(env)

    def dwh_env(self) -> Mapping[str, str]:
        if self.load_dwh_env is not None:
            return self.load_dwh_env()
        return self.r().read_env(Path(self.env_path))

    def runner_fn(self) -> Callable[..., Any]:
        if self.run_attempt is not None:
            return self.run_attempt
        from .process_runner import run_attempt

        return run_attempt

    def acquire_fn(self) -> Callable[..., tuple[bool, str | None]]:
        if self.acquire is not None:
            return self.acquire
        from .lock import acquire

        return acquire

    def release_fn(self) -> Callable[[Path, str], bool]:
        if self.release is not None:
            return self.release
        from .lock import release

        return release

    def lock_info_fn(self) -> Callable[[str, str], LockInfo]:
        if self.lock_info is not None:
            return self.lock_info
        from .lock import current_lock_info

        return current_lock_info

    def git(self) -> Any:
        if self.git_runner is not None:
            return self.git_runner()
        return self.r().GitRunner(Path(self.repo_root))


# ---------------------------------------------------------------------------
# In ra và run.log
# ---------------------------------------------------------------------------


class _Output:
    """In dòng đã che ra console và (khi bật) ``run.log``."""

    def __init__(self, out: Callable[[str], None], secrets_fn: Callable[[], Sequence[str]]) -> None:
        self._out = out
        self._secrets_fn = secrets_fn
        self._log_path: Path | None = None

    def secrets(self) -> list[str]:
        try:
            return [s for s in self._secrets_fn() if s]
        except Exception:  # noqa: BLE001
            return []

    def open_run_log(self, path: Path) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")
        self._log_path = path

    def __call__(self, text: str) -> None:
        masked = mask_output(str(text), self.secrets())
        self._out(masked)
        if self._log_path is not None:
            with open(self._log_path, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(masked.rstrip("\n") + "\n")


def _console(text: str) -> None:
    try:
        print(text, flush=True)
    except UnicodeEncodeError:
        enc = getattr(sys.stdout, "encoding", None) or "ascii"
        print(text.encode(enc, errors="replace").decode(enc, errors="replace"), flush=True)


# ---------------------------------------------------------------------------
# Tiện ích
# ---------------------------------------------------------------------------


def _iso(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


def _read_json(path: Path) -> Any | None:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None


def _write_text(path: Path, text: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _rel(path: Path, root: Path) -> str:
    try:
        return Path(path).resolve().relative_to(Path(root).resolve()).as_posix()
    except ValueError:
        return Path(path).name


def _reason(exc: BaseException) -> str:
    for attr in ("reason", "cause", "code"):
        value = getattr(exc, attr, None)
        if isinstance(value, str) and value:
            return value
    return type(exc).__name__


def _parse_time(text: Any) -> datetime | None:
    if not isinstance(text, str) or not text:
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


def _load_job(deps: Deps, name: str, say: Callable[[str], None]) -> tuple[Any | None, list[str]]:
    """``(job, vi phạm)``: job ``None`` khi không đọc được; vi phạm dạng ``step_id:mã:chi tiết``."""
    from .job_def import parse_job, validate_job
    from .paths import JOB_PATH

    try:
        JOB_PATH(name)  # kiểm tên job (không cho thoát khỏi ops/jobs/)
    except ValueError:
        return None, ["-:JOB_NAME_INVALID:tên job chỉ gồm chữ thường, chữ số, _ và -"]
    path = Path(deps.jobs_dir) / f"{name}.json"
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return None, [f"-:JOB_NOT_FOUND:không có ops/jobs/{name}.json"]
    except OSError as exc:
        return None, [f"-:JOB_UNREADABLE:{type(exc).__name__}"]
    try:
        job = parse_job(text)
    except ValueError as exc:
        return None, [f"-:{exc}"]
    findings = validate_job(job)
    return job, [f.render() for f in findings]


def _chain_stub(run_id: str, job: str, started_at: str, finished_at: str, status: str) -> ChainResult:
    return ChainResult(run_id=run_id, job=job, started_at=started_at, finished_at=finished_at, status=status,
                       steps=())


def _subcommand_ran(record: Mapping[str, Any], job: Any | None, subcommand: str) -> bool:
    """Step chạy lệnh con ``subcommand`` có ít nhất một Attempt trong bản ghi Run_History."""
    ids = {subcommand}
    if job is not None:
        ids = {s.id for s in job.steps if s.subcommand == subcommand} or ids
    for s in record.get("steps") or []:
        if isinstance(s, Mapping) and s.get("id") in ids and s.get("attempts"):
            return True
    return False


def _fresh(payload: Any, record: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """``payload`` khi được sinh trong Chain_Run ``record`` (``generated_at`` ≥ ``started_at``)."""
    if not isinstance(payload, Mapping):
        return None
    generated = _parse_time(payload.get("generated_at"))
    started = _parse_time(record.get("started_at"))
    if generated is not None and started is not None and generated < started:
        return None
    return payload


def _report_inputs(deps: Deps, record: Mapping[str, Any], job: Any | None) -> tuple[Any, Any]:
    recon = health = None
    if _subcommand_ran(record, job, _RECON_SUBCOMMAND):
        recon = _fresh(_read_json(deps.source_recon_path), record)
    if _subcommand_ran(record, job, _HEALTH_SUBCOMMAND):
        health = _fresh(_read_json(deps.health_path), record)
    return recon, health


ENV_LINE_PREFIX = "Môi trường:"


def _with_env_line(text: str, resolution: Any) -> str:
    """Chèn dòng ``Môi trường: <Env_Label>`` ngay sau tiêu đề đầu của báo cáo Markdown (Req 9.3).

    Báo cáo đã có dòng ``Môi trường:`` thì giữ nguyên (không lặp).
    """
    label = getattr(resolution, "label", None)
    if not label or any(line.startswith(ENV_LINE_PREFIX) for line in text.split("\n")):
        return text
    lines = text.split("\n")
    at = 1 if lines and lines[0].startswith("#") else 0
    lines[at:at] = ["", f"{ENV_LINE_PREFIX} {label}"] if at else [f"{ENV_LINE_PREFIX} {label}", ""]
    return "\n".join(lines)


def _write_ops_report(deps: Deps, record: Mapping[str, Any], job: Any | None, say: Callable[[str], None]) -> None:
    from .ops_report import render_ops_report

    recon, health = _report_inputs(deps, record, job)
    text = render_ops_report(record, recon, health, secrets=deps.secrets())
    _write_text(deps.ops_report_path, _with_env_line(text, deps.resolution()))
    say(f"ops_report: {_rel(deps.ops_report_path, deps.repo_root)}")


# ---------------------------------------------------------------------------
# plan / run
# ---------------------------------------------------------------------------


def _uv_display(deps: Deps, explicit: str | None) -> str:
    from .process_runner import InputError, resolve_uv

    try:
        return resolve_uv(explicit, deps.which)
    except InputError:
        return "uv"


def _cmd_plan(deps: Deps, args: argparse.Namespace, say: Callable[[str], None], *, refuse: bool) -> int:
    """Dry_Run. ``refuse``: ``run --dry-run`` dừng khi đặt ``DWH_DB_*`` (luồng ``run``); ``plan`` chỉ
    in lưu ý vì lệnh không chạy Step nào (Req 1.3 không áp dụng cho ``plan``)."""
    from .ops_report import render_plan

    prefix = "run" if refuse else "plan"
    job, problems = _load_job(deps, args.job, say)
    if problems:
        for p in problems:
            say(f"{prefix}: {p}")
        return EXIT_INPUT
    r = deps.r()
    try:
        r.refuse_external(deps.dwh_env())
    except r.Refused as exc:
        if refuse:
            say(f"{prefix}: REFUSED {_reason(exc)}")
            return EXIT_GUARD
        say(f"{prefix}: lưu ý {_reason(exc)}: `run` sẽ bị từ chối cho tới khi bỏ DWH_DB_* khỏi Env_File")
    say(render_plan(job, _uv_display(deps, getattr(args, "uv", None)), secrets=deps.secrets()))
    return EXIT_OK


def _cmd_run(deps: Deps, args: argparse.Namespace, out: _Output) -> int:
    if args.dry_run:
        return _cmd_plan(deps, args, out, refuse=True)

    from .history import append_history, chain_record
    from .job_def import resolve_command
    from .process_runner import InputError, resolve_uv

    secrets = deps.secrets()
    trigger = args.trigger
    started = deps.now()
    run_id = deps.new_run_id(started)
    out.open_run_log(deps.run_log_path)
    say = out

    def record_status(status: str, detail: str) -> None:
        stub = _chain_stub(run_id, args.job, _iso(started), _iso(deps.now()), status)
        append_history(deps.history_path, stub, trigger=trigger, detail=detail, secrets=secrets)

    job, problems = _load_job(deps, args.job, say)
    if problems:
        for p in problems:
            say(f"run: {p}")
        record_status(HISTORY_INVALID_JOB, problems[0].split(":", 2)[1] if ":" in problems[0] else "JOB_INVALID")
        return EXIT_INPUT

    r = deps.r()
    try:
        r.refuse_external(deps.dwh_env())
    except r.Refused as exc:
        say(f"run: REFUSED {_reason(exc)}")
        record_status(HISTORY_REFUSED, _reason(exc))
        return EXIT_GUARD

    try:
        uv_path = resolve_uv(args.uv, deps.which)
    except InputError as exc:
        say(f"run: {exc.code} (dùng --uv <đường dẫn uv>)")
        return EXIT_INPUT

    info = deps.lock_info_fn()(run_id, _iso(started))
    acquired, stale_reason = deps.acquire_fn()(deps.lock_path, info)
    if not acquired:
        say(f"run: LOCKED Run_Lock đang được Chain_Run khác giữ ({_rel(deps.lock_path, deps.repo_root)})")
        record_status(HISTORY_LOCKED, "RUN_LOCK_BUSY")
        return EXIT_LOCKED
    if stale_reason:
        say(f"run: {stale_reason}; đã thay bằng Run_Lock mới")

    runner = deps.runner_fn()
    repo_root = Path(deps.repo_root)
    runs_dir = Path(deps.runs_dir)
    # Env_Guard đã đạt trong main nên Active_Environment có giá trị (Req 7.4).
    expected_env = deps.resolution().environment

    def attempt(step: Any, attempt_no: int) -> Any:
        argv = resolve_command(step, uv_path)
        log_path = runs_dir / run_id / f"{step.id}.attempt{attempt_no}.log"
        return runner(argv, repo_root / step.cwd, step.timeout_s, log_path, secrets,
                      runs_dir=runs_dir, repo_root=repo_root, expected_env=expected_env)

    from .executor import execute_chain

    try:
        say(f"run: job {job.name}, run_id {run_id}, trigger {trigger}")
        try:
            result = execute_chain(job, run_id, attempt, sleep=deps.sleep, now=deps.now, log=say)
        except Exception as exc:
            say(f"run: UNEXPECTED {type(exc).__name__} khi chạy Step")
            record_status(STATUS_FAILED, f"UNEXPECTED {type(exc).__name__}")
            raise
        append_history(deps.history_path, result, trigger=trigger, secrets=secrets)
        record = chain_record(result, trigger=trigger, secrets=secrets)
        _write_ops_report(deps, record, job, say)
        say(f"run: Chain_Run {result.status}")
        return EXIT_OK if result.status == STATUS_SUCCEEDED else EXIT_CHAIN
    finally:
        try:
            deps.release_fn()(deps.lock_path, run_id)
        except OSError as exc:
            say(f"run: không xóa được Run_Lock ({type(exc).__name__})")


# ---------------------------------------------------------------------------
# Lệnh con dùng lại module Phase 5
# ---------------------------------------------------------------------------


def _cmd_dwh_ensure(deps: Deps, say: Callable[[str], None]) -> int:
    if deps.cmd_dwh_ensure is not None:
        return deps.cmd_dwh_ensure(say)
    from .dwh_session import cmd_dwh_ensure

    return cmd_dwh_ensure(out=say, reused_ns=deps.r())


def _cmd_reconcile(deps: Deps, say: Callable[[str], None]) -> int:
    if deps.cmd_reconcile is not None:
        return deps.cmd_reconcile(say)
    from .reconcile import ReconcileDeps, run_reconcile

    return run_reconcile(ReconcileDeps(reused_ns=deps.r(), env_path=Path(deps.env_path),
                                       output_path=Path(deps.source_recon_path), out=say,
                                       extra_secrets=deps.secrets()))


def _cmd_health(deps: Deps, say: Callable[[str], None]) -> int:
    if deps.cmd_health is not None:
        return deps.cmd_health(say)
    from .health import HealthDeps, run_health

    return run_health(HealthDeps(reused_ns=deps.r(), health_path=Path(deps.health_path), out=say))


def _cmd_test_all(deps: Deps, args: argparse.Namespace, say: Callable[[str], None]) -> int:
    if deps.cmd_test_all is not None:
        return deps.cmd_test_all(args.uv, say)
    from .process_runner import InputError
    from .test_all import default_deps, run_all

    try:
        td = default_deps(args.uv, log=say)
    except InputError as exc:
        say(f"test-all: {exc.code} (dùng --uv <đường dẫn uv>)")
        return EXIT_INPUT
    return run_all(td)


def _cmd_promotion(deps: Deps, say: Callable[[str], None]) -> int:
    if deps.cmd_promotion is not None:
        return deps.cmd_promotion(say)
    from .promotion import PromotionDeps, run_promotion_check

    return run_promotion_check(PromotionDeps(log=say))


# ---------------------------------------------------------------------------
# scheduler
# ---------------------------------------------------------------------------


def _cmd_scheduler(deps: Deps, args: argparse.Namespace, say: Callable[[str], None]) -> int:
    from .process_runner import InputError, resolve_uv
    from .scheduler import (
        TASK_FOLDER,
        parse_hhmm,
        render_register_script,
        render_task_xml,
        task_name,
        write_scheduler_files,
    )

    # Env_Guard đã đạt trong main: Active_Environment và Env_Label có giá trị (Req 10.1, 10.2).
    res = deps.resolution()
    env_name, label = res.environment, res.label
    try:
        hhmm = parse_hhmm(args.time)
    except ValueError:
        say("scheduler: TIME_INVALID (giờ phải dạng HH:MM 24 giờ, ví dụ 06:00)")
        return EXIT_INPUT
    job, problems = _load_job(deps, args.job, say)
    if problems:
        for p in problems:
            say(f"scheduler: {p}")
        return EXIT_INPUT
    try:
        uv_path = resolve_uv(args.uv, deps.which)
    except InputError as exc:
        say(f"scheduler: {exc.code} (dùng --uv <đường dẫn uv>)")
        return EXIT_INPUT
    try:
        xml_text = render_task_xml(
            uv_path=uv_path,
            ops_dir=str(Path(deps.ops_dir).resolve()),
            hhmm=hhmm,
            start_date=deps.today(),
            job_name=job.name,
            description=f"DWH Phase 5 ({label}): chạy chuỗi {job.name} hằng ngày (dwh_ops run --expect-env {env_name}).",
            expect_env=env_name,
        )
        name = task_name(label)
        script_text = render_register_script(SCHEDULER_XML_NAME, name, TASK_FOLDER)
    except ValueError as exc:
        say(f"scheduler: {exc}")
        return EXIT_INPUT
    xml_path, script_path = write_scheduler_files(xml_text, script_text, Path(deps.scheduler_dir))
    say(f"scheduler: tác vụ '{name}' (--expect-env {env_name})")
    say(f"scheduler: Scheduler_Definition {_rel(xml_path, deps.repo_root)} (hằng ngày {args.time})")
    say(f"scheduler: Registration_Helper {_rel(script_path, deps.repo_root)}")
    say("scheduler: chưa đăng ký. Data_Engineer tự chạy Registration_Helper với -Register khi sẵn sàng.")
    return EXIT_OK


def _schedule_time(xml_path: Path) -> str | None:
    """Giờ ``HH:MM`` của ``StartBoundary`` trong Scheduler_Definition; ``None`` khi không đọc được."""
    try:
        data = Path(xml_path).read_bytes()
    except OSError:
        return None
    try:
        text = data.decode("utf-16") if data[:2] in (b"\xff\xfe", b"\xfe\xff") else data.decode("utf-8-sig")
        text = text.split("?>", 1)[1] if text.lstrip().startswith("<?xml") else text
        root = ET.fromstring(text)
    except (UnicodeDecodeError, ET.ParseError, IndexError):
        return None
    node = root.find(f".//{_TASK_NS}StartBoundary")
    if node is None:
        node = root.find(".//StartBoundary")
    value = (node.text or "") if node is not None else ""
    if "T" not in value:
        return None
    clock = value.split("T", 1)[1]
    return clock[:5] if len(clock) >= 5 and clock[2] == ":" else None


# ---------------------------------------------------------------------------
# guide
# ---------------------------------------------------------------------------


def _dwh_state(deps: Deps) -> str:
    """Trạng thái Persistent_DWH qua ``status()`` (không khởi chạy server)."""
    if deps.dwh_state is not None:
        return deps.dwh_state()
    try:
        local = deps.r().default_local_deps()
        state = str(local.target_factory().status().state).upper()
    except Exception:  # noqa: BLE001
        return "UNKNOWN"
    return state if state in ("RUNNING", "STOPPED") else "UNKNOWN"


def _cmd_guide(deps: Deps, args: argparse.Namespace, say: Callable[[str], None]) -> int:
    from .guide import GuideContext, render_local_guide
    from .history import last_run
    from .process_runner import InputError, resolve_uv

    try:
        uv_path: str | None = resolve_uv(args.uv, deps.which)
    except InputError:
        uv_path = None
    xml_path = Path(deps.scheduler_dir) / SCHEDULER_XML_NAME
    ctx = GuideContext(
        repo_root=str(Path(deps.repo_root).resolve()),
        uv_path=uv_path,
        dwh_state=_dwh_state(deps),
        last_run=last_run(Path(deps.history_path)),
        schedule_time=_schedule_time(xml_path),
        scheduler_generated=xml_path.is_file(),
        generated_at=_iso(deps.now()),
        secrets=tuple(deps.secrets()),
    )
    _write_text(deps.local_guide_path, render_local_guide(ctx))
    say(f"guide: Local_Operation_Guide {_rel(deps.local_guide_path, deps.repo_root)} (chỉ lưu cục bộ)")
    return EXIT_OK


# ---------------------------------------------------------------------------
# hygiene
# ---------------------------------------------------------------------------


def _run_hygiene(deps: Deps, apply_append: bool) -> HygieneResult:
    if deps.hygiene_runner is not None:
        return deps.hygiene_runner(apply_append)
    from .hygiene_p5 import run_hygiene

    snapshot = _read_json(deps.snapshot_path)
    if not isinstance(snapshot, Mapping):
        snapshot = None
    return run_hygiene(Path(deps.repo_root), snapshot, Path(deps.env_path), deps.git(),
                       apply_append=apply_append, reused=deps.r())


def _cmd_hygiene(deps: Deps, args: argparse.Namespace, say: Callable[[str], None]) -> int:
    result = _run_hygiene(deps, not args.no_append)
    for item in result.appended:
        say(f"hygiene: appended {item}")
    for f in result.findings:
        say(f"hygiene: {f.render()}")
    say(f"hygiene: check-ignore {'OK' if result.ignored_ok else 'NOT_OK'}")
    say(f"hygiene: {'CLEAN' if result.clean else 'FINDINGS'} ({len(result.findings)} finding)")
    return EXIT_OK if result.clean else EXIT_HYGIENE


# ---------------------------------------------------------------------------
# report / checkpoint
# ---------------------------------------------------------------------------


def _cmd_report(deps: Deps, args: argparse.Namespace, say: Callable[[str], None]) -> int:
    from .history import read_history

    records, skipped = read_history(Path(deps.history_path))
    if skipped:
        say(f"report: bỏ qua {skipped} dòng Run_History không đọc được")
    if not records:
        say("report: NO_RUN_HISTORY")
        return EXIT_INPUT
    record = records[-1]
    job = None
    name = record.get("job")
    if isinstance(name, str):
        job, problems = _load_job(deps, name, say)
        if problems:
            job = None
    _write_ops_report(deps, record, job, say)
    return EXIT_OK


def _committable_files(deps: Deps) -> tuple[str, ...]:
    from .fingerprint import LS_FILES_ARGS, parse_ls_files
    from .hygiene_p5 import is_phase5_committable

    result = deps.git().run(list(LS_FILES_ARGS))
    if not getattr(result, "ok", False):
        return ()
    return tuple(p for p in parse_ls_files(result.stdout or b"") if is_phase5_committable(p))


def _cmd_checkpoint(deps: Deps, args: argparse.Namespace, say: Callable[[str], None]) -> int:
    from .history import read_history
    from .report_p5 import CheckpointInputs, build_checkpoint_p5, checkpoint_exit_code

    records, skipped = read_history(Path(deps.history_path))
    mart = _read_json(deps.mart_apply_path)
    counts = None
    counts_at = None
    if isinstance(mart, Mapping) and isinstance(mart.get("counts_after"), Mapping) and mart.get("counts_after"):
        counts = {str(k): v for k, v in mart["counts_after"].items()}
        counts_at = mart.get("generated_at") if isinstance(mart.get("generated_at"), str) else None

    hygiene: HygieneResult | None = None
    hygiene_error: str | None = None
    try:
        hygiene = _run_hygiene(deps, False)
    except Exception as exc:  # noqa: BLE001 - checkpoint vẫn được ghi
        hygiene_error = type(exc).__name__
    try:
        files = _committable_files(deps)
    except Exception:  # noqa: BLE001
        files = ()

    root = Path(deps.repo_root)
    xml_path = Path(deps.scheduler_dir) / SCHEDULER_XML_NAME
    script_path = Path(deps.scheduler_dir) / REGISTER_SCRIPT_NAME

    def obj(path: Path) -> Mapping[str, Any] | None:
        value = _read_json(path)
        return value if isinstance(value, Mapping) else None

    inputs = CheckpointInputs(
        generated_at=_iso(deps.now()),
        last_run=records[-1] if records else None,
        history_skipped=skipped,
        dwh_counts=counts,
        dwh_counts_at=counts_at,
        source_recon=obj(deps.source_recon_path),
        health=obj(deps.health_path),
        promotion=obj(deps.promotion_check_path),
        test_results=obj(deps.test_results_path),
        scheduler_xml=_rel(xml_path, root) if xml_path.is_file() else None,
        register_script=_rel(script_path, root) if script_path.is_file() else None,
        schedule_time=_schedule_time(xml_path),
        local_guide=_rel(deps.local_guide_path, root) if Path(deps.local_guide_path).is_file() else None,
        hygiene=hygiene,
        hygiene_error=hygiene_error,
        committable_files=files,
        secrets=tuple(deps.secrets()),
    )
    _write_text(deps.checkpoint_path, _with_env_line(build_checkpoint_p5(inputs), deps.resolution()))
    code = checkpoint_exit_code(inputs)
    say(f"checkpoint: {_rel(deps.checkpoint_path, root)} (exit {code})")
    return code


# ---------------------------------------------------------------------------
# Env_Guard và lệnh env (dwh-env-config Req 7)
# ---------------------------------------------------------------------------

# Env_Local_Root của phase khác mà Ops_Tool chỉ đọc, cộng Persistent_DWH_Dir (chỉ kiểm marker env khác;
# ETL_Tool ghi Env_Marker của Persistent_DWH_Dir khi khởi chạy).
_READ_ROOT_NAMES = ("discovery_output", "warehouse_local", "etl_local", "analytics_local")
# Lệnh không ghi file nào (Dry_Run): Env_Guard chỉ kiểm, không ghi Env_Marker.
_NO_WRITE_COMMANDS = ("plan",)


def _read_roots(roots: Any) -> tuple[Path, ...]:
    return (*(Path(getattr(roots, n)) for n in _READ_ROOT_NAMES), Path(roots.persistent_dwh))


def _write_roots(command: str, args: argparse.Namespace, roots: Any) -> tuple[Path, ...]:
    if command in _NO_WRITE_COMMANDS or (command == "run" and getattr(args, "dry_run", False)):
        return ()
    if command == "guide":
        return (Path(roots.ops_local), Path(roots.docs))
    return (Path(roots.ops_local),)


def _env_gate(deps: Deps, args: argparse.Namespace, say: Callable[[str], None]) -> int | None:
    """Env_Guard đầu mọi lệnh (trừ ``env``); trả mã thoát khi từ chối, ``None`` khi đạt (Req 7.1–7.3, 7.5).

    ``--expect-env`` được so trước mọi kiểm tra ghi file: lệch → ``ENV_EXPECTED_MISMATCH``, mã 3,
    không ghi Env_Marker, Run_History hay ``run.log`` và không chạy Step nào.
    """
    res = deps.resolution()
    command = args.command
    expect = getattr(args, "expect_env", None)
    if expect is not None and res.error is None:
        wanted = str(expect).strip()
        if wanted != res.environment:
            known = tuple(_env_mod.VALID_ENVS) + tuple(getattr(_env_mod, "UNSUPPORTED_ENVS", ()))
            shown = wanted if wanted in known else "?"
            say(_env_mod.refused_line(_env_mod.ENV_EXPECTED_MISMATCH,
                                      f"--expect-env={shown} active={res.environment}"))
            return EXIT_GUARD
    guard = None
    if res.error is None:
        guard = deps.guard(res, _write_roots(command, args, res.roots), _read_roots(res.roots))
    code = _env_mod.emit_guard(res, guard, out=say)
    return EXIT_GUARD if code else None


def _marker_state(root: Path, res: Any, legacy_docs: Path, legacy_roots: set[Path]) -> str:
    """Trạng thái Env_Marker của một root (chỉ đọc, không ghi)."""
    root = Path(root)
    if root == legacy_docs:
        return "NOT_USED (docs/ có file được track, không ghi Env_Marker)"
    try:
        state = _env_mod.read_root_state(root)
    except OSError as exc:
        return f"UNREADABLE {type(exc).__name__}"
    if not state.exists:
        return "ABSENT (ghi Env_Marker khi ghi lần đầu)"
    if res.environment is None:
        if state.marker is None:
            return "NO_MARKER"
        owner = _env_mod.parse_marker(state.marker.content) if state.marker.is_regular_file else None
        return f"MARKER {owner}" if owner else "MARKER_INVALID"
    action = _env_mod.marker_decision(state, res.environment, root in legacy_roots)
    if action.kind == _env_mod.MARKER_OK:
        return f"OK {res.environment}"
    if action.kind == _env_mod.MARKER_WRITE:
        return "EMPTY (ghi Env_Marker khi ghi lần đầu)"
    if action.kind == _env_mod.MARKER_ADOPT:
        return "NO_MARKER (Legacy_Layout dev, nhận nuôi khi ghi lần đầu)"
    return f"{action.code} {action.detail}".strip()


def _cmd_env(deps: Deps, say: Callable[[str], None]) -> int:
    """Lệnh chỉ đọc ``env`` (Req 7.6, PA-EC-16): không ghi file, không kết nối database."""
    res = deps.resolution()
    guard = None
    if res.error is None:
        # Không root nào cần ghi → run_guard chỉ kiểm (marker root, ENV_LABEL, nguồn DEV), không ghi gì.
        guard = deps.guard(res, (), (*(Path(p) for _, p in res.roots.items()), Path(res.roots.persistent_dwh)))
    code = _env_mod.emit_guard(res, guard, out=say)
    root = Path(deps.repo_root)
    say(f"env: environment {res.environment or '-'}")
    say(f"env: label {res.label or '-'}")
    say(f"env: branch {res.branch or '-'}")
    if res.environment is not None:
        secret = res.secret_file.name if res.secret_file is not None else "(không có)"
        say(f"env: secret_file {secret}")
    legacy = _env_mod.roots_for("dev", res.roots.docs.parent)
    legacy_roots = {Path(p) for _, p in legacy.items()} | {Path(legacy.persistent_dwh)}
    entries = [*res.roots.items(), ("persistent_dwh", res.roots.persistent_dwh)]
    for name, path in entries:
        state = _marker_state(Path(path), res, Path(legacy.docs), legacy_roots)
        say(f"env: root {name} {_rel(Path(path), root)} marker {state}")
    return EXIT_GUARD if code else EXIT_OK


# ---------------------------------------------------------------------------
# Parser và main
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROG,
        description="Ops_Tool Phase 5: chạy chuỗi vận hành DWH, đối soát nguồn, kiểm sức khỏe, chuẩn bị promote.",
    )
    sub = parser.add_subparsers(dest="command", required=True, metavar="<lệnh>")

    sub.add_parser("env", help="In môi trường theo nhánh, Env_Secret_File và Env_Local_Root (chỉ đọc)")

    p = sub.add_parser("plan", help="Kiểm Job_Definition và in kế hoạch chạy (Dry_Run)")
    p.add_argument("--job", default=DEFAULT_JOB, help="tên Job_Definition trong ops/jobs/ (mặc định daily_chain)")
    p.add_argument("--uv", default=None, help="đường dẫn uv để hiển thị trong kế hoạch")

    p = sub.add_parser("run", help="Chạy chuỗi theo Job_Definition")
    p.add_argument("--job", default=DEFAULT_JOB, help="tên Job_Definition trong ops/jobs/ (mặc định daily_chain)")
    p.add_argument("--dry-run", action="store_true", help="chỉ in kế hoạch, không chạy Step")
    p.add_argument("--uv", default=None, help="đường dẫn uv khi không có trong PATH")
    p.add_argument("--trigger", choices=TRIGGERS, default="manual", help="nguồn kích hoạt ghi vào Run_History")
    p.add_argument("--expect-env", default=None, metavar="<tên>",
                   help="môi trường mong đợi (dev/stg/uat); khác môi trường của nhánh → mã 3, không chạy Step")

    sub.add_parser("dwh-ensure", help="Khởi chạy hoặc dùng lại Persistent_DWH")
    sub.add_parser("reconcile-source", help="Đối soát CCP_DB DEV (read-only) với DWH")
    sub.add_parser("health", help="Kiểm sức khỏe Persistent_DWH, dữ liệu và dung lượng")

    p = sub.add_parser("scheduler", help="Sinh Scheduler_Definition và Registration_Helper (không đăng ký)")
    p.add_argument("--time", default="06:00", help="giờ chạy hằng ngày dạng HH:MM 24 giờ (mặc định 06:00)")
    p.add_argument("--uv", default=None, help="đường dẫn uv khi không có trong PATH")
    p.add_argument("--job", default=DEFAULT_JOB, help="tên Job_Definition (mặc định daily_chain)")

    p = sub.add_parser("test-all", help="Chạy bộ test Phase 2–5 và ghi Test_Results_Marker")
    p.add_argument("--uv", default=None, help="đường dẫn uv khi không có trong PATH")

    sub.add_parser("promotion-check", help="Kiểm điều kiện promote (không kết nối database)")

    p = sub.add_parser("guide", help="Sinh Local_Operation_Guide docs/OPERATION_GUIDE.md")
    p.add_argument("--uv", default=None, help="đường dẫn uv khi không có trong PATH")

    p = sub.add_parser("hygiene", help="Vệ sinh công bố Phase 5")
    p.add_argument("--no-append", action="store_true", help="chỉ quét, không append .gitignore/README.md")

    sub.add_parser("report", help="Sinh lại Ops_Report từ dòng Run_History cuối")
    sub.add_parser("checkpoint", help="Sinh Checkpoint_Report_P5")
    return parser


def _is_git_guard_violation(deps: Deps, exc: BaseException) -> bool:
    if deps.reused_ns is None:
        return type(exc).__name__ == "GitGuardViolation"
    cls = getattr(deps.reused_ns, "GitGuardViolation", None)
    return isinstance(cls, type) and isinstance(exc, cls)


def main(argv: Sequence[str] | None = None, *, deps: Deps | None = None,
         out: Callable[[str], None] | None = None) -> int:
    """Điểm vào CLI; trả mã thoát (không gọi ``sys.exit``)."""
    sys.dont_write_bytecode = True
    parser = build_parser()
    try:
        args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    except SystemExit as exc:  # --help (0) hoặc đối số sai (2)
        code = exc.code
        return code if isinstance(code, int) else (EXIT_OK if code is None else EXIT_INPUT)

    d = deps if deps is not None else Deps()
    output = _Output(out or _console, d.secrets)
    command = args.command
    try:
        if command == "env":
            return _cmd_env(d, output)
        refused = _env_gate(d, args, output)
        if refused is not None:
            return refused
        if command == "plan":
            return _cmd_plan(d, args, output, refuse=False)
        if command == "run":
            return _cmd_run(d, args, output)
        if command == "dwh-ensure":
            return _cmd_dwh_ensure(d, output)
        if command == "reconcile-source":
            return _cmd_reconcile(d, output)
        if command == "health":
            return _cmd_health(d, output)
        if command == "scheduler":
            return _cmd_scheduler(d, args, output)
        if command == "test-all":
            return _cmd_test_all(d, args, output)
        if command == "promotion-check":
            return _cmd_promotion(d, output)
        if command == "guide":
            return _cmd_guide(d, args, output)
        if command == "hygiene":
            return _cmd_hygiene(d, args, output)
        if command == "report":
            return _cmd_report(d, args, output)
        if command == "checkpoint":
            return _cmd_checkpoint(d, args, output)
        output(f"{command}: UNKNOWN_COMMAND")
        return EXIT_INPUT
    except Exception as exc:  # noqa: BLE001 - không in traceback hay thông báo gốc
        if _is_git_guard_violation(d, exc):
            output(f"{command}: GIT_GUARD {type(exc).__name__}")
            return EXIT_GUARD
        output(f"{command}: UNEXPECTED {type(exc).__name__}")
        return EXIT_OTHER


if __name__ == "__main__":
    raise SystemExit(main())
