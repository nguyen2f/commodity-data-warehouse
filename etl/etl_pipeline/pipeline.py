"""Pipeline: điều phối một Job_Run ETL (Design Phase 3, mục 13; Req 6, 14.5, 15, 16).

``run_pipeline(start_date=None, end_date=None, deps=default_deps())`` chạy trọn một chu trình:

1. Kiểm tra khoảng ngày (backfill cần đủ ``start_date`` và ``end_date``, ``start_date <= end_date``;
   sai → ``FAILED`` trước khi mở kết nối nào, Req 6.4). Không có khoảng ngày → chế độ watermark
   (Req 6.5).
2. Đọc cấu hình: ``CCP_DB_*`` qua ``config.load_config`` của Phase 1, ``DWH_DB_*`` qua
   ``config_etl.read_dwh_config`` (Env_File + biến môi trường). Giá trị chỉ nằm trong bộ nhớ.
3. Dựng Extract_Plan (Phase1_Snapshot + Source_Mapping_File + đề xuất watermark), kiểm tra với
   snapshot, ghi ``etl/local/extract_plan.json`` (Local_Only_Artifact); biên dịch quy tắc dựng dòng
   (Source_Mapping_File + Schema_Manifest); đọc mã Mua/Bán từ Confirmed_Meanings_File (Local_Only)
   theo cột ``side_code`` của ``fact_trades``. Mã nguồn không chứa tên nguồn hay giá trị mã nào.
4. ``make_target`` (từ chối đích trùng host:port CCP_DB) → ``prepare_target`` (khởi chạy hoặc dùng
   lại đích, áp dụng Migration_Set Phase 2, so Schema_Manifest). ``dwh.dim_date``/``dwh.dim_time``
   phải đã có dữ liệu từ Migration_Set; Pipeline không nạp lại hai bảng này (Req 16.3).
5. ``start_job`` (``RUNNING``, commit ngay) → mở phiên CCP_DB read-only.
6. Nạp theo thứ tự ``LOAD_ORDER`` (Req 16.2): ``dim_commodity`` → ``dim_contract`` → ``dim_member``
   (SCD_Type_2) → ``dim_account`` → ``fact_orders`` → ``fact_order_events`` → ``fact_trades`` →
   ``fact_daily_trading_summary``. Mỗi bảng một transaction trên DWH_Target: đọc watermark, trích
   xuất theo batch, biến đổi, Staging_Table, upsert (hoặc SCD2), ghi ``data_quality_log`` của bảng,
   commit. Lỗi → rollback bảng đó, dừng, Job_Run ``FAILED`` (Req 15.1, 15.2).
   Với ``fact_orders``/``fact_trades``, tổ hợp tổng hợp bị ảnh hưởng được đọc từ Staging_Table
   **trước** upsert; ``fact_daily_trading_summary`` được tính lại cho đúng các tổ hợp đó.
7. Kết thúc thành công: trong một transaction, ghi watermark mới của mọi bảng đã đọc (chỉ ở chế độ
   watermark, không bao giờ lùi, không ghi khi backfill — Req 6.3, 14.4, 14.5) rồi ``finish_job``
   ``SUCCEEDED``. Lỗi: ``finish_job`` ``FAILED`` với ``error_message`` đã che Secret; watermark không
   đổi (Req 14.3, 14.5, 15.3).
   dwh-etl-update-capture: Change_Watermark mới (``etl.etl_change_watermark``) được ghi trong cùng
   transaction đó, sau watermark chính; backfill không ghi bảng watermark nào. Ở chế độ watermark,
   Lookback_Bound tính một lần mỗi Job_Run từ ``deps.clock()`` và ``lookback_days`` (mặc định:
   ``lookback_days`` của Active_Environment trong Environment_Map_File, dwh-env-config Req 8.1); bảng có Watermark và Capture_Policy bật được đọc bằng ``CAPTURE``.
8. ``finally``: đóng phiên CCP_DB và kết nối DWH_Target (Req 15.5). Embedded_PG bền **không** bị
   dừng: server sống qua nhiều lệnh CLI và chỉ dừng bằng ``dwh-stop`` (D2).

Mọi phụ thuộc bên ngoài (đọc cấu hình, đích, Source_Reader, đầu vào JSON, đồng hồ, biến môi trường)
đi qua ``Deps`` để test thay bản giả. ``run_pipeline_detailed`` trả thêm thông tin cho CLI và
Checkpoint_Report_P3 (loại lỗi, thứ tự bảng đã nạp, watermark trước khi chạy, số dòng
inserted/updated, thông tin đích).

Khử trùng khóa: dòng nguồn của mọi Dimension được khử trùng theo Natural_Key bằng ``dedup_by_key``
với tiêu chí của ``dedup_spec_for`` (Q-P2-05, L7; với DEV chỉ ``dim_commodity`` có khóa trùng) để
một câu upsert không chạm một dòng hai lần. Dòng Fact trùng Business_Key giữa các batch (dòng được
cập nhật giữa hai trang) giữ bản đọc sau cùng.

``rows_extracted`` là tổng dòng trích xuất thỏa L1; ``rows_loaded`` là tổng dòng được chèn hoặc cập
nhật (Dimension, Fact, phiên bản SCD2, dòng tổng hợp); ``rows_excluded`` là dòng Fact bị loại theo
Load_Start_Date (L2) phát hiện phía Python; câu ``WHERE`` của khung SQL đã lọc L1 phía server nên
các dòng đó không được đếm.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from psycopg2 import sql

from . import dwh_target as _dwh_target
from .capture import (
    DEFAULT_LOOKBACK_DAYS,
    CapturePolicy,
    capture_policy,
    lookback_bound,
    validate_lookback_days,
)
from .config_etl import (
    DWH_VARS,
    DwhConfigError,
    EnvLookbackError,
    dwh_mask_values,
    env_lookback_days,
    is_unset,
    read_dwh_config,
)
from .extract_plan import (
    ExtractPlan,
    ExtractPlanError,
    TablePlan,
    build_extract_plan,
    load_plan_inputs,
    render_extract_plan_json,
    validate_plan_against_snapshot,
)
from .extractor import TableExtraction, extract_table
from .load.bookkeeping import (
    STATUS_FAILED,
    STATUS_SUCCEEDED,
    finish_job,
    log_dq,
    mask_error,
    save_change_watermark,
    save_watermark,
    start_job,
)
from .load.common import SCD1_KEYS, SUMMARY_TABLE, SURROGATE_KEYS, UNKNOWN_KEY, dwh_table, etl_table
from .load.scd2_load import apply_scd2, plan_scd2, read_member_versions
from .load.staging import stage_rows
from .load.summary import SUMMARY_SOURCES, collect_affected_keys, delete_orphan_summary, rebuild_summary
from .load.upsert import upsert_fact, upsert_scd1
from .models import ChangeWatermark, DqEvent, DwhDbConfig, JobResult, UpsertCounts, Watermark
from .paths import (
    CONFIRMED_MEANINGS_PATH,
    ENV_PATH,
    ETL_LOCAL_DIR,
    EXTRACT_PLAN_PATH,
    MANIFEST_PATH,
    MIGRATIONS_DIR,
    REPO_ROOT,
    RUN_LOG_PATH,
)
from .paths import environment as _environment
from .transform.lookup import DimIndex, normalize_natural_key
from .transform.rows import (
    LOOKUP,
    MEMBER_VIA_ACCOUNT,
    VIA_DIM_ATTRIBUTE,
    DimIndexes,
    RowMappingError,
    RowMappings,
    TargetMapping,
    build_dim_row,
    build_fact_row,
    build_row_mappings,
    dedup_by_key,
    dedup_spec_for,
)

__all__ = [
    "DIM_DATE_TABLE",
    "DIM_ORDER",
    "DIM_TIME_TABLE",
    "FACT_ORDER",
    "FAILURE_GUARD",
    "FAILURE_INPUT",
    "FAILURE_LOAD",
    "FAILURE_SOURCE",
    "FAILURE_TARGET",
    "JOB_NAME_BACKFILL",
    "JOB_NAME_FULL_RELOAD",
    "JOB_NAME_RUN",
    "LOAD_ORDER",
    "MODE_BACKFILL",
    "MODE_FULL_RELOAD",
    "MODE_WATERMARK",
    "REPORT_TABLES",
    "Deps",
    "PipelineInputError",
    "PipelineRun",
    "ResolvedConfig",
    "classify_failure",
    "default_deps",
    "policy_label",
    "read_dim_indexes",
    "resolve_config",
    "run_pipeline",
    "run_pipeline_detailed",
    "side_codes_from_meanings",
    "target_info_of",
]

LOGGER = logging.getLogger("etl_pipeline.pipeline")

DIM_ORDER: tuple[str, ...] = ("dim_commodity", "dim_contract", "dim_member", "dim_account")
FACT_ORDER: tuple[str, ...] = ("fact_orders", "fact_order_events", "fact_trades")
LOAD_ORDER: tuple[str, ...] = DIM_ORDER + FACT_ORDER + (SUMMARY_TABLE,)
DIM_DATE_TABLE = "dim_date"
DIM_TIME_TABLE = "dim_time"
# Bảng báo cáo số dòng (Req 16.4, 21.3): lịch + mọi bảng nạp.
REPORT_TABLES: tuple[str, ...] = (DIM_DATE_TABLE, DIM_TIME_TABLE) + LOAD_ORDER

MODE_WATERMARK = "WATERMARK"
MODE_BACKFILL = "BACKFILL"
MODE_FULL_RELOAD = "FULL_RELOAD"
JOB_NAME_RUN = "etl_run"
JOB_NAME_BACKFILL = "etl_backfill"
JOB_NAME_FULL_RELOAD = "etl_full_reload"
_JOB_NAMES = {MODE_WATERMARK: JOB_NAME_RUN, MODE_BACKFILL: JOB_NAME_BACKFILL, MODE_FULL_RELOAD: JOB_NAME_FULL_RELOAD}
_EXTRACT_MODES = {MODE_WATERMARK: "INCREMENTAL", MODE_BACKFILL: "RANGE", MODE_FULL_RELOAD: "FULL"}

# Loại lỗi (CLI ánh xạ sang exit code).
FAILURE_INPUT = "INPUT"
FAILURE_GUARD = "GUARD"
FAILURE_SOURCE = "SOURCE"
FAILURE_TARGET = "TARGET"
FAILURE_LOAD = "LOAD"

_DIM_MEMBER = "dim_member"
_DIM_ACCOUNT = "dim_account"
_FACT_TRADES = "fact_trades"
_SIDE_COLUMN = "side_code"  # cột DWH của fact_trades dùng để tính buy/sell_match_qty
_ACCOUNT_MEMBER_COLUMN = "member_code"  # cột DWH của dim_account
_BUY_WORD = "Mua"
_SELL_WORD = "Bán"
_ERROR_MAX = 2000
_EMBEDDED_PACKAGE = "pgserver==0.1.4"


class PipelineInputError(ValueError):
    """Đầu vào Pipeline không hợp lệ (khoảng ngày, mã Mua/Bán, lịch DWH chưa có dữ liệu...)."""


# ---------------------------------------------------------------------------
# Cấu hình và phụ thuộc
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ResolvedConfig:
    """Cấu hình đã nạp. ``mask_values``: mật khẩu và host cần che trong log, thông báo lỗi.

    ``repr`` không in giá trị nào.
    """

    ccp: Any = field(default=None, repr=False)  # AppConfig của Phase 1 (hoặc None trong test)
    dwh: DwhDbConfig | None = field(default=None, repr=False)
    mask_values: tuple[str, ...] = field(default=(), repr=False)

    def __repr__(self) -> str:
        return f"ResolvedConfig(ccp={'set' if self.ccp is not None else None}, dwh={'set' if self.dwh else None})"


def _default_clock() -> datetime:
    return datetime.now(timezone.utc)


def _read_json(path: Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


@dataclass
class Deps:
    """Phụ thuộc bên ngoài của Pipeline; mọi trường thay được trong test.

    - ``config``: ``ResolvedConfig`` đã nạp; ``None`` → ``resolve_config`` (Env_File + ``environ``).
    - ``load_ccp_config(env_path, environ)``: mặc định ``config.load_config`` của Phase 1.
    - ``target_factory(ccp_cfg, dwh_cfg)``: mặc định ``dwh_target.make_target``.
    - ``prepare_target(target)``: mặc định ``dwh_target.prepare_target`` (start, Migration_Set,
      Schema_Manifest); trả đối tượng có ``conn``, ``status``, ``apply_result``.
    - ``source_reader_factory(ccp_cfg, load_start_date=..., pii_columns=..., batch_size=...)``:
      mặc định ``SourceReader`` read-only của Phase 3.
    - ``load_plan_inputs()`` → ``(snapshot, source_mapping, analysis)``; ``load_manifest()`` →
      Schema_Manifest (dict); ``load_meanings()`` → Confirmed_Meanings_File (dict).
    - ``mappings``/``side_codes``: thay cho giá trị biên dịch từ file (test).
    - ``extract_plan_path``: nơi ghi Extract_Plan (``None`` → không ghi); phải nằm trong
      ``local_dir``.
    - ``before_commit(dwh_table, conn)``: hook gọi ngay trước commit mỗi bảng (test tiêm lỗi).
    """

    repo_root: Path = REPO_ROOT
    env_path: Path = ENV_PATH
    environ: Mapping[str, str] | None = None
    config: ResolvedConfig | None = None
    load_ccp_config: Callable[[Path, Mapping[str, str]], Any] | None = None
    target_factory: Callable[[Any, DwhDbConfig | None], Any] | None = None
    prepare_target: Callable[[Any], Any] | None = None
    source_reader_factory: Callable[..., Any] | None = None
    load_plan_inputs: Callable[[], tuple[Mapping[str, Any], Mapping[str, Any], Mapping[str, Any]]] = load_plan_inputs
    load_manifest: Callable[[], Mapping[str, Any]] = field(default=lambda: _read_json(MANIFEST_PATH))
    load_meanings: Callable[[], Mapping[str, Any]] = field(default=lambda: _read_json(CONFIRMED_MEANINGS_PATH))
    mappings: RowMappings | None = None
    side_codes: tuple[str, str] | None = None
    clock: Callable[[], datetime] = _default_clock
    extract_plan_path: Path | None = EXTRACT_PLAN_PATH
    local_dir: Path = ETL_LOCAL_DIR
    run_log_path: Path | None = RUN_LOG_PATH
    migrations_dir: Path = MIGRATIONS_DIR
    manifest_path: Path = MANIFEST_PATH
    batch_size: int | None = None
    git_runner: Any = None
    before_commit: Callable[[str, Any], None] | None = None
    reused: Any = None
    # dwh-etl-update-capture + dwh-env-config: Lookback_Window (ngày) của lệnh run. Thứ tự ưu tiên:
    # ``run_pipeline(lookback_days=N)`` (cờ ``--lookback-days``) > ``Deps.lookback_days`` (khác None)
    # > ``lookback_days`` của Active_Environment trong Environment_Map_File (Req 8.1, 8.2). Kiểm bằng
    # ``capture.validate_lookback_days`` trước khi mở kết nối.
    lookback_days: int | None = None

    def modules(self) -> Any:
        """``ReusedModules`` (Phase 1/Phase 2), nạp lười một lần."""
        if self.reused is None:
            from .reuse import load_reused_modules  # noqa: PLC0415 - import trễ (sys.path, -B)

            self.reused = load_reused_modules()
        return self.reused


def default_deps() -> Deps:
    """``Deps`` mặc định: Env_File của Git_Repo, Embedded_PG bền, CCP_DB DEV read-only."""
    return Deps()


def _merged_dwh_env(deps: Deps, environ: Mapping[str, str]) -> dict[str, str]:
    """``DWH_DB_*`` từ Env_File, ghi đè bởi biến môi trường đã đặt (cùng thứ tự ưu tiên Phase 1)."""
    names = DWH_VARS
    merged: dict[str, str] = {}
    env_path = Path(deps.env_path) if deps.env_path is not None else None
    if env_path is not None and env_path.is_file():
        parsed = deps.modules().parse_env_file(env_path.read_text(encoding="utf-8-sig"))
        merged.update({k: parsed[k] for k in names if k in parsed})
    for k in names:
        if not is_unset(environ.get(k)):
            merged[k] = environ[k]
    return merged


def resolve_config(deps: Deps, *, require_ccp: bool = True) -> ResolvedConfig:
    """Nạp cấu hình CCP_DB và DWH_Target vào bộ nhớ (không in, không ghi).

    Raise ``ConfigError`` (Phase 1) hoặc ``DwhConfigError``: chỉ mang tên biến. ``require_ccp=False``
    cho phép thiếu ``CCP_DB_*`` (lệnh ``dwh-*``); khi đó ``ccp`` là ``None``.
    """
    if deps.config is not None:
        return deps.config
    environ = os.environ if deps.environ is None else deps.environ
    dwh = read_dwh_config(_merged_dwh_env(deps, environ))
    reused = deps.modules()
    loader = deps.load_ccp_config or reused.load_config
    try:
        ccp = loader(Path(deps.env_path), environ)
    except reused.config.ConfigError:
        if require_ccp:
            raise
        ccp = None
    values: list[str] = []
    if ccp is not None:
        values.extend(s for s in (getattr(ccp, "secrets", None) or ()) if s)
        target = getattr(ccp, "ccp", None)
        if target is not None:
            values.extend(v for v in (getattr(target, "password", None), getattr(target, "host", None)) if v)
    values.extend(dwh_mask_values(dwh))  # mật khẩu, host của DWH_Target ngoài
    return ResolvedConfig(ccp=ccp, dwh=dwh, mask_values=tuple(dict.fromkeys(values)))


# ---------------------------------------------------------------------------
# Hàm hỗ trợ thuần
# ---------------------------------------------------------------------------


def _code_before(word: str, text: str) -> str | None:
    pattern = re.compile(r"(?<![\w])([A-Za-z0-9_]+)\s*[-–:=]\s*" + re.escape(word) + r"(?!\w)", re.IGNORECASE)
    found = {m.group(1) for m in pattern.finditer(text)}
    return found.pop() if len(found) == 1 else None


def side_codes_from_meanings(meanings: Mapping[str, Any], mappings: RowMappings) -> tuple[str, str]:
    """``(mã Mua, mã Bán)`` của cột nguồn nạp vào ``fact_trades.side_code`` (EV-5).

    Diễn giải đọc từ Confirmed_Meanings_File (Local_Only_Artifact), dạng ``<mã> - Mua`` và
    ``<mã> - Bán``. Không tìm thấy đúng một mã cho mỗi chiều → ``PipelineInputError``.
    """
    tm = mappings.target(_FACT_TRADES)
    column = tm.source_of(_SIDE_COLUMN)
    if column is None:
        raise PipelineInputError(f"{_FACT_TRADES}.{_SIDE_COLUMN} không có Source_Column")
    columns = meanings.get("columns") if isinstance(meanings, Mapping) else None
    entry = columns.get(f"{tm.source_table}.{column}") if isinstance(columns, Mapping) else None
    text = entry.get("meaning") if isinstance(entry, Mapping) else None
    if not isinstance(text, str) or not text.strip():
        raise PipelineInputError(f"Confirmed_Meanings_File thiếu diễn giải cho cột chiều của {_FACT_TRADES}")
    text = unicodedata.normalize("NFC", text)
    buy = _code_before(unicodedata.normalize("NFC", _BUY_WORD), text)
    sell = _code_before(unicodedata.normalize("NFC", _SELL_WORD), text)
    if buy is None or sell is None or buy == sell:
        raise PipelineInputError(f"không xác định được mã Mua/Bán của {_FACT_TRADES}")
    return buy, sell


def _validate_range(start_date: Any, end_date: Any) -> tuple[date, date] | None:
    if start_date is None and end_date is None:
        return None
    if start_date is None or end_date is None:
        raise PipelineInputError("backfill cần cả start_date và end_date")
    s, e = _as_date(start_date, "start_date"), _as_date(end_date, "end_date")
    if s > e:
        raise PipelineInputError(f"khoảng ngày không hợp lệ: start_date {s.isoformat()} > end_date {e.isoformat()}")
    return s, e


def _as_date(value: Any, name: str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip())
        except ValueError:
            raise PipelineInputError(f"{name} không phải ngày ISO (YYYY-MM-DD)") from None
    raise PipelineInputError(f"{name} không phải ngày")


def _short_error(exc: BaseException) -> str:
    text = str(exc).strip().splitlines()[0] if str(exc).strip() else ""
    msg = f"{type(exc).__name__}: {text}" if text else type(exc).__name__
    return msg[:_ERROR_MAX]


def classify_failure(exc: BaseException, reused: Any = None) -> str:
    """Loại lỗi của một ngoại lệ (CLI ánh xạ sang exit code)."""
    from .source_reader import PiiColumnRequested, SqlTemplateError  # noqa: PLC0415

    if isinstance(exc, (_dwh_target.TargetRejected, PiiColumnRequested)):
        return FAILURE_GUARD
    if isinstance(exc, _dwh_target.DwhTargetError):
        return FAILURE_TARGET
    if isinstance(exc, (PipelineInputError, ExtractPlanError, RowMappingError, DwhConfigError, SqlTemplateError)):
        return FAILURE_INPUT
    if reused is not None:
        if isinstance(exc, (reused.GuardViolation, reused.TargetRejected, reused.git_guard.GitGuardViolation)):
            return FAILURE_GUARD
        if isinstance(exc, reused.SourceUnavailable):
            return FAILURE_SOURCE
        if isinstance(exc, reused.config.ConfigError):
            return FAILURE_INPUT
    return FAILURE_LOAD


def _plan_table_for(plan: ExtractPlan, tm: TargetMapping) -> TablePlan:
    try:
        return plan.table(tm.source_table)
    except KeyError:
        raise PipelineInputError(f"Extract_Plan không có bảng nguồn cho {tm.dwh_table}") from None


# ---------------------------------------------------------------------------
# Đọc DWH (chỉ SELECT)
# ---------------------------------------------------------------------------


def _fetchall(conn: Any, query: Any, params: Any = None) -> list[Any]:
    with conn.cursor() as cur:
        cur.execute(query, params)
        return list(cur.fetchall() or [])


def _values(row: Any) -> tuple[Any, ...]:
    return tuple(row.values()) if isinstance(row, Mapping) else tuple(row)


def _count_rows(conn: Any, table: str) -> int:
    with conn.cursor() as cur:
        cur.execute(sql.SQL("SELECT count(*) FROM {}").format(dwh_table(table)))
        row = cur.fetchone()
    return int(_values(row)[0]) if row is not None else 0


def _needs(tm: TargetMapping) -> tuple[set[str], set[tuple[str, str]], bool]:
    dims = {r.dimension for r in tm.rules if r.kind == LOOKUP and r.dimension}
    attrs = {r.via_attribute for r in tm.rules if r.kind == VIA_DIM_ATTRIBUTE and r.via_attribute}
    accounts = any(r.kind == MEMBER_VIA_ACCOUNT for r in tm.rules)
    return dims, attrs, accounts  # type: ignore[return-value]


def read_dim_indexes(
    conn: Any,
    dims: Iterable[str] = (),
    attributes: Iterable[tuple[str, str]] = (),
    *,
    account_member: bool = False,
) -> DimIndexes:
    """Đọc chỉ mục tra cứu từ DWH_Target (trừ Unknown_Member ``-1``).

    ``dims``: Dimension SCD1 → ``DimIndex`` (Natural_Key → Surrogate_Key). ``attributes``:
    ``(dimension, cột)`` → (Surrogate_Key → giá trị). ``account_member``: số tài khoản → mã thành viên.
    """
    indexes: dict[str, DimIndex] = {}
    for dim in sorted(set(dims)):
        if dim not in SCD1_KEYS:
            raise PipelineInputError(f"không tra được Dimension {dim}")
        nk, sk = sql.Identifier(SCD1_KEYS[dim]), sql.Identifier(SURROGATE_KEYS[dim])
        rows = _fetchall(
            conn,
            sql.SQL("SELECT {nk}, {sk} FROM {t} WHERE {sk} <> %(unknown)s").format(nk=nk, sk=sk, t=dwh_table(dim)),
            {"unknown": UNKNOWN_KEY},
        )
        indexes[dim] = DimIndex.from_pairs(
            (normalize_natural_key(v[0]), int(v[1])) for v in map(_values, rows) if v[0] is not None
        )
    attrs: dict[tuple[str, str], dict[int, int]] = {}
    for dim, column in sorted(set(attributes)):
        if dim not in SURROGATE_KEYS:
            raise PipelineInputError(f"không tra được thuộc tính của {dim}")
        sk = sql.Identifier(SURROGATE_KEYS[dim])
        rows = _fetchall(
            conn,
            sql.SQL("SELECT {sk}, {c} FROM {t} WHERE {sk} <> %(unknown)s").format(
                sk=sk, c=sql.Identifier(column), t=dwh_table(dim)
            ),
            {"unknown": UNKNOWN_KEY},
        )
        attrs[(dim, column)] = {int(v[0]): int(v[1]) for v in map(_values, rows) if v[1] is not None}
    accounts: dict[str, str | None] = {}
    if account_member:
        nk, sk = sql.Identifier(SCD1_KEYS[_DIM_ACCOUNT]), sql.Identifier(SURROGATE_KEYS[_DIM_ACCOUNT])
        rows = _fetchall(
            conn,
            sql.SQL("SELECT {nk}, {m} FROM {t} WHERE {sk} <> %(unknown)s").format(
                nk=nk, m=sql.Identifier(_ACCOUNT_MEMBER_COLUMN), sk=sk, t=dwh_table(_DIM_ACCOUNT)
            ),
            {"unknown": UNKNOWN_KEY},
        )
        for v in map(_values, rows):
            if v[0] is not None:
                accounts[normalize_natural_key(v[0])] = normalize_natural_key(v[1])  # type: ignore[index]
    return DimIndexes(dims=indexes, account_member=accounts, dim_attributes=attrs)


def _read_watermarks(conn: Any) -> dict[str, str | None]:
    rows = _fetchall(
        conn,
        sql.SQL("SELECT table_name, last_watermark_value FROM {} ORDER BY table_name").format(
            etl_table("etl_watermark")
        ),
    )
    return {str(v[0]): (None if v[1] is None else str(v[1])) for v in map(_values, rows)}


def _read_change_watermarks(conn: Any) -> dict[str, str | None]:
    """``etl.etl_change_watermark``: bảng nguồn → Change_Watermark (text). Chỉ SELECT."""
    rows = _fetchall(
        conn,
        sql.SQL("SELECT table_name, last_change_value FROM {} ORDER BY table_name").format(
            etl_table("etl_change_watermark")
        ),
    )
    return {str(v[0]): (None if v[1] is None else str(v[1])) for v in map(_values, rows)}


def policy_label(policy: CapturePolicy | None) -> str:
    """Mô tả Capture_Policy (không chứa tên cột nguồn): ``bật (...)`` hoặc ``tắt``."""
    if policy is None or not policy.enabled:
        return "tắt"
    parts = []
    if policy.change_column is not None:
        parts.append("Change_Column")
    if policy.lookback_applies:
        parts.append("Lookback_Window")
    return "bật (" + ", ".join(parts) + ")"


def _end_read(conn: Any) -> None:
    with contextlib.suppress(Exception):
        if not getattr(conn, "autocommit", False):
            conn.rollback()


# ---------------------------------------------------------------------------
# Kết quả chi tiết
# ---------------------------------------------------------------------------


@dataclass
class PipelineRun:
    """Kết quả chi tiết của một Job_Run (``result`` là ``JobResult`` của Req 16.4)."""

    result: JobResult
    mode: str
    failure_kind: str | None = None
    failed_table: str | None = None
    tables_loaded: list[str] = field(default_factory=list)
    watermarks_before: dict[str, str | None] = field(default_factory=dict)
    upsert_counts: dict[str, UpsertCounts] = field(default_factory=dict)
    target_status: Any = None
    target_info: Any = None
    mask_values: tuple[str, ...] = field(default=(), repr=False)

    @property
    def succeeded(self) -> bool:
        return self.result.status == STATUS_SUCCEEDED


@dataclass
class _RunState:
    rows_extracted: int = 0
    rows_loaded: int = 0
    rows_excluded: int = 0
    dq_counts: Counter = field(default_factory=Counter)
    pending_watermarks: list[Watermark] = field(default_factory=list)
    pending_change_watermarks: list[ChangeWatermark] = field(default_factory=list)
    capture_modes: dict[str, str] = field(default_factory=dict)
    capture_policies: dict[str, str] = field(default_factory=dict)
    affected_keys: set[tuple[int, int, int]] = field(default_factory=set)
    summary_orphans_deleted: int = 0
    tables_loaded: list[str] = field(default_factory=list)
    upsert_counts: dict[str, UpsertCounts] = field(default_factory=dict)


def target_info_of(target: Any, status: Any, apply_result: Any, *, schema_ok: bool | None) -> Any:
    """``report_p3.TargetInfo`` của DWH_Target (không có host, cổng, user, mật khẩu)."""
    import platform  # noqa: PLC0415

    from .report_p3 import TargetInfo  # noqa: PLC0415

    kind = getattr(status, "kind", None) or getattr(target, "kind", "UNKNOWN")
    info = getattr(target, "info", None)
    files = getattr(apply_result, "files", None) or ()
    return TargetInfo(
        kind=str(kind),
        server_version=getattr(status, "server_version", None),
        server_version_num=getattr(status, "server_version_num", None),
        package=_EMBEDDED_PACKAGE if kind == "EMBEDDED" else None,
        python_version=platform.python_version(),
        listen_addresses=tuple(getattr(info, "listen_addresses", ()) or ()),
        data_dir=getattr(status, "data_dir", None),
        migrations_applied=tuple(str(getattr(f, "name", f)) for f in files),
        schema_matches_manifest=schema_ok,
    )


# ---------------------------------------------------------------------------
# Nạp từng bảng (mỗi hàm chạy trong transaction do caller quản lý)
# ---------------------------------------------------------------------------


@dataclass
class _Ctx:
    conn: Any
    reader: Any
    plan: ExtractPlan
    mappings: RowMappings
    mode: str
    date_range: tuple[date, date] | None
    job_id: int
    batch_size: int | None
    clock: Callable[[], datetime]
    side_codes: tuple[str, str]
    state: _RunState
    fact_indexes: DimIndexes | None = None
    member_scd: Mapping[str, Sequence[Any]] | None = None
    # dwh-etl-update-capture: Lookback_Window (ngày) và Lookback_Bound tính một lần mỗi Job_Run.
    lookback_days: int = DEFAULT_LOOKBACK_DAYS
    lookback: date | None = None


def _extract(ctx: _Ctx, tp: TablePlan) -> TableExtraction:
    # Backfill (RANGE) không dùng Capture_Policy: không đọc, không đề xuất Change_Watermark (Req 6.6).
    policy = None if ctx.mode == MODE_BACKFILL else capture_policy(tp, ctx.lookback_days)
    if policy is not None:
        ctx.state.capture_policies[tp.logical] = policy_label(policy)
    return extract_table(
        ctx.reader,
        ctx.conn,
        tp,
        _EXTRACT_MODES[ctx.mode],
        date_range=ctx.date_range if ctx.mode == MODE_BACKFILL else None,
        load_start_date=ctx.plan.load_start_date,
        batch_size=ctx.batch_size,
        policy=policy,
        lookback=ctx.lookback if policy is not None and policy.lookback_applies else None,
    )


def _finish_extraction(ctx: _Ctx, extraction: TableExtraction) -> None:
    ctx.state.rows_extracted += extraction.rows_extracted
    ctx.state.rows_excluded += extraction.rows_excluded
    ctx.state.capture_modes[extraction.tp.logical] = str(extraction.mode)
    if ctx.mode == MODE_BACKFILL or not extraction.completed:
        return
    if extraction.watermark_changed:
        wm = extraction.new_watermark
        if wm is not None:
            ctx.state.pending_watermarks.append(wm)
    if extraction.change_watermark_changed:
        cw = extraction.new_change_watermark
        if cw is not None:
            ctx.state.pending_change_watermarks.append(cw)


def _load_dimension(ctx: _Ctx, dim: str) -> tuple[UpsertCounts, list[DqEvent]]:
    tm = ctx.mappings.target(dim)
    tp = _plan_table_for(ctx.plan, tm)
    extraction = _extract(ctx, tp)
    raw: list[dict[str, Any]] = [row for batch in extraction for row in batch]
    _finish_extraction(ctx, extraction)

    kept, events = dedup_by_key(raw, dedup_spec_for(tp, mappings=ctx.mappings, dwh_table=dim))
    dims, attrs, accounts = _needs(tm)
    indexes = read_dim_indexes(ctx.conn, dims, attrs, account_member=accounts)
    rows = []
    for source_row in kept:
        dim_row, row_events = build_dim_row(
            tp, source_row, indexes, mappings=ctx.mappings, dwh_table=dim, load_start_date=ctx.plan.load_start_date
        )
        events.extend(row_events)
        if dim_row is not None:
            rows.append(dim_row)
    if not rows:
        return UpsertCounts(0, 0), events

    if dim == _DIM_MEMBER:
        changes = plan_scd2(rows, read_member_versions(ctx.conn), ctx.clock())
        counts = apply_scd2(ctx.conn, changes, ctx.job_id)
        return UpsertCounts(inserted=counts.inserted, updated=counts.closed + counts.refreshed), events

    columns = tm.dwh_columns
    stage_rows(ctx.conn, dim, rows, columns, key_columns=(tm.key_dwh_column,))
    return upsert_scd1(ctx.conn, dim, tm.key_dwh_column, columns, ctx.job_id), events


def _fact_lookups(ctx: _Ctx) -> tuple[DimIndexes, Mapping[str, Sequence[Any]]]:
    if ctx.fact_indexes is None or ctx.member_scd is None:
        dims: set[str] = set()
        attrs: set[tuple[str, str]] = set()
        accounts = False
        for fact in FACT_ORDER:
            d, a, acc = _needs(ctx.mappings.target(fact))
            dims |= d
            attrs |= a
            accounts = accounts or acc
        ctx.fact_indexes = read_dim_indexes(ctx.conn, dims, attrs, account_member=accounts)
        ctx.member_scd = read_member_versions(ctx.conn)
    return ctx.fact_indexes, ctx.member_scd


def _load_fact(ctx: _Ctx, fact: str) -> tuple[UpsertCounts, list[DqEvent]]:
    tm = ctx.mappings.target(fact)
    tp = _plan_table_for(ctx.plan, tm)
    indexes, member_scd = _fact_lookups(ctx)
    extraction = _extract(ctx, tp)
    by_key: dict[str, Any] = {}
    events: list[DqEvent] = []
    for batch in extraction:
        for source_row in batch:
            fact_row, row_events = build_fact_row(
                fact, source_row, indexes, member_scd, ctx.plan.load_start_date, mappings=ctx.mappings
            )
            events.extend(row_events)
            if fact_row is not None:
                by_key[fact_row.business_key] = fact_row
            elif not row_events:
                ctx.state.rows_excluded += 1  # L2: Fact_Grain_Date < Load_Start_Date
    _finish_extraction(ctx, extraction)
    if not by_key:
        return UpsertCounts(0, 0), events

    columns = tm.dwh_columns
    stage_rows(ctx.conn, fact, list(by_key.values()), columns, key_columns=(tm.key_dwh_column,))
    if fact in SUMMARY_SOURCES:
        ctx.state.affected_keys |= collect_affected_keys(ctx.conn, fact)
    return upsert_fact(ctx.conn, fact, tm.key_dwh_column, columns, ctx.job_id), events


def _load_summary(ctx: _Ctx) -> tuple[UpsertCounts, list[DqEvent]]:
    n = 0
    if ctx.state.affected_keys:
        buy, sell = ctx.side_codes
        n = rebuild_summary(ctx.conn, sorted(ctx.state.affected_keys), ctx.job_id, buy_code=buy, sell_code=sell)
    # PA-UC-15: mỗi Job_Run dọn một lần, cùng transaction với tính lại, kể cả khi không có tổ hợp
    # bị ảnh hưởng (tổ hợp mồ côi do Job_Run lỗi trước đó không bao giờ vào ``affected_keys``).
    ctx.state.summary_orphans_deleted += delete_orphan_summary(ctx.conn)
    return UpsertCounts(inserted=n, updated=0), []


def _load_table(ctx: _Ctx, table: str) -> tuple[UpsertCounts, list[DqEvent]]:
    if table in DIM_ORDER:
        return _load_dimension(ctx, table)
    if table in FACT_ORDER:
        return _load_fact(ctx, table)
    if table == SUMMARY_TABLE:
        return _load_summary(ctx)
    raise PipelineInputError(f"bảng không thuộc thứ tự nạp: {table}")  # pragma: no cover


# ---------------------------------------------------------------------------
# run_pipeline
# ---------------------------------------------------------------------------


def _failed(mode: str, kind: str, message: str, mask_values: Sequence[str], **extra: Any) -> PipelineRun:
    masked = mask_error(message, mask_values)
    return PipelineRun(
        result=JobResult(status=STATUS_FAILED, job_id=None, error_message=masked),
        mode=mode,
        failure_kind=kind,
        mask_values=tuple(mask_values),
        **extra,
    )


def _write_extract_plan(deps: Deps, plan: ExtractPlan) -> None:
    if deps.extract_plan_path is None:
        return
    path = Path(deps.extract_plan_path)
    local = Path(deps.local_dir).resolve()
    try:
        path.resolve().relative_to(local)
    except ValueError:
        raise PipelineInputError("Extract_Plan phải nằm trong Local_Work_Dir") from None
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_extract_plan_json(plan), encoding="utf-8", newline="\n")


def _default_reader_factory(ccp_cfg: Any, *, load_start_date: date, pii_columns: Mapping[str, Any],
                            batch_size: int | None = None, env_path: Path = ENV_PATH) -> Any:
    from .source_reader import SourceReader  # noqa: PLC0415

    kwargs: dict[str, Any] = {
        "config": ccp_cfg,
        "env_path": env_path,
        "load_start_date": load_start_date,
        "pii_columns": pii_columns,
    }
    if batch_size is not None:
        kwargs["batch_size"] = batch_size
    return SourceReader(**kwargs)


def _make_reader(deps: Deps, cfg: ResolvedConfig, plan: ExtractPlan, snapshot: Mapping[str, Any]) -> Any:
    from .source_reader import pii_columns_from_snapshot  # noqa: PLC0415

    pii = pii_columns_from_snapshot(snapshot)
    if deps.source_reader_factory is not None:
        return deps.source_reader_factory(
            cfg.ccp, load_start_date=plan.load_start_date, pii_columns=pii, batch_size=deps.batch_size
        )
    return _default_reader_factory(
        cfg.ccp, load_start_date=plan.load_start_date, pii_columns=pii, batch_size=deps.batch_size,
        env_path=Path(deps.env_path),
    )


def _close_quietly(obj: Any) -> None:
    if obj is None:
        return
    with contextlib.suppress(Exception):
        obj.close()


def map_lookback_days(repo_root: Path) -> int:
    """``lookback_days`` của Active_Environment từ Environment_Map_File của ``repo_root`` (Req 8.1).

    Đọc qua Env_Resolver (``read_head`` → ``load_map`` → ``resolve_env``); không đọc Env_Secret_File.
    Lỗi (HEAD, map, nhánh không khớp, giá trị ngoài 0..90) → ``PipelineInputError`` chỉ mang mã
    ``ENV_*`` hoặc tên môi trường.
    """
    repo = Path(repo_root)
    try:
        head = _environment.read_head(repo)
        if head.error is not None:
            raise _environment.EnvError(head.error, "path=.git/HEAD")
        env_map = _environment.load_map(repo)
        env = _environment.resolve_env(head.branch or "", env_map)
        return env_lookback_days(env_map.lookback_days, env)
    except _environment.EnvError as exc:
        raise PipelineInputError(f"không lấy được lookback_days từ Environment_Map_File ({exc.code})") from None
    except EnvLookbackError as exc:
        raise PipelineInputError(str(exc)) from None


def _effective_lookback_days(deps: Deps, explicit: int | None, mode: str) -> int:
    """Lookback_Window của Job_Run: ``explicit`` > ``deps.lookback_days`` > Environment_Map_File.

    Backfill không dùng Lookback_Window (Req 6.6) nên không đọc map; trả giá trị mặc định cũ.
    """
    chosen = explicit if explicit is not None else deps.lookback_days
    if chosen is None:
        if mode == MODE_BACKFILL:
            return DEFAULT_LOOKBACK_DAYS
        return map_lookback_days(deps.repo_root)
    try:
        return validate_lookback_days(chosen)
    except ValueError as exc:
        raise PipelineInputError(str(exc)) from None


def run_pipeline(
    start_date: date | str | None = None,
    end_date: date | str | None = None,
    deps: Deps | None = None,
    *,
    full_reload: bool = False,
    lookback_days: int | None = None,
) -> JobResult:
    """Chạy một Job_Run; trả ``JobResult`` (Req 16.1, 16.4). Không raise khi Job_Run lỗi.

    ``start_date``/``end_date`` có giá trị → backfill (không cập nhật watermark); cả hai ``None`` →
    chế độ watermark. ``full_reload=True`` (chỉ chế độ watermark): đọc lại toàn bộ nguồn, bỏ qua
    watermark đã lưu khi lọc; watermark vẫn chỉ tiến.

    ``lookback_days`` (dwh-etl-update-capture): Lookback_Window N ngày (0..90) của chế độ ``CAPTURE``;
    ``None`` → ``deps.lookback_days``; cả hai ``None`` → ``lookback_days`` của Active_Environment trong
    Environment_Map_File (dwh-env-config, Req 8.1). Giá trị sai hoặc không lấy được từ map → ``FAILED``
    loại ``INPUT`` trước khi mở kết nối nào (Req 3.2). Backfill không dùng Lookback_Window.
    """
    return run_pipeline_detailed(
        start_date, end_date, deps, full_reload=full_reload, lookback_days=lookback_days
    ).result


def run_pipeline_detailed(
    start_date: date | str | None = None,
    end_date: date | str | None = None,
    deps: Deps | None = None,
    *,
    full_reload: bool = False,
    lookback_days: int | None = None,
) -> PipelineRun:
    """Như ``run_pipeline`` nhưng trả ``PipelineRun`` (loại lỗi, bảng đã nạp, thông tin đích...)."""
    deps = deps if deps is not None else default_deps()
    mode = MODE_BACKFILL if (start_date is not None or end_date is not None) else (
        MODE_FULL_RELOAD if full_reload else MODE_WATERMARK
    )
    reused: Any = None
    mask_values: tuple[str, ...] = ()

    # --- 1–3: đầu vào (chưa mở kết nối nào)
    try:
        days = _effective_lookback_days(deps, lookback_days, mode)
        date_range = _validate_range(start_date, end_date)
        if date_range is not None and full_reload:
            raise PipelineInputError("full_reload không dùng chung với backfill")
        reused = deps.modules()
        cfg = resolve_config(deps)
        mask_values = cfg.mask_values
        snapshot, source_mapping, analysis = deps.load_plan_inputs()
        plan = build_extract_plan(snapshot, source_mapping, analysis)
        problems = validate_plan_against_snapshot(plan, snapshot)
        if problems:
            raise ExtractPlanError(problems)
        mappings = deps.mappings or build_row_mappings(source_mapping, deps.load_manifest())
        side_codes = deps.side_codes or side_codes_from_meanings(deps.load_meanings(), mappings)
        for table in DIM_ORDER + FACT_ORDER:
            _plan_table_for(plan, mappings.target(table))
        _write_extract_plan(deps, plan)
    except Exception as exc:  # noqa: BLE001 - mọi lỗi đầu vào → FAILED, không raise
        LOGGER.error("Đầu vào không hợp lệ: %s", _short_error(exc))
        return _failed(mode, classify_failure(exc, reused), _short_error(exc), mask_values)

    target: Any = None
    conn: Any = None
    reader: Any = None
    job_id: int | None = None
    state = _RunState()
    run = PipelineRun(result=JobResult(status=STATUS_FAILED, job_id=None), mode=mode, mask_values=mask_values)
    failure: BaseException | None = None
    failed_table: str | None = None
    try:
        # --- 4: DWH_Target (start/dùng lại, Migration_Set, Schema_Manifest)
        factory = deps.target_factory or _dwh_target.make_target
        target = factory(cfg.ccp, cfg.dwh)
        preparer = deps.prepare_target or (
            lambda t: _dwh_target.prepare_target(t, deps.migrations_dir, deps.manifest_path)
        )
        prepared = preparer(target)
        conn = prepared.conn
        run.target_status = prepared.status
        run.target_info = target_info_of(target, prepared.status, prepared.apply_result, schema_ok=True)
        for cal in (DIM_DATE_TABLE, DIM_TIME_TABLE):  # Req 16.3: có sẵn từ Migration_Set, không nạp lại
            if _count_rows(conn, cal) <= 1:
                raise PipelineInputError(f"dwh.{cal} chưa có dữ liệu từ Migration_Set")
        run.watermarks_before = _read_watermarks(conn)
        _end_read(conn)
        job_id = start_job(conn, _JOB_NAMES[mode])
        conn.commit()

        LOGGER.info("Job_Run %s bắt đầu (chế độ %s)", job_id, mode)
        # --- 5: nguồn read-only
        reader = _make_reader(deps, cfg, plan, snapshot)
        reader.open()

        ctx = _Ctx(
            conn=conn, reader=reader, plan=plan, mappings=mappings, mode=mode, date_range=date_range,
            job_id=job_id, batch_size=deps.batch_size, clock=deps.clock, side_codes=side_codes, state=state,
            lookback_days=days,
            # Lookback_Bound một lần mỗi Job_Run, chỉ ở chế độ watermark (Req 3.3, 3.4).
            lookback=lookback_bound(deps.clock(), days) if mode == MODE_WATERMARK else None,
        )
        # --- 6: nạp theo thứ tự, mỗi bảng một transaction
        for table in LOAD_ORDER:
            failed_table = table
            try:
                counts, events = _load_table(ctx, table)
                n_dq = log_dq(conn, job_id, events) if events else 0
                if deps.before_commit is not None:
                    deps.before_commit(table, conn)
                conn.commit()
            except BaseException:
                with contextlib.suppress(Exception):
                    conn.rollback()
                raise
            state.dq_counts.update(e.rule_code for e in events)
            state.rows_loaded += counts.inserted + counts.updated
            state.upsert_counts[table] = counts
            state.tables_loaded.append(table)
            LOGGER.info("Đã nạp %s: inserted=%d updated=%d dq=%d", table, counts.inserted, counts.updated, n_dq)
        failed_table = None

        # --- 7: watermark + SUCCEEDED trong một transaction
        try:
            for wm in state.pending_watermarks:
                save_watermark(conn, wm, job_id=job_id)
            # Change_Watermark cùng transaction với watermark chính (Req 6.4); backfill không có pending.
            for cw in state.pending_change_watermarks:
                save_change_watermark(conn, cw, job_id=job_id)
            finish_job(conn, job_id, STATUS_SUCCEEDED, state.rows_extracted, state.rows_loaded)
            conn.commit()
        except BaseException:
            with contextlib.suppress(Exception):
                conn.rollback()
            raise
        status = STATUS_SUCCEEDED
        error_message = None
    except Exception as exc:  # noqa: BLE001 - Job_Run lỗi → FAILED (Req 15.2)
        failure = exc
        status = STATUS_FAILED
        error_message = mask_error(_short_error(failure), mask_values)
        for detail in getattr(exc, "details", ()) or ():
            LOGGER.error("  %s", detail)
        LOGGER.error("Job_Run %s thất bại%s: %s", job_id, f" ở {failed_table}" if failed_table else "", error_message)
        if conn is not None and job_id is not None:
            try:
                finish_job(
                    conn, job_id, STATUS_FAILED, state.rows_extracted, state.rows_loaded, error_message,
                    secrets=mask_values,
                )
                conn.commit()
            except Exception as log_exc:  # noqa: BLE001 - vẫn trả FAILED
                with contextlib.suppress(Exception):
                    conn.rollback()
                LOGGER.error("Không ghi được etl_job_log FAILED: %s", type(log_exc).__name__)
    finally:
        _close_quietly(reader)

    row_counts: dict[str, int] = {}
    watermarks: dict[str, str | None] = {}
    change_watermarks: dict[str, str | None] = {}
    if conn is not None:
        try:
            row_counts = {t: _count_rows(conn, t) for t in REPORT_TABLES}
            watermarks = _read_watermarks(conn)
        except Exception as exc:  # noqa: BLE001 - số liệu báo cáo là best-effort
            LOGGER.warning("Không đọc được số dòng/watermark sau Job_Run: %s", type(exc).__name__)
            _end_read(conn)
        try:
            change_watermarks = _read_change_watermarks(conn)
        except Exception as exc:  # noqa: BLE001 - best-effort (DWH chưa có 008 khi Job_Run lỗi sớm)
            LOGGER.warning("Không đọc được Change_Watermark sau Job_Run: %s", type(exc).__name__)
        finally:
            _end_read(conn)
            _close_quietly(conn)

    run.result = JobResult(
        status=status,
        job_id=job_id,
        rows_extracted=state.rows_extracted,
        rows_loaded=state.rows_loaded,
        rows_excluded=state.rows_excluded,
        dq_counts=dict(sorted(state.dq_counts.items())),
        row_counts=row_counts,
        watermarks=watermarks,
        error_message=error_message,
        change_watermarks=change_watermarks,
        capture_modes=dict(sorted(state.capture_modes.items())),
        capture_policies=dict(sorted(state.capture_policies.items())),
        summary_orphans_deleted=state.summary_orphans_deleted,
    )
    run.tables_loaded = list(state.tables_loaded)
    run.upsert_counts = dict(state.upsert_counts)
    if status != STATUS_SUCCEEDED:
        run.failure_kind = classify_failure(failure, reused) if failure is not None else FAILURE_LOAD
        run.failed_table = failed_table
    else:
        LOGGER.info("Job_Run %s SUCCEEDED: extracted=%d loaded=%d", job_id, state.rows_extracted, state.rows_loaded)
    return run
