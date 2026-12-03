"""Unit test cho dựng câu lệnh trích xuất và ``EtlSqlSource`` (Req 2.3, 4.2, 4.5, 5.4, 5.6).

Chạy offline hoàn toàn: không kết nối CCP_DB, không Docker. Phiên read-only của Phase 1 được mở trên
``FakeConnection``/``FakeCursor`` (thêm ``mogrify``/``set_session`` như driver) để mọi câu lệnh đi
đúng đường ``ReadOnlySession.query`` → ``GuardedCursorProxy`` → ``sql_guard``.

Nội dung kiểm tra:

- Câu lệnh ghép chứa đúng định danh schema/bảng/cột (đã quote, kể cả tên có ``%``, ``{}``, nháy),
  ``ORDER BY`` theo cột watermark rồi khóa nghiệp vụ, giá trị chỉ đi qua bind param.
- Mọi câu lệnh dựng được (mọi chế độ, mọi loại trang, nhiều kiểu cột) qua ``sql_guard.check``.
- Kiểu cột ngoài tập ánh xạ bị từ chối; PII_Column bị từ chối trước khi dựng/chạy câu lệnh.
- ``EtlSqlSource`` chỉ chuyển tiếp qid phiên Q00 của Phase 1, từ chối qid khác.
- Khung SQL trong ``sql/`` không chứa tên nguồn hay tham chiếu ``<bảng>.<cột>``.

Mọi tên schema/bảng/cột trong file là tên giả (``syn_*``, ``c_*``).
"""

from __future__ import annotations

import dataclasses
import importlib
import re
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from psycopg2 import sql as pgsql

from etl_pipeline import source_reader as sr
from etl_pipeline.extract_plan import SourceColumnPlan, TablePlan
from etl_pipeline.models import Watermark
from etl_pipeline.paths import SQL_DIR
from tests.conftest import FakeConnection, FakeCursor

SYN_SCHEMA = "syn_src"
SYN_FACT = "syn_fact_t"
SYN_DIM = "syn_dim_t"

MODES = ("INCREMENTAL", "FULL", "RANGE")
WM_VALUE = "2031-07-08 09:10:11.121314"
LSD = date(2030, 1, 2)
RANGE = (date(2029, 12, 1), date(2030, 2, 3))


# ---------------------------------------------------------------------------
# Tiện ích
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def phase1(reused: Any) -> SimpleNamespace:
    """Module Phase 1 dùng trong test (sau khi ``load_reused_modules`` đặt ``sys.path``)."""
    return SimpleNamespace(
        guard=reused.sql_guard,
        connection=reused.connection,
        catalog=importlib.import_module("dwh_discovery.sql_catalog"),
        models=importlib.import_module("dwh_discovery.models"),
        find_source_refs=reused.find_source_refs,
    )


@pytest.fixture(scope="module")
def source() -> sr.EtlSqlSource:
    return sr.EtlSqlSource()


def col(name: str, type_sql: str) -> SourceColumnPlan:
    return SourceColumnPlan(name=name, type_sql=type_sql)


def fact_plan(**overrides: Any) -> TablePlan:
    fields: dict[str, Any] = dict(
        logical=SYN_FACT,
        schema=SYN_SCHEMA,
        table=SYN_FACT,
        columns=(
            col("c_id", "bigint"),
            col("c_wm", "timestamp without time zone"),
            col("c_grain", "date"),
            col("c_val", "numeric(18,4)"),
            col("c_txt", "character varying(20)"),
        ),
        watermark_column="c_wm",
        watermark_type="TIMESTAMP",
        fact_grain_date="c_grain",
        business_key=("c_id",),
    )
    fields.update(overrides)
    return TablePlan(**fields)


def dim_plan(**overrides: Any) -> TablePlan:
    fields: dict[str, Any] = dict(
        logical=SYN_DIM,
        schema=SYN_SCHEMA,
        table=SYN_DIM,
        columns=(
            col("c_code", "character varying(32)"),
            col("c_name", "text"),
            col("c_changed", "timestamp(6) without time zone"),
        ),
        watermark_column="c_changed",
        watermark_type="TIMESTAMP",
        fact_grain_date=None,
        business_key=("c_code",),
    )
    fields.update(overrides)
    return TablePlan(**fields)


def build(source: sr.EtlSqlSource, tp: TablePlan, mode: str, **kwargs: Any) -> sr.ExtractStatement:
    kwargs.setdefault("watermark", WM_VALUE if mode in ("INCREMENTAL", "CAPTURE") else None)
    kwargs.setdefault("load_start_date", LSD)
    kwargs.setdefault("date_range", RANGE if mode == "RANGE" else None)
    return sr.build_statement(source, tp, mode=mode, **kwargs)  # type: ignore[arg-type]


def norm(text: str) -> str:
    return " ".join(text.split())


def assert_guard_ok(phase1: SimpleNamespace, text: str) -> None:
    decision = phase1.guard.check(text)
    assert decision.allowed, decision.reason


def tokens_of(phase1: SimpleNamespace, text: str, kind: str) -> list[str]:
    return [t.value for t in phase1.guard.tokenize(text) if t.kind == kind]


def mogrify_offline(phase1: SimpleNamespace, query: Any, params: Any) -> str:
    """Như ``cursor.mogrify`` của psycopg2: ghép ``%(name)s`` bằng literal đã quote, ``%%`` → ``%``."""
    catalog = phase1.catalog
    text = catalog.render_composable(query) if isinstance(query, pgsql.Composable) else str(query)
    if params is None:
        return text
    return text % {k: catalog.quote_literal(v) for k, v in params.items()}


def null_params(stmt: sr.ExtractStatement) -> sr.ExtractStatement:
    return dataclasses.replace(stmt, params={k: None for k in stmt.params})


# ---------------------------------------------------------------------------
# Khung SQL trong sql/ (Req 4.5)
# ---------------------------------------------------------------------------

_TEMPLATE_KEYWORDS = frozenset(
    {"select", "from", "where", "and", "or", "is", "not", "null", "cast", "as", "date", "true",
     "order", "by", "asc", "nulls", "first", "limit"}
)
_EXPECTED_BINDS = {
    sr.TEMPLATE_INCREMENTAL: {"wm", "lsd", "limit"},
    sr.TEMPLATE_FULL: {"lsd", "limit"},
    sr.TEMPLATE_RANGE: {"start", "end", "limit"},
    sr.TEMPLATE_CAPTURE: {"wm", "lb", "chg_wm", "lsd", "limit"},
}


@pytest.mark.parametrize("name", sr.TEMPLATES)
def test_template_body_has_only_keywords_and_placeholders(phase1, source, name):
    template = source.template(name)
    assert template.name == name and template.purpose
    assert template.bind_params == _EXPECTED_BINDS[name]
    assert {"schema", "table", "cols", "wm", "page", "bk"} <= template.placeholders
    assert ("wm_cast" in template.placeholders) == (name in (sr.TEMPLATE_INCREMENTAL, sr.TEMPLATE_CAPTURE))
    assert ({"chg", "chg_cast"} <= template.placeholders) == (name == sr.TEMPLATE_CAPTURE)

    body = template.text
    for ph in template.placeholders:
        body = body.replace("{" + ph + "}", f"ph_{ph}")
    body = re.sub(r"%\(\w+\)s", "NULL", body)
    tokens = phase1.guard.tokenize(body)

    words = {t.folded for t in tokens if t.kind == "WORD"}
    assert words - _TEMPLATE_KEYWORDS <= {f"ph_{ph}" for ph in template.placeholders}
    assert not [t for t in tokens if t.kind in ("QIDENT", "STRING")]
    dotted = [
        (tokens[i - 1].value, tokens[i + 1].value)
        for i, t in enumerate(tokens)
        if t.is_punct(".") and 0 < i < len(tokens) - 1
    ]
    assert dotted == [("ph_schema", "ph_table")]


@pytest.mark.parametrize("name", sr.TEMPLATES)
def test_template_file_has_no_source_reference(phase1, source, name):
    raw = (SQL_DIR / f"{name}.sql").read_text(encoding="utf-8")
    # Chỉ ``psycopg2.sql`` (trong comment) có dạng ``<tên>.<tên>``; ``{schema}.{table}`` là placeholder.
    refs = set(re.findall(r"(?<![\w.])[A-Za-z_]\w*\.[A-Za-z_]\w*", raw))
    assert refs <= {"psycopg2.sql"}
    assert '"' not in raw
    assert phase1.find_source_refs(raw, SYN_SCHEMA, [SYN_FACT, SYN_DIM]) == []
    # Đối chứng: câu lệnh đã ghép (chỉ nằm trong bộ nhớ) thì có tên nguồn.
    mode = {
        sr.TEMPLATE_INCREMENTAL: "INCREMENTAL",
        sr.TEMPLATE_FULL: "FULL",
        sr.TEMPLATE_RANGE: "RANGE",
        sr.TEMPLATE_CAPTURE: "CAPTURE",
    }[name]
    rendered = sr.render_final(build(source, fact_plan(), mode))
    assert phase1.find_source_refs(rendered, SYN_SCHEMA, [SYN_FACT]) != []


# ---------------------------------------------------------------------------
# EtlSqlSource
# ---------------------------------------------------------------------------


def test_source_serves_templates_and_registered_statements(source):
    templates = source.templates()
    assert set(templates) == set(sr.TEMPLATES)
    for name, template in templates.items():
        assert source(name) == [template.text]

    src = sr.EtlSqlSource()
    stmt = build(src, fact_plan(), "FULL")
    qid = src.register(stmt.text)
    assert qid.startswith(sr.REGISTERED_QID_PREFIX)
    assert src.register(stmt.text) == qid and src.registered_count == 1
    assert src(qid) == [stmt.text]
    other = src.register(build(src, fact_plan(), "RANGE").text)
    assert other != qid and src.registered_count == 2


def test_source_passes_through_phase1_session_qids_only(phase1):
    conn_mod = phase1.connection
    src = sr.EtlSqlSource()
    for qid in (conn_mod.QID_SESSION_CHECKS, conn_mod.QID_VERSION):
        assert src(qid) == list(conn_mod.default_sql_source(qid))

    other_phase1 = [q for q in phase1.catalog.qids() if not q.startswith("Q00")]
    assert other_phase1, "catalog Phase 1 phải có qid ngoài Q00"
    for qid in (other_phase1[0], "extract_other", "etl_extract:0000000000000000", ""):
        with pytest.raises(KeyError):
            src(qid)


def test_source_never_consults_fallback_for_other_qids(phase1):
    calls: list[str] = []

    def fallback(qid: str) -> list[str]:
        calls.append(qid)
        return ["SELECT 1"]

    src = sr.EtlSqlSource(fallback=fallback)
    with pytest.raises(KeyError):
        src("Q01_anything")
    assert calls == []
    assert src(phase1.connection.QID_VERSION) == ["SELECT 1"]
    assert calls == [phase1.connection.QID_VERSION]

    session = phase1.connection.ReadOnlySession(_target(phase1), sql_source=src)
    with pytest.raises(phase1.connection.SqlSourceUnavailable):
        session.prepare("Q01_anything")


def test_template_lookup_rejects_unknown_name(source):
    with pytest.raises(KeyError):
        source.template("extract_other")


_GOOD_HEADER = "-- qid: extract_full\n-- purpose: synthetic\n"
_GOOD_BODY = (
    "SELECT {cols} FROM {schema}.{table} WHERE {page} "
    "ORDER BY {wm} ASC NULLS FIRST, {bk} LIMIT %(limit)s;\n"
)


@pytest.mark.parametrize(
    "content",
    [
        pytest.param("-- qid: extract_other\n-- purpose: x\n" + _GOOD_BODY, id="qid-mismatch"),
        pytest.param("-- qid: extract_full\n" + _GOOD_BODY, id="no-purpose"),
        pytest.param(_GOOD_HEADER + _GOOD_BODY + "SELECT 1;\n", id="two-statements"),
        pytest.param(_GOOD_HEADER + _GOOD_BODY.replace("{page}", "{page} AND {foo}"), id="unknown-placeholder"),
        pytest.param(_GOOD_HEADER + _GOOD_BODY.replace("{page}", "TRUE"), id="missing-placeholder"),
        pytest.param(_GOOD_HEADER + _GOOD_BODY.replace("{page}", "{page} AND %(x)s"), id="unknown-bind"),
        pytest.param(_GOOD_HEADER + _GOOD_BODY.replace("%(limit)s", "10"), id="no-limit-bind"),
        pytest.param(_GOOD_HEADER + _GOOD_BODY.replace("{page}", "{page} AND 5 % 2 = 1"), id="stray-percent"),
    ],
)
def test_malformed_template_rejected(tmp_path: Path, content: str):
    (tmp_path / "extract_full.sql").write_text(content, encoding="utf-8")
    with pytest.raises(sr.SqlTemplateError):
        sr.EtlSqlSource(tmp_path).template(sr.TEMPLATE_FULL)


def test_missing_template_file_rejected(tmp_path: Path):
    with pytest.raises(sr.SqlTemplateError):
        sr.EtlSqlSource(tmp_path).template(sr.TEMPLATE_RANGE)


# ---------------------------------------------------------------------------
# build_statement: định danh, ORDER BY, bind param (Req 4.2, 5.4, 5.6)
# ---------------------------------------------------------------------------


def test_full_first_page_exact_statement(source):
    stmt = build(source, fact_plan(), "FULL")
    assert norm(stmt.text) == (
        'SELECT "c_id", "c_wm", "c_grain", "c_val", "c_txt" FROM "syn_src"."syn_fact_t" '
        'WHERE (CAST(%(lsd)s AS date) IS NULL OR "c_grain" IS NULL OR "c_grain" >= CAST(%(lsd)s AS date)) '
        'AND TRUE ORDER BY "c_wm" ASC NULLS FIRST, "c_id" ASC NULLS FIRST LIMIT %(limit)s'
    )
    assert stmt.params == {"lsd": "2030-01-02", "limit": sr.BATCH_SIZE}
    assert stmt.order_columns == ("c_wm", "c_id")
    assert stmt.template == sr.TEMPLATE_FULL and stmt.mode == "FULL"


def test_incremental_casts_watermark_to_column_type(source):
    tp = fact_plan(
        columns=(col("c_id", "bigint"), col("c_seq", "numeric(20,0)"), col("c_grain", "date")),
        watermark_column="c_seq",
        watermark_type="NUMERIC",
    )
    stmt = build(source, tp, "INCREMENTAL", watermark=Watermark(SYN_FACT, "c_seq", "12345", "NUMERIC"))
    text = norm(stmt.text)
    assert '"c_seq" > CAST(%(wm)s AS numeric)' in text
    assert 'ORDER BY "c_seq" ASC NULLS FIRST, "c_id" ASC NULLS FIRST' in text
    assert stmt.params == {"wm": "12345", "lsd": "2030-01-02", "limit": sr.BATCH_SIZE}


def test_dimension_uses_watermark_as_grain_and_no_load_start(source):
    tp = dim_plan()
    full = build(source, tp, "FULL")
    assert full.params["lsd"] is None
    assert '"c_changed" >= CAST(%(lsd)s AS date)' in norm(full.text)
    rng = build(source, tp, "RANGE")
    assert rng.params == {"start": "2029-12-01", "end": "2030-02-03", "limit": sr.BATCH_SIZE}
    text = norm(rng.text)
    assert '"c_changed" >= CAST(%(start)s AS date)' in text
    assert '"c_changed" < CAST(%(end)s AS date) + 1' in text


def test_range_raises_start_to_load_start_for_fact_and_ignores_watermark(source):
    stmt = build(source, fact_plan(), "RANGE", watermark=WM_VALUE)
    assert stmt.params == {"start": "2030-01-02", "end": "2030-02-03", "limit": sr.BATCH_SIZE}
    assert "%(wm)s" not in stmt.text
    assert '"c_grain" >= CAST(%(start)s AS date)' in norm(stmt.text)


def test_multi_column_business_key_order_and_after_page(source):
    tp = fact_plan(business_key=("c_id", "c_txt"))
    key = (datetime(2031, 1, 2, 3, 4, 5), 7, "k")
    stmt = build(source, tp, "FULL", page=sr.PageSpec("AFTER", key))
    text = norm(stmt.text)
    assert stmt.order_columns == ("c_wm", "c_id", "c_txt")
    assert 'ORDER BY "c_wm" ASC NULLS FIRST, "c_id" ASC NULLS FIRST, "c_txt" ASC NULLS FIRST LIMIT' in text
    assert (
        '("c_wm" > CAST(%(k1)s AS timestamp) OR ("c_wm" = CAST(%(k1)s AS timestamp) AND '
        '("c_id" > CAST(%(k2)s AS bigint) OR ("c_id" = CAST(%(k2)s AS bigint) AND '
        '"c_txt" > CAST(%(k3)s AS text)))))'
    ) in text
    assert {k: stmt.params[k] for k in ("k1", "k2", "k3")} == {"k1": "2031-01-02 03:04:05", "k2": "7", "k3": "k"}


def test_page_keys_with_null_use_is_null_without_bind(source):
    after = build(source, fact_plan(), "FULL", page=sr.PageSpec("AFTER", (None, 3)))
    assert '("c_wm" IS NOT NULL OR ("c_wm" IS NULL AND "c_id" > CAST(%(k2)s AS bigint)))' in norm(after.text)
    assert "k1" not in after.params and after.params["k2"] == "3"
    tie = build(source, fact_plan(), "FULL", page=sr.PageSpec("TIE", (None, None)), limit=None)
    assert '("c_wm" IS NULL AND "c_id" IS NULL)' in norm(tie.text)
    assert set(tie.params) == {"lsd", "limit"} and tie.params["limit"] is None
    assert norm(sr.render_final(tie)).endswith("LIMIT NULL")


def test_tie_page_binds_every_key(source):
    tie = build(source, fact_plan(), "INCREMENTAL", page=sr.PageSpec("TIE", (datetime(2031, 1, 1), 9)))
    assert '("c_wm" = CAST(%(k1)s AS timestamp) AND "c_id" = CAST(%(k2)s AS bigint))' in norm(tie.text)
    assert tie.params["k1"] == "2031-01-01 00:00:00" and tie.params["k2"] == "9"


_HOSTILE_VALUES = {
    "watermark": "x' OR '1'='1 %(lsd)s {page}",
    "k2": "50%; DROP TABLE t; --",
}


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("kind", ["FIRST", "AFTER", "TIE"])
def test_values_only_travel_as_bind_params(phase1, source, mode, kind):
    tp = fact_plan(business_key=("c_txt",))
    key = (datetime(2031, 5, 6, 7, 8, 9), _HOSTILE_VALUES["k2"]) if kind != "FIRST" else ()
    stmt = build(source, tp, mode, watermark=_HOSTILE_VALUES["watermark"] if mode == "INCREMENTAL" else None,
                 page=sr.PageSpec(kind, key))  # type: ignore[arg-type]
    values = [v for k, v in stmt.params.items() if k != "limit" and v is not None]
    assert values, "phải có ít nhất một giá trị bind"
    for v in values:
        assert v not in stmt.text
    assert set(stmt.params) <= sr.ALLOWED_BIND_PARAMS | {"k1", "k2"}
    assert isinstance(stmt.params["limit"], int)

    final = sr.render_final(stmt)
    assert_guard_ok(phase1, final)
    # Literal chuỗi trong câu cuối cùng đúng bằng các giá trị bind (không gì khác).
    assert set(tokens_of(phase1, final, "STRING")) == set(values)
    # Bỏ giá trị bind: câu lệnh không còn literal chuỗi nào.
    assert tokens_of(phase1, sr.render_final(null_params(stmt)), "STRING") == []


# ---------------------------------------------------------------------------
# Mọi câu lệnh dựng được qua sql_guard (Req 2.3)
# ---------------------------------------------------------------------------

_WM_TYPES = (
    "timestamp without time zone",
    "timestamp(3) with time zone",
    "timestamptz",
    "date",
    "numeric(20,0)",
    "bigint",
    "integer",
)
_BK_TYPES = ("character varying(32)", "character(3)", "text", "uuid", "bigint", "smallint", "boolean", "double precision")
_PAGE_KEYS: dict[str, Any] = {
    "timestamp without time zone": datetime(2031, 2, 3, 4, 5, 6, 7),
    "timestamp(3) with time zone": "2031-02-03 04:05:06+07",
    "timestamptz": "2031-02-03 04:05:06+00",
    "date": date(2031, 2, 3),
    "numeric(20,0)": Decimal("123456789012345678"),
    "bigint": -5,
    "integer": 0,
    "character varying(32)": "v",
    "character(3)": "abc",
    "text": "",
    "uuid": "00000000-0000-0000-0000-000000000001",
    "smallint": 3,
    "boolean": True,
    "double precision": 1.5,
}


@pytest.mark.parametrize("wm_type", _WM_TYPES)
@pytest.mark.parametrize("bk_type", _BK_TYPES)
def test_every_built_statement_passes_guard(phase1, source, wm_type, bk_type):
    tp = fact_plan(
        columns=(col("c_wm", wm_type), col("c_bk", bk_type), col("c_grain", "date"), col("c_j", "jsonb")),
        business_key=("c_bk",),
    )
    pages = [
        sr.FIRST_PAGE,
        sr.PageSpec("AFTER", (_PAGE_KEYS[wm_type], _PAGE_KEYS[bk_type])),
        sr.PageSpec("TIE", (_PAGE_KEYS[wm_type], None)),
    ]
    for mode in MODES:
        for page in pages:
            for limit in (1, None):
                stmt = build(source, tp, mode, page=page, limit=limit)
                assert_guard_ok(phase1, sr.render_final(stmt))
                assert f"AS {sr.cast_type_sql(wm_type)}" in stmt.text or mode != "INCREMENTAL"


# ---------------------------------------------------------------------------
# Định danh khó (%, {}, nháy...) được quote và đi qua đường Phase 1 nguyên vẹn
# ---------------------------------------------------------------------------

_HOSTILE_NAMES = (
    "pct%name",
    "pct%%x",
    "bind%(wm)s",
    "brace{x}",
    "{schema}",
    "a{{b}}",
    'q"uote',
    "apos'trophe",
    "semi;DROP TABLE t",
    "dash--comment",
    "slash/*c*/",
    "space name",
    "dollar$1",
    "Ünïcødé",
    "select",
)


def _hostile_plan(i: int) -> TablePlan:
    n = len(_HOSTILE_NAMES)
    name = lambda k: _HOSTILE_NAMES[(i + k) % n]  # noqa: E731
    return TablePlan(
        logical=SYN_FACT,
        schema=name(0),
        table=name(1),
        columns=(col(name(2), "bigint"), col(name(3), "timestamp"), col(name(4), "date"), col(name(5), "text")),
        watermark_column=name(3),
        watermark_type="TIMESTAMP",
        fact_grain_date=name(4),
        business_key=(name(2), name(5)),
    )


def _target(phase1: SimpleNamespace) -> Any:
    return phase1.models.DbTarget("ccp.example.invalid", 5432, "syn_db", "syn_user", "")


@pytest.mark.parametrize("i", range(len(_HOSTILE_NAMES)))
@pytest.mark.parametrize("mode", MODES)
def test_hostile_identifiers_are_quoted(phase1, mode, i):
    tp = _hostile_plan(i)
    src = sr.EtlSqlSource()
    session = phase1.connection.ReadOnlySession(_target(phase1), sql_source=src)
    # Khóa trang theo order_columns: (watermark timestamp, khóa bigint, khóa text).
    pages = [sr.FIRST_PAGE, sr.PageSpec("AFTER", (datetime(2031, 1, 1), 1, "z")), sr.PageSpec("TIE", (None, 2, "y"))]
    referenced = {tp.schema, tp.table, *tp.column_names}
    for page in pages:
        stmt = sr.build_statement(src, tp, mode=mode, watermark=WM_VALUE, load_start_date=LSD,  # type: ignore[arg-type]
                                  date_range=RANGE, page=page)
        final = sr.render_final(stmt)
        assert_guard_ok(phase1, final)
        tokens = phase1.guard.tokenize(final)
        assert {t.value for t in tokens if t.kind == "QIDENT"} == referenced
        assert {t.value for t in tokens if t.kind == "STRING"} <= {
            v for v in stmt.params.values() if isinstance(v, str)
        }
        # schema.table là hai QIDENT nối bằng '.'
        idx = [k for k, t in enumerate(tokens) if t.is_word("from")][0]
        assert [t.value for t in tokens[idx + 1:idx + 4]] == [tp.schema, ".", tp.table]

        # Đường Phase 1: register → ReadOnlySession.prepare (validate_call + format + escape '%')
        # → mogrify cho đúng chuỗi render_final.
        qid = src.register(stmt.text)
        statement, bind = session.prepare(qid, stmt.params)
        assert mogrify_offline(phase1, statement, bind) == final


# ---------------------------------------------------------------------------
# Kiểu cột, bind_text, chế độ, tham số sai
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("type_sql", "expected"),
    [
        ("timestamp without time zone", "timestamp"),
        ("timestamp(6) without time zone", "timestamp"),
        ("timestamp with time zone", "timestamptz"),
        ("TIMESTAMPTZ", "timestamptz"),
        ("time without time zone", "time"),
        ("time(3) with time zone", "timetz"),
        ("date", "date"),
        ("numeric(18,4)", "numeric"),
        ("decimal", "numeric"),
        ("bigint", "bigint"),
        ("int8", "bigint"),
        ("integer", "integer"),
        ("int4", "integer"),
        ("smallint", "smallint"),
        ("real", "real"),
        ("DOUBLE   PRECISION", "double precision"),
        ("float8", "double precision"),
        ("character varying(20)", "text"),
        ("varchar", "text"),
        ("text", "text"),
        ("character(3)", "bpchar"),
        ("bpchar", "bpchar"),
        ("boolean", "boolean"),
        ("uuid", "uuid"),
    ],
)
def test_cast_type_sql_known(type_sql, expected):
    assert sr.cast_type_sql(type_sql) == expected


@pytest.mark.parametrize(
    "type_sql",
    ["jsonb", "json", "bytea", "integer[]", "interval", "money", "xml", "point", "tsvector", "inet",
     "user_defined_t", "text; DROP TABLE t", "", "   ", None, 5],
)
def test_cast_type_sql_rejects_unknown(type_sql):
    with pytest.raises(ValueError):
        sr.cast_type_sql(type_sql)  # type: ignore[arg-type]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("which", ["watermark", "business_key", "grain"])
def test_unknown_type_on_condition_column_rejected(source, mode, which):
    types = {"watermark": "timestamp", "business_key": "bigint", "grain": "date"}
    types[which] = "jsonb"
    tp = fact_plan(
        columns=(col("c_id", types["business_key"]), col("c_wm", types["watermark"]), col("c_grain", types["grain"])),
    )
    with pytest.raises(ValueError):
        build(source, tp, mode)


def test_unknown_type_on_plain_selected_column_allowed(phase1, source):
    tp = fact_plan(columns=(*fact_plan().columns, col("c_doc", "jsonb")))
    stmt = build(source, tp, "INCREMENTAL")
    assert '"c_doc"' in stmt.text
    assert_guard_ok(phase1, sr.render_final(stmt))


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        (True, "true"),
        (False, "false"),
        (datetime(2031, 1, 2, 3, 4, 5, 6), "2031-01-02 03:04:05.000006"),
        (date(2031, 1, 2), "2031-01-02"),
        (time(3, 4, 5), "03:04:05"),
        (Decimal("-1.50"), "-1.50"),
        (42, "42"),
        (0.25, "0.25"),
        ("a'b", "a'b"),
    ],
)
def test_bind_text(value, expected):
    assert sr.bind_text(value) == expected


def test_bind_text_rejects_nul_and_unsupported_types():
    with pytest.raises(ValueError):
        sr.bind_text("a\x00b")
    for bad in (b"x", object(), [1], {"a": 1}):
        with pytest.raises(TypeError):
            sr.bind_text(bad)


def test_choose_mode():
    wm = Watermark(SYN_FACT, "c_wm", "2031-01-01 00:00:00", "TIMESTAMP")
    assert sr.choose_mode(None, None) == "FULL"
    assert sr.choose_mode(dataclasses.replace(wm, value=None), None) == "FULL"
    assert sr.choose_mode(wm, None) == "INCREMENTAL"
    assert sr.choose_mode(wm, RANGE) == "RANGE"
    assert sr.choose_mode(None, RANGE) == "RANGE"


# ---------------------------------------------------------------------------
# CAPTURE (dwh-etl-update-capture, Req 4.1, 4.2, 4.5)
# ---------------------------------------------------------------------------


def _capture_policy(tp: TablePlan, lookback_days: int) -> Any:
    from etl_pipeline.capture import capture_policy

    return capture_policy(tp, lookback_days)


def test_choose_mode_with_capture_policy():
    wm = Watermark(SYN_FACT, "c_wm", "2031-01-01 00:00:00", "TIMESTAMP")
    on = _capture_policy(fact_plan(), 7)
    off = _capture_policy(dim_plan(), 7)
    assert on.enabled and not off.enabled
    assert sr.choose_mode(wm, None, on) == "CAPTURE"
    assert sr.choose_mode(wm, None, off) == "INCREMENTAL"
    assert sr.choose_mode(None, None, on) == "FULL"
    assert sr.choose_mode(wm, RANGE, on) == "RANGE"


def test_sources_have_four_templates_including_capture(source):
    templates = source.templates()
    assert len(templates) == 4
    assert set(templates) == {
        sr.TEMPLATE_INCREMENTAL, sr.TEMPLATE_FULL, sr.TEMPLATE_RANGE, sr.TEMPLATE_CAPTURE,
    }


def test_capture_template_parses(phase1):
    template = sr._parse_template(SQL_DIR / f"{sr.TEMPLATE_CAPTURE}.sql")
    assert template.name == sr.TEMPLATE_CAPTURE and template.purpose
    assert phase1.catalog.split_statements(template.path.read_text(encoding="utf-8")) == [template.text]
    assert template.placeholders <= sr.IDENT_PLACEHOLDERS | sr.FRAGMENT_PLACEHOLDERS
    assert {"chg", "chg_cast", "grain", "wm_cast"} <= template.placeholders
    assert template.bind_params == {"wm", "lb", "chg_wm", "lsd", "limit"}


def test_capture_without_change_column_binds_null_change_watermark(phase1, source):
    tp = fact_plan()
    assert tp.change_column is None
    stmt = build(source, tp, "CAPTURE", lookback=date(2031, 6, 1))
    assert stmt.template == sr.TEMPLATE_CAPTURE and stmt.mode == "CAPTURE"
    assert stmt.params == {
        "wm": WM_VALUE, "lb": "2031-06-01", "chg_wm": None, "lsd": "2030-01-02", "limit": sr.BATCH_SIZE,
    }
    text = norm(stmt.text)
    # Không có Change_Column: {chg} là cột watermark.
    assert '"c_wm" > CAST(%(chg_wm)s AS timestamp)' in text
    assert '"c_grain" >= CAST(%(lb)s AS date)' in text
    assert 'ORDER BY "c_wm" ASC NULLS FIRST, "c_id" ASC NULLS FIRST' in text
    assert_guard_ok(phase1, sr.render_final(stmt))


def test_capture_with_change_column_binds_change_watermark(phase1, source):
    tp = fact_plan(
        columns=(*fact_plan().columns, col("c_chg", "timestamp without time zone")),
        change_column="c_chg",
    )
    stmt = build(source, tp, "CAPTURE", change_watermark="2031-07-01 00:00:00")
    assert stmt.params["chg_wm"] == "2031-07-01 00:00:00" and stmt.params["lb"] is None
    assert '"c_chg" > CAST(%(chg_wm)s AS timestamp)' in norm(stmt.text)
    assert_guard_ok(phase1, sr.render_final(stmt))


def test_capture_on_table_without_grain_binds_null_lookback(phase1, source):
    tp = dim_plan()
    stmt = build(source, tp, "CAPTURE")
    assert stmt.params["lb"] is None and stmt.params["lsd"] is None and stmt.params["chg_wm"] is None
    assert '"c_changed" >= CAST(%(lb)s AS date)' in norm(stmt.text)
    assert_guard_ok(phase1, sr.render_final(stmt))
    with pytest.raises(ValueError):
        build(source, tp, "CAPTURE", lookback=date(2031, 6, 1))


@pytest.mark.parametrize("watermark", [None, Watermark(SYN_FACT, "c_wm", None, "TIMESTAMP")])
def test_capture_without_watermark_rejected(source, watermark):
    with pytest.raises(ValueError):
        build(source, fact_plan(), "CAPTURE", watermark=watermark)


@pytest.mark.parametrize("mode", MODES)
def test_capture_only_arguments_rejected_in_other_modes(source, mode):
    with pytest.raises(ValueError):
        build(source, fact_plan(), mode, lookback=date(2031, 6, 1))


@pytest.mark.parametrize(
    ("tp_overrides", "kwargs"),
    [
        pytest.param({}, {"mode": "DELTA"}, id="unknown-mode"),
        pytest.param({}, {"mode": "INCREMENTAL", "watermark": None}, id="incremental-without-watermark"),
        pytest.param({}, {"mode": "RANGE", "date_range": None}, id="range-without-dates"),
        pytest.param({}, {"mode": "RANGE", "date_range": (date(2030, 2, 1), date(2030, 1, 1))}, id="range-reversed"),
        pytest.param({}, {"mode": "FULL", "limit": 0}, id="limit-zero"),
        pytest.param({}, {"mode": "FULL", "limit": -1}, id="limit-negative"),
        pytest.param({}, {"mode": "FULL", "limit": True}, id="limit-bool"),
        pytest.param({}, {"mode": "FULL", "limit": 1.5}, id="limit-float"),
        pytest.param({}, {"mode": "FULL", "page": sr.PageSpec("FIRST", (1, 2))}, id="first-with-key"),
        pytest.param({}, {"mode": "FULL", "page": sr.PageSpec("AFTER", (1,))}, id="short-key"),
        pytest.param({}, {"mode": "FULL", "page": sr.PageSpec("BEFORE", (1, 2))}, id="bad-page-kind"),  # type: ignore[arg-type]
        pytest.param({"columns": ()}, {"mode": "FULL"}, id="no-columns"),
        pytest.param({"business_key": ()}, {"mode": "FULL"}, id="no-business-key"),
        pytest.param({"watermark_column": "c_absent"}, {"mode": "FULL"}, id="watermark-not-read"),
        pytest.param({"business_key": ("c_absent",)}, {"mode": "FULL"}, id="key-not-read"),
        pytest.param({"fact_grain_date": "c_absent"}, {"mode": "RANGE"}, id="grain-not-read"),
    ],
)
def test_invalid_build_arguments_rejected(source, tp_overrides, kwargs):
    kwargs = dict(kwargs)
    mode = kwargs.pop("mode")
    with pytest.raises(ValueError):
        build(source, fact_plan(**tp_overrides), mode, **kwargs)


# ---------------------------------------------------------------------------
# SourceReader trên FakeConnection: guard, application_name, keyset paging, PII (Req 2.3, 2.6)
# ---------------------------------------------------------------------------


class DriverCursor(FakeCursor):
    """``FakeCursor`` có ``mogrify`` như psycopg2 (trả bytes)."""

    def mogrify(self, query: Any, vars: Any = None) -> bytes:
        return mogrify_offline(self.connection.phase1, query, vars).encode("utf-8")


class DriverConnection(FakeConnection):
    """``FakeConnection`` có ``set_session`` và cursor ``DriverCursor``."""

    def __init__(self, phase1: SimpleNamespace, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.phase1 = phase1
        self.session_calls: list[dict[str, Any]] = []

    def set_session(self, **kwargs: Any) -> None:
        self.session_calls.append(kwargs)

    def cursor(self, name: str | None = None, **kwargs: Any) -> DriverCursor:
        if self.closed:
            raise RuntimeError("DriverConnection: connection đã đóng")
        cur = DriverCursor(self, name=name, **kwargs)
        self.cursors.append(cur)
        return cur


class FakeDriver:
    """Thay ``psycopg2.connect``: trả lời Q00 và trả các trang trích xuất theo kịch bản."""

    def __init__(self, phase1: SimpleNamespace, pages: list[list[dict[str, Any]]]) -> None:
        self.phase1 = phase1
        self.pages = list(pages)
        self.app_names: list[Any] = []
        self.connections: list[DriverConnection] = []

    def __call__(self, **kwargs: Any) -> DriverConnection:
        self.app_names.append(kwargs.get("application_name"))
        app = kwargs.get("application_name") or ""
        show = {
            "transaction_read_only": "on",
            "default_transaction_read_only": "on",
            "standard_conforming_strings": "on",
            "application_name": app,
            "server_version": "16.2",
            "is_superuser": "off",
        }

        def results(text: str, params: Any) -> list[Any]:
            if text.startswith("SHOW "):
                return [(show.get(text.split()[1].rstrip(";"), "0"),)]
            if "version()" in text:
                return [{"version": "PostgreSQL 16.2", "db_name": "syn_db", "discovered_at": None}]
            return self.pages.pop(0) if self.pages else []

        conn = DriverConnection(self.phase1, results, description=[("v",)])
        self.connections.append(conn)
        return conn

    @property
    def executed(self) -> list[tuple[str, Any]]:
        return [pair for conn in self.connections for pair in conn.executed_with_params]


def _reader(phase1: SimpleNamespace, driver: FakeDriver, **kwargs: Any) -> sr.SourceReader:
    config = SimpleNamespace(ccp=_target(phase1), secrets=())
    return sr.SourceReader(config=config, connect=driver, load_start_date=LSD, **kwargs)


def test_reader_session_and_keyset_paging_through_guard(phase1):
    t = [datetime(2031, 1, d) for d in range(1, 4)]
    r1 = {"c_id": 1, "c_wm": t[0]}
    r2 = {"c_id": 2, "c_wm": t[1]}
    r3 = {"c_id": 2, "c_wm": t[1], "c_val": "dup"}
    r4 = {"c_id": 2, "c_wm": t[1], "c_val": "dup2"}
    r5 = {"c_id": 5, "c_wm": t[2]}
    driver = FakeDriver(phase1, pages=[[r1, r2, r3], [r2, r3, r4], [r5]])
    wm = Watermark(SYN_FACT, "c_wm", "2030-12-31 00:00:00", "TIMESTAMP")

    with _reader(phase1, driver, batch_size=3) as reader:
        assert reader.session_info.session_settings["application_name"] == sr.APPLICATION_NAME
        batches = list(reader.fetch_batches(fact_plan(), watermark=wm))
        assert reader.queries == 3

    assert batches == [[r1, r2, r3, r4], [r5]]
    assert driver.app_names == [sr.APPLICATION_NAME]
    assert driver.connections[0].session_calls == [{"readonly": True, "autocommit": True}]
    assert driver.connections[0].closed

    executed = driver.executed
    # Chuỗi gửi tới driver là chuỗi đã guard kiểm (execute không kèm tham số), và đều được chấp nhận.
    assert all(params is None for _, params in executed)
    for text, _ in executed:
        assert_guard_ok(phase1, text)
    assert executed[0][0].startswith("SHOW transaction_read_only")

    extract = [norm(text) for text, _ in executed if '"syn_src"."syn_fact_t"' in text]
    assert len(extract) == 3
    for text in extract:
        assert text.startswith('SELECT "c_id", "c_wm", "c_grain", "c_val", "c_txt" FROM "syn_src"."syn_fact_t"')
        assert "\"c_wm\" > CAST('2030-12-31 00:00:00' AS timestamp)" in text
        assert "CAST('2030-01-02' AS date)" in text
        assert 'ORDER BY "c_wm" ASC NULLS FIRST, "c_id" ASC NULLS FIRST LIMIT' in text
    first, tie, after = extract
    assert "AND TRUE" in first and first.endswith("LIMIT 3")
    assert (
        "(\"c_wm\" = CAST('2031-01-02 00:00:00' AS timestamp) AND \"c_id\" = CAST('2' AS bigint))" in tie
        and tie.endswith("LIMIT NULL")
    )
    assert (
        "(\"c_wm\" > CAST('2031-01-02 00:00:00' AS timestamp) OR (\"c_wm\" = CAST('2031-01-02 00:00:00' AS timestamp)"
        " AND \"c_id\" > CAST('2' AS bigint)))" in after
        and after.endswith("LIMIT 3")
    )


def test_reader_refuses_pii_columns(phase1):
    driver = FakeDriver(phase1, pages=[[{"c_id": 1}]])
    tp = fact_plan(columns=(*fact_plan().columns, col("c_secret", "text")))
    for pii in ({SYN_FACT: {"c_secret"}}, {"syn_other_name": set(), SYN_FACT: ["c_secret", "c_absent"]}):
        reader = _reader(phase1, driver, pii_columns=pii)
        with pytest.raises(sr.PiiColumnRequested) as exc:
            reader.statement(tp)
        assert "c_secret" not in str(exc.value)
        with reader:
            with pytest.raises(sr.PiiColumnRequested):
                list(reader.fetch_batches(tp))
            assert reader.queries == 0
        # Bảng không đọc PII_Column vẫn dựng được câu lệnh.
        assert '"c_secret"' not in reader.statement(fact_plan()).text

    # PII khai báo theo tên logical (khác tên bảng vật lý) cũng bị chặn.
    reader = _reader(phase1, driver, pii_columns={"syn_logical": {"c_secret"}})
    with pytest.raises(sr.PiiColumnRequested):
        reader.statement(dataclasses.replace(tp, logical="syn_logical"))
    assert not [t for t, _ in driver.executed if "c_secret" in t]
