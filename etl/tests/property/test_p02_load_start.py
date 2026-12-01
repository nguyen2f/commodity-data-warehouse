"""Property 2: Lọc Load_Start_Date.

*Với mọi* giá trị Fact_Grain_Date (gồm null và các ngày quanh Load_Start_Date), một dòng Fact được
nạp khi và chỉ khi Fact_Grain_Date null hoặc lớn hơn hoặc bằng Load_Start_Date; dòng có
Fact_Grain_Date khác null và nhỏ hơn Load_Start_Date không xuất hiện trong kết quả và không sinh
dòng ``data_quality_log``.

**Validates: Requirements 7.1, 7.2**

Kiểm tra trên ``passes_load_start``, ``WhereSpec.matches`` (mô hình tham chiếu của câu ``WHERE``) và
``extract_table`` với ``FakeSourceReader``/``FakeConnection`` (không DB). Tên bảng/cột là tên giả.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from etl_pipeline.extract_plan import SourceColumnPlan, TablePlan
from etl_pipeline.extractor import build_where, extract_table, passes_load_start
from etl_pipeline.models import Watermark
from tests.conftest import FakeConnection, FakeSourceReader

SYN_SCHEMA = "syn_src"
SYN_FACT = "syn_fact_p02"
SYN_DIM = "syn_dim_p02"
STORED_WM = "2000-01-01 00:00:00"


def _fact_plan() -> TablePlan:
    return TablePlan(
        logical=SYN_FACT,
        schema=SYN_SCHEMA,
        table=SYN_FACT,
        columns=(
            SourceColumnPlan(name="c_id", type_sql="bigint"),
            SourceColumnPlan(name="c_wm", type_sql="timestamp without time zone"),
            SourceColumnPlan(name="c_grain", type_sql="date"),
        ),
        watermark_column="c_wm",
        watermark_type="TIMESTAMP",
        fact_grain_date="c_grain",
        business_key=("c_id",),
    )


def _dim_plan() -> TablePlan:
    return TablePlan(
        logical=SYN_DIM,
        schema=SYN_SCHEMA,
        table=SYN_DIM,
        columns=(
            SourceColumnPlan(name="c_code", type_sql="character varying(32)"),
            SourceColumnPlan(name="c_changed", type_sql="timestamp without time zone"),
            SourceColumnPlan(name="c_grain", type_sql="date"),
        ),
        watermark_column="c_changed",
        watermark_type="TIMESTAMP",
        fact_grain_date=None,
        business_key=("c_code",),
    )


# ---------------------------------------------------------------------------
# Generator
# ---------------------------------------------------------------------------

load_start_dates = st.dates(min_value=date(2001, 1, 1), max_value=date(2098, 12, 31))


@st.composite
def grain_values(draw: Any, lsd: date) -> Any:
    """Fact_Grain_Date quanh Load_Start_Date: null, ``date``, ``datetime`` (gồm biên đầu/cuối ngày)."""
    kind = draw(st.sampled_from(("none", "date", "datetime", "datetime_edge")))
    if kind == "none":
        return None
    day = lsd + timedelta(days=draw(st.integers(min_value=-3, max_value=3)))
    if kind == "date":
        return day
    if kind == "datetime_edge":
        return datetime.combine(day, draw(st.sampled_from((time.min, time.max))))
    return datetime.combine(day, draw(st.times()))


def _expected(value: Any, lsd: date) -> bool:
    if value is None:
        return True
    day = value.date() if isinstance(value, datetime) else value
    return day >= lsd


@st.composite
def fact_cases(draw: Any) -> tuple[date, list[dict[str, Any]], int]:
    lsd = draw(load_start_dates)
    grains = draw(st.lists(grain_values(lsd), max_size=25))
    rows = [
        {"c_id": i, "c_wm": datetime(2001, 1, 1) + timedelta(minutes=i), "c_grain": g}
        for i, g in enumerate(grains)
    ]
    return lsd, rows, draw(st.integers(min_value=1, max_value=6))


def _watermark_conn(stored: bool) -> FakeConnection:
    if not stored:
        return FakeConnection()
    return FakeConnection({"etl.etl_watermark": [(SYN_FACT, "c_wm", STORED_WM, "TIMESTAMP")]})


# ---------------------------------------------------------------------------
# passes_load_start / WhereSpec.matches
# ---------------------------------------------------------------------------


@settings(max_examples=300)
@given(data=st.data(), lsd=load_start_dates)
def test_passes_load_start_iff_null_or_on_or_after(data: st.DataObject, lsd: date) -> None:
    value = data.draw(grain_values(lsd))
    assert passes_load_start(value, lsd) is _expected(value, lsd)


@settings(max_examples=100)
@given(data=st.data(), lsd=load_start_dates)
def test_no_load_start_date_filters_nothing(data: st.DataObject, lsd: date) -> None:
    assert passes_load_start(data.draw(grain_values(lsd)), None) is True


@settings(max_examples=200)
@given(data=st.data(), lsd=load_start_dates, stored=st.booleans())
def test_where_spec_applies_l1_like_passes_load_start(data: st.DataObject, lsd: date, stored: bool) -> None:
    tp = _fact_plan()
    wm = Watermark(table_name=SYN_FACT, column="c_wm", value=STORED_WM, wm_type="TIMESTAMP") if stored else None
    spec = build_where(tp, wm, load_start_date=lsd)
    assert spec.params["lsd"] is not None
    value = data.draw(grain_values(lsd))
    row = {"c_id": 1, "c_wm": datetime(2001, 1, 1), "c_grain": value}
    assert spec.matches(row) is _expected(value, lsd)


# ---------------------------------------------------------------------------
# extract_table
# ---------------------------------------------------------------------------


@settings(max_examples=200)
@given(case=fact_cases(), mode=st.sampled_from(("INCREMENTAL", "FULL")), stored=st.booleans())
def test_extract_table_keeps_exactly_passing_rows(
    case: tuple[date, list[dict[str, Any]], int], mode: str, stored: bool
) -> None:
    lsd, rows, batch_size = case
    tp = _fact_plan()
    reader = FakeSourceReader({SYN_FACT: rows})
    reader.open()
    conn = _watermark_conn(stored)

    ext = extract_table(reader, conn, tp, mode, load_start_date=lsd, batch_size=batch_size)
    batches = list(ext)
    out = [row for batch in batches for row in batch]

    expected = [r for r in rows if _expected(r["c_grain"], lsd)]
    assert out == expected  # đúng tập dòng, giữ thứ tự nguồn
    assert ext.rows_extracted == len(expected)
    assert ext.rows_excluded == len(rows) - len(expected)
    assert ext.completed
    assert all(batches)  # batch toàn dòng bị loại không được trả
    assert ext.batches == len(batches)

    # Dòng bị loại không ghi data_quality_log; Extractor chỉ đọc watermark, không commit.
    executed = conn.executed
    assert all("data_quality_log" not in sql for sql in executed)
    assert all(sql.lstrip().upper().startswith("SELECT") for sql in executed)
    assert conn.commit_count == 0


@settings(max_examples=100)
@given(case=fact_cases())
def test_extract_table_without_load_start_date_filters_nothing(
    case: tuple[date, list[dict[str, Any]], int],
) -> None:
    _, rows, batch_size = case
    reader = FakeSourceReader({SYN_FACT: rows})
    reader.open()
    ext = extract_table(reader, None, _fact_plan(), "FULL", batch_size=batch_size)
    out = [row for batch in ext for row in batch]
    assert out == rows
    assert ext.rows_extracted == len(rows)
    assert ext.rows_excluded == 0


@settings(max_examples=100)
@given(case=fact_cases())
def test_dimension_table_is_not_filtered_by_load_start_date(
    case: tuple[date, list[dict[str, Any]], int],
) -> None:
    lsd, fact_rows, batch_size = case
    rows = [
        {"c_code": f"syn_code_{r['c_id']}", "c_changed": r["c_wm"], "c_grain": r["c_grain"]}
        for r in fact_rows
    ]
    reader = FakeSourceReader({SYN_DIM: rows})
    reader.open()
    ext = extract_table(reader, None, _dim_plan(), "FULL", load_start_date=lsd, batch_size=batch_size)
    out = [row for batch in ext for row in batch]
    assert out == rows
    assert ext.rows_extracted == len(rows)
    assert ext.rows_excluded == 0
