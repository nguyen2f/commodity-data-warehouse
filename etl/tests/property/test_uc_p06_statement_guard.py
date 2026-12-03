"""Property 6: Câu lệnh CAPTURE qua Sql_Guard và tham số hóa.

Feature: dwh-etl-update-capture, Property 6: Câu lệnh CAPTURE qua Sql_Guard và tham số hóa

*Với mọi* TablePlan với tên schema, bảng, cột sinh ngẫu nhiên (gồm ký tự ``%``, ``{``, ``}``, dấu
nháy), mọi Watermark, Lookback_Bound, Change_Watermark và mọi trang keyset, ``build_statement`` ở chế
độ ``CAPTURE`` cho câu mà ``render_final`` qua ``sql_guard``; tập bind param bằng đúng tập của
Capture_Template cộng khóa trang; không giá trị nào của Watermark, Lookback_Bound hay
Change_Watermark xuất hiện trong ``text`` trước khi bind.

**Validates: Requirements 1.1, 1.2, 4.4, 4.5**

Chạy offline: ``sql_guard``, ``sql_catalog`` và ``ReadOnlySession.prepare`` thật của Phase 1, không
kết nối database. Mọi tên schema/bảng/cột là chuỗi sinh ngẫu nhiên lúc chạy. Tên sinh ra không chứa
chữ số, còn giá trị Watermark/Lookback_Bound/Change_Watermark luôn bắt đầu bằng chữ số, nên phép kiểm
"giá trị không có trong ``text``" không bị trùng ngẫu nhiên với định danh.
"""

from __future__ import annotations

import dataclasses
import importlib
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from psycopg2 import sql as pgsql

from etl_pipeline import source_reader as sr
from etl_pipeline.extract_plan import SourceColumnPlan, TablePlan
from etl_pipeline.models import ChangeWatermark, Watermark

CAPTURE_BINDS = frozenset({"wm", "lb", "chg_wm", "lsd", "limit"})

# ---------------------------------------------------------------------------
# Phase 1 thật (session fixture ``reused`` của conftest đặt sys.path)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def phase1(reused: Any) -> SimpleNamespace:
    return SimpleNamespace(
        guard=reused.sql_guard,
        connection=reused.connection,
        catalog=importlib.import_module("dwh_discovery.sql_catalog"),
        models=importlib.import_module("dwh_discovery.models"),
    )


@pytest.fixture(scope="module")
def source() -> sr.EtlSqlSource:
    return sr.EtlSqlSource()


# ---------------------------------------------------------------------------
# Generator
# ---------------------------------------------------------------------------

# Chữ cái, khoảng trắng và ký tự khó (%, {, }, nháy đơn/kép, ;, -, /, *, $, (, )); không chữ số.
_IDENT_ALPHABET = "abcxyzQRSÜé_ %{}'\";-/*$()"
_idents = st.text(alphabet=_IDENT_ALPHABET, min_size=1, max_size=10)

_tz = st.integers(min_value=-12 * 60, max_value=14 * 60).map(lambda m: timezone(timedelta(minutes=m)))
_naive_dt = st.datetimes(min_value=datetime(1990, 1, 1), max_value=datetime(2099, 12, 31))
_aware_dt = st.datetimes(min_value=datetime(1990, 1, 1), max_value=datetime(2099, 12, 31), timezones=_tz)
_dates = st.dates(min_value=date(1990, 1, 1), max_value=date(2099, 12, 31))
_hostile_text = st.text(alphabet="ab'\"%(){};-/* s", max_size=12)

# Kiểu cột (type_sql như Phase1_Snapshot) → giá trị khóa trang hợp kiểu.
_KEY_VALUES: dict[str, st.SearchStrategy[Any]] = {
    "timestamp without time zone": _naive_dt,
    "timestamp(3) with time zone": _aware_dt,
    "timestamptz": _aware_dt,
    "date": _dates,
    "numeric(20,0)": st.decimals(allow_nan=False, allow_infinity=False, places=0,
                                 min_value=-10**18, max_value=10**18),
    "bigint": st.integers(min_value=-2**63, max_value=2**63 - 1),
    "integer": st.integers(min_value=-2**31, max_value=2**31 - 1),
    "character varying(32)": _hostile_text,
    "text": _hostile_text,
    "character(3)": _hostile_text,
    "boolean": st.booleans(),
    "uuid": st.uuids().map(str),
    "double precision": st.floats(allow_nan=False, allow_infinity=False, width=64),
}
_WM_TYPES = ("timestamp without time zone", "timestamp(3) with time zone", "timestamptz", "date",
             "numeric(20,0)", "bigint", "integer")
_CHG_TYPES = ("timestamp without time zone", "timestamp(3) with time zone", "timestamptz")
_BK_TYPES = tuple(_KEY_VALUES)


def _value_text(draw: st.DrawFn) -> str:
    """Giá trị text bắt đầu bằng chữ số (ISO timestamp/số) kèm đuôi khó tùy chọn."""
    head = draw(st.one_of(
        _naive_dt.map(lambda d: d.isoformat(sep=" ")),
        _aware_dt.map(lambda d: d.isoformat(sep=" ")),
        # Tối thiểu 3 chữ số: bind name khóa trang (``%(k1)s``...) chỉ có 1 chữ số.
        st.integers(min_value=100, max_value=10**12).map(str),
    ))
    return head + draw(_hostile_text)


@st.composite
def capture_cases(draw: st.DrawFn) -> dict[str, Any]:
    has_grain = draw(st.booleans())
    has_chg = draw(st.booleans())
    n_bk = draw(st.integers(min_value=1, max_value=2))
    n_extra = draw(st.integers(min_value=0, max_value=2))
    n_cols = 1 + int(has_grain) + int(has_chg) + n_bk + n_extra
    names = draw(st.lists(_idents, min_size=n_cols + 2, max_size=n_cols + 2, unique=True))
    schema, table, *col_names = names
    it = iter(col_names)
    wm_col = next(it)
    grain_col = next(it) if has_grain else None
    chg_col = next(it) if has_chg else None
    bk_cols = [next(it) for _ in range(n_bk)]
    extra_cols = [next(it) for _ in range(n_extra)]

    wm_type = draw(st.sampled_from(_WM_TYPES))
    types: dict[str, str] = {wm_col: wm_type}
    if grain_col is not None:
        types[grain_col] = "date"
    if chg_col is not None:
        types[chg_col] = draw(st.sampled_from(_CHG_TYPES))
    for c in bk_cols:
        types[c] = draw(st.sampled_from(_BK_TYPES))
    for c in extra_cols:
        types[c] = draw(st.sampled_from(("jsonb", "text", "bigint")))

    order = draw(st.permutations([wm_col, *([grain_col] if grain_col else []),
                                  *([chg_col] if chg_col else []), *bk_cols, *extra_cols]))
    wm_kind = {"date": "DATE", "numeric(20,0)": "NUMERIC", "bigint": "NUMERIC",
               "integer": "NUMERIC"}.get(wm_type, "TIMESTAMP")
    tp = TablePlan(
        logical=table,
        schema=schema,
        table=table,
        columns=tuple(SourceColumnPlan(name=c, type_sql=types[c]) for c in order),
        watermark_column=wm_col,
        watermark_type=wm_kind,  # type: ignore[arg-type]
        fact_grain_date=grain_col,
        business_key=tuple(bk_cols),
        change_column=chg_col,
    )

    wm_text = _value_text(draw)
    watermark: Any = draw(st.sampled_from(("obj", "text")))
    watermark = Watermark(table, wm_col, wm_text, wm_kind) if watermark == "obj" else wm_text

    lookback = draw(st.one_of(st.none(), _dates)) if has_grain else None

    change_watermark: Any = None
    if chg_col is not None:
        kind = draw(st.sampled_from(("none", "obj", "obj_null", "text")))
        if kind == "obj":
            change_watermark = ChangeWatermark(table, chg_col, _value_text(draw), "TIMESTAMP")
        elif kind == "obj_null":
            change_watermark = ChangeWatermark(table, chg_col, None, "TIMESTAMP")
        elif kind == "text":
            change_watermark = _value_text(draw)

    load_start = draw(st.one_of(st.none(), _dates))

    keys = sr.order_columns(tp)
    page_kind = draw(st.sampled_from(("FIRST", "AFTER", "TIE")))
    if page_kind == "FIRST":
        page = sr.FIRST_PAGE
    else:
        page = sr.PageSpec(page_kind, tuple(  # type: ignore[arg-type]
            draw(st.one_of(st.none(), _KEY_VALUES[types[k]])) for k in keys
        ))
    limit = draw(st.one_of(st.none(), st.integers(min_value=1, max_value=10**6)))
    return dict(tp=tp, watermark=watermark, lookback=lookback, change_watermark=change_watermark,
                load_start_date=load_start, page=page, limit=limit)


# ---------------------------------------------------------------------------
# Tiện ích
# ---------------------------------------------------------------------------


def _bound_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, (Watermark, ChangeWatermark)):
        return value.value
    return sr.bind_text(value)


def _mogrify_offline(catalog: Any, query: Any, params: Any) -> str:
    """Như ``cursor.mogrify``: ghép ``%(name)s`` bằng literal đã quote, ``%%`` → ``%``."""
    text = catalog.render_composable(query) if isinstance(query, pgsql.Composable) else str(query)
    if params is None:
        return text
    return text % {k: catalog.quote_literal(v) for k, v in params.items()}


# ---------------------------------------------------------------------------
# Property 6
# ---------------------------------------------------------------------------


@settings(max_examples=100, deadline=None)
@given(case=capture_cases())
def test_capture_statement_guarded_and_parameterized(phase1, source, case):
    tp: TablePlan = case["tp"]
    stmt = sr.build_statement(
        source, tp, mode="CAPTURE",
        watermark=case["watermark"], lookback=case["lookback"],
        change_watermark=case["change_watermark"], load_start_date=case["load_start_date"],
        page=case["page"], limit=case["limit"],
    )
    assert stmt.template == sr.TEMPLATE_CAPTURE and stmt.mode == "CAPTURE"

    # Tập bind param = Capture_Template + khóa trang (khóa null dùng IS NULL, không bind).
    page: sr.PageSpec = case["page"]
    page_binds = {f"k{i + 1}" for i, v in enumerate(page.key) if v is not None}
    assert set(stmt.params) == set(CAPTURE_BINDS) | page_binds
    assert stmt.params["limit"] == case["limit"]
    assert stmt.params["wm"] == _bound_text(case["watermark"])
    assert stmt.params["lb"] == _bound_text(case["lookback"])
    assert stmt.params["chg_wm"] == _bound_text(case["change_watermark"])
    assert stmt.params["lsd"] == (_bound_text(case["load_start_date"]) if tp.fact_grain_date else None)

    # Giá trị Watermark, Lookback_Bound, Change_Watermark không nằm trong text trước khi bind.
    for name in ("wm", "lb", "chg_wm"):
        value = stmt.params[name]
        if value is not None:
            assert value not in stmt.text, name

    # Câu cuối cùng qua sql_guard; định danh đúng bằng tên plan; literal chỉ đến từ bind param.
    final = sr.render_final(stmt)
    decision = phase1.guard.check(final)
    assert decision.allowed, decision.reason
    tokens = phase1.guard.tokenize(final)
    assert {t.value for t in tokens if t.kind == "QIDENT"} == {tp.schema, tp.table, *tp.column_names}
    string_params = {v for v in stmt.params.values() if isinstance(v, str)}
    assert {t.value for t in tokens if t.kind == "STRING"} <= string_params
    nulled = dataclasses.replace(stmt, params={k: None for k in stmt.params})
    assert [t for t in phase1.guard.tokenize(sr.render_final(nulled)) if t.kind == "STRING"] == []

    # Đường Phase 1: register → ReadOnlySession.prepare → mogrify cho đúng chuỗi render_final.
    target = phase1.models.DbTarget("ccp.example.invalid", 5432, "syn_db", "syn_user", "")
    session = phase1.connection.ReadOnlySession(target, sql_source=source)
    qid = source.register(stmt.text)
    statement, bind = session.prepare(qid, stmt.params)
    assert _mogrify_offline(phase1.catalog, statement, bind) == final
