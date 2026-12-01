"""Câu tổng hợp nguồn của Source_Reconciler (Req 1.1, 9.5, 9.6, 9.11, 9.12; design mục 11, D10–D12).

Mỗi bảng nguồn được đọc bằng **một** câu ``SELECT`` tổng hợp dựng từ khung Committable
``ops/dwh_ops/sql/recon_source_aggregate.sql`` (chỉ placeholder, không tên nguồn, không string literal):

- Identifier ``{schema}``, ``{table}``, ``{k}``, ``{w}``, ``{g}`` lấy từ ``ReconTableSpec`` (Extract_Plan +
  RowMappings của Phase 3, Local_Only) và ghép bằng ``psycopg2.sql.Identifier``.
- ``{wm_cast}`` là kết quả ``cast_type_sql`` của Phase 3, được kiểm lại thuộc tập kiểu đóng.
- ``{mcols}``/``{msums}`` dựng từ alias cố định ``m1..mn``; scale làm tròn ghép bằng ``sql.SQL(str(int))``
  sau khi kiểm 0..30 (``render_composable`` của Phase 1 không hỗ trợ ``sql.Literal``).
- Load_Start_Date và watermark đã lưu đi qua bind param ``%(lsd)s``, ``%(wm)s``. Bảng không có
  Fact_Grain_Date dùng cột watermark cho ``{g}`` và ``lsd = None`` (cùng quy ước khung SQL Phase 3).

Câu đã ghép được render như Phase 3 (``render_composable(escape_percent_in_identifiers(...))``, nhân đôi
``{``/``}``), đăng ký bằng ``EtlSqlSource.register`` và chạy bằng ``ReadOnlySession.query`` nên
``sql_guard`` của Phase 1 kiểm từng câu sau ``mogrify``. Phiên CCP_DB chỉ mở bằng
``connection.open_readonly`` với ``application_name`` riêng của Phase 5; sau khi mở, ``SourceSession``
xác nhận lại ``transaction_read_only = on`` và ``application_name``. Văn bản câu lệnh (chứa tên nguồn)
chỉ nằm trong bộ nhớ.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from psycopg2 import sql

from .paths import ENV_PATH, SQL_DIR
from .recon_spec import MAX_SCALE, ReconTableSpec

__all__ = [
    "ALLOWED_WM_CASTS",
    "APPLICATION_NAME",
    "BIND_PARAMS",
    "COUNT_COLUMNS",
    "DEFAULT_KEY_PAGE_SIZE",
    "KEYS_BIND_PARAMS",
    "KEYS_PLACEHOLDERS",
    "KEYS_TEMPLATE_PATH",
    "KEYS_TEMPLATE_QID",
    "KeysStatement",
    "build_keys_statement",
    "keys_params",
    "PLACEHOLDERS",
    "TEMPLATE_PATH",
    "TEMPLATE_QID",
    "PiiColumnRequested",
    "SourceAggregate",
    "SourceSession",
    "SourceStatement",
    "SourceTemplateError",
    "build_source_statement",
    "load_template_text",
    "parse_source_row",
    "parse_template",
    "render_source_preview",
]

APPLICATION_NAME = "dwh_phase5_ops"
TEMPLATE_QID = "recon_source_aggregate"
TEMPLATE_PATH: Path = SQL_DIR / f"{TEMPLATE_QID}.sql"

PLACEHOLDERS: frozenset[str] = frozenset({"schema", "table", "k", "w", "g", "wm_cast", "mcols", "msums"})
BIND_PARAMS: frozenset[str] = frozenset({"lsd", "wm"})
COUNT_COLUMNS: tuple[str, ...] = ("scope_rows", "before_lsd_rows", "empty_key_rows", "distinct_keys", "late_rows")

# Khung khóa (PA5-20): khóa phân biệt khác rỗng trong Recon_Window, phân trang keyset.
KEYS_TEMPLATE_QID = "recon_source_keys"
KEYS_TEMPLATE_PATH: Path = SQL_DIR / f"{KEYS_TEMPLATE_QID}.sql"
KEYS_PLACEHOLDERS: frozenset[str] = frozenset({"schema", "table", "k", "g"})
KEYS_BIND_PARAMS: frozenset[str] = frozenset({"lsd", "after", "page"})
DEFAULT_KEY_PAGE_SIZE = 10_000
MAX_KEY_PAGE_SIZE = 50_000

# Tập kiểu đầu ra của ``cast_type_sql`` (Phase 3); kiểu khác bị từ chối trước khi ghép vào câu lệnh.
ALLOWED_WM_CASTS: frozenset[str] = frozenset(
    {
        "date",
        "smallint",
        "integer",
        "bigint",
        "numeric",
        "real",
        "double precision",
        "text",
        "bpchar",
        "boolean",
        "uuid",
        "timestamp",
        "timestamptz",
        "time",
        "timetz",
    }
)

_HEADER_RE = re.compile(r"^--\s*(qid|purpose)\s*:\s*(.*?)\s*$")
_ALIAS_RE = re.compile(r"m[1-9][0-9]{0,2}")


class SourceTemplateError(ValueError):
    """Khung SQL đối soát sai cấu trúc (header, số câu lệnh, placeholder, bind param)."""


class PiiColumnRequested(ValueError):
    """Đặc tả đối soát yêu cầu đọc PII_Column; câu lệnh không được gửi (Req 9.12)."""


# ---------------------------------------------------------------------------
# Phase 1/3 (import trễ)
# ---------------------------------------------------------------------------


def _reused() -> Any:
    from .reuse import reused

    return reused()


# ---------------------------------------------------------------------------
# Khung SQL
# ---------------------------------------------------------------------------


def load_template_text(path: Path = TEMPLATE_PATH) -> str:
    """Nội dung file khung SQL (UTF-8)."""
    return Path(path).read_text(encoding="utf-8")


def parse_template(
    template_text: str,
    *,
    catalog: Any = None,
    qid: str = TEMPLATE_QID,
    placeholders: frozenset[str] = PLACEHOLDERS,
    binds: frozenset[str] = BIND_PARAMS,
) -> str:
    """Kiểm header ``-- qid:``/``-- purpose:``, đúng một câu lệnh, đúng placeholder và bind param.

    Mặc định kiểm khung tổng hợp; khung khóa (PA5-20) truyền ``qid``/``placeholders``/``binds`` của nó.
    Trả câu lệnh khung (đã bỏ comment và ``;`` cuối, còn placeholder).
    """
    catalog = catalog if catalog is not None else _reused().sql_catalog
    header: dict[str, str] = {}
    for line in template_text.splitlines():
        stripped = line.strip().lstrip("\ufeff")
        if not stripped:
            continue
        if not stripped.startswith("--"):
            break
        m = _HEADER_RE.match(stripped)
        if m and m.group(1) not in header:
            header[m.group(1)] = m.group(2)
    if header.get("qid") != qid:
        raise SourceTemplateError(f"header '-- qid:' phải bằng '{qid}'")
    if not header.get("purpose"):
        raise SourceTemplateError("thiếu header '-- purpose:'")
    try:
        stmts = catalog.split_statements(template_text)
        if len(stmts) != 1:
            raise SourceTemplateError("khung SQL phải có đúng một câu lệnh")
        text = stmts[0]
        found_placeholders = catalog.placeholders_of(text)
        found_binds = catalog.bind_params_of(text)
    except catalog.CatalogError as exc:
        raise SourceTemplateError(str(exc)) from None
    if found_placeholders != placeholders:
        raise SourceTemplateError(
            f"placeholder không khớp: thiếu {sorted(placeholders - found_placeholders)}, "
            f"thừa {sorted(found_placeholders - placeholders)}"
        )
    if found_binds != binds:
        raise SourceTemplateError(f"bind param không khớp: {sorted(found_binds)}")
    return text


# ---------------------------------------------------------------------------
# Dựng câu lệnh (thuần, không kết nối)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SourceStatement:
    """Câu tổng hợp đã ghép identifier; ``text`` còn bind param ``%(name)s`` cho driver.

    ``aliases``: alias ``m1..mn`` → cột số đo DWH. ``text`` chứa tên nguồn: chỉ giữ trong bộ nhớ.
    """

    text: str
    params: dict[str, Any]
    aliases: Mapping[str, str]


def _ident_name(value: Any, role: str) -> str:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise ValueError(f"{role} không hợp lệ")
    return value


def _check_scale(scale: Any) -> int | None:
    if scale is None:
        return None
    if isinstance(scale, bool) or not isinstance(scale, int) or not 0 <= scale <= MAX_SCALE:
        raise ValueError(f"scale phải là số nguyên trong 0..{MAX_SCALE}")
    return scale


def _iso_date(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, date):
        raise TypeError("load_start_date phải là date hoặc None")
    return value.isoformat()


def build_source_statement(
    template_text: str,
    spec: ReconTableSpec,
    *,
    load_start_date: date | None,
    watermark_value: str | None,
    catalog: Any = None,
) -> SourceStatement:
    """Dựng câu tổng hợp nguồn cho ``spec`` từ nội dung khung SQL (không kết nối).

    ``watermark_value``: ``etl.etl_watermark.last_watermark_value`` (text) hoặc ``None`` khi chưa có
    (khi đó ``late_rows = 0``). ``load_start_date`` chỉ áp dụng khi bảng có Fact_Grain_Date.
    """
    catalog = catalog if catalog is not None else _reused().sql_catalog
    template = parse_template(template_text, catalog=catalog)
    where = spec.table.dwh_table

    schema = _ident_name(spec.schema, f"{where}: schema nguồn")
    table = _ident_name(spec.source_table, f"{where}: bảng nguồn")
    key = _ident_name(spec.key_column, f"{where}: cột khóa nguồn")
    wm_col = _ident_name(spec.watermark_column, f"{where}: cột watermark nguồn")
    grain = spec.grain_column
    if grain is not None:
        grain = _ident_name(grain, f"{where}: cột Fact_Grain_Date nguồn")
    if spec.watermark_cast not in ALLOWED_WM_CASTS:
        raise ValueError(f"{where}: kiểu ép watermark ngoài tập cho phép")
    if watermark_value is not None and (not isinstance(watermark_value, str) or "\x00" in watermark_value):
        raise ValueError(f"{where}: giá trị watermark phải là text")

    aliases: dict[str, str] = {}
    mcols: list[sql.Composable] = []
    msums: list[sql.Composable] = []
    for m in spec.measures:
        if not isinstance(m.alias, str) or not _ALIAS_RE.fullmatch(m.alias) or m.alias in aliases:
            raise ValueError(f"{where}: alias số đo không hợp lệ hoặc trùng")
        if m.dwh_column in aliases.values():
            raise ValueError(f"{where}: cột số đo DWH bị lặp")
        src = _ident_name(m.source_column, f"{where}.{m.dwh_column}: cột số đo nguồn")
        scale = _check_scale(m.scale)
        alias = sql.Identifier(m.alias)
        aliases[m.alias] = m.dwh_column
        mcols.append(sql.SQL(", {c} AS {a}").format(c=sql.Identifier(src), a=alias))
        value: sql.Composable = sql.SQL("CAST(s.{a} AS numeric)").format(a=alias)
        if scale is not None:
            value = sql.SQL("round({v}, {n})").format(v=value, n=sql.SQL(str(scale)))
        msums.append(
            sql.SQL(
                ", coalesce(sum({v}) FILTER (WHERE s.in_scope AND length(CAST(s.k AS text)) > 0), 0) AS {a}"
            ).format(v=value, a=alias)
        )

    args: dict[str, sql.Composable] = {
        "schema": sql.Identifier(schema),
        "table": sql.Identifier(table),
        "k": sql.Identifier(key),
        "w": sql.Identifier(wm_col),
        "g": sql.Identifier(grain if grain is not None else wm_col),
        "wm_cast": sql.SQL(spec.watermark_cast),
        "mcols": sql.Composed(mcols) if mcols else sql.SQL(""),
        "msums": sql.Composed(msums) if msums else sql.SQL(""),
    }
    composed = sql.SQL(template).format(**args)
    # '%' trong identifier được escape thành '%%' (driver ghép bind param sau); '{'/'}' được nhân đôi
    # để ``ReadOnlySession.query`` (định dạng lại bằng ``sql.SQL.format``) giữ nguyên identifier.
    text = catalog.render_composable(catalog.escape_percent_in_identifiers(composed))
    text = text.replace("{", "{{").replace("}", "}}")
    params: dict[str, Any] = {
        "lsd": _iso_date(load_start_date) if grain is not None else None,
        "wm": watermark_value,
    }
    if catalog.bind_params_of(text) != BIND_PARAMS:  # pragma: no cover - khung đã kiểm
        raise SourceTemplateError("bind param của câu đã ghép không khớp")
    return SourceStatement(text=text, params=params, aliases=dict(aliases))


@dataclass(frozen=True)
class KeysStatement:
    """Câu liệt kê khóa nguồn đã ghép identifier (PA5-20); ``text`` còn bind param, chứa tên nguồn."""

    text: str
    lsd: str | None
    page_size: int


def keys_params(stmt: KeysStatement, after: str | None) -> dict[str, Any]:
    """Bind param của một trang: ``after`` là khóa cuối trang trước (``None`` ở trang đầu)."""
    if after is not None and (not isinstance(after, str) or "\x00" in after):
        raise ValueError("khóa phân trang phải là text")
    return {"lsd": stmt.lsd, "after": after, "page": stmt.page_size}


def build_keys_statement(
    template_text: str,
    spec: ReconTableSpec,
    *,
    load_start_date: date | None,
    page_size: int = DEFAULT_KEY_PAGE_SIZE,
    catalog: Any = None,
) -> KeysStatement:
    """Dựng câu liệt kê khóa phân biệt khác rỗng trong Recon_Window của ``spec`` (không kết nối).

    Cùng Recon_Window với câu tổng hợp: ``{g}`` là Fact_Grain_Date, bảng không có Fact_Grain_Date dùng
    cột watermark và ``lsd = None``. Khóa được ép sang text (Phase 3 ánh xạ khóa bằng ``cast_text``).
    """
    catalog = catalog if catalog is not None else _reused().sql_catalog
    template = parse_template(
        template_text,
        catalog=catalog,
        qid=KEYS_TEMPLATE_QID,
        placeholders=KEYS_PLACEHOLDERS,
        binds=KEYS_BIND_PARAMS,
    )
    where = spec.table.dwh_table
    if isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= MAX_KEY_PAGE_SIZE:
        raise ValueError(f"{where}: page_size phải trong 1..{MAX_KEY_PAGE_SIZE}")
    schema = _ident_name(spec.schema, f"{where}: schema nguồn")
    table = _ident_name(spec.source_table, f"{where}: bảng nguồn")
    key = _ident_name(spec.key_column, f"{where}: cột khóa nguồn")
    wm_col = _ident_name(spec.watermark_column, f"{where}: cột watermark nguồn")
    grain = spec.grain_column
    if grain is not None:
        grain = _ident_name(grain, f"{where}: cột Fact_Grain_Date nguồn")
    composed = sql.SQL(template).format(
        schema=sql.Identifier(schema),
        table=sql.Identifier(table),
        k=sql.Identifier(key),
        g=sql.Identifier(grain if grain is not None else wm_col),
    )
    text = catalog.render_composable(catalog.escape_percent_in_identifiers(composed))
    text = text.replace("{", "{{").replace("}", "}}")
    if catalog.bind_params_of(text) != KEYS_BIND_PARAMS:  # pragma: no cover - khung đã kiểm
        raise SourceTemplateError("bind param của câu khóa đã ghép không khớp")
    lsd = _iso_date(load_start_date) if grain is not None else None
    return KeysStatement(text=text, lsd=lsd, page_size=page_size)


def render_source_preview(stmt: SourceStatement, *, catalog: Any = None) -> str:
    """Chuỗi SQL cuối cùng (như ``mogrify``) không cần kết nối; dùng để kiểm bằng ``sql_guard``."""
    catalog = catalog if catalog is not None else _reused().sql_catalog
    return catalog.render_preview(stmt.text, stmt.params)


# ---------------------------------------------------------------------------
# Kết quả
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SourceAggregate:
    """Kết quả câu tổng hợp nguồn; ``measures`` theo cột số đo DWH."""

    scope_rows: int
    before_lsd_rows: int
    empty_key_rows: int
    distinct_keys: int
    late_rows: int
    measures: Mapping[str, Decimal]


def _as_count(value: Any, name: str) -> int:
    if value is None:
        return 0
    if isinstance(value, bool):
        raise ValueError(f"cột {name} không phải số đếm")
    if isinstance(value, Decimal):
        if value != value.to_integral_value():
            raise ValueError(f"cột {name} không phải số nguyên")
        value = int(value)
    if not isinstance(value, int) or value < 0:
        raise ValueError(f"cột {name} không phải số đếm không âm")
    return value


def _as_decimal(value: Any, name: str) -> Decimal:
    if value is None:
        return Decimal(0)
    if isinstance(value, bool):
        raise ValueError(f"cột {name} không phải số")
    if isinstance(value, Decimal):
        return value
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, str):
        return Decimal(value)
    raise ValueError(f"cột {name} không phải numeric")


def parse_source_row(row: Mapping[str, Any], stmt: SourceStatement) -> SourceAggregate:
    """Chuyển dòng kết quả (dict theo tên cột) thành ``SourceAggregate`` (thuần)."""
    missing = [c for c in (*COUNT_COLUMNS, *stmt.aliases) if c not in row]
    if missing:
        raise ValueError(f"dòng tổng hợp thiếu cột: {missing}")
    counts = {c: _as_count(row[c], c) for c in COUNT_COLUMNS}
    if counts["empty_key_rows"] + counts["distinct_keys"] > counts["scope_rows"]:
        raise ValueError("số đếm tổng hợp không nhất quán")
    measures = {dwh: _as_decimal(row[alias], alias) for alias, dwh in stmt.aliases.items()}
    return SourceAggregate(measures=measures, **counts)


# ---------------------------------------------------------------------------
# Phiên CCP_DB read-only
# ---------------------------------------------------------------------------


class SourceSession:
    """Phiên CCP_DB DEV read-only cho câu tổng hợp đối soát.

    ``config``: ``AppConfig`` của Phase 1 (mặc định ``load_config(env_path)`` khi ``open``).
    ``connect``: thay ``psycopg2.connect`` (test). ``reused``: namespace ``Reused``.
    ``pii``: ``{tên bảng nguồn: PII_Column}``; đặc tả chạm tới cột trong tập này bị từ chối.
    """

    def __init__(
        self,
        *,
        config: Any = None,
        env_path: Path = ENV_PATH,
        connect: Callable[..., Any] | None = None,
        reused: Any = None,
        pii: Mapping[str, Collection[str]] | None = None,
        template_text: str | None = None,
        sql_source: Any = None,
        keys_template_text: str | None = None,
    ) -> None:
        self._config = config
        self._env_path = Path(env_path)
        self._connect = connect
        self._reused_ns = reused
        self._pii = {k: frozenset(v) for k, v in (pii or {}).items()}
        self._template_text = template_text
        self._keys_template_text = keys_template_text
        self._sql_source = sql_source
        self._session: Any = None
        self.queries = 0
        self.key_queries = 0

    # -- vòng đời ---------------------------------------------------------

    def _modules(self) -> Any:
        return self._reused_ns if self._reused_ns is not None else _reused()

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
    def sql_source(self) -> Any:
        if self._sql_source is None:
            self._sql_source = self._modules().EtlSqlSource()
        return self._sql_source

    def _template(self) -> str:
        if self._template_text is None:
            self._template_text = load_template_text()
        return self._template_text

    def open(self) -> None:
        """Mở phiên read-only (Req 1.1, 9.12); raise ``SourceUnavailable`` (đã che Secret)."""
        if self._session is not None:
            return
        mods = self._modules()
        cfg = self._config if self._config is not None else mods.load_config(self._env_path)
        session = mods.open_readonly(
            cfg.ccp,
            secrets=tuple(getattr(cfg, "secrets", ()) or ()),
            sql_source=self.sql_source,
            connect=self._connect_with_app_name,
        )
        try:
            self._confirm_session(session, mods)
        except BaseException:
            session.close()
            raise
        self._session = session

    @staticmethod
    def _confirm_session(session: Any, mods: Any) -> None:
        info = getattr(session, "info", None)
        settings = dict(getattr(info, "session_settings", None) or {})
        read_only = (settings.get("transaction_read_only") or "").strip().lower()
        if read_only != "on":
            raise mods.SourceUnavailable(
                "READONLY_NOT_CONFIRMED", "transaction_read_only của phiên không phải 'on'"
            )
        app = (settings.get("application_name") or "").strip()
        if app != APPLICATION_NAME:
            raise mods.SourceUnavailable(
                "CONNECT_FAILED", f"application_name của phiên không phải '{APPLICATION_NAME}'"
            )

    def close(self) -> None:
        if self._session is not None:
            try:
                self._session.close()
            finally:
                self._session = None

    def __enter__(self) -> "SourceSession":
        self.open()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # -- đọc --------------------------------------------------------------

    def check_pii(self, spec: ReconTableSpec) -> None:
        """Raise ``PiiColumnRequested`` khi đặc tả đọc PII_Column (chỉ nêu bảng DWH và số cột)."""
        pii = self._pii.get(spec.source_table, frozenset()) | self._pii.get(spec.logical, frozenset())
        used = {spec.key_column, spec.watermark_column, *(m.source_column for m in spec.measures)}
        if spec.grain_column is not None:
            used.add(spec.grain_column)
        hit = used & pii
        if hit:
            raise PiiColumnRequested(f"{spec.table.dwh_table}: đặc tả yêu cầu đọc PII_Column ({len(hit)} cột)")

    def statement(
        self, spec: ReconTableSpec, *, load_start_date: date | None, watermark_value: str | None
    ) -> SourceStatement:
        """Câu tổng hợp của ``spec`` (không kết nối), sau khi kiểm PII."""
        self.check_pii(spec)
        return build_source_statement(
            self._template(),
            spec,
            load_start_date=load_start_date,
            watermark_value=watermark_value,
            catalog=self._modules().sql_catalog,
        )

    def aggregate(
        self, spec: ReconTableSpec, *, load_start_date: date | None, watermark_value: str | None
    ) -> SourceAggregate:
        """Chạy câu tổng hợp qua ``ReadOnlySession.query`` (có ``sql_guard``)."""
        if self._session is None:
            raise RuntimeError("SourceSession chưa mở (gọi open)")
        stmt = self.statement(spec, load_start_date=load_start_date, watermark_value=watermark_value)
        qid = self.sql_source.register(stmt.text)
        rows = self._session.query(qid, stmt.params)
        self.queries += 1
        if len(rows) != 1:
            raise ValueError(f"{spec.table.dwh_table}: câu tổng hợp phải trả đúng một dòng")
        return parse_source_row(rows[0], stmt)

    # -- khóa (PA5-20) ------------------------------------------------------

    def _keys_template(self) -> str:
        if self._keys_template_text is None:
            self._keys_template_text = load_template_text(KEYS_TEMPLATE_PATH)
        return self._keys_template_text

    def keys_statement(
        self, spec: ReconTableSpec, *, load_start_date: date | None, page_size: int = DEFAULT_KEY_PAGE_SIZE
    ) -> KeysStatement:
        """Câu liệt kê khóa của ``spec`` (không kết nối), sau khi kiểm PII."""
        self.check_pii(spec)
        return build_keys_statement(
            self._keys_template(),
            spec,
            load_start_date=load_start_date,
            page_size=page_size,
            catalog=self._modules().sql_catalog,
        )

    def source_keys(
        self,
        spec: ReconTableSpec,
        *,
        load_start_date: date | None,
        max_keys: int,
        page_size: int = DEFAULT_KEY_PAGE_SIZE,
    ) -> list[str] | None:
        """Khóa phân biệt khác rỗng (text) trong Recon_Window, đọc theo trang qua ``ReadOnlySession.query``.

        Trả ``None`` khi số khóa vượt ``max_keys`` (kiểm mức khóa bị bỏ qua). Giá trị khóa chỉ nằm trong
        bộ nhớ của người gọi, không được in hay ghi.
        """
        if self._session is None:
            raise RuntimeError("SourceSession chưa mở (gọi open)")
        stmt = self.keys_statement(spec, load_start_date=load_start_date, page_size=page_size)
        qid = self.sql_source.register(stmt.text)
        keys: list[str] = []
        after: str | None = None
        while True:
            rows = self._session.query(qid, keys_params(stmt, after))
            self.key_queries += 1
            page = [r["k"] for r in rows]
            if any(not isinstance(k, str) for k in page):
                raise ValueError(f"{spec.table.dwh_table}: câu khóa phải trả khóa dạng text")
            keys.extend(page)
            if len(keys) > max_keys:
                return None
            if len(page) < stmt.page_size:
                return keys
            after = page[-1]
