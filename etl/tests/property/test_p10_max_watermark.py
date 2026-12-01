"""Property 10: Watermark mới là giá trị lớn nhất đã trích xuất.

*Với mọi* tập dòng đã trích xuất cho một bảng, watermark mới bằng giá trị lớn nhất của cột watermark
trên tập đó; tập rỗng giữ nguyên watermark cũ.

Kiểm tra ở ba mức:

- ``max_watermark``: giá trị lớn nhất (khác null, so theo ``watermark_sort_key``) hoặc ``current``
  khi không có giá trị khác null.
- ``next_watermark``: watermark lưu sau khi bảng nạp xong là ``max(previous, max_value)``; không bao
  giờ nhỏ hơn watermark cũ; không có giá trị mới → giữ watermark cũ.
- ``extract_table`` (``FakeSourceReader`` + ``FakeConnection``, không DB): ``new_watermark`` bằng giá
  trị lớn nhất trên các dòng đã trả (thỏa L1), ``None`` ở ``RANGE``.

Tên bảng/cột là tên tổng hợp, không phải tên nguồn.

**Validates: Requirements 14.4**
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from hypothesis import assume, given, settings
from hypothesis import strategies as st

from etl_pipeline.extract_plan import TablePlan
from etl_pipeline.extractor import (
    extract_table,
    filter_rows,
    max_watermark,
    next_watermark,
    passes_load_start,
    watermark_sort_key,
)
from etl_pipeline.models import WATERMARK_TYPES, Watermark
from etl_pipeline.source_reader import bind_text
from tests.conftest import FakeConnection, FakeSourceReader

TABLE = "synthetic_tbl"
WM_COL = "wm_col"
GRAIN_COL = "grain_col"
BK_COL = "bk_col"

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


def values_of(wm_type: str, *, mixed: bool = False) -> st.SearchStrategy:
    """Giá trị cột watermark theo loại; ``mixed`` trộn kiểu Python cùng loại (có/không múi giờ, int/Decimal)."""
    if wm_type == "TIMESTAMP":
        return st.one_of(_naive_dt, _aware_dt) if mixed else _naive_dt
    if wm_type == "DATE":
        return _dates
    return st.one_of(_decimals, _ints) if mixed else _decimals


_wm_types = st.sampled_from(WATERMARK_TYPES)


@st.composite
def typed_values(draw, *, mixed: bool = True, min_size: int = 0, max_size: int = 30):
    wm_type = draw(_wm_types)
    vals = draw(st.lists(st.one_of(st.none(), values_of(wm_type, mixed=mixed)), min_size=min_size, max_size=max_size))
    return wm_type, vals


def _key(value, wm_type):
    return watermark_sort_key(value, wm_type)


def _plan(wm_type: str, with_grain: bool) -> TablePlan:
    return TablePlan(
        logical=TABLE,
        schema="synthetic_schema",
        table=TABLE,
        columns=(),
        watermark_column=WM_COL,
        watermark_type=wm_type,  # type: ignore[arg-type]
        fact_grain_date=GRAIN_COL if with_grain else None,
        business_key=(BK_COL,),
    )


# ---------------------------------------------------------------------------
# max_watermark
# ---------------------------------------------------------------------------


@settings(max_examples=300)
@given(data=typed_values(), current=st.one_of(st.none(), st.just("synthetic_current")))
def test_max_watermark_is_largest_non_null_or_current(data, current):
    wm_type, vals = data
    rows = [{WM_COL: v, BK_COL: i} for i, v in enumerate(vals)]
    result = max_watermark(rows, WM_COL, wm_type, current=current)
    non_null = [v for v in vals if v is not None]
    if not non_null:
        assert result is current
        return
    # trả nguyên một giá trị nguồn (không đổi kiểu), có khóa so sánh lớn nhất
    assert any(result is v for v in non_null)
    best = max(_key(v, wm_type) for v in non_null)
    assert _key(result, wm_type) == best
    assert all(_key(v, wm_type) <= _key(result, wm_type) for v in non_null)


@settings(max_examples=200)
@given(data=typed_values(mixed=False), perm=st.randoms(use_true_random=False))
def test_max_watermark_independent_of_row_order_and_untyped_compare(data, perm):
    wm_type, vals = data
    rows = [{WM_COL: v} for v in vals]
    shuffled = list(rows)
    perm.shuffle(shuffled)
    a = max_watermark(rows, WM_COL, wm_type)
    b = max_watermark(shuffled, WM_COL, wm_type)
    if a is None:
        assert b is None
    else:
        assert _key(a, wm_type) == _key(b, wm_type)
    # cùng kiểu Python thì so trực tiếp (wm_type=None) cho cùng kết quả
    c = max_watermark(rows, WM_COL)
    assert (a is None and c is None) or _key(a, wm_type) == _key(c, wm_type)


# ---------------------------------------------------------------------------
# next_watermark
# ---------------------------------------------------------------------------


@settings(max_examples=300)
@given(
    data=typed_values(min_size=0, max_size=1),
    prev=st.data(),
    with_grain=st.booleans(),
    prev_kind=st.sampled_from(["none", "match", "other_column", "other_type"]),
)
def test_next_watermark_is_max_of_previous_and_new_never_below(data, prev, with_grain, prev_kind):
    wm_type, vals = data
    max_value = vals[0] if vals else None
    tp = _plan(wm_type, with_grain)
    previous = None
    if prev_kind != "none":
        prev_value = prev.draw(values_of(wm_type, mixed=True))
        other_type = next(t for t in WATERMARK_TYPES if t != wm_type)
        previous = Watermark(
            table_name=TABLE,
            column="synthetic_other_col" if prev_kind == "other_column" else WM_COL,
            value=bind_text(prev_value),
            wm_type=other_type if prev_kind == "other_type" else wm_type,
        )
    usable = previous if prev_kind == "match" else None

    new = next_watermark(tp, previous, max_value)

    if max_value is None:
        # tập rỗng (hoặc toàn null): giữ watermark cũ dùng được
        assert new == usable
        return
    assert new is not None
    assert (new.table_name, new.column, new.wm_type) == (TABLE, WM_COL, wm_type)
    new_key = _key(new.value, wm_type)
    if usable is None:
        assert new.value == bind_text(max_value)
        assert new_key == _key(max_value, wm_type)
    else:
        prev_key = _key(usable.value, wm_type)
        assert new_key == max(prev_key, _key(max_value, wm_type))
        assert new_key >= prev_key  # không bao giờ lùi
        if _key(max_value, wm_type) > prev_key:
            assert new.value == bind_text(max_value)
        else:
            assert new == usable


@settings(max_examples=200)
@given(wm_type=_wm_types, value=st.data())
def test_bind_text_round_trips_sort_key(wm_type, value):
    v = value.draw(values_of(wm_type, mixed=True))
    assert _key(bind_text(v), wm_type) == _key(v, wm_type)


# ---------------------------------------------------------------------------
# extract_table (FakeSourceReader + FakeConnection; không DB)
# ---------------------------------------------------------------------------


@st.composite
def extraction_case(draw):
    wm_type = draw(_wm_types)
    mode = draw(st.sampled_from(["INCREMENTAL", "FULL", "RANGE"]))
    with_grain = draw(st.booleans())
    # RANGE của Dimension lọc theo cột watermark dạng ngày; NUMERIC không áp dụng
    assume(not (mode == "RANGE" and not with_grain and wm_type == "NUMERIC"))
    n = draw(st.integers(min_value=0, max_value=25))
    rows = [
        {
            BK_COL: i,
            WM_COL: draw(st.one_of(st.none(), values_of(wm_type, mixed=True))),
            GRAIN_COL: draw(st.one_of(st.none(), _dates)) if with_grain else None,
        }
        for i in range(n)
    ]
    stored_kind = draw(st.sampled_from(["none", "match", "stale", "null_value"]))
    stored_value = draw(values_of(wm_type, mixed=True))
    lsd = draw(st.one_of(st.none(), _dates))
    d1, d2 = draw(_dates), draw(_dates)
    date_range = (min(d1, d2), max(d1, d2)) if mode == "RANGE" else None
    server_filters = draw(st.booleans())
    batch_size = draw(st.integers(min_value=1, max_value=7))
    return wm_type, mode, with_grain, rows, stored_kind, stored_value, lsd, date_range, server_filters, batch_size


@settings(max_examples=300)
@given(case=extraction_case())
def test_extract_table_new_watermark_is_max_extracted(case):
    wm_type, mode, with_grain, rows, stored_kind, stored_value, lsd, date_range, server_filters, batch_size = case
    tp = _plan(wm_type, with_grain)

    results = {}
    if stored_kind != "none":
        stored_row = (
            TABLE,
            "synthetic_old_col" if stored_kind == "stale" else WM_COL,
            None if stored_kind == "null_value" else bind_text(stored_value),
            wm_type,
        )
        results = {"etl.etl_watermark": [stored_row]}
    conn = FakeConnection(results=results)
    reader = FakeSourceReader()

    ext = extract_table(
        reader, conn, tp, mode, date_range=date_range, load_start_date=lsd, batch_size=batch_size
    )
    # Mô phỏng nguồn: lọc phía server theo cùng điều kiện, hoặc trả thô (Extractor áp lại L1)
    reader.rows_by_table[TABLE] = filter_rows(rows, ext.where) if server_filters else [dict(r) for r in rows]
    reader.open()
    extracted = [row for batch in ext for row in batch]

    assert ext.completed
    assert conn.commit_count == 0 and conn.rollback_count == 0
    # chỉ dòng thỏa L1 được trả
    effective_lsd = lsd if with_grain else None
    assert all(passes_load_start(r.get(GRAIN_COL), effective_lsd) for r in extracted)
    assert ext.rows_extracted == len(extracted)

    non_null = [r[WM_COL] for r in extracted if r[WM_COL] is not None]
    if non_null:
        assert _key(ext.max_value, wm_type) == max(_key(v, wm_type) for v in non_null)
    else:
        assert ext.max_value is None

    if mode == "RANGE":
        assert ext.new_watermark is None
        return

    previous = (
        Watermark(TABLE, WM_COL, bind_text(stored_value), wm_type) if stored_kind == "match" else None
    )
    assert ext.previous == previous
    new = ext.new_watermark
    if not non_null:
        # tập rỗng: giữ watermark cũ
        assert new == previous
        assert not ext.watermark_changed
        return
    assert new is not None
    assert (new.table_name, new.column, new.wm_type) == (TABLE, WM_COL, wm_type)
    max_key = max(_key(v, wm_type) for v in non_null)
    new_key = _key(new.value, wm_type)
    if previous is None:
        assert new_key == max_key
    else:
        prev_key = _key(previous.value, wm_type)
        assert new_key == max(prev_key, max_key)
        assert new_key >= prev_key
        if mode == "INCREMENTAL" and server_filters:
            # nguồn chỉ trả dòng > watermark cũ nên giá trị mới chính là max đã trích xuất
            assert new_key == max_key and max_key > prev_key
