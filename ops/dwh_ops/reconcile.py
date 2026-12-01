"""Lệnh ``reconcile-source``: đối soát CCP_DB DEV với DWH (Req 1.1, 1.3, 9.3, 9.4, 9.10, 9.13, 10.4; design mục 12).

Thứ tự (mỗi bước lỗi thì dừng, không sang bước sau):

1. ``refuse_external`` (Phase 4): Env_File/biến môi trường đặt ``DWH_DB_*`` → mã 3
   ``EXTERNAL_TARGET_REFUSED`` trước mọi kết nối (Req 1.3, PA5-08).
2. Đầu vào, **trước khi kết nối** (lỗi → mã 2, Req 9.3): cấu hình CCP_DB của Phase 1
   (``load_config``), ``load_plan_inputs`` + ``build_extract_plan`` + ``validate_plan_against_snapshot``
   + ``build_row_mappings`` (Phase 3), Recon_Manifest + ``check_recon_manifest``,
   ``resolve_recon_specs`` (từ chối PII_Column, kiểu khóa ngoài D12), và dựng thử câu tổng hợp của mọi
   bảng (``SourceSession.statement``, không kết nối).
3. Persistent_DWH read-only (``dwh_session.dwh_read_only``): ``Refused`` → 3, ``DwhStartFailed`` → 7.
   Đọc watermark, Job_Run ``SUCCEEDED`` gần nhất, ``data_quality_log`` theo ``rule_code``,
   DWH_Aggregate mỗi bảng và DWH_Internal_Check. Watermark lưu cho cột khác cột watermark của
   Extract_Plan → mã 2 (không thể đếm Late_Row đúng).
4. CCP_DB DEV read-only (``SourceSession``: ``open_readonly`` + ``sql_guard``): ``SourceUnavailable`` →
   6, ``GuardViolation`` → 3, ``QueryTimeout``/``QueryError`` → 1. Chỉ bảng đã có watermark được truy
   vấn; bảng chưa có watermark là ``NOT_LOADED``.
4b. PA5-20: bảng mà phép so số dòng cho ``FAIL``/``DWH_GREATER`` được kiểm mức khóa: khóa nguồn qua
   khung ``recon_source_keys.sql`` (phân trang keyset, ``ReadOnlySession.query`` + ``sql_guard``), khóa
   và số đo DWH qua ``recon_dwh.dwh_key_rows`` (read-only); vượt ``MAX_KEY_CHECK_KEYS`` →
   ``KEY_CHECK_SKIPPED``. Giá trị khóa chỉ nằm trong bộ nhớ; chỉ số đếm được in hay ghi.
5. ``evaluate_table`` mỗi bảng → ghi Source_Reconciliation_File (``Decimal`` dạng chuỗi) →
   ``recon_exit_code`` (0 khi mọi bảng ``PASS`` hoặc ``SOURCE_DELETED`` và mọi DWH_Internal_Check
   đạt, ngược lại 5).

Source_Reconciliation_File chỉ được ghi khi bước 5 chạy tới cuối (lỗi kết nối không ghi đè file cũ).
Hai kết nối được đóng trong ``finally``. Mọi dòng in ra đi qua ``mask_output``; thông báo chỉ nêu
tên bảng DWH và loại lỗi, không nêu tên nguồn, câu SQL, host, cổng hay Secret.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from . import recon_dwh
from .dwh_session import close_quietly, dwh_read_only
from .exit_codes import (
    EXIT_CCP_UNAVAILABLE,
    EXIT_DWH_UNAVAILABLE,
    EXIT_GUARD,
    EXIT_INPUT,
    EXIT_OK,
    EXIT_OTHER,
)
from .masking_ops import mask_output
from .models import InternalCheck, Watermark
from .paths import ENV_PATH, MANIFEST_PATH, RECON_MANIFEST_PATH, SOURCE_RECON_PATH
from .recon_compare import (
    REASON_DWH_GREATER,
    STATUS_FAIL,
    STATUS_PASS,
    STATUS_SOURCE_DELETED,
    KeyCheck,
    TableRecon,
    compute_key_check,
    evaluate_table,
    key_check_skipped,
    key_normalizer,
    recon_exit_code,
)
from .recon_manifest import ReconTable, check_recon_manifest, load_recon_manifest
from .recon_spec import ReconTableSpec, resolve_recon_specs

__all__ = [
    "ReconcileDeps",
    "ReconInputs",
    "build_reconciliation",
    "run_reconcile",
]

PREFIX = "reconcile-source"

# PA5-20: trần số khóa mỗi phía của kiểm mức khóa; vượt trần → KEY_CHECK_SKIPPED (bảng giữ FAIL).
MAX_KEY_CHECK_KEYS = 500_000
KEY_PAGE_SIZE = 10_000
SKIP_KEY_LIMIT = "KEY_LIMIT"


class _Stop(Exception):
    """Dừng lệnh với mã thoát và thông báo (đã che khi in)."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# ---------------------------------------------------------------------------
# Phụ thuộc I/O
# ---------------------------------------------------------------------------


def _default_reused() -> Any:
    from .reuse import reused  # import trễ

    return reused()


def _read_json(path: Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def _default_write_text(path: Path, text: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


@dataclass
class ReconcileDeps:
    """Phụ thuộc I/O của ``run_reconcile``; test thay bằng fake.

    - ``local_deps``: ``LocalDwhDeps`` của Phase 4 (``None`` → mặc định, Persistent_DWH thật).
    - ``load_config()``: ``AppConfig`` của Phase 1 (mặc định ``load_config(env_path)``).
    - ``load_plan_inputs()`` → ``(snapshot, source_mapping, analysis)``; ``load_schema_manifest()``;
      ``load_recon_manifest()`` → ``tuple[ReconTable, ...]``.
    - ``open_dwh()`` → ``(target, conn)`` read-only (mặc định ``dwh_session.dwh_read_only``).
    - ``source_factory(config, pii)`` → đối tượng có ``statement``, ``open``, ``aggregate``, ``close``
      (mặc định ``recon_source.SourceSession``).
    - Hàm đọc DWH mặc định là hàm của ``recon_dwh``.
    """

    local_deps: Any | None = None
    reused_ns: Any | None = None
    env_path: Path = ENV_PATH
    load_config: Callable[[], Any] | None = None
    load_plan_inputs: Callable[[], tuple[Mapping[str, Any], Mapping[str, Any], Mapping[str, Any]]] | None = None
    load_schema_manifest: Callable[[], Mapping[str, Any]] = lambda: _read_json(MANIFEST_PATH)
    load_recon_manifest: Callable[[], Sequence[ReconTable]] = lambda: load_recon_manifest(RECON_MANIFEST_PATH)
    open_dwh: Callable[[], tuple[Any, Any]] | None = None
    source_factory: Callable[[Any, Mapping[str, frozenset[str]]], Any] | None = None
    read_watermarks: Callable[[Any], Mapping[str, Watermark]] = recon_dwh.read_watermarks
    last_succeeded_job: Callable[[Any], Any] = recon_dwh.last_succeeded_job
    dq_counts: Callable[[Any, int], Mapping[str, Mapping[str, int]]] = recon_dwh.dq_counts
    dwh_aggregate: Callable[[Any, ReconTable], Any] = recon_dwh.dwh_aggregate
    internal_checks: Callable[[Any], Sequence[InternalCheck]] = recon_dwh.internal_checks
    dwh_key_rows: Callable[[Any, ReconTable], Sequence[tuple[Any, Mapping[str, Any]]]] = recon_dwh.dwh_key_rows
    max_key_check_keys: int = MAX_KEY_CHECK_KEYS
    key_page_size: int = KEY_PAGE_SIZE
    output_path: Path = SOURCE_RECON_PATH
    write_text: Callable[[Path, str], None] = _default_write_text
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)
    out: Callable[[str], None] = print
    extra_secrets: tuple[str, ...] = field(default_factory=tuple)

    def r(self) -> Any:
        return self.reused_ns if self.reused_ns is not None else _default_reused()

    def local(self) -> Any:
        if self.local_deps is None:
            self.local_deps = self.r().default_local_deps()
        return self.local_deps

    def config(self) -> Any:
        if self.load_config is not None:
            return self.load_config()
        return self.r().load_config(self.env_path)

    def plan_inputs(self) -> tuple[Mapping[str, Any], Mapping[str, Any], Mapping[str, Any]]:
        if self.load_plan_inputs is not None:
            return self.load_plan_inputs()
        return self.r().load_plan_inputs()

    def dwh(self) -> tuple[Any, Any]:
        if self.open_dwh is not None:
            return self.open_dwh()
        return dwh_read_only(self.local(), reused_ns=self.r())

    def source(self, config: Any, pii: Mapping[str, frozenset[str]]) -> Any:
        if self.source_factory is not None:
            return self.source_factory(config, pii)
        from .recon_source import SourceSession

        return SourceSession(config=config, env_path=self.env_path, reused=self.r(), pii=pii)


# ---------------------------------------------------------------------------
# Tiện ích
# ---------------------------------------------------------------------------


def _reason(exc: BaseException) -> str:
    """Mã lý do ngắn của ngoại lệ (không kèm thông báo gốc có thể chứa tên nguồn)."""
    for attr in ("reason", "cause", "status"):
        value = getattr(exc, attr, None)
        if isinstance(value, str) and value:
            return value
    return type(exc).__name__


def _problems(exc: BaseException) -> list[str]:
    raw = getattr(exc, "problems", None)
    if isinstance(raw, (list, tuple)) and raw:
        return [str(p) for p in raw]
    return [type(exc).__name__]


def _iso(value: Any) -> str:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat(timespec="seconds")
    return str(value)


@dataclass(frozen=True)
class ReconInputs:
    """Đầu vào đã kiểm của lệnh (chỉ trong bộ nhớ; ``specs`` chứa tên nguồn)."""

    config: Any
    load_start_date: date
    specs: tuple[ReconTableSpec, ...]
    pii: Mapping[str, frozenset[str]]


# ---------------------------------------------------------------------------
# Các bước
# ---------------------------------------------------------------------------


def _load_inputs(deps: ReconcileDeps) -> ReconInputs:
    """Bước 2: mọi lỗi → ``_Stop(EXIT_INPUT)``; không kết nối database nào."""
    r = deps.r()
    try:
        config = deps.config()
    except getattr(r.config, "ConfigError", ValueError) as exc:
        raise _Stop(EXIT_INPUT, f"INPUT_INVALID cấu hình CCP_DB ({type(exc).__name__})") from None

    try:
        snapshot, source_mapping, analysis = deps.plan_inputs()
    except (OSError, ValueError) as exc:
        raise _Stop(EXIT_INPUT, f"INPUT_INVALID đầu vào Extract_Plan ({type(exc).__name__})") from None

    try:
        plan = r.build_extract_plan(snapshot, source_mapping, analysis)
    except r.ExtractPlanError as exc:
        raise _Stop(EXIT_INPUT, f"EXTRACT_PLAN_INVALID {len(_problems(exc))} vấn đề") from None
    drift = r.validate_plan_against_snapshot(plan, snapshot)
    if drift:
        raise _Stop(EXIT_INPUT, f"EXTRACT_PLAN_SNAPSHOT_MISMATCH {len(drift)} cột")

    try:
        schema_manifest = deps.load_schema_manifest()
        tables = tuple(deps.load_recon_manifest())
    except (OSError, ValueError) as exc:
        raise _Stop(EXIT_INPUT, f"INPUT_INVALID Schema_Manifest/Recon_Manifest ({type(exc).__name__})") from None
    manifest_problems = check_recon_manifest(tables, schema_manifest)
    if manifest_problems:
        raise _Stop(EXIT_INPUT, "RECON_MANIFEST_INVALID " + "; ".join(manifest_problems))

    row_mapping_error = getattr(getattr(r, "transform_rows", None), "RowMappingError", ValueError)
    try:
        mappings = r.build_row_mappings(source_mapping, schema_manifest)
    except row_mapping_error as exc:
        raise _Stop(EXIT_INPUT, f"ROW_MAPPINGS_INVALID {len(_problems(exc))} vấn đề") from None

    pii = r.pii_columns_from_snapshot(snapshot)
    specs, errors = resolve_recon_specs(
        tables, plan, mappings, schema_manifest, pii, cast_type_sql=r.cast_type_sql
    )
    if errors:
        raise _Stop(EXIT_INPUT, "RECON_SPEC_INVALID " + "; ".join(errors))

    return ReconInputs(
        config=config,
        load_start_date=plan.load_start_date,
        specs=tuple(specs),
        pii=pii,
    )


def _check_statements(source: Any, inputs: ReconInputs) -> None:
    """Dựng thử câu tổng hợp mọi bảng (không kết nối): PII hoặc khung SQL sai → mã 2."""
    for spec in inputs.specs:
        try:
            source.statement(spec, load_start_date=inputs.load_start_date, watermark_value=None)
            keys_statement = getattr(source, "keys_statement", None)
            if keys_statement is not None:
                keys_statement(spec, load_start_date=inputs.load_start_date)
        except (OSError, ValueError, TypeError) as exc:
            raise _Stop(
                EXIT_INPUT, f"SOURCE_STATEMENT_INVALID {spec.table.dwh_table} ({type(exc).__name__})"
            ) from None


@dataclass(frozen=True)
class _DwhSide:
    watermarks: Mapping[str, Watermark]
    dq_job_id: int | None
    dq: Mapping[str, Mapping[str, int]]
    aggregates: Mapping[str, Any]
    checks: tuple[InternalCheck, ...]


def _read_dwh(deps: ReconcileDeps, conn: Any, specs: Sequence[ReconTableSpec]) -> _DwhSide:
    watermarks = dict(deps.read_watermarks(conn))
    job = deps.last_succeeded_job(conn)
    job_id = None if job is None else int(job[0])
    dq = {} if job_id is None else {k: dict(v) for k, v in deps.dq_counts(conn, job_id).items()}
    aggregates = {s.table.dwh_table: deps.dwh_aggregate(conn, s.table) for s in specs}
    checks = tuple(deps.internal_checks(conn))
    return _DwhSide(watermarks=watermarks, dq_job_id=job_id, dq=dq, aggregates=aggregates, checks=checks)


def _check_watermark_columns(specs: Sequence[ReconTableSpec], watermarks: Mapping[str, Watermark]) -> None:
    for spec in specs:
        wm = watermarks.get(spec.logical)
        if wm is not None and wm.column != spec.watermark_column:
            raise _Stop(
                EXIT_INPUT, f"WATERMARK_COLUMN_MISMATCH {spec.table.dwh_table}: watermark đã lưu khác Extract_Plan"
            )


def _needs_key_check(
    specs: Sequence[ReconTableSpec], side: _DwhSide, sources: Mapping[str, Any]
) -> list[ReconTableSpec]:
    """Bảng mà phép so số dòng cho ``FAIL``/``DWH_GREATER`` (thuần; ``late_rows = 0`` vì ``DRIFT`` đứng trước)."""
    out: list[ReconTableSpec] = []
    for spec in specs:
        name = spec.table.dwh_table
        src = sources.get(name)
        if src is None or spec.logical not in side.watermarks:
            continue
        pre = evaluate_table(spec.table, src, side.aggregates[name], True, {})
        if pre.status == STATUS_FAIL and pre.reason == REASON_DWH_GREATER:
            out.append(spec)
    return out


def _key_check(
    deps: ReconcileDeps,
    source: Any,
    conn: Any,
    spec: ReconTableSpec,
    src: Any,
    side: _DwhSide,
    inputs: ReconInputs,
) -> KeyCheck:
    """Kiểm mức khóa một bảng (PA5-20): khóa nguồn qua ``ReadOnlySession``, khóa + số đo DWH read-only.

    Vượt ``max_key_check_keys`` ở bất kỳ phía nào → ``KEY_CHECK_SKIPPED``. Giá trị khóa chỉ nằm trong
    bộ nhớ của hàm này.
    """
    limit = int(deps.max_key_check_keys)
    dwh_rows = int(side.aggregates[spec.table.dwh_table].rows)
    if int(src.distinct_keys) > limit or dwh_rows > limit:
        return key_check_skipped(SKIP_KEY_LIMIT)
    keys = source.source_keys(
        spec, load_start_date=inputs.load_start_date, max_keys=limit, page_size=int(deps.key_page_size)
    )
    if keys is None:
        return key_check_skipped(SKIP_KEY_LIMIT)
    rows = deps.dwh_key_rows(conn, spec.table)
    if len(rows) > limit:
        return key_check_skipped(SKIP_KEY_LIMIT)
    return compute_key_check(
        keys, rows, spec.table.measures if spec.table.kind == "FACT" else (),
        normalize=key_normalizer(bool(getattr(spec, "key_numeric", False))),
    )


def build_reconciliation(
    specs: Sequence[ReconTableSpec],
    side: _DwhSide,
    sources: Mapping[str, Any],
    *,
    load_start_date: date,
    generated_at: str,
    key_checks: Mapping[str, KeyCheck] | None = None,
) -> tuple[list[TableRecon], dict[str, Any], int]:
    """Gán Recon_Status mỗi bảng và dựng nội dung Source_Reconciliation_File (thuần).

    ``sources``: ``{bảng dwh: SourceAggregate}`` chỉ cho bảng đã có watermark. ``key_checks``:
    ``{bảng dwh: KeyCheck}`` của kiểm mức khóa PA5-20 (chỉ bảng ``FAIL``/``DWH_GREATER``).
    Trả ``(kết quả từng bảng, nội dung file, mã thoát)``. ``warnings`` liệt kê bảng ``SOURCE_DELETED``
    (không chặn mã thoát).
    """
    checks_by_table = dict(key_checks or {})
    results: list[TableRecon] = []
    for spec in specs:
        name = spec.table.dwh_table
        results.append(
            evaluate_table(
                spec.table,
                sources.get(name),
                side.aggregates[name],
                spec.logical in side.watermarks,
                side.dq.get(name, {}),
                logical=spec.logical,
                key_check=checks_by_table.get(name),
            )
        )
    code = recon_exit_code(results, side.checks)
    payload = {
        "generated_at": generated_at,
        "load_start_date": load_start_date.isoformat(),
        "dq_job_id": side.dq_job_id,
        "overall": STATUS_PASS if code == EXIT_OK else "FAIL",
        "warnings": [t.dwh_table for t in results if t.status == STATUS_SOURCE_DELETED],
        "tables": [t.as_dict() for t in results],
        "internal_checks": [
            {"code": c.code, "left": int(c.left), "right": int(c.right), "ok": bool(c.ok)} for c in side.checks
        ],
    }
    return results, payload, code


# ---------------------------------------------------------------------------
# Lệnh
# ---------------------------------------------------------------------------


def run_reconcile(deps: ReconcileDeps | None = None) -> int:
    """Lệnh ``reconcile-source``: 0 / 1 / 2 / 3 / 5 / 6 / 7 (xem docstring module)."""
    deps = deps or ReconcileDeps()
    secrets: list[str] = [s for s in deps.extra_secrets if s]

    def say(text: str) -> None:
        deps.out(mask_output(f"{PREFIX}: {text}", secrets))

    r = deps.r()
    local = deps.local()
    secrets.extend(s for s in (getattr(local, "secrets", ()) or ()) if s)

    # 1. Từ chối đích External trước mọi việc khác.
    try:
        r.refuse_external(local.load_env())
    except r.Refused as exc:
        say(f"REFUSED {_reason(exc)}")
        return EXIT_GUARD

    conn: Any = None
    source: Any = None
    try:
        # 2. Đầu vào, trước khi kết nối.
        inputs = _load_inputs(deps)
        secrets.extend(s for s in (getattr(inputs.config, "secrets", ()) or ()) if s)
        host = getattr(getattr(inputs.config, "ccp", None), "host", None)
        if isinstance(host, str) and host.strip():
            secrets.append(host.strip())
        source = deps.source(inputs.config, inputs.pii)
        _check_statements(source, inputs)

        # 3. DWH read-only.
        try:
            _target, conn = deps.dwh()
        except r.Refused as exc:
            raise _Stop(EXIT_GUARD, f"REFUSED {_reason(exc)}") from None
        except r.DwhStartFailed as exc:
            raise _Stop(EXIT_DWH_UNAVAILABLE, f"DWH_UNAVAILABLE {_reason(exc)}") from None
        side = _read_dwh(deps, conn, inputs.specs)
        _check_watermark_columns(inputs.specs, side.watermarks)

        # 4. CCP_DB DEV read-only, chỉ bảng đã có watermark.
        loaded = [s for s in inputs.specs if s.logical in side.watermarks]
        sources: dict[str, Any] = {}
        if loaded:
            try:
                source.open()
            except r.SourceUnavailable as exc:
                raise _Stop(EXIT_CCP_UNAVAILABLE, f"CCP_UNAVAILABLE {_reason(exc)}") from None
            for spec in loaded:
                name = spec.table.dwh_table
                try:
                    sources[name] = source.aggregate(
                        spec,
                        load_start_date=inputs.load_start_date,
                        watermark_value=side.watermarks[spec.logical].value,
                    )
                except r.SourceUnavailable as exc:
                    raise _Stop(EXIT_CCP_UNAVAILABLE, f"CCP_UNAVAILABLE {_reason(exc)} ({name})") from None
                except r.GuardViolation:
                    raise _Stop(EXIT_GUARD, f"GUARD_VIOLATION câu tổng hợp {name}") from None
                except r.QueryTimeout:
                    raise _Stop(EXIT_OTHER, f"QUERY_TIMEOUT {name}") from None
                except r.QueryError:
                    raise _Stop(EXIT_OTHER, f"QUERY_ERROR {name}") from None

        # 4b. PA5-20: kiểm mức khóa cho bảng FAIL/DWH_GREATER theo số dòng (chỉ số đếm ra ngoài).
        key_checks: dict[str, KeyCheck] = {}
        for spec in _needs_key_check(inputs.specs, side, sources):
            name = spec.table.dwh_table
            try:
                key_checks[name] = _key_check(deps, source, conn, spec, sources[name], side, inputs)
            except r.SourceUnavailable as exc:
                raise _Stop(EXIT_CCP_UNAVAILABLE, f"CCP_UNAVAILABLE {_reason(exc)} ({name})") from None
            except r.GuardViolation:
                raise _Stop(EXIT_GUARD, f"GUARD_VIOLATION câu khóa {name}") from None
            except r.QueryTimeout:
                raise _Stop(EXIT_OTHER, f"QUERY_TIMEOUT câu khóa {name}") from None
            except r.QueryError:
                raise _Stop(EXIT_OTHER, f"QUERY_ERROR câu khóa {name}") from None

        # 5. Đánh giá và ghi file.
        results, payload, code = build_reconciliation(
            inputs.specs,
            side,
            sources,
            load_start_date=inputs.load_start_date,
            generated_at=_iso(deps.now()),
            key_checks=key_checks,
        )
        deps.write_text(deps.output_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        for t in results:
            diff = "-" if t.difference is None else str(t.difference)
            deleted = "" if t.source_deleted_keys is None else f" source_deleted_keys={t.source_deleted_keys}"
            skipped = (
                f" key_check=SKIPPED({t.key_check.skip_reason})"
                if t.key_check is not None and not t.key_check.ran
                else ""
            )
            say(
                f"{t.dwh_table} {t.status} expected={t.expected_rows} dwh={t.dwh_rows} diff={diff}"
                f" measures={t.measure_check}{(' reason=' + t.reason) if t.reason else ''}{deleted}{skipped}"
            )
            if t.status == STATUS_SOURCE_DELETED:
                say(f"WARN {t.dwh_table}: dòng đã bị xóa cứng ở nguồn vẫn còn trong DWH (PA5-12, PA5-20)")
        for c in side.checks:
            say(f"{c.code} {'OK' if c.ok else 'NOT_OK'} left={c.left} right={c.right}")
        say(f"overall {payload['overall']} (exit {code})")
        return code
    except _Stop as stop:
        say(stop.message)
        return stop.code
    except Exception as exc:  # noqa: BLE001 - thông báo gốc có thể chứa tên nguồn/host
        say(f"UNEXPECTED {type(exc).__name__}")
        return EXIT_OTHER
    finally:
        if source is not None:
            try:
                source.close()
            except Exception:  # noqa: BLE001
                pass
        close_quietly(conn)
