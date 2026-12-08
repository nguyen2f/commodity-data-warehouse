"""CLI của ETL_Tool: ``python -B -m etl_pipeline <lệnh>`` (Design Phase 3, "Lệnh chạy"; Req 16.5).

Lệnh:

- ``run [--lookback-days N]``: chạy ETL tăng dần theo watermark (``run_pipeline()``). Bảng có
  Capture_Policy bật được đọc bằng ``CAPTURE``; N (0..90; thiếu cờ → ``lookback_days`` của
  Active_Environment trong Environment_Map_File, dwh-env-config Req 8.1) là Lookback_Window theo
  Fact_Grain_Date. N sai → argparse từ chối, exit code 2, không mở kết nối.
- ``backfill --start-date YYYY-MM-DD --end-date YYYY-MM-DD``: nạp lại theo khoảng ngày; không lùi
  watermark. ``start_date > end_date`` → Job_Run ``FAILED`` trước khi mở kết nối (Req 6.4).
- ``dwh-start`` / ``dwh-status`` / ``dwh-stop``: vòng đời DWH_Target (Embedded_PG bền), không nạp
  dữ liệu (Req 3.8, 17.4). ``run``/``backfill`` không tự dừng Embedded_PG bền; server chỉ dừng bằng
  ``dwh-stop``. Đích ngoài (``DWH_DB_*``) không được ETL_Tool khởi chạy hay dừng.
- ``hygiene [--no-append]``: append phần còn thiếu của ``.gitignore``/``.env.example``/``README.md``
  (trừ khi ``--no-append``) rồi quét vệ sinh công bố.
- ``checkpoint``: chạy hai Job_Run liên tiếp trên cùng nguồn (lần 1 theo watermark, lần 2 đọc lại
  toàn bộ nguồn và upsert lại), so số dòng mọi Dimension/Fact, quét vệ sinh (không append) và ghi
  Checkpoint_Report_P3 vào ``etl/local/`` (Req 21.2, 21.3).

``run``/``backfill``/``checkpoint`` ghi log ra console và ``etl/local/run.log`` (ghi đè); mọi handler
gắn ``MaskingFilter`` của Phase 1 với mật khẩu CCP_DB/DWH_Target và host của hai phía. Output không
in giá trị nào của Env_File.

Mọi lệnh chạy Env_Guard (dwh-env-config) ngay sau khi parse tham số, trước khi đọc input, mở kết nối
hay ghi file: từ chối → một dòng ``ENV_REFUSED <mã>`` và exit 3; đạt → dòng đầu tiên
``ENVIRONMENT <Env_Label> (branch <nhánh>)``.

Exit code (cùng quy ước với Discovery_Tool Phase 1): 0 thành công; 1 lỗi khác (gồm lỗi khi nạp một
bảng); 2 cấu hình/đầu vào (tham số, ``CCP_DB_*``/``DWH_DB_*``, Extract_Plan, khoảng ngày); 3 guard
(Env_Guard, Env_Marker của Persistent_DWH_Dir khi ``dwh-start``, SQL guard, Git guard, đích trùng
CCP_DB hoặc không loopback, yêu cầu đọc PII_Column); 4 vệ sinh
công bố chưa đạt; 5 Checkpoint không idempotent; 6 CCP_DB không kết nối được hoặc không xác nhận
read-only; 7 DWH_Target không dùng được (khởi chạy, phiên bản, Migration_Set, Schema_Manifest, dừng).
"""

from __future__ import annotations

import argparse
import dataclasses
import logging
import os
import sys
from collections.abc import Callable, Sequence
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from . import dwh_target as _dwh_target
from .capture import MAX_LOOKBACK_DAYS, validate_lookback_days
from .config_etl import DwhConfigError
from .paths import REPO_ROOT, SNAPSHOT_PATH
from .paths import environment as _environment
from .pipeline import (
    FAILURE_GUARD,
    FAILURE_INPUT,
    FAILURE_SOURCE,
    FAILURE_TARGET,
    Deps,
    PipelineRun,
    ResolvedConfig,
    default_deps,
    resolve_config,
    run_pipeline_detailed,
)

__all__ = [
    "EXIT_CHECKPOINT",
    "EXIT_GUARD",
    "EXIT_HYGIENE",
    "EXIT_INPUT",
    "EXIT_OK",
    "EXIT_OTHER",
    "EXIT_SOURCE_UNAVAILABLE",
    "EXIT_TARGET",
    "LOGGER_NAME",
    "build_parser",
    "exit_code_for",
    "main",
]

EXIT_OK = 0
EXIT_OTHER = 1
EXIT_INPUT = 2
EXIT_GUARD = 3
EXIT_HYGIENE = 4
EXIT_CHECKPOINT = 5
EXIT_SOURCE_UNAVAILABLE = 6
EXIT_TARGET = 7

_EXIT_BY_FAILURE = {
    FAILURE_INPUT: EXIT_INPUT,
    FAILURE_GUARD: EXIT_GUARD,
    FAILURE_SOURCE: EXIT_SOURCE_UNAVAILABLE,
    FAILURE_TARGET: EXIT_TARGET,
}

LOGGER_NAME = "etl_pipeline"
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

Out = Callable[[str], object]


def exit_code_for(run: PipelineRun) -> int:
    """Exit code của một Job_Run: 0 khi ``SUCCEEDED``, ngược lại theo loại lỗi."""
    if run.succeeded:
        return EXIT_OK
    return _EXIT_BY_FAILURE.get(run.failure_kind or "", EXIT_OTHER)


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------


def _iso_date(text: str) -> date:
    try:
        return date.fromisoformat(text.strip())
    except ValueError:
        raise argparse.ArgumentTypeError("cần ngày dạng YYYY-MM-DD") from None


def _lookback_days(text: str) -> int:
    try:
        return validate_lookback_days(int(text.strip()))
    except ValueError:
        raise argparse.ArgumentTypeError(f"cần số nguyên trong 0..{MAX_LOOKBACK_DAYS}") from None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m etl_pipeline",
        description=(
            "ETL_Tool Phase 3: trích xuất read-only từ CCP_DB DEV, biến đổi và nạp idempotent vào DWH đích "
            "(Embedded_PG bền hoặc PostgreSQL theo DWH_DB_*)."
        ),
    )
    sub = parser.add_subparsers(dest="command", metavar="<lệnh>")
    sub.required = True
    rn = sub.add_parser("run", help="chạy ETL tăng dần theo watermark")
    rn.add_argument(
        "--lookback-days",
        type=_lookback_days,
        default=None,
        metavar="N",
        help=(
            f"Lookback_Window: số ngày đọc lại theo Fact_Grain_Date ở chế độ CAPTURE "
            f"(0..{MAX_LOOKBACK_DAYS}; mặc định lookback_days của môi trường trong "
            f"config/environments.json; 0 tắt)"
        ),
    )
    bf = sub.add_parser("backfill", help="nạp lại theo khoảng ngày [start, end]; không lùi watermark")
    bf.add_argument("--start-date", required=True, type=_iso_date, metavar="YYYY-MM-DD")
    bf.add_argument("--end-date", required=True, type=_iso_date, metavar="YYYY-MM-DD")
    sub.add_parser("dwh-start", help="khởi chạy (hoặc dùng lại) Embedded_PG bền; không nạp dữ liệu")
    sub.add_parser("dwh-status", help="trạng thái và phiên bản DWH_Target")
    sub.add_parser("dwh-stop", help="dừng Embedded_PG bền; giữ nguyên data dir")
    hy = sub.add_parser("hygiene", help="append phần còn thiếu rồi quét vệ sinh công bố")
    hy.add_argument("--no-append", action="store_true", help="chỉ quét, không append vào file gốc")
    sub.add_parser(
        "checkpoint",
        help="chạy hai Job_Run trên cùng nguồn, so số dòng và ghi Checkpoint_Report_P3 vào etl/local/",
    )
    return parser


# ---------------------------------------------------------------------------
# Logging (console + run.log, che Secret)
# ---------------------------------------------------------------------------


class _LoggingSetup:
    def __init__(self, deps: Deps, mask_values: Sequence[str]) -> None:
        masking = deps.modules().masking
        self.logger = logging.getLogger(LOGGER_NAME)
        self._old_level = self.logger.level
        self._old_propagate = self.logger.propagate
        self.handlers: list[logging.Handler] = []
        handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
        log_path = deps.run_log_path
        if log_path is not None:
            log_path = Path(log_path)
            local = Path(deps.local_dir).resolve()
            log_path.resolve().relative_to(local)  # ValueError khi ngoài Local_Work_Dir
            log_path.parent.mkdir(parents=True, exist_ok=True)
            handlers.append(logging.FileHandler(log_path, mode="w", encoding="utf-8"))
        formatter = logging.Formatter(LOG_FORMAT)
        for h in handlers:
            h.setLevel(logging.INFO)
            h.setFormatter(formatter)
            h.addFilter(masking.MaskingFilter(list(mask_values)))
            self.logger.addHandler(h)
            self.handlers.append(h)
        self.logger.setLevel(logging.INFO)
        self.logger.propagate = False

    def close(self) -> None:
        for h in self.handlers:
            self.logger.removeHandler(h)
            try:
                h.close()
            except Exception:  # pragma: no cover
                pass
        self.handlers = []
        self.logger.setLevel(self._old_level)
        self.logger.propagate = self._old_propagate


def _masker(deps: Deps, mask_values: Sequence[str], out: Out) -> Out:
    values = [v for v in mask_values if v]
    if not values:
        return out
    mask = deps.modules().mask

    def safe(text: str) -> object:
        return out(mask(str(text), values))

    return safe


# ---------------------------------------------------------------------------
# Lệnh
# ---------------------------------------------------------------------------


def _print_result(run: PipelineRun, out: Out) -> None:
    r = run.result
    out(f"Job_Run {r.job_id if r.job_id is not None else '-'} [{run.mode}]: {r.status}")
    out(f"  rows_extracted={r.rows_extracted} rows_loaded={r.rows_loaded} rows_excluded={r.rows_excluded}")
    if r.dq_counts:
        out("  data_quality_log: " + ", ".join(f"{k}={v}" for k, v in sorted(r.dq_counts.items())))
    if r.row_counts:
        out("  row_counts: " + ", ".join(f"{k}={v}" for k, v in r.row_counts.items()))
    if r.error_message:
        where = f" ({run.failed_table})" if run.failed_table else ""
        out(f"  lỗi{where}: {r.error_message}")


def _config_or_exit(deps: Deps, out: Out, *, require_ccp: bool = True) -> ResolvedConfig | int:
    reused = deps.modules()
    try:
        return resolve_config(deps, require_ccp=require_ccp)
    except (reused.config.ConfigError, DwhConfigError) as exc:  # chỉ mang tên biến
        out(f"Lỗi cấu hình: {exc}")
        return EXIT_INPUT
    except (OSError, UnicodeDecodeError) as exc:
        out(f"Không đọc được Env_File ({type(exc).__name__})")
        return EXIT_INPUT


def _with_logging(deps: Deps, out: Out, body: Callable[[Deps, Out], int]) -> int:
    cfg = _config_or_exit(deps, out)
    if isinstance(cfg, int):
        return cfg
    deps = dataclasses.replace(deps, config=cfg)
    safe_out = _masker(deps, cfg.mask_values, out)
    try:
        logs = _LoggingSetup(deps, cfg.mask_values)
    except (OSError, ValueError) as exc:
        safe_out(f"Không mở được run.log ({type(exc).__name__})")
        return EXIT_OTHER
    try:
        return body(deps, safe_out)
    finally:
        logs.close()


def _cmd_run(args: argparse.Namespace, deps: Deps, out: Out) -> int:
    def body(d: Deps, o: Out) -> int:
        if args.command == "backfill":
            run = run_pipeline_detailed(args.start_date, args.end_date, d)
        else:
            run = run_pipeline_detailed(deps=d, lookback_days=args.lookback_days)
        _print_result(run, o)
        if getattr(run.target_status, "kind", None) == "EMBEDDED":
            o("Embedded_PG bền vẫn chạy; dừng bằng lệnh dwh-stop.")
        return exit_code_for(run)

    return _with_logging(deps, out, body)


def _target_for(deps: Deps, out: Out) -> Any:
    cfg = _config_or_exit(deps, out, require_ccp=False)
    if isinstance(cfg, int):
        return cfg
    if cfg.ccp is None and cfg.dwh is not None:
        out("Lỗi cấu hình: cần CCP_DB_* để chặn DWH_Target trùng CCP_DB")
        return EXIT_INPUT
    factory = deps.target_factory or _dwh_target.make_target
    try:
        return factory(cfg.ccp, cfg.dwh)
    except _dwh_target.TargetRejected as exc:
        out(f"DWH_Target bị từ chối: {exc.reason}")
        return EXIT_GUARD


def _describe(status: Any) -> str:
    kind = getattr(status, "kind", None) or "DWH_Target"
    state = getattr(status, "state", None)
    if state is None:
        state = "RUNNING" if getattr(status, "running", False) else "STOPPED"
    version = getattr(status, "server_version", None)
    text = f"{kind}: {state}"
    if version:
        text += f", PostgreSQL {version}"
    return text


def _cmd_dwh(args: argparse.Namespace, deps: Deps, out: Out) -> int:
    target = _target_for(deps, out)
    if isinstance(target, int):
        return target
    try:
        if args.command == "dwh-start":
            status = target.start()
            reused = " (dùng lại server đang chạy)" if getattr(status, "reused", False) else ""
            out(_describe(status) + reused)
            return EXIT_OK
        if args.command == "dwh-status":
            out(_describe(target.status()))
            return EXIT_OK
        result = target.stop()
        error = getattr(result, "error", None)
        if error == "NOT_MANAGED":
            out("DWH_Target ngoài (DWH_DB_*): ETL_Tool không dừng server này.")
            return EXIT_OK
        if result is None or getattr(result, "stopped", True):
            method = getattr(result, "method", None)
            out("Embedded_PG bền đã dừng" + (f" ({method})" if method else "") + "; data dir giữ nguyên.")
            return EXIT_OK
        out(f"Embedded_PG bền chưa dừng được ({error or 'TIMEOUT'}); data dir giữ nguyên.")
        return EXIT_TARGET
    except _dwh_target.TargetRejected as exc:
        out(f"DWH_Target bị từ chối: {exc.reason}")
        return EXIT_GUARD
    except _dwh_target.DwhTargetError as exc:
        if str(exc.cause).startswith("ENV_"):  # Env_Marker của Persistent_DWH_Dir (Req 5.6)
            out(_environment.refused_line(exc.cause, exc.detail or ""))
            return EXIT_GUARD
        out(f"DWH_Target không dùng được: {exc}")
        return EXIT_TARGET


def _snapshot_path(deps: Deps) -> Path:
    return Path(deps.repo_root) / SNAPSHOT_PATH.relative_to(REPO_ROOT)


def _run_hygiene(deps: Deps) -> Any:
    from .hygiene_etl import load_snapshot, run_hygiene  # noqa: PLC0415

    return run_hygiene(
        Path(deps.repo_root),
        load_snapshot(_snapshot_path(deps)),
        Path(deps.env_path),
        deps.git_runner,
        reused=deps.modules(),
        environ=deps.environ,
    )


def _cmd_hygiene(args: argparse.Namespace, deps: Deps, out: Out) -> int:
    from .hygiene_etl import AppendError, apply_appends  # noqa: PLC0415

    reused = deps.modules()
    try:
        if not args.no_append:
            res = apply_appends(deps.repo_root)
            for rel in res.appended:
                out(f"APPENDED {rel}")
        result = _run_hygiene(deps)
    except reused.git_guard.GitGuardViolation as exc:
        out(f"Git guard từ chối lệnh: {type(exc).__name__}")
        return EXIT_GUARD
    except (AppendError, OSError, ValueError) as exc:
        out(f"Không chạy được hygiene ({type(exc).__name__})")
        return EXIT_INPUT
    for f in result.findings:
        loc = f.file if f.line is None else f"{f.file}:{f.line}"
        out(f"{f.severity} {loc} {f.kind}")
    out("HYGIENE PASSED" if result.passed else "HYGIENE FAILED")
    return EXIT_OK if result.passed else EXIT_HYGIENE


# ---------------------------------------------------------------------------
# Env_Guard (dwh-env-config, Req 5, 7.1–7.3)
# ---------------------------------------------------------------------------

# Lệnh ghi vào Local_Work_Dir Phase 3 (run.log, Extract_Plan, Checkpoint_Report_P3).
_WRITES_ETL_LOCAL = frozenset({"run", "backfill", "checkpoint"})
# Lệnh có thể khởi chạy Embedded_PG bền (tạo Persistent_DWH_Dir trong Warehouse_Local_Root).
_MAY_START_DWH = frozenset({"run", "backfill", "checkpoint", "dwh-start"})
# Lệnh chạm Persistent_DWH_Dir (kiểm Env_Marker chỉ đọc ở đây; dwh_target kiểm lại trước khi khởi chạy).
_USES_DWH = _MAY_START_DWH | {"dwh-status", "dwh-stop"}


def _same_file(a: Path, b: Path) -> bool:
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def _env_guard(command: str, deps: Deps, out: Out) -> int:
    """Env_Guard trước khi đọc input, mở kết nối hay ghi file; trả 0 hoặc Guard_Exit_Code.

    Env_Resolution tính cho ``deps.repo_root`` (``DWH_ENV_EXPECTED`` đọc từ ``deps.environ``).
    ``deps.env_path`` phải là Env_Secret_File đã chọn (khác → ``ENV_FILE_OVERRIDE_MISMATCH``).
    Root cần ghi: Local_Work_Dir (``run``/``backfill``/``checkpoint``) và Warehouse_Local_Root
    (lệnh có thể khởi chạy Embedded_PG bền). Root chỉ đọc: Discovery_Output_Root và
    Persistent_DWH_Dir. Đạt → dòng ``ENVIRONMENT <Env_Label> (branch <nhánh>)`` đầu output.
    """
    resolution = _environment.resolve_layout(Path(deps.repo_root), deps.environ)
    if resolution.error is None:
        expected = resolution.secret_file or (Path(deps.repo_root) / _environment.LEGACY_ENV_FILE)
        if not _same_file(Path(deps.env_path), expected):
            out(
                _environment.refused_line(
                    _environment.ENV_FILE_OVERRIDE_MISMATCH,
                    f"file={_environment.secret_file_name(resolution.environment)}",
                )
            )
            return EXIT_GUARD
    roots = resolution.roots
    to_write: list[Path] = []
    to_read: list[Path] = [roots.discovery_output]
    if command in _WRITES_ETL_LOCAL:
        to_write.append(Path(deps.local_dir))
    if command in _MAY_START_DWH:
        to_write.append(roots.warehouse_local)
    if command in _USES_DWH:
        to_read.append(roots.persistent_dwh)
    guard = None
    if resolution.error is None:
        guard = _environment.run_guard(resolution, to_write, to_read)
    code = _environment.emit_guard(resolution, guard, out)
    return EXIT_GUARD if code else EXIT_OK


def _now_text() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _cmd_checkpoint(args: argparse.Namespace, deps: Deps, out: Out) -> int:
    from .report_p3 import TargetInfo, build_checkpoint_p3, compare_runs, write_checkpoint_p3  # noqa: PLC0415

    def body(d: Deps, o: Out) -> int:
        log = logging.getLogger(LOGGER_NAME)
        started = _now_text()
        first = run_pipeline_detailed(deps=d)
        _print_result(first, o)
        second = run_pipeline_detailed(deps=d, full_reload=True) if first.succeeded else None
        if second is not None:
            _print_result(second, o)
        hygiene = None
        try:
            hygiene = _run_hygiene(d)
        except Exception as exc:  # noqa: BLE001 - báo cáo vẫn được sinh, mục vệ sinh để trống
            log.warning("Không quét được vệ sinh công bố: %s", type(exc).__name__)
        runs = (first, second or first)
        info = second.target_info if second is not None and second.target_info else first.target_info
        text = build_checkpoint_p3(
            runs[0].result,
            runs[1].result,
            info or TargetInfo(kind="UNKNOWN"),
            watermarks_before=first.watermarks_before,
            upsert_counts=(first.upsert_counts, second.upsert_counts if second is not None else None),
            hygiene=hygiene,
            started_at=started,
            finished_at=_now_text(),
            mask_values=d.config.mask_values if d.config is not None else (),
        )
        path = write_checkpoint_p3(text, local_dir=d.local_dir)
        o(f"Đã ghi Checkpoint_Report_P3: {path.name} trong Local_Work_Dir")
        if not first.succeeded:
            return exit_code_for(first)
        if second is not None and not second.succeeded:
            return exit_code_for(second)
        if not compare_runs(runs[0].result, runs[1].result).idempotent:
            o("Hai lần chạy cho số dòng khác nhau: KHÔNG idempotent.")
            return EXIT_CHECKPOINT
        if hygiene is None or not getattr(hygiene, "passed", False):
            o("Vệ sinh công bố chưa đạt hoặc không quét được.")
            return EXIT_HYGIENE
        o("Checkpoint đạt: hai lần chạy cho cùng số dòng.")
        return EXIT_OK

    return _with_logging(deps, out, body)


_COMMANDS: dict[str, Callable[[argparse.Namespace, Deps, Out], int]] = {
    "run": _cmd_run,
    "backfill": _cmd_run,
    "dwh-start": _cmd_dwh,
    "dwh-status": _cmd_dwh,
    "dwh-stop": _cmd_dwh,
    "hygiene": _cmd_hygiene,
    "checkpoint": _cmd_checkpoint,
}


def main(argv: Sequence[str] | None = None, *, deps: Deps | None = None, out: Out | None = None) -> int:
    """Điểm vào CLI; trả exit code. ``deps``/``out`` chỉ dùng cho test."""
    parser = build_parser()
    try:
        args = parser.parse_args(None if argv is None else list(argv))
    except SystemExit as exc:  # --help (0) hoặc tham số sai (2)
        code = exc.code
        return code if isinstance(code, int) else EXIT_INPUT
    printer: Out = out or print
    d = deps if deps is not None else default_deps()
    try:
        guarded = _env_guard(args.command, d, printer)
        if guarded != EXIT_OK:
            return guarded
        return _COMMANDS[args.command](args, d, printer)
    except Exception as exc:  # noqa: BLE001 - không để traceback lộ giá trị
        printer(f"Lỗi không mong đợi ({type(exc).__name__})")
        return EXIT_OTHER


if __name__ == "__main__":
    sys.exit(main())
