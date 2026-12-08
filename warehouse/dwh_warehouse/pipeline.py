"""Điều phối lệnh ``verify`` và ``cleanup`` của Warehouse_Tool (design mục 16, quyết định D21).

Luồng ``verify`` (mỗi bước ghi ``CheckResult`` theo danh sách check_id của design):

1. Xóa biến libpq ``PG*`` khỏi môi trường của tiến trình, sinh ``run_id`` mới.
2. ``V18_APPENDS``: append ``.gitignore`` (``warehouse/local/``), ``.env.example``, ``README.md``.
   Lỗi → dừng trước khi tạo bất kỳ file nào trong ``warehouse/local/`` (exit 2).
3. ``S04_INPUT_FILES``: đọc Phase1_Snapshot, Confirmed_Meanings_File, Schema_Manifest,
   Source_Mapping_File.
4. ``S01_MIGRATION_FILENAMES``, ``S02_MIGRATION_LINT``, ``S03_MAPPING_OFFLINE``.
5. Embedded_PG (chỉ khi S01, S02, S04 đạt): ``V01`` start → kết nối Migration_Runner →
   ``V02``/``V03`` server_info → ``V04`` apply lần 1 → ``V05`` Schema_Manifest, ``V06`` quy ước →
   ``V07`` số dòng, ``V08`` Unknown_Member, ``V09`` ``dim_date``, ``V10`` ``dim_time`` → ``V11`` probe →
   ``V12`` Mapping_Checker trên catalog → ``V13`` apply lần 2 + so catalog và số dòng.
   ``stop`` luôn chạy trong ``finally`` (``V14``); ``delete`` chỉ khi không ``--keep-data-dir`` và
   ``stop`` đã xác nhận (``V15``). Apply lần 1 lỗi → V05–V13 ``SKIPPED`` kèm lý do.
6. ``V16_DESIGN_DOC``: ``update_doc`` (``ensure_doc`` + ``replace_blocks`` + ``check_doc``).
7. ``V17_COMPOSE_FILE``: ``yaml.safe_load`` + ``check_compose``; không chạy ``docker``.
8. ``H01``–``H05``: ``run_hygiene``. Chỉ ở bước này (sau khi Embedded_PG đã dừng) mới đọc ``.env``.
9. Ghi Verification_Report và Checkpoint_Report_P2 (khi ``.gitignore`` đã có ``warehouse/local/``),
   trả exit code theo ``report.exit_code`` (ưu tiên 6, 3, 2, 5, 4).

Guard từ chối (``TargetRejected``, ``GitGuardViolation``, ``GuardViolation``) → ``G01_GUARD`` (exit 3).
Exception không lường trước ở một bước → ``X01_UNEXPECTED_ERROR`` (exit 1), các bước sau vẫn chạy và
báo cáo vẫn được ghi.

Mọi phụ thuộc I/O nằm trong ``Deps`` để test thay bằng bản giả: server factory, manager/runner
factory, ``connect``, thao tác đọc catalog/dữ liệu, ``GitRunner``, môi trường, đồng hồ, bộ ghi báo cáo.

Log không chứa URI, cổng, mật khẩu hay host nguồn. Giá trị mật khẩu/host đọc ở bước hygiene được
chuyển cho ``Deps.mask_sink`` (để CLI che log) và cho ``write_reports(mask_values=...)``; không được
lưu trong kết quả trả về.
"""

from __future__ import annotations

import json
import logging
import os
import platform
import time
from collections.abc import Callable, Iterable, MutableMapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import paths as _paths
from .appenders import apply_appends, plan_gitignore
from .calendar_model import (
    EXPECTED_DATE_TABLE_ROWS,
    EXPECTED_TIME_TABLE_ROWS,
    check_dim_date,
    check_dim_time,
)
from .compose_check import ComposeParseError, check_compose, example_var_names, parse_compose_text
from .design_doc import update_doc
from .embedded_pg import (
    DeleteResult,
    EmbeddedPgManager,
    EmbeddedPgUnavailable,
    check_server_info,
    new_run_id,
    pgserver_factory,
)
from .hygiene import CHECK_IDS as HYGIENE_CHECK_IDS
from .hygiene import read_scan_secrets, run_hygiene
from .manifest import ManifestFormatError, check_conventions, diff, load_manifest, to_catalog_shape
from .mapping import (
    MappingFormatError,
    SnapshotFormatError,
    check_against_catalog,
    load_mapping,
    snapshot_from_raw,
    validate_offline,
)
from .migrations import lint_migration_set, load_migration_set
from .models import CatalogSnapshot, CheckResult
from .phase1 import load_phase1_modules
from .report import (
    CHECK_IDS,
    GUARD_CHECK_ID,
    UNEXPECTED_CHECK_ID,
    RunResult,
    VerificationReport,
    build_report,
    write_reports,
)
from .runner import MigrationRunner, TargetRejected, scrub_libpq_env

__all__ = [
    "DbOps",
    "Deps",
    "LOGGER_NAME",
    "MAX_DETAILS",
    "POSTGRES_LOG_LOGGER_NAME",
    "PG_CHECK_IDS",
    "RepoPaths",
    "VerifyOutcome",
    "default_db_ops",
    "default_deps",
    "run_cleanup",
    "run_verify",
    "verify",
]

LOGGER_NAME = "dwh_warehouse.pipeline"
# Log postgres (tối đa 50 dòng cuối) chỉ dành cho run.log; CLI định tuyến logger này ra file.
POSTGRES_LOG_LOGGER_NAME = "dwh_warehouse.postgres_log"
MAX_DETAILS = 200

log = logging.getLogger(LOGGER_NAME)
_pg_log = logging.getLogger(POSTGRES_LOG_LOGGER_NAME)

# Check của bước Embedded_PG (bỏ qua toàn bộ khi điều kiện tiên quyết không đạt).
PG_CHECK_IDS: tuple[str, ...] = (
    "V01_EMBEDDED_PG_START", "V02_PG_MAJOR_16", "V03_LOOPBACK_ONLY",
    "V04_APPLY_FIRST", "V05_SCHEMA_MANIFEST", "V06_CONVENTIONS", "V07_ROW_COUNTS",
    "V08_UNKNOWN_MEMBERS", "V09_DIM_DATE_CONTENT", "V10_DIM_TIME_CONTENT", "V11_CONSTRAINT_PROBES",
    "V12_MAPPING_CATALOG", "V13_REAPPLY_IDEMPOTENT",
)
_AFTER_APPLY_IDS: tuple[str, ...] = PG_CHECK_IDS[4:]  # V05..V13
_CLEANUP_IDS: tuple[str, ...] = ("V14_STOP", "V15_DELETE")
_STATIC_IDS: tuple[str, ...] = (
    "S04_INPUT_FILES", "S01_MIGRATION_FILENAMES", "S02_MIGRATION_LINT", "S03_MAPPING_OFFLINE",
)
_GUARD_EXCEPTION_NAMES = frozenset({"GitGuardViolation", "GuardViolation"})


# ---------------------------------------------------------------------------
# Đường dẫn theo gốc Git_Repo (cho phép test dùng repo tạm)
# ---------------------------------------------------------------------------


def _under(root: Path, default_path: Path) -> Path:
    return root / default_path.relative_to(_paths.REPO_ROOT)


# Giá trị mặc định của ``RepoPaths.for_root(env=...)``: Active_Environment của Git_Repo.
_ACTIVE_ENV: object = object()


def _env_file_for(env: str | None, root: Path) -> Path:
    """Env_Secret_File dưới ``root`` theo ``environment.select_secret``; thiếu → ``.env`` (DEV)."""
    if env is None:
        return root / ".env"
    choice = _paths.environment.select_secret(env, lambda p: p.is_file(), root)
    if choice.path is not None:
        return choice.path
    return root / (".env" if env == "dev" else choice.expected_name)


@dataclass(frozen=True)
class RepoPaths:
    """Các đường dẫn của ``paths.py`` tính lại từ ``root``."""

    root: Path
    migrations_dir: Path
    manifest: Path
    compose: Path
    local_dir: Path
    pg_root: Path
    source_mapping: Path
    snapshot: Path
    confirmed_meanings: Path
    design_doc: Path
    gitignore: Path
    env_example: Path
    env_file: Path

    @classmethod
    def for_root(cls, root: Path, env: str | None | object = _ACTIVE_ENV) -> "RepoPaths":
        """Đường dẫn dưới ``root``; Env_Local_Root qua ``environment.roots_for(env, root)``.

        ``env`` mặc định là Active_Environment của Git_Repo (``paths.ENV_RESOLUTION``); ``None`` →
        Unresolved_Layout. Committable inputs tính theo vị trí tương đối cố định.
        """
        r = Path(root)
        env_name = _paths.ENV_RESOLUTION.environment if env is _ACTIVE_ENV else env
        roots = _paths.environment.roots_for(env_name, r)
        local = roots.warehouse_local
        return cls(
            root=r,
            migrations_dir=_under(r, _paths.MIGRATIONS_DIR),
            manifest=_under(r, _paths.MANIFEST_PATH),
            compose=_under(r, _paths.COMPOSE_PATH),
            local_dir=local,
            pg_root=local / _paths.LOCAL_PG_ROOT.name,
            source_mapping=local / _paths.SOURCE_MAPPING_PATH.name,
            snapshot=roots.discovery_output / _paths.SNAPSHOT_PATH.name,
            confirmed_meanings=roots.discovery_output / _paths.CONFIRMED_MEANINGS_PATH.name,
            design_doc=roots.docs / _paths.DESIGN_DOC_PATH.name,
            gitignore=r / ".gitignore",
            env_example=r / ".env.example",
            env_file=_env_file_for(env_name, r),
        )

    def rel(self, path: Path) -> str:
        try:
            return Path(path).relative_to(self.root).as_posix()
        except ValueError:
            return Path(path).name


# ---------------------------------------------------------------------------
# Phụ thuộc
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DbOps:
    """Thao tác đọc trên Embedded_PG (mặc định: ``catalog`` và ``checks``)."""

    read_catalog: Callable[[Any], CatalogSnapshot]
    row_counts: Callable[[Any, Iterable[str]], dict[str, int]]
    check_unknown_members: Callable[[Any, Any], list[CheckResult]]
    fetch_dim_date: Callable[[Any], list[Any]]
    fetch_dim_time: Callable[[Any], list[Any]]
    run_constraint_probes: Callable[[Any], list[Any]]
    pg_error: type[BaseException]


def default_db_ops() -> DbOps:
    """Import trễ ``psycopg2`` (qua ``catalog``/``checks``): chỉ nạp sau khi môi trường đã được dọn."""
    import psycopg2  # noqa: PLC0415

    from . import catalog, checks  # noqa: PLC0415

    return DbOps(
        read_catalog=catalog.read_catalog,
        row_counts=catalog.row_counts,
        check_unknown_members=checks.check_unknown_members,
        fetch_dim_date=checks.fetch_dim_date,
        fetch_dim_time=checks.fetch_dim_time,
        run_constraint_probes=checks.run_constraint_probes,
        pg_error=psycopg2.Error,
    )


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _process_environ() -> MutableMapping[str, str]:
    return os.environ


@dataclass
class Deps:
    """Mọi phụ thuộc I/O của ``verify``/``cleanup``.

    - ``manager_factory(pg_root, run_id)``: mặc định ``EmbeddedPgManager(pg_root, run_id,
      server_factory, clock)``.
    - ``runner_factory(target, manager)``: mặc định ``MigrationRunner(target, manager, connect,
      environ=environ, error_class=db_ops().pg_error)``.
    - ``git_runner_factory(repo_root)``: mặc định ``phase1.GitRunner(repo_root)``.
    - ``mask_sink(values)``: nhận giá trị mật khẩu/host đọc ở bước hygiene (để CLI che log).
    """

    repo_root: Path = _paths.REPO_ROOT
    pg_root: Path | None = None
    environ: MutableMapping[str, str] = field(default_factory=_process_environ)
    server_factory: Callable[..., Any] = pgserver_factory
    manager_factory: Callable[[Path, str], Any] | None = None
    connect: Callable[..., Any] | None = None
    runner_factory: Callable[[Any, Any], Any] | None = None
    db_ops: Callable[[], DbOps] = default_db_ops
    phase1_loader: Callable[[], Any] = load_phase1_modules
    git_runner_factory: Callable[[Path], Any] | None = None
    hygiene_runner: Callable[..., Any] = run_hygiene
    report_writer: Callable[..., Any] = write_reports
    clock: Callable[[], float] = time.monotonic
    now: Callable[[], datetime] = _utcnow
    run_id_factory: Callable[[], str] | None = None
    python_version: str = field(default_factory=platform.python_version)
    mask_sink: Callable[[tuple[str, ...]], None] | None = None


def default_deps() -> Deps:
    return Deps()


@dataclass(frozen=True)
class VerifyOutcome:
    """Kết quả ``verify``. Không chứa Secret: báo cáo đã chuẩn hóa và exit code."""

    report: VerificationReport
    exit_code: int
    reports_written: bool
    report_paths: tuple[Path, ...] = ()


# ---------------------------------------------------------------------------
# Trạng thái một lần chạy
# ---------------------------------------------------------------------------


def _cap(details: Sequence[dict]) -> tuple[dict, ...]:
    if len(details) <= MAX_DETAILS:
        return tuple(details)
    kept = list(details[: MAX_DETAILS - 1])
    kept.append({"omitted": len(details) - len(kept)})
    return tuple(kept)


def _plain(v: Any) -> Any:
    if isinstance(v, tuple):
        return [_plain(x) for x in v]
    if isinstance(v, (list, set, frozenset)):
        return [_plain(x) for x in v]
    return v


@dataclass
class _State:
    run_id: str
    started_at: str
    keep_data_dir: bool
    checks: dict[str, CheckResult] = field(default_factory=dict)
    # đầu vào
    snapshot_raw: Any = None
    snapshot: Any = None
    meanings_raw: Any = None
    manifest: Any = None
    mapping: Any = None
    mset: Any = None
    # Embedded_PG
    server_info: Any = None
    embedded_pg_error: str | None = None
    first_apply: Any = None
    reapply: Any = None
    reapply_catalog_equal: bool | None = None
    reapply_row_counts_equal: bool | None = None
    row_counts: dict[str, int] = field(default_factory=dict)
    catalog: CatalogSnapshot | None = None
    probes: tuple[Any, ...] = ()
    mapping_ran: bool = False
    mapping_findings: set[Any] = field(default_factory=set)
    stop: Any = None
    delete: Any = None
    run_dir: str | None = None
    # sau Embedded_PG
    design_doc: Any = None
    hygiene: Any = None
    masks: tuple[str, ...] = field(default=(), repr=False)

    def put(self, result: CheckResult) -> None:
        self.checks[result.check_id] = result
        log.info("%s %s", result.check_id, result.status)

    def passed(self, check_id: str) -> bool:
        c = self.checks.get(check_id)
        return c is not None and c.status in ("PASSED", "INFO")

    def skip(self, check_ids: Iterable[str], reason: str) -> None:
        for cid in check_ids:
            if cid not in self.checks:
                self.put(CheckResult(cid, "SKIPPED", None, None, ({"reason": reason},)))

    def add_failure(self, check_id: str, detail: dict) -> None:
        prev = self.checks.get(check_id)
        details = (*(prev.details if prev is not None else ()), detail)
        count = len(details)
        self.put(CheckResult(check_id, "FAILED", 0, count, _cap(details)))

    def ordered_checks(self) -> tuple[CheckResult, ...]:
        order = {cid: i for i, cid in enumerate(CHECK_IDS)}
        return tuple(sorted(self.checks.values(), key=lambda c: (order.get(c.check_id, len(order)), c.check_id)))


def _result(check_id: str, ok: bool, expected: Any, observed: Any, details: Sequence[dict] = ()) -> CheckResult:
    return CheckResult(check_id, "PASSED" if ok else "FAILED", expected, observed, _cap(list(details)))


def _is_guard(exc: BaseException) -> bool:
    return isinstance(exc, TargetRejected) or type(exc).__name__ in _GUARD_EXCEPTION_NAMES


def _guard_detail(step: str, exc: BaseException) -> dict:
    reason = getattr(exc, "reason", None)
    return {"step": step, "error": type(exc).__name__, "reason": str(reason) if reason else None}


def _guarded(st: _State, step: str, fn: Callable[[], None]) -> None:
    """Chạy một bước; guard từ chối → ``G01_GUARD``, exception khác → ``X01_UNEXPECTED_ERROR``."""
    try:
        fn()
    except Exception as exc:  # noqa: BLE001 - mọi lỗi của một bước được ghi vào báo cáo
        if _is_guard(exc):
            log.error("Guard từ chối ở bước %s: %s", step, type(exc).__name__)
            st.add_failure(GUARD_CHECK_ID, _guard_detail(step, exc))
        else:
            log.error("Lỗi không lường trước ở bước %s (%s)", step, type(exc).__name__, exc_info=True)
            st.add_failure(UNEXPECTED_CHECK_ID, {"step": step, "error": type(exc).__name__})


def _rollback(conn: Any) -> None:
    try:
        if not getattr(conn, "autocommit", False):
            conn.rollback()
    except Exception:  # noqa: BLE001
        log.debug("rollback lỗi", exc_info=True)


# ---------------------------------------------------------------------------
# Bước 2: append file đã chấp nhận
# ---------------------------------------------------------------------------


def _step_appends(st: _State, rp: RepoPaths) -> None:
    try:
        res = apply_appends(rp.root)
    except OSError as exc:
        detail: dict[str, Any] = {"error": type(exc).__name__}
        filename = getattr(exc, "filename", None)
        if filename:
            detail["file"] = rp.rel(Path(filename))
        elif exc.args and isinstance(exc.args[0], str) and type(exc).__name__ == "AppendError":
            detail["reason"] = exc.args[0]
        log.error("Không append được file đã chấp nhận (%s)", type(exc).__name__)
        st.put(CheckResult("V18_APPENDS", "FAILED", "APPENDED", None, (detail,)))
        return
    st.put(CheckResult(
        "V18_APPENDS", "PASSED", None,
        {"appended": list(res.appended), "unchanged": list(res.unchanged)},
        ({"env_vars_added": list(res.env_vars_added)},) if res.env_vars_added else (),
    ))


def _gitignore_ok(rp: RepoPaths) -> bool:
    """``.gitignore`` đã có ``warehouse/local/`` (điều kiện để ghi file vào Local_Work_Dir)."""
    try:
        with open(rp.gitignore, "r", encoding="utf-8", newline="") as fh:
            text = fh.read()
    except (OSError, UnicodeDecodeError):
        return False
    return plan_gitignore(text) is None


# ---------------------------------------------------------------------------
# Bước 3–4: đầu vào và kiểm tra tĩnh
# ---------------------------------------------------------------------------


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _step_inputs(st: _State, rp: RepoPaths) -> None:
    problems: list[dict] = []

    def problem(path: Path, json_path: str, reason: str) -> None:
        problems.append({"file": rp.rel(path), "json_path": json_path, "reason": reason})

    try:
        raw = _read_json(rp.snapshot)
        st.snapshot = snapshot_from_raw(raw)
        st.snapshot_raw = raw
    except (OSError, UnicodeDecodeError) as exc:
        problem(rp.snapshot, "$", f"không đọc được file ({type(exc).__name__})")
    except json.JSONDecodeError as exc:
        problem(rp.snapshot, "$", f"JSON không hợp lệ (dòng {exc.lineno}, cột {exc.colno})")
    except SnapshotFormatError as exc:
        problem(rp.snapshot, exc.json_path, exc.reason)

    try:
        raw = _read_json(rp.confirmed_meanings)
        if not isinstance(raw, dict) or not isinstance(raw.get("columns"), dict):
            problem(rp.confirmed_meanings, "$.columns", "phải là object")
        else:
            st.meanings_raw = raw
    except (OSError, UnicodeDecodeError) as exc:
        problem(rp.confirmed_meanings, "$", f"không đọc được file ({type(exc).__name__})")
    except json.JSONDecodeError as exc:
        problem(rp.confirmed_meanings, "$", f"JSON không hợp lệ (dòng {exc.lineno}, cột {exc.colno})")

    try:
        st.manifest = load_manifest(rp.manifest)
    except ManifestFormatError as exc:
        problem(rp.manifest, exc.json_path, exc.reason)

    try:
        st.mapping = load_mapping(rp.source_mapping)
    except MappingFormatError as exc:
        problem(rp.source_mapping, exc.json_path, exc.reason)

    st.put(CheckResult("S04_INPUT_FILES", "FAILED" if problems else "PASSED", 0, len(problems),
                       _cap(problems)))


def _step_static(st: _State, rp: RepoPaths) -> None:
    # S01 + S02
    try:
        mset = load_migration_set(rp.migrations_dir)
    except OSError as exc:
        st.put(CheckResult("S01_MIGRATION_FILENAMES", "FAILED", None, None,
                           ({"file": rp.rel(rp.migrations_dir), "error": type(exc).__name__},)))
        st.skip(["S02_MIGRATION_LINT"], "S01_MIGRATION_FILENAMES_FAILED")
    else:
        violations = [{"code": v.code, "name": v.name, "detail": v.detail} for v in mset.violations]
        st.put(_result("S01_MIGRATION_FILENAMES", mset.ok, 0, len(violations), violations))
        if mset.ok:
            st.mset = mset
            findings = [{"file": f.file, "line": f.line, "code": f.code, "detail": f.detail}
                        for f in lint_migration_set(mset)]
            st.put(_result("S02_MIGRATION_LINT", not findings, 0, len(findings), findings))
        else:
            st.skip(["S02_MIGRATION_LINT"], "S01_MIGRATION_FILENAMES_FAILED")

    # S03
    if st.mapping is None or st.snapshot is None:
        st.skip(["S03_MAPPING_OFFLINE"], "INPUT_UNAVAILABLE")
        return
    offline = validate_offline(st.mapping, st.snapshot, st.meanings_raw)
    st.mapping_findings.update(offline)
    st.put(_result("S03_MAPPING_OFFLINE", not offline, 0, len(offline), [_mapping_detail(f) for f in offline]))


def _mapping_detail(f: Any) -> dict:
    return {"code": f.code, "dwh_table": f.dwh_table, "dwh_column": f.dwh_column, "detail": f.detail}


# ---------------------------------------------------------------------------
# Bước 5: Embedded_PG
# ---------------------------------------------------------------------------


def _make_manager(deps: Deps, pg_root: Path, run_id: str) -> Any:
    if deps.manager_factory is not None:
        return deps.manager_factory(pg_root, run_id)
    return EmbeddedPgManager(pg_root, run_id, deps.server_factory, deps.clock)


def _make_runner(deps: Deps, target: Any, manager: Any, ops: DbOps) -> Any:
    if deps.runner_factory is not None:
        return deps.runner_factory(target, manager)
    return MigrationRunner(target, manager, deps.connect, environ=deps.environ, error_class=ops.pg_error)


def _applied_detail(result: Any) -> list[dict]:
    failed = result.failed
    if failed is None:
        return []
    return [{"file": failed.name, "pgcode": failed.pgcode, "message": failed.message}]


def _step_pg(st: _State, deps: Deps, rp: RepoPaths) -> None:
    blockers = [cid for cid in ("S04_INPUT_FILES", "S01_MIGRATION_FILENAMES", "S02_MIGRATION_LINT")
                if not st.passed(cid)]
    if blockers or st.mset is None or st.manifest is None:
        reason = "PRECONDITION_FAILED:" + ",".join(blockers or ["INPUT_UNAVAILABLE"])
        # V01–V03 không được ghi SKIPPED: nhóm exit 6 của chúng sẽ che nguyên nhân thật (exit 2).
        st.skip(PG_CHECK_IDS[3:] + _CLEANUP_IDS, reason)
        return

    ops = deps.db_ops()
    pg_root = deps.pg_root if deps.pg_root is not None else rp.pg_root
    manager = _make_manager(deps, pg_root, st.run_id)
    st.run_dir = str(manager.run_dir) if getattr(manager, "run_dir", None) is not None else None
    runner: Any = None
    try:
        try:
            target = manager.start()
        except EmbeddedPgUnavailable as exc:
            st.embedded_pg_error = exc.cause if exc.detail is None else f"{exc.cause}: {exc.detail}"
            log.error("Embedded_PG không khởi chạy được: %s", st.embedded_pg_error)
            for line in exc.log_tail:
                _pg_log.info("%s", line)
            st.put(CheckResult("V01_EMBEDDED_PG_START", "FAILED", "STARTED", exc.cause,
                               ({"cause": exc.cause, "detail": exc.detail},)))
            st.skip(PG_CHECK_IDS, "EMBEDDED_PG_UNAVAILABLE")
            return
        st.put(CheckResult("V01_EMBEDDED_PG_START", "PASSED", "STARTED", "STARTED"))

        runner = _make_runner(deps, target, manager, ops)
        conn = runner.connect()

        try:
            info = manager.server_info(conn)
        except (EmbeddedPgUnavailable, ops.pg_error) as exc:
            reason = exc.cause if isinstance(exc, EmbeddedPgUnavailable) else type(exc).__name__
            st.embedded_pg_error = f"SERVER_INFO_FAILED: {reason}"
            st.put(CheckResult("V03_LOOPBACK_ONLY", "FAILED", "LOOPBACK_ONLY", None,
                               ({"reason": "SERVER_INFO_FAILED", "error": reason},)))
            st.skip(PG_CHECK_IDS, "SERVER_INFO_FAILED")
            return
        st.server_info = info
        sc = check_server_info(info)
        st.put(_result("V02_PG_MAJOR_16", sc.major_ok, 16, info.server_version_num // 10000,
                       [{"server_version": info.server_version, "server_version_num": info.server_version_num}]))
        st.put(_result("V03_LOOPBACK_ONLY", sc.loopback_ok, "LOOPBACK_ONLY",
                       "LOOPBACK_ONLY" if sc.loopback_ok else "NOT_LOOPBACK",
                       [{"problem": p} for p in sc.problems if p != "MAJOR_VERSION"]))
        if not sc.ok:
            st.embedded_pg_error = ",".join(sc.problems)
            st.skip(PG_CHECK_IDS, "EMBEDDED_PG_CHECK_FAILED")
            return

        _verify_database(st, runner, conn, ops)
    finally:
        if runner is not None:
            try:
                runner.close()
            except Exception:  # noqa: BLE001
                log.debug("đóng connection lỗi", exc_info=True)
        _stop_and_delete(st, manager)


def _stop_and_delete(st: _State, manager: Any) -> None:
    stopped = False
    try:
        stop = manager.stop()
    except Exception as exc:  # noqa: BLE001 - vẫn ghi báo cáo
        log.error("Dừng Embedded_PG lỗi (%s)", type(exc).__name__)
        st.put(CheckResult("V14_STOP", "FAILED", "STOPPED", None, ({"error": type(exc).__name__},)))
    else:
        st.stop = stop
        stopped = bool(stop.stopped)
        st.put(CheckResult("V14_STOP", "PASSED" if stopped else "FAILED", "STOPPED",
                           stop.method, ({"stopped": stopped, "error": stop.error},)))

    path = st.run_dir or ""
    if st.keep_data_dir:
        st.delete = None
        st.put(CheckResult("V15_DELETE", "INFO", "KEPT", "KEPT", ({"reason": "KEEP_DATA_DIR"},)))
        log.info("Giữ lại data dir của Embedded_PG (--keep-data-dir)")
        return
    if not stopped:
        st.delete = DeleteResult(path=path, deleted=False, reason="NOT_STOPPED")
        st.put(CheckResult("V15_DELETE", "FAILED", "DELETED", "NOT_STOPPED", ({"reason": "NOT_STOPPED"},)))
        return
    try:
        result = manager.delete()
    except Exception as exc:  # noqa: BLE001
        st.put(CheckResult("V15_DELETE", "FAILED", "DELETED", None, ({"error": type(exc).__name__},)))
        return
    st.delete = result
    if result.deleted:
        st.put(CheckResult("V15_DELETE", "PASSED", "DELETED", "DELETED"))
    elif result.reason == "NOT_CREATED":
        st.put(CheckResult("V15_DELETE", "INFO", "DELETED", "NOT_CREATED", ({"reason": "NOT_CREATED"},)))
    else:
        st.put(CheckResult("V15_DELETE", "FAILED", "DELETED", "NOT_DELETED", ({"reason": result.reason},)))


class _DbFailed(Exception):
    pass


def _db(st: _State, conn: Any, ops: DbOps, check_id: str, fn: Callable[[], Any]) -> Any:
    """Chạy ``fn``; lỗi PostgreSQL → ``check_id`` FAILED, rollback, raise ``_DbFailed``."""
    try:
        return fn()
    except ops.pg_error as exc:
        _rollback(conn)
        st.put(CheckResult(check_id, "FAILED", None, None,
                           ({"error": type(exc).__name__, "pgcode": getattr(exc, "pgcode", None)},)))
        raise _DbFailed(check_id) from None


def _catalog_and_counts(conn: Any, ops: DbOps) -> tuple[CatalogSnapshot, dict[str, int]]:
    catalog = ops.read_catalog(conn)
    counts = ops.row_counts(conn, sorted(catalog.tables))
    _rollback(conn)
    return catalog, dict(counts)


def _verify_database(st: _State, runner: Any, conn: Any, ops: DbOps) -> None:
    from . import checks as ck  # noqa: PLC0415 - import trễ (psycopg2)

    manifest, mapping, mset = st.manifest, st.mapping, st.mset

    first = runner.apply(mset)
    st.first_apply = first
    applied = sum(1 for f in first.files if f.status == "APPLIED")
    st.put(_result("V04_APPLY_FIRST", first.ok, len(mset.files), applied, _applied_detail(first)))
    if not first.ok:
        st.skip(_AFTER_APPLY_IDS, "V04_APPLY_FIRST_FAILED")
        return
    _rollback(conn)

    # V05–V07: catalog, quy ước, số dòng
    catalog1: CatalogSnapshot | None = None
    counts1: dict[str, int] = {}
    try:
        catalog1, counts1 = _db(st, conn, ops, "V05_SCHEMA_MANIFEST", lambda: _catalog_and_counts(conn, ops))
    except _DbFailed:
        st.skip(("V06_CONVENTIONS", "V07_ROW_COUNTS", "V12_MAPPING_CATALOG", "V13_REAPPLY_IDEMPOTENT"),
                "CATALOG_UNAVAILABLE")
    if catalog1 is not None:
        st.catalog = catalog1
        st.row_counts = counts1
        diffs = diff(to_catalog_shape(manifest), catalog1)
        st.put(_result("V05_SCHEMA_MANIFEST", not diffs, 0, len(diffs), [
            {"kind": d.kind, "object_type": d.object_type, "key": d.key,
             "expected": _plain(d.expected), "observed": _plain(d.observed)} for d in diffs]))
        conv = check_conventions(catalog1, manifest)
        st.put(_result("V06_CONVENTIONS", not conv, 0, len(conv), [
            {"code": f.code, "object_type": f.object_type, "key": f.key, "detail": f.detail} for f in conv]))
        st.put(ck.aggregate("V07_ROW_COUNTS", ck.check_row_counts(counts1, manifest)))

    # V08–V10: Unknown_Member và lịch
    try:
        st.put(_db(st, conn, ops, "V08_UNKNOWN_MEMBERS",
                   lambda: ck.aggregate("V08_UNKNOWN_MEMBERS", ops.check_unknown_members(conn, manifest))))
    except _DbFailed:
        pass
    _rollback(conn)
    try:
        rows = _db(st, conn, ops, "V09_DIM_DATE_CONTENT", lambda: ops.fetch_dim_date(conn))
        st.put(ck.calendar_result("V09_DIM_DATE_CONTENT", check_dim_date(rows), len(rows), EXPECTED_DATE_TABLE_ROWS))
    except _DbFailed:
        pass
    _rollback(conn)
    try:
        rows = _db(st, conn, ops, "V10_DIM_TIME_CONTENT", lambda: ops.fetch_dim_time(conn))
        st.put(ck.calendar_result("V10_DIM_TIME_CONTENT", check_dim_time(rows), len(rows), EXPECTED_TIME_TABLE_ROWS))
    except _DbFailed:
        pass
    _rollback(conn)

    # V11: probe ràng buộc (transaction được rollback)
    try:
        probes = _db(st, conn, ops, "V11_CONSTRAINT_PROBES", lambda: ops.run_constraint_probes(conn))
        st.probes = tuple(probes)
        st.put(ck.probes_result(probes))
    except _DbFailed:
        pass
    _rollback(conn)

    # V12: Mapping_Checker trên catalog
    if catalog1 is not None and mapping is not None and st.snapshot is not None:
        found = check_against_catalog(mapping, catalog1, st.snapshot)
        st.mapping_findings.update(found)
        st.mapping_ran = True
        st.put(_result("V12_MAPPING_CATALOG", not found, 0, len(found), [_mapping_detail(f) for f in found]))
    else:
        st.skip(["V12_MAPPING_CATALOG"], "CATALOG_OR_MAPPING_UNAVAILABLE")

    # V13: áp dụng lại toàn bộ Migration_Set
    if catalog1 is None:
        return
    second = runner.apply(mset)
    st.reapply = second
    if not second.ok:
        st.put(CheckResult("V13_REAPPLY_IDEMPOTENT", "FAILED", "SAME_CATALOG_AND_ROW_COUNTS", "APPLY_FAILED",
                           _cap(_applied_detail(second))))
        return
    _rollback(conn)
    try:
        catalog2, counts2 = _db(st, conn, ops, "V13_REAPPLY_IDEMPOTENT", lambda: _catalog_and_counts(conn, ops))
    except _DbFailed:
        return
    catalog_equal = catalog1 == catalog2
    counts_equal = counts1 == counts2
    st.reapply_catalog_equal = catalog_equal
    st.reapply_row_counts_equal = counts_equal
    details: list[dict] = [
        {"kind": d.kind, "object_type": d.object_type, "key": d.key,
         "expected": _plain(d.expected), "observed": _plain(d.observed)} for d in diff(catalog1, catalog2)]
    if not catalog_equal and not details:
        details.append({"reason": "CATALOG_DETAIL_CHANGED"})  # ví dụ comment hoặc thứ tự cột
    for table in sorted(counts1.keys() | counts2.keys()):
        if counts1.get(table) != counts2.get(table):
            details.append({"table": table, "first": counts1.get(table), "second": counts2.get(table)})
    ok = catalog_equal and counts_equal
    st.put(CheckResult("V13_REAPPLY_IDEMPOTENT", "PASSED" if ok else "FAILED",
                       "SAME_CATALOG_AND_ROW_COUNTS",
                       {"catalog_equal": catalog_equal, "row_counts_equal": counts_equal}, _cap(details)))


# ---------------------------------------------------------------------------
# Bước 6–8: Design_Doc, Compose_File, hygiene
# ---------------------------------------------------------------------------


def _step_design_doc(st: _State, rp: RepoPaths) -> None:
    if st.mapping is None or st.manifest is None:
        st.skip(["V16_DESIGN_DOC"], "INPUT_UNAVAILABLE")
        return
    try:
        result = update_doc(rp.design_doc, st.mapping, st.manifest, st.meanings_raw, st.snapshot_raw)
    except OSError as exc:
        st.put(CheckResult("V16_DESIGN_DOC", "FAILED", None, None,
                           ({"file": rp.rel(rp.design_doc), "error": type(exc).__name__},)))
        return
    st.design_doc = result
    st.put(_result("V16_DESIGN_DOC", result.ok, 0, len(result.findings), [
        {"code": f.code, "line": f.line, "key": f.key, "detail": f.detail} for f in result.findings]))


def _step_compose(st: _State, rp: RepoPaths) -> None:
    rel = rp.rel(rp.compose)
    try:
        text = rp.compose.read_text(encoding="utf-8")
    except FileNotFoundError:
        st.put(CheckResult("V17_COMPOSE_FILE", "FAILED", None, None, ({"file": rel, "reason": "COMPOSE_MISSING"},)))
        return
    except (OSError, UnicodeDecodeError) as exc:
        st.put(CheckResult("V17_COMPOSE_FILE", "FAILED", None, None, ({"file": rel, "error": type(exc).__name__},)))
        return
    try:
        doc = parse_compose_text(text)
    except ComposeParseError as exc:
        st.put(CheckResult("V17_COMPOSE_FILE", "FAILED", None, None, (
            {"file": rel, "reason": "YAML_ERROR", "message": str(exc), "line": exc.line, "column": exc.column},)))
        return
    try:
        example_text = rp.env_example.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        example_text = ""
    findings = check_compose(doc, example_var_names(example_text))
    st.put(_result("V17_COMPOSE_FILE", not findings, 0, len(findings), [
        {"code": f.code, "service": f.service, "key": f.key, "detail": f.detail} for f in findings]))


def _step_hygiene(st: _State, deps: Deps, rp: RepoPaths) -> None:
    if st.snapshot_raw is None:
        st.skip(HYGIENE_CHECK_IDS, "SNAPSHOT_UNAVAILABLE")
        return
    try:
        phase1 = deps.phase1_loader()
        git = deps.git_runner_factory(rp.root) if deps.git_runner_factory is not None else phase1.GitRunner(rp.root)
        # Chỉ ở bước này (Embedded_PG đã dừng) mới đọc giá trị mật khẩu/host, để che log và báo cáo.
        secrets = read_scan_secrets(rp.env_file, phase1.parse_env_file, deps.environ)
        st.masks = tuple(v for v in (*secrets.passwords, *secrets.hosts) if v)
        del secrets
        if deps.mask_sink is not None and st.masks:
            deps.mask_sink(st.masks)
        result = deps.hygiene_runner(rp.root, st.snapshot_raw, phase1, git=git, environ=deps.environ)
    except ValueError as exc:
        if _is_guard(exc):
            raise
        log.error("Hygiene không chạy được (%s)", type(exc).__name__)
        for cid in HYGIENE_CHECK_IDS:
            st.put(CheckResult(cid, "FAILED", None, None, ({"reason": "HYGIENE_INPUT_ERROR",
                                                            "error": type(exc).__name__},)))
        return
    st.hygiene = result


# ---------------------------------------------------------------------------
# verify / cleanup
# ---------------------------------------------------------------------------


def _iso(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


def verify(keep_data_dir: bool = False, deps: Deps | None = None) -> VerifyOutcome:
    """Chạy toàn bộ luồng ``verify`` và trả ``VerifyOutcome`` (báo cáo đã ghi khi được phép)."""
    deps = deps if deps is not None else default_deps()
    rp = RepoPaths.for_root(deps.repo_root)

    scrubbed = scrub_libpq_env(deps.environ)
    if scrubbed:
        log.info("Đã xóa %d biến môi trường libpq khỏi tiến trình", len(scrubbed))
    run_id = deps.run_id_factory() if deps.run_id_factory is not None else new_run_id(deps.now())
    st = _State(run_id=run_id, started_at=_iso(deps.now()), keep_data_dir=keep_data_dir)
    log.info("verify run_id=%s", run_id)

    # Check bị bỏ qua được ghi SKIPPED kèm lý do, trừ khi nhóm exit của chúng sẽ che nguyên nhân thật:
    # V01–V03 (exit 6) chỉ có kết quả khi Embedded_PG được khởi chạy; bước dừng giữa chừng vì
    # exception chỉ để lại G01_GUARD / X01_UNEXPECTED_ERROR (kèm tên bước).
    _guarded(st, "appends", lambda: _step_appends(st, rp))
    if not st.passed("V18_APPENDS"):
        st.skip(_STATIC_IDS + PG_CHECK_IDS[3:] + _CLEANUP_IDS + ("V16_DESIGN_DOC", "V17_COMPOSE_FILE")
                + HYGIENE_CHECK_IDS, "APPENDS_FAILED")
    else:
        _guarded(st, "inputs", lambda: _step_inputs(st, rp))
        _guarded(st, "static", lambda: _step_static(st, rp))
        _guarded(st, "embedded_pg", lambda: _step_pg(st, deps, rp))
        _guarded(st, "design_doc", lambda: _step_design_doc(st, rp))
        _guarded(st, "compose", lambda: _step_compose(st, rp))
        _guarded(st, "hygiene", lambda: _step_hygiene(st, deps, rp))

    run = RunResult(
        run_id=st.run_id,
        started_at=st.started_at,
        finished_at=_iso(deps.now()),
        checks=st.ordered_checks(),
        python_version=deps.python_version,
        server_info=st.server_info,
        embedded_pg_error=st.embedded_pg_error,
        migration_files=tuple(st.mset.files) if st.mset is not None else (),
        first_apply=st.first_apply,
        reapply=st.reapply,
        reapply_catalog_equal=st.reapply_catalog_equal,
        reapply_row_counts_equal=st.reapply_row_counts_equal,
        row_counts=dict(st.row_counts),
        catalog=st.catalog,
        probes=st.probes,
        mapping_ran=st.mapping_ran,
        mapping_findings=tuple(sorted(st.mapping_findings)),
        hygiene=st.hygiene,
        design_doc=st.design_doc,
        design_doc_path=rp.rel(rp.design_doc),
        dropped_attributes=tuple(st.mapping.dropped_attributes) if st.mapping is not None else (),
        stop=st.stop,
        delete=st.delete,
        keep_data_dir=keep_data_dir,
        run_dir=st.run_dir,
    )
    report = build_report(run)
    code = report.exit_code
    written = False
    paths_written: tuple[Path, ...] = ()
    if _gitignore_ok(rp):
        pa = tuple(st.mapping.pa_status) if st.mapping is not None else ()
        questions = tuple(st.mapping.open_questions) if st.mapping is not None else ()
        try:
            out = deps.report_writer(report, pa, questions, mask_values=st.masks, local_dir=rp.local_dir)
            written = True
            paths_written = tuple(out) if out else ()
        except (OSError, ValueError) as exc:
            log.error("Không ghi được báo cáo (%s)", type(exc).__name__)
            if code == 0:
                code = 1
    else:
        log.error(".gitignore chưa có warehouse/local/; không ghi báo cáo vào Local_Work_Dir")
    log.info("verify kết thúc: %s, exit %d", report.status, code)
    return VerifyOutcome(report=report, exit_code=code, reports_written=written, report_paths=paths_written)


def run_verify(keep_data_dir: bool = False, deps: Deps | None = None) -> int:
    """Lệnh ``verify``: trả exit code (0 đạt; 1–6 theo bảng exit code của design)."""
    return verify(keep_data_dir, deps).exit_code


def run_cleanup(deps: Deps | None = None) -> int:
    """Lệnh ``cleanup``: dừng (nếu còn chạy) và xóa mọi ``warehouse/local/pg/run-*`` có file đánh dấu.

    Thư mục không có file đánh dấu hợp lệ được liệt kê và giữ nguyên. Trả 0 khi mọi thư mục được xóa
    (hoặc không có thư mục nào), 5 khi còn thư mục không xóa được.
    """
    deps = deps if deps is not None else default_deps()
    rp = RepoPaths.for_root(deps.repo_root)
    scrub_libpq_env(deps.environ)
    pg_root = deps.pg_root if deps.pg_root is not None else rp.pg_root
    run_id = deps.run_id_factory() if deps.run_id_factory is not None else new_run_id(deps.now())
    manager = _make_manager(deps, pg_root, run_id)
    results = manager.cleanup_all()
    for r in results:
        name = Path(r.path).name
        if r.deleted:
            log.info("cleanup: đã xóa %s", name)
        else:
            log.warning("cleanup: giữ nguyên %s (%s)", name, r.reason)
    if not results:
        log.info("cleanup: không có thư mục Embedded_PG nào")
    return 0 if all(r.deleted for r in results) else 5
