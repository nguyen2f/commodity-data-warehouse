"""Property 5: Tập dòng CAPTURE là hợp của ba điều kiện và bao tập INCREMENTAL.

# Feature: dwh-etl-update-capture, Property 5: Tập dòng CAPTURE là hợp của ba điều kiện và bao tập INCREMENTAL

*Với mọi* tập dòng nguồn sinh ngẫu nhiên (giá trị null và quanh các mốc), mọi Watermark,
Lookback_Bound (hoặc không), Change_Watermark (hoặc không) và Load_Start_Date, một dòng được
``capture_matches`` chọn khi và chỉ khi nó thỏa L1 và thỏa ít nhất một trong: Watermark_Column >
Watermark, Fact_Grain_Date >= Lookback_Bound, Change_Column > Change_Watermark; mọi dòng mà mô hình
``INCREMENTAL`` chọn với cùng Watermark đều được chọn; khi Lookback_Bound và Change_Watermark đều
vắng, hai tập bằng nhau.

**Validates: Requirements 4.3, 4.7**

Oracle độc lập: mỗi giá trị watermark / Change_Column sinh từ một số nguyên (thứ tự số nguyên là thứ
tự giá trị, nhiều dạng biểu diễn: múi giờ khác nhau, scale Decimal khác nhau), mỗi Fact_Grain_Date
sinh từ độ lệch ngày. Change_Watermark ghi cho cột khác hoặc loại khác, hoặc giá trị null, bị bỏ qua
(Req 5.6). Mô hình ``INCREMENTAL`` là ``extractor.build_where(...).matches`` của Phase 3.

Tên schema/bảng/cột là tên tổng hợp sinh lúc chạy (tiền tố ``s_``, ``t_``, ``c_``).
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from etl_pipeline.capture import capture_matches
from etl_pipeline.extract_plan import SourceColumnPlan, TablePlan
from etl_pipeline.extractor import build_where
from etl_pipeline.models import ChangeWatermark, Watermark
from etl_pipeline.source_reader import bind_text

BASE_TS = datetime(2024, 3, 1, 8, 30, 0)
BASE_DAY = date(2024, 3, 10)

_WM_TYPES = ("TIMESTAMP", "DATE", "NUMERIC")
_TYPE_SQL = {
    "TIMESTAMP": "timestamp without time zone",
    "DATE": "date",
    "NUMERIC": "numeric(18,4)",
}


# ---------------------------------------------------------------------------
# Sinh dữ liệu
# ---------------------------------------------------------------------------


def _ident(prefix: str) -> st.SearchStrategy[str]:
    return st.text(alphabet="abcdefghijklmnop", min_size=1, max_size=5).map(lambda s: prefix + s)


@st.composite
def _typed(draw: st.DrawFn, n: int, kind: str) -> Any:
    """Giá trị loại ``kind`` có thứ tự trùng thứ tự của ``n`` (nhiều dạng biểu diễn)."""
    if kind == "TIMESTAMP":
        moment = BASE_TS + timedelta(minutes=17 * n)
        if draw(st.booleans()):
            return moment
        tz = timezone(timedelta(hours=draw(st.integers(-12, 14))))
        return moment.replace(tzinfo=timezone.utc).astimezone(tz)
    if kind == "DATE":
        return BASE_DAY + timedelta(days=n)
    if draw(st.booleans()):
        return Decimal(n).scaleb(-2)
    return Decimal(n * 10).scaleb(-3)


@st.composite
def _grain(draw: st.DrawFn) -> tuple[Any, int | None]:
    """Fact_Grain_Date (date hoặc timestamp trong ngày) và độ lệch ngày so với BASE_DAY."""
    d = draw(st.none() | st.integers(-6, 6))
    if d is None:
        return None, None
    day = BASE_DAY + timedelta(days=d)
    if draw(st.booleans()):
        return day, d
    return datetime.combine(day, datetime.min.time()) + timedelta(hours=draw(st.integers(0, 23))), d


@st.composite
def capture_case(draw: st.DrawFn) -> dict[str, Any]:
    names = draw(st.lists(_ident("c_"), min_size=5, max_size=5, unique=True))
    key_col, wm_col, grain_col, chg_col, other_col = names
    logical = draw(_ident("t_"))
    wm_type = draw(st.sampled_from(_WM_TYPES))
    is_fact = draw(st.booleans())
    has_change = draw(st.booleans())
    chg_type = draw(st.sampled_from(_WM_TYPES))

    cols = [SourceColumnPlan(name=key_col, type_sql="text"), SourceColumnPlan(name=wm_col, type_sql=_TYPE_SQL[wm_type])]
    if is_fact:
        cols.append(SourceColumnPlan(name=grain_col, type_sql="date"))
    if has_change:
        cols.append(SourceColumnPlan(name=chg_col, type_sql=_TYPE_SQL[chg_type]))
    tp = TablePlan(
        logical=logical,
        schema=draw(_ident("s_")),
        table=logical,
        columns=tuple(cols),
        watermark_column=wm_col,
        watermark_type=wm_type,  # type: ignore[arg-type]
        fact_grain_date=grain_col if is_fact else None,
        business_key=(key_col,),
        change_column=chg_col if has_change else None,
    )

    rows: list[dict[str, Any]] = []
    meta: list[dict[str, Any]] = []
    for i in range(draw(st.integers(0, 25))):
        n = draw(st.none() | st.integers(0, 30))
        row: dict[str, Any] = {key_col: f"k{i}", wm_col: None if n is None else draw(_typed(n, wm_type))}
        g = None
        if is_fact:
            row[grain_col], g = draw(_grain())
        m = None
        if has_change:
            m = draw(st.none() | st.integers(0, 30))
            row[chg_col] = None if m is None else draw(_typed(m, chg_type))
        rows.append(row)
        meta.append({"n": n, "g": g, "m": m})

    w = draw(st.integers(-2, 32))
    wm_text = bind_text(draw(_typed(w, wm_type)))
    watermark: Any = (
        Watermark(table_name=logical, column=wm_col, value=wm_text, wm_type=wm_type)
        if draw(st.booleans())
        else wm_text
    )

    lb_offset = draw(st.none() | st.integers(-7, 7))
    lookback = None if lb_offset is None else BASE_DAY + timedelta(days=lb_offset)

    lsd_offset = draw(st.none() | st.integers(-5, 5))
    lsd = None if lsd_offset is None else BASE_DAY + timedelta(days=lsd_offset)

    # Change_Watermark: vắng, text, đúng cột/loại, cột khác, loại khác, giá trị null.
    c = draw(st.integers(-2, 32))
    c_text = bind_text(draw(_typed(c, chg_type)))
    other_type = draw(st.sampled_from([t for t in _WM_TYPES if t != chg_type]))
    form = draw(st.sampled_from(["none", "text", "match", "match", "other_column", "other_type", "null_value"]))
    if form == "none":
        cw: Any = None
    elif form == "text":
        cw = c_text
    elif form == "match":
        cw = ChangeWatermark(table_name=logical, column=chg_col, value=c_text, change_type=chg_type)
    elif form == "other_column":
        cw = ChangeWatermark(table_name=logical, column=other_col, value=c_text, change_type=chg_type)
    elif form == "other_type":
        cw = ChangeWatermark(table_name=logical, column=chg_col, value=c_text, change_type=other_type)
    else:
        cw = ChangeWatermark(table_name=logical, column=chg_col, value=None, change_type=chg_type)
    cw_usable = has_change and form in ("text", "match")

    return {
        "tp": tp,
        "rows": rows,
        "meta": meta,
        "w": w,
        "wm_text": wm_text,
        "watermark": watermark,
        "lb_offset": lb_offset,
        "lookback": lookback,
        "lsd_offset": lsd_offset,
        "lsd": lsd,
        "c": c,
        "cw": cw,
        "cw_usable": cw_usable,
        "is_fact": is_fact,
    }


def _oracle(case: dict[str, Any], meta: dict[str, Any]) -> bool:
    n, g, m = meta["n"], meta["g"], meta["m"]
    if case["is_fact"] and case["lsd_offset"] is not None and g is not None and g < case["lsd_offset"]:
        return False  # L1
    cond_wm = n is not None and n > case["w"]
    cond_lb = case["is_fact"] and case["lb_offset"] is not None and g is not None and g >= case["lb_offset"]
    cond_chg = case["cw_usable"] and m is not None and m > case["c"]
    return cond_wm or cond_lb or cond_chg


def _matches(case: dict[str, Any], row: dict[str, Any], *, lookback: Any, cw: Any) -> bool:
    return capture_matches(
        row,
        case["tp"],
        watermark=case["watermark"],
        lookback=lookback,
        change_watermark=cw,
        load_start_date=case["lsd"],
    )


# ---------------------------------------------------------------------------
# Property 5
# ---------------------------------------------------------------------------


@settings(max_examples=300, deadline=None)
@given(capture_case())
def test_uc_p05_capture_is_union_of_conditions_and_superset_of_incremental(case: dict[str, Any]) -> None:
    """Feature: dwh-etl-update-capture, Property 5: Tập dòng CAPTURE là hợp của ba điều kiện và bao tập INCREMENTAL."""
    tp, rows = case["tp"], case["rows"]
    incremental = build_where(
        tp,
        Watermark(table_name=tp.logical, column=tp.watermark_column, value=case["wm_text"], wm_type=tp.watermark_type),
        load_start_date=case["lsd"],
    )
    assert incremental.mode == "INCREMENTAL"

    for row, meta in zip(rows, case["meta"]):
        got = _matches(case, row, lookback=case["lookback"], cw=case["cw"])
        # Hợp của ba điều kiện, giao L1.
        assert got == _oracle(case, meta), (row, meta)
        # Bao tập INCREMENTAL với cùng Watermark.
        if incremental.matches(row):
            assert got
        # Lookback_Bound và Change_Watermark đều vắng → bằng INCREMENTAL.
        assert _matches(case, row, lookback=None, cw=None) == incremental.matches(row)


@settings(max_examples=100, deadline=None)
@given(capture_case(), st.sampled_from(["none", "null_value"]))
def test_uc_p05_capture_requires_watermark(case: dict[str, Any], how: str) -> None:
    """Feature: dwh-etl-update-capture, Property 5: CAPTURE chỉ dùng khi đã có Watermark."""
    tp = case["tp"]
    watermark = None if how == "none" else Watermark(tp.logical, tp.watermark_column, None, tp.watermark_type)
    row = case["rows"][0] if case["rows"] else {}
    with pytest.raises(ValueError):
        capture_matches(
            row,
            tp,
            watermark=watermark,
            lookback=case["lookback"],
            change_watermark=case["cw"],
            load_start_date=case["lsd"],
        )
