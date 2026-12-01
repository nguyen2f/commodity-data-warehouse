"""Property 1: Lọc watermark chỉ lấy dòng mới.

Feature: dwh-phase3-etl, Property 1: Lọc watermark chỉ lấy dòng mới

*Với mọi* tập dòng nguồn có giá trị cột watermark và mọi giá trị watermark đã lưu, tập dòng mà bộ
lọc trích xuất chọn đúng bằng tập dòng có giá trị watermark lớn hơn giá trị watermark đã lưu; khi
chưa có watermark, mọi dòng đều được chọn.

**Validates: Requirements 5.2, 5.3**

Bộ lọc kiểm tra là ``extractor.build_where(...).matches`` / ``filter_rows`` (mô hình tham chiếu của
câu ``WHERE`` trong ``extract_*.sql``) và ``extract_table`` với ``FakeSourceReader``. Oracle độc lập:
mỗi giá trị watermark sinh từ một số nguyên ``n`` (thứ tự của ``n`` là thứ tự của giá trị), nên dòng
được chọn ở ``INCREMENTAL`` là dòng có ``n > w``. Các bất biến đi kèm của bộ lọc cũng được kiểm:

- ``INCREMENTAL``: so sánh nghiêm ngặt ``>``; dòng có watermark null không được chọn.
- ``FULL`` / chưa có watermark: mọi dòng được chọn, gồm dòng có watermark null.
- L1 (Fact_Grain_Date null hoặc ``>=`` Load_Start_Date) chỉ áp dụng cho bảng có Fact_Grain_Date.
- ``RANGE``: Fact lọc theo Fact_Grain_Date với ``start`` nâng lên Load_Start_Date; Dimension lọc
  theo cột watermark; watermark đã lưu bị bỏ qua; ``start > end`` raise ``ValueError``.

Mọi tên schema/bảng/cột là tên tổng hợp (tiền tố ``s_``, ``t_``, ``c_``), không dùng tên nguồn thật.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from etl_pipeline.extract_plan import SourceColumnPlan, TablePlan
from etl_pipeline.extractor import build_where, extract_table, filter_rows
from etl_pipeline.models import Watermark
from etl_pipeline.source_reader import bind_text
from tests.conftest import FakeConnection, FakeSourceReader

WM_COL = "c_wm"
GRAIN_COL = "c_grain"
KEY_COL = "c_key"
NOISE_COL = "c_noise"
OTHER_WM_COL = "c_wm_old"

BASE_TS = datetime(2024, 3, 1, 8, 30, 0)
BASE_DAY = date(2024, 3, 10)

_WM_TYPES = ("TIMESTAMP", "DATE", "NUMERIC")


# ---------------------------------------------------------------------------
# Sinh dữ liệu
# ---------------------------------------------------------------------------


def _ident(prefix: str) -> st.SearchStrategy[str]:
    return st.text(alphabet="abcdefghij", min_size=1, max_size=4).map(lambda s: prefix + s)


def _plan(logical: str, wm_type: str, is_fact: bool) -> TablePlan:
    cols = [KEY_COL, WM_COL, NOISE_COL] + ([GRAIN_COL] if is_fact else [])
    return TablePlan(
        logical=logical,
        schema="s_" + logical,
        table=logical,
        columns=tuple(SourceColumnPlan(name=c, type_sql="text") for c in cols),
        watermark_column=WM_COL,
        watermark_type=wm_type,  # type: ignore[arg-type]
        fact_grain_date=GRAIN_COL if is_fact else None,
        business_key=(KEY_COL,),
    )


@st.composite
def _typed(draw: st.DrawFn, n: int, wm_type: str) -> Any:
    """Giá trị watermark kiểu ``wm_type`` có thứ tự trùng thứ tự của ``n`` (nhiều dạng biểu diễn)."""
    if wm_type == "TIMESTAMP":
        moment = BASE_TS + timedelta(minutes=17 * n)
        if draw(st.booleans()):
            return moment
        tz = timezone(timedelta(hours=draw(st.integers(-12, 14))))
        return moment.replace(tzinfo=timezone.utc).astimezone(tz)  # cùng thời điểm, khác múi giờ
    if wm_type == "DATE":
        return BASE_DAY + timedelta(days=n)
    # NUMERIC: n/100, đôi khi khác scale (n*10/1000) để thử dấu bằng ở biên
    if draw(st.booleans()):
        return Decimal(n).scaleb(-2)
    return Decimal(n * 10).scaleb(-3)


_grain_value = st.one_of(
    st.none(),
    st.integers(-6, 6).map(lambda d: BASE_DAY + timedelta(days=d)),
    st.tuples(st.integers(-6, 6), st.integers(0, 23)).map(
        lambda t: datetime.combine(BASE_DAY + timedelta(days=t[0]), datetime.min.time()) + timedelta(hours=t[1])
    ),
)


def _day(value: Any) -> date:
    return value.date() if isinstance(value, datetime) else value


@st.composite
def _rows(draw: st.DrawFn, wm_type: str, is_fact: bool) -> tuple[list[dict[str, Any]], list[int | None]]:
    """Dòng nguồn và số nguyên ``n`` (hoặc ``None``) tương ứng với cột watermark của từng dòng."""
    ns = draw(st.lists(st.none() | st.integers(0, 30), max_size=25))
    rows: list[dict[str, Any]] = []
    for i, n in enumerate(ns):
        row: dict[str, Any] = {
            KEY_COL: f"k{i}",
            WM_COL: None if n is None else draw(_typed(n, wm_type)),
            NOISE_COL: draw(st.none() | st.integers(-5, 5)),
        }
        if is_fact:
            row[GRAIN_COL] = draw(_grain_value)
        rows.append(row)
    return rows, ns


def _passes_l1(row: dict[str, Any], is_fact: bool, lsd: date | None) -> bool:
    if not is_fact or lsd is None:
        return True
    grain = row.get(GRAIN_COL)
    return grain is None or _day(grain) >= lsd


_lsd = st.none() | st.integers(-4, 4).map(lambda d: BASE_DAY + timedelta(days=d))


@st.composite
def incremental_case(draw: st.DrawFn) -> dict[str, Any]:
    wm_type = draw(st.sampled_from(_WM_TYPES))
    is_fact = draw(st.booleans())
    logical = draw(_ident("t_"))
    rows, ns = draw(_rows(wm_type, is_fact))
    w = draw(st.integers(-2, 32))
    stored_value = draw(_typed(w, wm_type))
    return {
        "tp": _plan(logical, wm_type, is_fact),
        "is_fact": is_fact,
        "rows": rows,
        "ns": ns,
        "w": w,
        "watermark": Watermark(table_name=logical, column=WM_COL, value=bind_text(stored_value), wm_type=wm_type),
        "lsd": draw(_lsd),
    }


# ---------------------------------------------------------------------------
# Property 1: INCREMENTAL chọn đúng dòng có watermark lớn hơn watermark đã lưu
# ---------------------------------------------------------------------------


@settings(max_examples=200, deadline=None)
@given(incremental_case())
def test_p01_incremental_selects_only_newer_rows(case: dict[str, Any]) -> None:
    """Feature: dwh-phase3-etl, Property 1: Lọc watermark chỉ lấy dòng mới."""
    tp, rows, ns, w, lsd = case["tp"], case["rows"], case["ns"], case["w"], case["lsd"]
    spec = build_where(tp, case["watermark"], load_start_date=lsd)

    assert spec.mode == "INCREMENTAL"
    assert spec.params["wm"] == case["watermark"].value
    expected = [
        row for row, n in zip(rows, ns) if n is not None and n > w and _passes_l1(row, case["is_fact"], lsd)
    ]
    assert filter_rows(rows, spec) == expected
    # Dòng có watermark null hoặc bằng watermark đã lưu không bao giờ được chọn.
    for row, n in zip(rows, ns):
        if n is None or n <= w:
            assert not spec.matches(row)
    # L1 chỉ bật cho bảng có Fact_Grain_Date.
    assert spec.load_start_date == (lsd if case["is_fact"] else None)
    assert spec.params["lsd"] == (bind_text(lsd) if case["is_fact"] else None)


# ---------------------------------------------------------------------------
# Property 1: chưa có watermark (hoặc FULL) → mọi dòng, gồm dòng watermark null
# ---------------------------------------------------------------------------


@st.composite
def full_case(draw: st.DrawFn) -> dict[str, Any]:
    case = draw(incremental_case())
    tp = case["tp"]
    how = draw(st.sampled_from(["none", "null_value", "forced_full"]))
    if how == "none":
        watermark, mode = None, None
    elif how == "null_value":
        watermark, mode = Watermark(tp.logical, WM_COL, None, tp.watermark_type), None
    else:
        watermark, mode = case["watermark"], "FULL"
    case.update(watermark=watermark, mode=mode)
    return case


@settings(max_examples=200, deadline=None)
@given(full_case())
def test_p01_without_watermark_selects_all_rows(case: dict[str, Any]) -> None:
    """Feature: dwh-phase3-etl, Property 1: Lọc watermark chỉ lấy dòng mới."""
    tp, rows, lsd, is_fact = case["tp"], case["rows"], case["lsd"], case["is_fact"]
    spec = build_where(tp, case["watermark"], load_start_date=lsd, mode=case["mode"])

    assert spec.mode == "FULL"
    assert "wm" not in spec.params
    assert filter_rows(rows, spec) == [row for row in rows if _passes_l1(row, is_fact, lsd)]
    if not is_fact or lsd is None:
        assert filter_rows(rows, spec) == rows  # gồm cả dòng có watermark null


# ---------------------------------------------------------------------------
# RANGE (backfill): Fact theo Fact_Grain_Date (start nâng lên LSD), Dimension theo cột watermark
# ---------------------------------------------------------------------------


@st.composite
def range_case(draw: st.DrawFn) -> dict[str, Any]:
    is_fact = draw(st.booleans())
    # RANGE của Dimension so theo ngày của cột watermark: chỉ TIMESTAMP/DATE (không múi giờ).
    wm_type = draw(st.sampled_from(_WM_TYPES if is_fact else ("TIMESTAMP", "DATE")))
    logical = draw(_ident("t_"))
    a, b = sorted(draw(st.lists(st.integers(-8, 8), min_size=2, max_size=2)))
    rows: list[dict[str, Any]] = []
    for i in range(draw(st.integers(0, 25))):
        if is_fact:
            wm = None if draw(st.booleans()) else draw(_typed(draw(st.integers(0, 30)), wm_type))
            row = {KEY_COL: f"k{i}", WM_COL: wm, GRAIN_COL: draw(_grain_value)}
        else:
            offset = draw(st.none() | st.integers(-10, 10))
            if offset is None:
                wm = None
            elif wm_type == "DATE":
                wm = BASE_DAY + timedelta(days=offset)
            else:
                wm = datetime.combine(BASE_DAY + timedelta(days=offset), datetime.min.time()) + timedelta(
                    minutes=draw(st.integers(0, 24 * 60 - 1))
                )
            row = {KEY_COL: f"k{i}", WM_COL: wm}
        rows.append(row)
    stored = draw(st.none() | st.integers(-2, 32).map(lambda n: bind_text(BASE_DAY + timedelta(days=n))))
    watermark = None if stored is None else Watermark(logical, WM_COL, stored, "DATE")
    return {
        "tp": _plan(logical, wm_type, is_fact),
        "is_fact": is_fact,
        "rows": rows,
        "start": BASE_DAY + timedelta(days=a),
        "end": BASE_DAY + timedelta(days=b),
        "lsd": draw(_lsd),
        "watermark": watermark if wm_type == "DATE" else None,
    }


@settings(max_examples=200, deadline=None)
@given(range_case())
def test_p01_range_filters_on_grain_or_watermark_and_ignores_stored_watermark(case: dict[str, Any]) -> None:
    """Feature: dwh-phase3-etl, Property 1: Lọc watermark chỉ lấy dòng mới."""
    tp, rows, lsd, is_fact = case["tp"], case["rows"], case["lsd"], case["is_fact"]
    start, end = case["start"], case["end"]
    spec = build_where(tp, case["watermark"], (start, end), load_start_date=lsd)

    assert spec.mode == "RANGE"
    assert "wm" not in spec.params
    effective_start = max(start, lsd) if (is_fact and lsd is not None) else start
    assert spec.params == {"start": bind_text(effective_start), "end": bind_text(end)}
    assert spec.empty_range == (effective_start > end)

    column = GRAIN_COL if is_fact else WM_COL
    expected = [
        row
        for row in rows
        if row.get(column) is not None and effective_start <= _day(row[column]) <= end
    ]
    assert filter_rows(rows, spec) == expected
    if spec.empty_range:
        assert expected == []


@settings(max_examples=100, deadline=None)
@given(
    st.sampled_from(_WM_TYPES),
    st.booleans(),
    st.integers(-8, 8),
    st.integers(1, 10),
)
def test_p01_range_start_after_end_raises(wm_type: str, is_fact: bool, end_offset: int, gap: int) -> None:
    """Feature: dwh-phase3-etl, Property 1: Lọc watermark chỉ lấy dòng mới."""
    tp = _plan("t_range", wm_type, is_fact)
    end = BASE_DAY + timedelta(days=end_offset)
    start = end + timedelta(days=gap)
    with pytest.raises(ValueError):
        build_where(tp, None, (start, end), load_start_date=BASE_DAY)
    reader = FakeSourceReader({tp.logical: []})
    reader.open()
    with pytest.raises(ValueError):
        extract_table(reader, None, tp, "RANGE", date_range=(start, end), load_start_date=BASE_DAY)
    assert reader.fetch_calls == []


# ---------------------------------------------------------------------------
# extract_table với FakeSourceReader: watermark đọc từ etl.etl_watermark, L1 áp dụng lại
# ---------------------------------------------------------------------------


@st.composite
def extract_case(draw: st.DrawFn) -> dict[str, Any]:
    case = draw(incremental_case())
    tp = case["tp"]
    case["stored_state"] = draw(st.sampled_from(["missing", "match", "match", "other_column", "null_value"]))
    case["mode"] = draw(st.sampled_from(["INCREMENTAL", "INCREMENTAL", "FULL"]))
    case["batch_size"] = draw(st.none() | st.integers(1, 6))
    if case["stored_state"] == "missing":
        case["db_rows"] = []
    else:
        column = OTHER_WM_COL if case["stored_state"] == "other_column" else WM_COL
        value = None if case["stored_state"] == "null_value" else case["watermark"].value
        case["db_rows"] = [(tp.logical, column, value, tp.watermark_type)]
    return case


@settings(max_examples=200, deadline=None)
@given(extract_case())
def test_p01_extract_table_uses_stored_watermark_and_reapplies_l1(case: dict[str, Any]) -> None:
    """Feature: dwh-phase3-etl, Property 1: Lọc watermark chỉ lấy dòng mới."""
    tp, rows, ns, w, lsd, is_fact = (case[k] for k in ("tp", "rows", "ns", "w", "lsd", "is_fact"))
    state, mode = case["stored_state"], case["mode"]
    uses_watermark = mode == "INCREMENTAL" and state == "match"

    # Nguồn giả trả dòng đã lọc watermark phía server nhưng chưa lọc L1: Extractor phải tự loại L1.
    if uses_watermark:
        server_rows = [row for row, n in zip(rows, ns) if n is not None and n > w]
    else:
        server_rows = list(rows)
    reader = FakeSourceReader({tp.logical: server_rows})
    reader.open()
    conn = FakeConnection({"etl.etl_watermark": case["db_rows"]})

    ex = extract_table(reader, conn, tp, mode, load_start_date=lsd, batch_size=case["batch_size"])
    assert ex.mode == ("INCREMENTAL" if uses_watermark else "FULL")
    assert ex.stale_watermark == (state == "other_column")
    assert reader.fetch_calls == []  # chưa đọc nguồn trước khi lặp

    out = [row for batch in ex for row in batch]

    expected_all = (
        [row for row, n in zip(rows, ns) if n is not None and n > w] if uses_watermark else list(rows)
    )
    expected = [row for row in expected_all if _passes_l1(row, is_fact, lsd)]
    assert out == expected
    assert out == filter_rows(server_rows, ex.where)
    assert ex.rows_extracted == len(expected)
    assert ex.rows_excluded == len(server_rows) - len(expected)
    assert ex.completed

    assert len(reader.fetch_calls) == 1
    call = reader.fetch_calls[0]
    assert call.table == tp.logical
    assert call.date_range is None
    if uses_watermark:
        assert call.watermark == Watermark(tp.logical, WM_COL, case["watermark"].value, tp.watermark_type)
    else:
        assert call.watermark is None
    # Chỉ một câu SELECT trên etl.etl_watermark, có bind param tên bảng; không commit.
    assert conn.executed_with_params == [
        (conn.executed[0], {"table_name": tp.logical}),
    ]
    assert conn.executed[0].lstrip().upper().startswith("SELECT")
    assert conn.commit_count == 0
