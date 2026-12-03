"""Source_Reader: đọc CCP_DB read-only theo Extract_Plan (Design Phase 3, mục 4; D1, D4, D6).

Lớp bảo vệ dùng lại nguyên của Phase 1 (không sửa ``discovery/``):

- Phiên mở bằng ``connection.open_readonly`` với cấu hình ``config.load_config`` (biến ``CCP_DB_*``),
  nên vẫn có ``default_transaction_read_only=on``, ``statement_timeout``, ``lock_timeout``,
  ``set_session(readonly=True, autocommit=True)``, xác nhận ``transaction_read_only = on`` trước
  câu lệnh đầu tiên, kết nối lại tối đa một lần (lặp lại xác nhận) và che Secret trong mọi lỗi.
- ``application_name`` của phiên là ``APPLICATION_NAME`` (``dwh_phase3_etl``): hàm ``connect``
  truyền cho ``open_readonly`` thay đúng tham số đó trước khi gọi ``psycopg2.connect`` (Req 2.5).
  Sau khi mở, Source_Reader kiểm tra lại giá trị ``SHOW`` mà Phase 1 đã ghi nhận:
  ``transaction_read_only`` phải là ``on`` và ``application_name`` phải khớp; khác thì đóng phiên.
- Mọi câu lệnh trích xuất đi qua ``ReadOnlySession.query`` → ``sql_catalog.validate_call`` →
  ``GuardedCursor`` (``mogrify`` → ``sql_guard`` → gửi đúng chuỗi đã kiểm) (Req 2.2, 2.3).

Khung SQL (``etl_pipeline/sql/extract_*.sql``) là Phase3_Committable_File: chỉ có placeholder.
Tên schema, bảng, cột thật lấy từ ``TablePlan`` (Extract_Plan, Local_Only) và ghép bằng
``psycopg2.sql.Identifier``; giá trị watermark, ngày và khóa trang đi qua bind param (Req 4.2, 5.4).
Câu lệnh đã ghép (identifier đã quote, bind param còn nguyên) được ``EtlSqlSource.register`` đăng ký
dưới một qid sinh từ băm nội dung, rồi ``ReadOnlySession.query(qid, params)`` chạy nó. Văn bản đã
ghép chỉ nằm trong bộ nhớ.

Đọc theo batch bằng keyset pagination, không dùng server-side cursor (Req 5.5, 5.6)
----------------------------------------------------------------------------------
Named cursor của psycopg2 gửi ``DECLARE ... CURSOR FOR <query>``: chuỗi thực sự tới server không
phải chuỗi ``sql_guard`` đã kiểm (guard chỉ cho phép câu bắt đầu bằng SELECT/WITH/SHOW/SET), và phiên
Phase 1 chạy ``autocommit`` nên named cursor không ``WITH HOLD`` không dùng được. Vì vậy mỗi batch là
một câu ``SELECT ... ORDER BY <watermark> ASC NULLS FIRST, <khóa nghiệp vụ> ASC NULLS FIRST
LIMIT %(limit)s`` riêng, đọc bằng ``fetchall`` của Phase 1 (tối đa ``limit`` dòng):

- Trang đầu: ``{page}`` là ``TRUE``.
- Trang sau: ``{page}`` là điều kiện "đứng sau khóa của dòng cuối trang trước" theo thứ tự từ điển
  của (watermark, khóa nghiệp vụ), có xét null (null đứng đầu).
- Khóa sắp xếp có thể trùng (ví dụ khóa nghiệp vụ không duy nhất hoặc null). Khi trang đầy, các dòng
  ở cuối trang có cùng khóa với dòng cuối được thay bằng toàn bộ nhóm dòng có đúng khóa đó (câu
  ``{page}`` bằng nhau, ``LIMIT NULL``), rồi trang sau bắt đầu sau khóa đó. Không dòng nào bị bỏ sót;
  batch có thể dài hơn ``limit`` đúng bằng kích thước nhóm trùng khóa ở biên.
- Dòng bị cập nhật giữa hai trang (watermark tăng) được đọc lại ở trang sau; Loader upsert nên không
  sinh trùng. Không có ``OFFSET`` nên dòng dịch chỗ không làm sót dòng khác.

Điều kiện theo chế độ (khung SQL tương ứng):

- ``INCREMENTAL`` (``extract_incremental``): ``<watermark> > CAST(%(wm)s AS <kiểu>)`` (Req 5.3).
- ``FULL`` (``extract_full``): bảng chưa có watermark, gồm dòng có watermark null (Req 5.2, 5.7).
- ``RANGE`` (``extract_range``): backfill ``[start, end]``; Fact theo Fact_Grain_Date, Dimension theo
  cột watermark; watermark đã lưu không tham gia (Req 6.1, 6.2).
- ``CAPTURE`` (``extract_capture``, dwh-etl-update-capture): bảng đã có watermark và Capture_Policy
  bật; chọn dòng thỏa ít nhất một điều kiện: ``<watermark> > CAST(%(wm)s ...)``;
  ``<Fact_Grain_Date> >= CAST(%(lb)s AS date)`` (Lookback_Bound, NULL khi không áp dụng);
  ``<Change_Column> > CAST(%(chg_wm)s ...)`` (Change_Watermark, NULL khi không có). Bảng không có
  Change_Column thì ``{chg}`` là cột watermark và ``%(chg_wm)s`` là NULL (Req 4.3, 4.4).
- Bảng có Fact_Grain_Date: ``INCREMENTAL``/``FULL``/``CAPTURE`` thêm điều kiện L1 (null hoặc ``>=``
  Load_Start_Date); ``RANGE`` nâng ``start`` lên Load_Start_Date (Req 7.1, 7.2).

Kiểu dùng trong ``CAST`` lấy từ ``type_sql`` của Phase1_Snapshot qua tập ánh xạ đóng
(``cast_type_sql``), không đoán kiểu; kiểu ngoài tập bị từ chối.

PII_Column không bao giờ có trong câu lệnh: Extract_Plan đã loại, và ``SourceReader`` từ chối
``TablePlan`` có cột thuộc ``pii_columns`` (Req 2.6).
"""

from __future__ import annotations

import hashlib
import importlib
import re
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from types import ModuleType
from typing import Any, Literal

from psycopg2 import sql

from .extract_plan import TablePlan, snapshot_columns
from .models import Watermark
from .paths import ENV_PATH, SQL_DIR

__all__ = [
    "ALLOWED_BIND_PARAMS",
    "APPLICATION_NAME",
    "BATCH_SIZE",
    "FIRST_PAGE",
    "FRAGMENT_PLACEHOLDERS",
    "IDENT_PLACEHOLDERS",
    "REGISTERED_QID_PREFIX",
    "TEMPLATES",
    "TEMPLATE_CAPTURE",
    "TEMPLATE_FULL",
    "TEMPLATE_INCREMENTAL",
    "TEMPLATE_RANGE",
    "DateRange",
    "EtlSqlSource",
    "ExtractStatement",
    "PageSpec",
    "PiiColumnRequested",
    "ReadMode",
    "SourceReader",
    "SqlTemplate",
    "SqlTemplateError",
    "bind_text",
    "build_statement",
    "cast_type_sql",
    "choose_mode",
    "order_columns",
    "pii_columns_from_snapshot",
    "render_final",
    "watermark_text",
]

APPLICATION_NAME = "dwh_phase3_etl"
BATCH_SIZE = 5000

TEMPLATE_INCREMENTAL = "extract_incremental"
TEMPLATE_FULL = "extract_full"
TEMPLATE_RANGE = "extract_range"
TEMPLATE_CAPTURE = "extract_capture"
TEMPLATES: tuple[str, ...] = (TEMPLATE_INCREMENTAL, TEMPLATE_FULL, TEMPLATE_RANGE, TEMPLATE_CAPTURE)

ReadMode = Literal["INCREMENTAL", "FULL", "RANGE", "CAPTURE"]
_TEMPLATE_OF_MODE: dict[str, str] = {
    "INCREMENTAL": TEMPLATE_INCREMENTAL,
    "FULL": TEMPLATE_FULL,
    "RANGE": TEMPLATE_RANGE,
    "CAPTURE": TEMPLATE_CAPTURE,
}

IDENT_PLACEHOLDERS: frozenset[str] = frozenset({"schema", "table", "wm", "grain", "chg"})
FRAGMENT_PLACEHOLDERS: frozenset[str] = frozenset({"cols", "wm_cast", "chg_cast", "page", "bk"})
_REQUIRED_PLACEHOLDERS: frozenset[str] = frozenset({"schema", "table", "cols", "wm", "page", "bk"})
ALLOWED_BIND_PARAMS: frozenset[str] = frozenset(
    {"wm", "lsd", "start", "end", "limit", "lb", "chg_wm"}
)

# Giá trị mặc định của ``build_statement(change_column=...)``: lấy Change_Column từ ``TablePlan``.
_FROM_PLAN: Any = object()

REGISTERED_QID_PREFIX = "etl_extract:"

_HEADER_RE = re.compile(r"^--\s*(qid|purpose)\s*:\s*(.*?)\s*$")


# ---------------------------------------------------------------------------
# Phase 1 (import lười, không sinh bytecode)
# ---------------------------------------------------------------------------


@lru_cache(maxsize=1)
def _phase1() -> tuple[Any, ModuleType]:
    """``(ReusedModules, dwh_discovery.sql_catalog)``; ``load_reused_modules`` đặt ``sys.path``."""
    from .reuse import load_reused_modules

    reused = load_reused_modules()
    return reused, importlib.import_module("dwh_discovery.sql_catalog")


def _sql_catalog() -> ModuleType:
    return _phase1()[1]


# ---------------------------------------------------------------------------
# Khung SQL và EtlSqlSource
# ---------------------------------------------------------------------------


class SqlTemplateError(ValueError):
    """Khung SQL sai cấu trúc (header, số câu lệnh, placeholder, bind param)."""


class PiiColumnRequested(ValueError):
    """``TablePlan`` yêu cầu đọc PII_Column; câu lệnh không được dựng (Req 2.6)."""


@dataclass(frozen=True)
class SqlTemplate:
    name: str
    purpose: str
    path: Path
    text: str  # đúng một câu lệnh, đã bỏ comment và ';' cuối
    placeholders: frozenset[str]
    bind_params: frozenset[str]


def _parse_template(path: Path) -> SqlTemplate:
    catalog = _sql_catalog()
    raw = path.read_text(encoding="utf-8")
    header: dict[str, str] = {}
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if not stripped.startswith("--"):
            break
        m = _HEADER_RE.match(stripped)
        if m and m.group(1) not in header:
            header[m.group(1)] = m.group(2)
    name = path.stem
    if header.get("qid") != name:
        raise SqlTemplateError(f"{path.name}: header '-- qid:' phải bằng '{name}'")
    if not header.get("purpose"):
        raise SqlTemplateError(f"{path.name}: thiếu header '-- purpose:'")
    try:
        stmts = catalog.split_statements(raw)
        if len(stmts) != 1:
            raise SqlTemplateError(f"{path.name}: phải có đúng một câu lệnh")
        text = stmts[0]
        placeholders = catalog.placeholders_of(text)
        binds = catalog.bind_params_of(text)
    except catalog.CatalogError as exc:
        raise SqlTemplateError(f"{path.name}: {exc}") from None
    unknown = placeholders - IDENT_PLACEHOLDERS - FRAGMENT_PLACEHOLDERS
    if unknown:
        raise SqlTemplateError(f"{path.name}: placeholder không được phép: {sorted(unknown)}")
    missing = _REQUIRED_PLACEHOLDERS - placeholders
    if missing:
        raise SqlTemplateError(f"{path.name}: thiếu placeholder: {sorted(missing)}")
    bad_binds = binds - ALLOWED_BIND_PARAMS
    if bad_binds or "limit" not in binds:
        raise SqlTemplateError(f"{path.name}: bind param không hợp lệ: {sorted(bad_binds)}")
    return SqlTemplate(name, header["purpose"], path, text, placeholders, binds)


class EtlSqlSource:
    """``SqlSource`` của Phase 3 cho ``ReadOnlySession`` (``qid -> list[str]``).

    - Tên khung (``extract_incremental``...) → câu lệnh khung đọc từ ``sql_dir`` (còn placeholder).
    - qid đã ``register`` → câu lệnh đã ghép identifier, sẵn sàng cho ``ReadOnlySession.query``.
    - qid phiên của Phase 1 (``Q00_session_checks``, ``Q00_version``) → ``fallback`` (mặc định
      ``connection.default_sql_source`` của Phase 1), để ``open_readonly`` xác nhận read-only.
    - qid khác → ``KeyError`` (Phase 1 báo ``SqlSourceUnavailable``).
    """

    def __init__(
        self,
        sql_dir: Path = SQL_DIR,
        *,
        fallback: Callable[[str], Sequence[str]] | None = None,
        fallback_qids: Collection[str] | None = None,
    ) -> None:
        self.sql_dir = Path(sql_dir)
        self._fallback = fallback
        self._fallback_qids = frozenset(fallback_qids) if fallback_qids is not None else None
        self._templates: dict[str, SqlTemplate] = {}
        self._registered: dict[str, str] = {}

    # -- khung -----------------------------------------------------------

    def template(self, name: str) -> SqlTemplate:
        if name not in TEMPLATES:
            raise KeyError(f"không phải khung SQL trích xuất: {name}")
        if name not in self._templates:
            path = self.sql_dir / f"{name}.sql"
            if not path.is_file():
                raise SqlTemplateError(f"không tìm thấy khung SQL: {path.name}")
            self._templates[name] = _parse_template(path)
        return self._templates[name]

    def templates(self) -> dict[str, SqlTemplate]:
        return {name: self.template(name) for name in TEMPLATES}

    # -- câu lệnh đã ghép --------------------------------------------------

    def register(self, text: str) -> str:
        """Đăng ký câu lệnh đã ghép; trả qid ổn định theo nội dung."""
        qid = REGISTERED_QID_PREFIX + hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
        self._registered[qid] = text
        return qid

    @property
    def registered_count(self) -> int:
        return len(self._registered)

    # -- SqlSource ---------------------------------------------------------

    def _fallback_source(self) -> tuple[Callable[[str], Sequence[str]], frozenset[str]]:
        fallback = self._fallback
        qids = self._fallback_qids
        if fallback is None or qids is None:
            connection = _phase1()[0].connection
            fallback = fallback or connection.default_sql_source
            if qids is None:
                qids = frozenset({connection.QID_SESSION_CHECKS, connection.QID_VERSION})
        return fallback, qids

    def __call__(self, qid: str) -> list[str]:
        if qid in self._registered:
            return [self._registered[qid]]
        if qid in TEMPLATES:
            return [self.template(qid).text]
        fallback, qids = self._fallback_source()
        if qid in qids:
            return list(fallback(qid))
        raise KeyError(f"qid không có trong EtlSqlSource: {qid}")


# ---------------------------------------------------------------------------
# Hàm thuần: kiểu, bind param, chế độ
# ---------------------------------------------------------------------------

_CAST_BY_BASE: dict[str, str] = {
    "date": "date",
    "smallint": "smallint",
    "int2": "smallint",
    "integer": "integer",
    "int": "integer",
    "int4": "integer",
    "bigint": "bigint",
    "int8": "bigint",
    "numeric": "numeric",
    "decimal": "numeric",
    "real": "real",
    "float4": "real",
    "double precision": "double precision",
    "float8": "double precision",
    "text": "text",
    "character varying": "text",
    "varchar": "text",
    "character": "bpchar",
    "char": "bpchar",
    "bpchar": "bpchar",
    "boolean": "boolean",
    "bool": "boolean",
    "uuid": "uuid",
}


def cast_type_sql(type_sql: str) -> str:
    """Tên kiểu dùng trong ``CAST(%(x)s AS <kiểu>)`` theo ``type_sql`` của Phase1_Snapshot.

    Kết quả thuộc tập đóng, không có modifier (``(n)``) để câu lệnh qua ``sql_guard``.
    ``character(n)`` → ``bpchar`` (so sánh bỏ khoảng trắng cuối như cột); ``varchar`` → ``text``.
    Kiểu ngoài tập raise ``ValueError``.
    """
    if not isinstance(type_sql, str) or not type_sql.strip():
        raise ValueError("type_sql rỗng")
    t = " ".join(type_sql.strip().lower().split())
    if t.startswith("timestamptz") or (t.startswith("timestamp") and "with time zone" in t):
        return "timestamptz"
    if t.startswith("timestamp"):
        return "timestamp"
    if t.startswith("timetz") or (t.startswith("time") and "with time zone" in t):
        return "timetz"
    if t.startswith("time"):
        return "time"
    base = t.split("(", 1)[0].strip()
    if base in _CAST_BY_BASE:
        return _CAST_BY_BASE[base]
    raise ValueError(f"kiểu cột không hỗ trợ cho điều kiện trích xuất: {type_sql}")


def bind_text(value: Any) -> str | None:
    """Giá trị bind param dạng text (``CAST`` phía server chuyển về đúng kiểu cột)."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, str):
        if "\x00" in value:
            raise ValueError("giá trị không được chứa NUL")
        return value
    raise TypeError(f"kiểu giá trị không hỗ trợ cho bind param: {type(value).__name__}")


def watermark_text(watermark: Any) -> str | None:
    """Giá trị watermark đã lưu dạng text (``Watermark.value``); ``None`` khi chưa có."""
    if watermark is None:
        return None
    if isinstance(watermark, Watermark):
        return watermark.value
    return bind_text(watermark)


@dataclass(frozen=True)
class DateRange:
    start: date
    end: date

    @staticmethod
    def of(value: Any) -> "DateRange":
        """Từ ``DateRange``, cặp ``(start, end)`` hoặc đối tượng có ``start``/``end`` (date hoặc ISO)."""
        if isinstance(value, DateRange):
            dr = value
        else:
            if isinstance(value, (tuple, list)) and len(value) == 2:
                start, end = value
            else:
                start, end = getattr(value, "start"), getattr(value, "end")
            dr = DateRange(_as_date(start), _as_date(end))
        if dr.start > dr.end:
            raise ValueError(f"khoảng ngày không hợp lệ: {dr.start.isoformat()} > {dr.end.isoformat()}")
        return dr


def _as_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        return date.fromisoformat(value.strip())
    raise TypeError(f"không phải ngày: {type(value).__name__}")


def choose_mode(watermark: Any, date_range: Any, policy: Any = None) -> ReadMode:
    """``RANGE`` khi có khoảng ngày (bỏ qua watermark, Req 6.2); ``FULL`` khi chưa có watermark
    (Req 5.2); có watermark: ``CAPTURE`` khi ``policy`` (``CapturePolicy``) bật, ngược lại
    ``INCREMENTAL`` (Req 4.1, 4.2). ``policy=None`` cho kết quả như Phase 3."""
    if date_range is not None:
        return "RANGE"
    if watermark_text(watermark) is None:
        return "FULL"
    if policy is not None and policy.enabled:
        return "CAPTURE"
    return "INCREMENTAL"


def order_columns(tp: TablePlan) -> tuple[str, ...]:
    """Cột sắp xếp và khóa trang: cột watermark rồi khóa nghiệp vụ (Req 5.6)."""
    return (tp.watermark_column, *tp.business_key)


@dataclass(frozen=True)
class PageSpec:
    """``FIRST``: trang đầu; ``AFTER``: sau ``key``; ``TIE``: đúng ``key`` (nhóm trùng khóa ở biên)."""

    kind: Literal["FIRST", "AFTER", "TIE"] = "FIRST"
    key: tuple[Any, ...] = ()


FIRST_PAGE = PageSpec()


@dataclass(frozen=True)
class ExtractStatement:
    """Câu lệnh đã ghép identifier; ``text`` còn bind param ``%(name)s`` cho driver."""

    template: str
    mode: ReadMode
    text: str
    params: dict[str, Any]
    order_columns: tuple[str, ...]


# ---------------------------------------------------------------------------
# Dựng câu lệnh (thuần, không kết nối)
# ---------------------------------------------------------------------------


def _types_by_column(tp: TablePlan) -> dict[str, str]:
    return {c.name: c.type_sql for c in tp.columns}


def _require_column(tp: TablePlan, types: Mapping[str, str], name: str) -> str:
    if name not in types:
        raise ValueError(f"{tp.logical}: cột '{name}' không có trong danh sách cột đọc của Extract_Plan")
    return cast_type_sql(types[name])


def _bind(name: str) -> sql.SQL:
    # ``name`` luôn là hằng sinh trong module (k1, k2...), không đến từ dữ liệu.
    return sql.SQL(f"%({name})s")


def _page_fragment(
    cols: Sequence[tuple[str, str]], page: PageSpec
) -> tuple[sql.Composable, dict[str, Any]]:
    if page.kind == "FIRST":
        if page.key:
            raise ValueError("trang đầu không có khóa")
        return sql.SQL("TRUE"), {}
    if page.kind not in ("AFTER", "TIE"):
        raise ValueError(f"loại trang không hợp lệ: {page.kind}")
    if len(page.key) != len(cols):
        raise ValueError(f"khóa trang cần {len(cols)} giá trị, nhận {len(page.key)}")
    params: dict[str, Any] = {}

    def eq(i: int) -> sql.Composable:
        name, cast = cols[i]
        value = page.key[i]
        if value is None:
            return sql.SQL("{c} IS NULL").format(c=sql.Identifier(name))
        params[f"k{i + 1}"] = bind_text(value)
        return sql.SQL("{c} = CAST({p} AS {t})").format(
            c=sql.Identifier(name), p=_bind(f"k{i + 1}"), t=sql.SQL(cast)
        )

    def gt(i: int) -> sql.Composable:
        name, cast = cols[i]
        value = page.key[i]
        if value is None:  # null đứng đầu: mọi giá trị khác null đứng sau
            return sql.SQL("{c} IS NOT NULL").format(c=sql.Identifier(name))
        params[f"k{i + 1}"] = bind_text(value)
        return sql.SQL("{c} > CAST({p} AS {t})").format(
            c=sql.Identifier(name), p=_bind(f"k{i + 1}"), t=sql.SQL(cast)
        )

    if page.kind == "TIE":
        parts = [eq(i) for i in range(len(cols))]
        return sql.SQL("({})").format(sql.SQL(" AND ").join(parts)), params

    def after(i: int) -> sql.Composable:
        if i == len(cols) - 1:
            return gt(i)
        return sql.SQL("({g} OR ({e} AND {rest}))").format(g=gt(i), e=eq(i), rest=after(i + 1))

    return sql.SQL("({})").format(after(0)), params


def _change_watermark_text(tp: TablePlan, chg_column: str | None, change_watermark: Any) -> str | None:
    """Change_Watermark dạng text cho ``%(chg_wm)s``; ``None`` khi không có (Req 4.3, 5.6)."""
    if change_watermark is None:
        return None
    if chg_column is None:
        raise ValueError(f"{tp.logical}: có Change_Watermark nhưng bảng không có Change_Column")
    column = getattr(change_watermark, "column", None)
    if column is not None:  # ChangeWatermark
        if column != chg_column:
            raise ValueError(f"{tp.logical}: Change_Watermark ghi cho cột khác Change_Column")
        value = change_watermark.value
        return None if value is None else bind_text(value)
    return bind_text(change_watermark)


def build_statement(
    source: EtlSqlSource,
    tp: TablePlan,
    *,
    mode: ReadMode,
    watermark: Any = None,
    load_start_date: date | None = None,
    date_range: Any = None,
    page: PageSpec = FIRST_PAGE,
    limit: int | None = BATCH_SIZE,
    lookback: date | None = None,
    change_watermark: Any = None,
    change_column: Any = _FROM_PLAN,
) -> ExtractStatement:
    """Dựng câu lệnh trích xuất từ khung ``mode`` và ``TablePlan`` (không kết nối).

    - Identifier (schema, bảng, cột) ghép bằng ``psycopg2.sql.Identifier``; giá trị qua bind param.
    - ``load_start_date`` chỉ áp dụng khi bảng có Fact_Grain_Date.
    - ``RANGE``: ``date_range`` bắt buộc; bảng có Fact_Grain_Date thì ``start`` được nâng lên
      ``load_start_date`` (caller bỏ qua bảng khi ``start > end`` sau khi nâng).
    - ``CAPTURE``: ``watermark`` bắt buộc; ``lookback`` (Lookback_Bound) chỉ được có khi bảng có
      Fact_Grain_Date; ``change_watermark`` (``ChangeWatermark`` hoặc giá trị) chỉ được có khi có
      Change_Column. ``change_column`` mặc định là ``tp.change_column``; truyền ``None`` để tắt điều
      kiện Change_Column. Không có Change_Column thì ``{chg}`` là cột watermark và ``chg_wm`` NULL.
    - ``lookback``/``change_watermark``/``change_column`` chỉ dùng ở ``CAPTURE``.
    - ``limit=None`` sinh ``LIMIT NULL`` (dùng cho nhóm trùng khóa).
    """
    if mode not in _TEMPLATE_OF_MODE:
        raise ValueError(f"chế độ không hợp lệ: {mode}")
    chg_column = tp.change_column if change_column is _FROM_PLAN else change_column
    if mode != "CAPTURE" and (
        lookback is not None or change_watermark is not None or change_column is not _FROM_PLAN
    ):
        raise ValueError(f"lookback/change_watermark/change_column chỉ dùng ở CAPTURE, không ở {mode}")
    if limit is not None and (not isinstance(limit, int) or isinstance(limit, bool) or limit < 1):
        raise ValueError("limit phải là số nguyên dương hoặc None")
    if not tp.columns:
        raise ValueError(f"{tp.logical}: Extract_Plan không có cột đọc")
    if not tp.business_key:
        raise ValueError(f"{tp.logical}: Extract_Plan không có khóa nghiệp vụ")
    template = source.template(_TEMPLATE_OF_MODE[mode])
    types = _types_by_column(tp)
    keys = order_columns(tp)
    key_casts = [(name, _require_column(tp, types, name)) for name in keys]
    wm_cast = key_casts[0][1]
    grain_col = tp.fact_grain_date or tp.watermark_column
    _require_column(tp, types, grain_col)

    params: dict[str, Any] = {"limit": limit}
    lsd = load_start_date if tp.fact_grain_date else None
    if mode == "INCREMENTAL":
        wm_value = watermark_text(watermark)
        if wm_value is None:
            raise ValueError("chế độ INCREMENTAL cần watermark")
        params["wm"] = wm_value
        params["lsd"] = bind_text(lsd)
    elif mode == "FULL":
        params["lsd"] = bind_text(lsd)
    elif mode == "CAPTURE":
        wm_value = watermark_text(watermark)
        if wm_value is None:
            raise ValueError("chế độ CAPTURE cần watermark")
        if lookback is not None:
            if tp.fact_grain_date is None:
                raise ValueError(f"{tp.logical}: Lookback_Bound chỉ áp dụng cho bảng có Fact_Grain_Date")
            if isinstance(lookback, datetime) or not isinstance(lookback, date):
                raise ValueError("Lookback_Bound phải là date")
        if chg_column is not None and chg_column != tp.change_column:
            raise ValueError(f"{tp.logical}: Change_Column khác Change_Column của Extract_Plan")
        chg_value = _change_watermark_text(tp, chg_column, change_watermark)
        chg_ident = chg_column if chg_column is not None else tp.watermark_column
        chg_cast = _require_column(tp, types, chg_ident)
        params["wm"] = wm_value
        params["lb"] = bind_text(lookback)
        params["chg_wm"] = chg_value
        params["lsd"] = bind_text(lsd)
    else:
        if date_range is None:
            raise ValueError("chế độ RANGE cần date_range")
        dr = DateRange.of(date_range)
        start = max(dr.start, lsd) if lsd is not None else dr.start
        params["start"] = bind_text(start)
        params["end"] = bind_text(dr.end)

    page_sql, page_params = _page_fragment(key_casts, page)
    params.update(page_params)

    args: dict[str, sql.Composable] = {
        "schema": sql.Identifier(tp.schema),
        "table": sql.Identifier(tp.table),
        "wm": sql.Identifier(tp.watermark_column),
        "grain": sql.Identifier(grain_col),
        "cols": sql.SQL(", ").join(sql.Identifier(c.name) for c in tp.columns),
        "wm_cast": sql.SQL(wm_cast),
        "page": page_sql,
        **(
            {"chg": sql.Identifier(chg_ident), "chg_cast": sql.SQL(chg_cast)}
            if mode == "CAPTURE"
            else {}
        ),
        "bk": sql.SQL(", ").join(
            sql.SQL("{c} ASC NULLS FIRST").format(c=sql.Identifier(k)) for k in tp.business_key
        ),
    }
    missing = template.placeholders - set(args)
    if missing:  # pragma: no cover - _parse_template đã giới hạn placeholder
        raise SqlTemplateError(f"{template.name}: placeholder chưa có giá trị: {sorted(missing)}")
    composed = sql.SQL(template.text).format(**{k: args[k] for k in template.placeholders})

    expected_binds = template.bind_params | set(page_params)
    unknown = set(params) - expected_binds
    absent = template.bind_params - set(params)
    if unknown or absent:
        raise SqlTemplateError(
            f"{template.name}: bind param không khớp: thừa {sorted(unknown)}, thiếu {sorted(absent)}"
        )

    catalog = _sql_catalog()
    # '%' trong identifier được escape thành '%%' (driver ghép bind param sau); '{'/'}' được nhân đôi
    # để ``ReadOnlySession.query`` (định dạng lại bằng ``sql.SQL.format``) giữ nguyên identifier.
    text = catalog.render_composable(catalog.escape_percent_in_identifiers(composed))
    text = text.replace("{", "{{").replace("}", "}}")
    return ExtractStatement(template.name, mode, text, params, keys)


def render_final(stmt: ExtractStatement) -> str:
    """Chuỗi SQL cuối cùng (như ``mogrify``) không cần kết nối; dùng để kiểm bằng ``sql_guard``."""
    return _sql_catalog().render_preview(stmt.text, stmt.params)


# ---------------------------------------------------------------------------
# PII_Column
# ---------------------------------------------------------------------------


def pii_columns_from_snapshot(snapshot: Mapping[str, Any]) -> dict[str, frozenset[str]]:
    """``{tên bảng: tập PII_Column}`` theo cờ ``is_pii`` của Phase1_Snapshot."""
    out: dict[str, frozenset[str]] = {}
    tables = snapshot.get("core_tables") if isinstance(snapshot, Mapping) else None
    if not isinstance(tables, Mapping):
        return out
    for key, entry in tables.items():
        if not isinstance(entry, Mapping):
            continue
        name = entry.get("name") if isinstance(entry.get("name"), str) else str(key)
        pii = frozenset(c.name for c in snapshot_columns(entry).values() if c.is_pii)
        if pii:
            out[name] = pii
    return out


# ---------------------------------------------------------------------------
# SourceReader
# ---------------------------------------------------------------------------


class SourceReader:
    """Phiên CCP_DB read-only và đọc batch theo ``TablePlan``.

    ``config``: ``AppConfig`` của Phase 1 (mặc định ``load_config(env_path)`` khi ``open``).
    ``connect``: thay ``psycopg2.connect`` (test). ``reused``: namespace ``ReusedModules``.
    ``load_start_date``: Load_Start_Date của Extract_Plan (L1 cho bảng có Fact_Grain_Date).
    ``pii_columns``: ``{tên bảng: PII_Column}``; ``TablePlan`` đọc cột trong tập này bị từ chối.
    """

    def __init__(
        self,
        *,
        config: Any = None,
        env_path: Path = ENV_PATH,
        load_start_date: date | None = None,
        sql_source: EtlSqlSource | None = None,
        connect: Callable[..., Any] | None = None,
        reused: Any = None,
        pii_columns: Mapping[str, Collection[str]] | None = None,
        batch_size: int = BATCH_SIZE,
    ) -> None:
        if not isinstance(batch_size, int) or isinstance(batch_size, bool) or batch_size < 1:
            raise ValueError("batch_size phải là số nguyên dương")
        self._config = config
        self._env_path = Path(env_path)
        self.load_start_date = load_start_date
        self.sql_source = sql_source or EtlSqlSource()
        self._connect = connect
        self._reused = reused
        self._pii = {k: frozenset(v) for k, v in (pii_columns or {}).items()}
        self.batch_size = batch_size
        self._session: Any = None
        self.queries = 0

    # -- vòng đời ---------------------------------------------------------

    def _modules(self) -> Any:
        return self._reused if self._reused is not None else _phase1()[0]

    def _connect_with_app_name(self, **kwargs: Any) -> Any:
        kwargs["application_name"] = APPLICATION_NAME
        if self._connect is not None:
            return self._connect(**kwargs)
        import psycopg2

        return psycopg2.connect(**kwargs)

    @property
    def is_open(self) -> bool:
        return self._session is not None

    @property
    def session_info(self) -> Any:
        return self._session.info if self._session is not None else None

    def open(self) -> None:
        """Mở phiên read-only (Req 2.1, 2.2, 2.5); raise ``SourceUnavailable`` (đã che Secret)."""
        if self._session is not None:
            return
        reused = self._modules()
        cfg = self._config if self._config is not None else reused.load_config(self._env_path)
        session = reused.open_readonly(
            cfg.ccp,
            secrets=tuple(getattr(cfg, "secrets", ()) or ()),
            sql_source=self.sql_source,
            connect=self._connect_with_app_name,
        )
        try:
            self._confirm_session(session, reused)
        except BaseException:
            session.close()
            raise
        self._session = session

    @staticmethod
    def _confirm_session(session: Any, reused: Any) -> None:
        info = getattr(session, "info", None)
        settings = dict(getattr(info, "session_settings", None) or {})
        read_only = (settings.get("transaction_read_only") or "").strip().lower()
        if read_only != "on":
            raise reused.SourceUnavailable(
                "READONLY_NOT_CONFIRMED", "transaction_read_only của phiên không phải 'on'"
            )
        app = (settings.get("application_name") or "").strip()
        if app != APPLICATION_NAME:
            raise reused.SourceUnavailable(
                "CONNECT_FAILED", f"application_name của phiên không phải '{APPLICATION_NAME}'"
            )

    def close(self) -> None:
        if self._session is not None:
            try:
                self._session.close()
            finally:
                self._session = None

    def __enter__(self) -> "SourceReader":
        self.open()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # -- đọc --------------------------------------------------------------

    def _check_pii(self, tp: TablePlan) -> None:
        pii = self._pii.get(tp.table, frozenset()) | self._pii.get(tp.logical, frozenset())
        hit = sorted(set(tp.column_names) & pii)
        if hit:
            raise PiiColumnRequested(f"{tp.logical}: Extract_Plan yêu cầu đọc PII_Column ({len(hit)} cột)")

    def statement(
        self,
        tp: TablePlan,
        *,
        watermark: Any = None,
        date_range: Any = None,
        page: PageSpec = FIRST_PAGE,
        limit: int | None = None,
        policy: Any = None,
        lookback: date | None = None,
        change_watermark: Any = None,
    ) -> ExtractStatement:
        """Câu lệnh của một trang (không kết nối); ``limit`` mặc định ``batch_size``.

        ``policy`` (``CapturePolicy``) bật và đã có watermark → ``CAPTURE``; khi đó ``lookback`` chỉ
        dùng nếu ``policy.lookback_applies``, ``change_watermark`` chỉ dùng nếu policy có Change_Column.
        """
        self._check_pii(tp)
        return self._build(
            tp,
            watermark=watermark,
            date_range=date_range,
            page=page,
            limit=self.batch_size if limit is None else limit,
            policy=policy,
            lookback=lookback,
            change_watermark=change_watermark,
        )

    def _build(
        self,
        tp: TablePlan,
        *,
        watermark: Any,
        date_range: Any,
        page: PageSpec,
        limit: int | None,
        policy: Any,
        lookback: date | None,
        change_watermark: Any,
    ) -> ExtractStatement:
        mode = choose_mode(watermark, date_range, policy)
        extra: dict[str, Any] = {}
        if mode == "CAPTURE":
            chg_column = policy.change_column
            extra = {
                "lookback": lookback if policy.lookback_applies else None,
                "change_column": chg_column,
                "change_watermark": change_watermark if chg_column is not None else None,
            }
        return build_statement(
            self.sql_source,
            tp,
            mode=mode,
            watermark=watermark,
            load_start_date=self.load_start_date,
            date_range=date_range,
            page=page,
            limit=limit,
            **extra,
        )

    def _run(self, stmt: ExtractStatement) -> list[dict[str, Any]]:
        if self._session is None:
            raise RuntimeError("SourceReader chưa mở (gọi open)")
        qid = self.sql_source.register(stmt.text)
        rows = self._session.query(qid, stmt.params)
        self.queries += 1
        return rows

    def fetch_batches(
        self,
        tp: TablePlan,
        *,
        watermark: Any = None,
        date_range: Any = None,
        batch_size: int | None = None,
        policy: Any = None,
        lookback: date | None = None,
        change_watermark: Any = None,
    ) -> Iterator[list[dict[str, Any]]]:
        """Đọc ``tp`` theo batch (keyset pagination, xem docstring module).

        ``watermark``: ``Watermark`` (hoặc giá trị) đã lưu; ``None`` → lần nạp đầu. ``date_range``:
        ``(start, end)`` cho backfill, ưu tiên hơn watermark. ``policy``/``lookback``/
        ``change_watermark``: chế độ ``CAPTURE`` (xem ``statement``). Batch rỗng không được trả.
        """
        if self._session is None:
            raise RuntimeError("SourceReader chưa mở (gọi open)")
        size = self.batch_size if batch_size is None else batch_size
        if not isinstance(size, int) or isinstance(size, bool) or size < 1:
            raise ValueError("batch_size phải là số nguyên dương")
        self._check_pii(tp)
        if date_range is not None:
            dr = DateRange.of(date_range)
            if tp.fact_grain_date and self.load_start_date is not None and self.load_start_date > dr.end:
                return  # toàn bộ khoảng nằm trước Load_Start_Date (L2)
            date_range = dr
        keys = order_columns(tp)

        def key_of(row: Mapping[str, Any]) -> tuple[Any, ...]:
            return tuple(row.get(k) for k in keys)

        capture = {"policy": policy, "lookback": lookback, "change_watermark": change_watermark}
        page = FIRST_PAGE
        while True:
            rows = self._run(
                self.statement(tp, watermark=watermark, date_range=date_range, page=page, limit=size, **capture)
            )
            if not rows:
                return
            if len(rows) < size:
                yield rows
                return
            last = key_of(rows[-1])
            head = list(rows)
            while head and key_of(head[-1]) == last:
                head.pop()
            tie_page = PageSpec("TIE", last)
            ties = self._run(
                self._build(tp, watermark=watermark, date_range=date_range, page=tie_page, limit=None, **capture)
            )
            yield head + ties
            page = PageSpec("AFTER", last)
