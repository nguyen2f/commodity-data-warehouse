# Feature: dwh-etl-update-capture, Property 8: Watermark chính và Change_Watermark chỉ tiến
"""Property 8: Watermark chính và Change_Watermark chỉ tiến.

*Với mọi* mốc cũ (có/không), mọi tập dòng đã trích xuất (gồm dòng có Watermark_Column hoặc
Change_Column nhỏ hơn mốc cũ, hoặc null) và mọi chế độ: ở ``CAPTURE`` và ``FULL``, Watermark mới bằng
max(cũ, max Watermark_Column) và Change_Watermark mới bằng max(cũ, max Change_Column), không bao giờ
nhỏ hơn mốc cũ; không có giá trị khác null thì giữ mốc cũ; ở ``RANGE`` cả hai đều ``None``.

Kiểm:

- ``capture.next_change_watermark`` với mọi chế độ (``INCREMENTAL`` cũng ``None``), mốc cũ khớp,
  ghi cho cột khác, ghi cho loại khác, hoặc giá trị null (ba loại cuối bị bỏ qua), bảng không có
  Change_Column (luôn ``None``).
- ``extractor.next_watermark`` trên ``max_watermark`` của cùng tập dòng ở ``CAPTURE``/``FULL``; ở
  ``RANGE``, ``extract_table`` (FakeSourceReader + FakeConnection, không DB) cho ``new_watermark``
  ``None`` và ``next_change_watermark`` cho ``None``.

Tên bảng/cột là tên tổng hợp, không phải tên nguồn.

**Validates: Requirements 6.1, 6.2, 6.3, 6.6**
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from hypothesis import given, settings
from hypothesis import strategies as st

from etl_pipeline.capture import next_change_watermark
from etl_pipeline.extract_plan import SourceColumnPlan, TablePlan
from etl_pipeline.extractor import extract_table, max_watermark, next_watermark, watermark_sort_key
from etl_pipeline.models import WATERMARK_TYPES, ChangeWatermark, Watermark
from etl_pipeline.source_reader import bind_text
from tests.conftest import FakeConnection, FakeSourceReader

TABLE = "synthetic_tbl"
WM_COL = "wm_col"
CHG_COL = "chg_col"
GRAIN_COL = "grain_col"
BK_COL = "bk_col"
OTHER_COL = "synthetic_other_col"

_TYPE_SQL = {
    "TIMESTAMP": "timestamp without time zone",
    "DATE": "date",
    "NUMERIC": "numeric(18,4)",
}

# ---------------------------------------------------------------------------
# Generators
# ---------------------------------------------------------------------------

_naive_dt = st.datetimes(min_value=datetime(1990, 1, 1), max_value=datetime(2100, 1, 1))
_offsets = st.integers(min_value=-14 * 60, max_value=14 * 60).map(lambda m: timezone(timedelta(minutes=m)))
_aware_dt = st.builds(lambda d, tz: d.replace(tzinfo=tz), _naive_dt, _offsets)
_dates = st.dates(min_value=date(1990, 1, 1), max_value=date(2100, 1, 1))
_decimals = st.decimals(
    min_value=Decimal(-10**12), max_value=Decimal(10**12), places=4, allow_nan=False, allow_infinity=False
)
_ints = st.integers(min_value=-10**12, max_value=10**12)
_wm_types = st.sampled_from(WATERMARK_TYPES)


def values_of(kind: str) -> st.SearchStrategy:
    """Giá trị theo loại, trộn kiểu Python cùng loại (có/không múi giờ, int/Decimal)."""
    if kind == "TIMESTAMP":
        return st.one_of(_naive_dt, _aware_dt)
    if kind == "DATE":
        return _dates
    return st.one_of(_decimals, _ints)


def _key(value, kind):
    return watermark_sort_key(value, kind)


def _plan(wm_type: str, chg_type: str | None, with_grain: bool) -> TablePlan:
    cols = [SourceColumnPlan(BK_COL, "bigint"), SourceColumnPlan(WM_COL, _TYPE_SQL[wm_type])]
    if chg_type is not None:
        cols.append(SourceColumnPlan(CHG_COL, _TYPE_SQL[chg_type]))
    if with_grain:
        cols.append(SourceColumnPlan(GRAIN_COL, "date"))
    return TablePlan(
        logical=TABLE,
        schema="synthetic_schema",
        table=TABLE,
        columns=tuple(cols),
        watermark_column=WM_COL,
        watermark_type=wm_type,  # type: ignore[arg-type]
        fact_grain_date=GRAIN_COL if with_grain else None,
        business_key=(BK_COL,),
        change_column=CHG_COL if chg_type is not None else None,
    )


@st.composite
def monotonic_case(draw):
    """Plan, mốc cũ của cả hai loại, và dòng có giá trị quanh mốc cũ (nhỏ hơn, bằng, lớn hơn, null)."""
    wm_type = draw(_wm_types)
    has_chg = draw(st.booleans())
    chg_type = draw(_wm_types) if has_chg else None
    tp = _plan(wm_type, chg_type, draw(st.booleans()))

    old_wm_value = draw(values_of(wm_type))
    old_wm = draw(st.sampled_from(["none", "match"]))
    previous = Watermark(TABLE, WM_COL, bind_text(old_wm_value), wm_type) if old_wm == "match" else None

    kind = chg_type or "TIMESTAMP"
    old_chg_value = draw(values_of(kind))
    old_chg_kind = draw(st.sampled_from(["none", "match", "other_column", "other_type", "null_value"]))
    old_chg = None
    if old_chg_kind != "none":
        other_type = next(t for t in WATERMARK_TYPES if t != kind)
        old_chg = ChangeWatermark(
            table_name=TABLE,
            column=OTHER_COL if old_chg_kind == "other_column" else CHG_COL,
            value=None if old_chg_kind == "null_value" else bind_text(old_chg_value),
            change_type=other_type if old_chg_kind == "other_type" else kind,
        )

    # Giá trị dòng: có thể lấy nguyên mốc cũ để có trường hợp bằng nhau và nhỏ hơn.
    wm_vals = st.one_of(st.none(), values_of(wm_type), st.just(old_wm_value))
    chg_vals = st.one_of(st.none(), values_of(kind), st.just(old_chg_value))
    n = draw(st.integers(min_value=0, max_value=20))
    rows = []
    for i in range(n):
        row = {BK_COL: i, WM_COL: draw(wm_vals)}
        if chg_type is not None:
            row[CHG_COL] = draw(chg_vals)
        rows.append(row)
    mode = draw(st.sampled_from(["CAPTURE", "FULL", "RANGE", "INCREMENTAL"]))
    return tp, previous, old_chg, old_chg_kind, rows, mode


# ---------------------------------------------------------------------------
# Change_Watermark
# ---------------------------------------------------------------------------


@settings(max_examples=300, deadline=None)
@given(case=monotonic_case())
def test_change_watermark_only_advances(case):
    tp, _previous, old_chg, old_chg_kind, rows, mode = case

    new = next_change_watermark(old_chg, rows, tp, mode)

    if mode in ("RANGE", "INCREMENTAL") or tp.change_column is None:
        assert new is None
        return

    kind = next(c.type_sql for c in tp.columns if c.name == CHG_COL)
    kind = {v: k for k, v in _TYPE_SQL.items()}[kind]
    usable = old_chg if old_chg_kind == "match" else None
    non_null = [r[CHG_COL] for r in rows if r.get(CHG_COL) is not None]

    if not non_null:
        # không giá trị mới: giữ mốc cũ dùng được (mốc cột/loại khác hoặc null → None)
        assert new == usable
        return

    assert new is not None
    assert (new.table_name, new.column, new.change_type) == (TABLE, CHG_COL, kind)
    max_key = max(_key(v, kind) for v in non_null)
    new_key = _key(new.value, kind)
    if usable is None:
        assert new_key == max_key
        assert any(new.value == bind_text(v) for v in non_null if _key(v, kind) == max_key)
        return
    old_key = _key(usable.value, kind)
    assert new_key == max(old_key, max_key)
    assert new_key >= old_key  # không bao giờ lùi
    if max_key > old_key:
        assert any(new.value == bind_text(v) for v in non_null if _key(v, kind) == max_key)
    else:
        assert new == usable


# ---------------------------------------------------------------------------
# Watermark chính ở CAPTURE/FULL
# ---------------------------------------------------------------------------


@settings(max_examples=300, deadline=None)
@given(case=monotonic_case())
def test_main_watermark_only_advances(case):
    tp, previous, _old_chg, _kind, rows, mode = case
    if mode not in ("CAPTURE", "FULL"):
        return
    wm_type = tp.watermark_type

    new = next_watermark(tp, previous, max_watermark(rows, WM_COL, wm_type))

    non_null = [r[WM_COL] for r in rows if r[WM_COL] is not None]
    if not non_null:
        assert new == previous
        return
    assert new is not None
    assert (new.table_name, new.column, new.wm_type) == (TABLE, WM_COL, wm_type)
    max_key = max(_key(v, wm_type) for v in non_null)
    new_key = _key(new.value, wm_type)
    if previous is None:
        assert new_key == max_key
        return
    old_key = _key(previous.value, wm_type)
    assert new_key == max(old_key, max_key)
    assert new_key >= old_key
    if not max_key > old_key:
        assert new == previous


# ---------------------------------------------------------------------------
# RANGE: không đề xuất mốc nào
# ---------------------------------------------------------------------------


@settings(max_examples=100, deadline=None)
@given(case=monotonic_case(), d1=_dates, d2=_dates, batch_size=st.integers(min_value=1, max_value=7))
def test_range_proposes_no_watermark(case, d1, d2, batch_size):
    tp, previous, old_chg, _kind, rows, _mode = case
    # RANGE của bảng không Fact_Grain_Date lọc theo cột watermark dạng ngày; NUMERIC không áp dụng
    if tp.fact_grain_date is None and tp.watermark_type == "NUMERIC":
        return
    if tp.fact_grain_date is not None:
        rows = [{**r, GRAIN_COL: d1} for r in rows]

    results = {}
    if previous is not None:
        results = {"etl.etl_watermark": [(TABLE, WM_COL, previous.value, previous.wm_type)]}
    conn = FakeConnection(results=results)
    reader = FakeSourceReader()
    ext = extract_table(reader, conn, tp, "RANGE", date_range=(min(d1, d2), max(d1, d2)), batch_size=batch_size)
    reader.rows_by_table[TABLE] = [dict(r) for r in rows]
    reader.open()
    extracted = [row for batch in ext for row in batch]

    assert ext.completed
    assert ext.new_watermark is None
    assert next_change_watermark(old_chg, extracted, tp, "RANGE") is None
