"""Property 4: Capture_Policy và chọn chế độ.

# Feature: dwh-etl-update-capture, Property 4: Capture_Policy và chọn chế độ

*Với mọi* TablePlan (có/không Change_Column, có/không Fact_Grain_Date), mọi N hợp lệ, mọi Watermark
(có/không) và mọi khoảng backfill (có/không): ``capture_policy`` bật khi và chỉ khi có Change_Column
hoặc (có Fact_Grain_Date và N > 0); ``choose_mode`` trả ``RANGE`` khi có khoảng ngày, ``FULL`` khi
chưa có Watermark, ``CAPTURE`` khi có Watermark và policy bật, ``INCREMENTAL`` khi có Watermark và
policy tắt.

**Validates: Requirements 3.5, 4.1, 4.2, 8.1**

Tên schema/bảng/cột là tên tổng hợp sinh lúc chạy (tiền tố ``s_``, ``t_``, ``c_``). "Chưa có
Watermark" gồm ``None`` và ``Watermark`` có ``value`` null.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from etl_pipeline.capture import MAX_LOOKBACK_DAYS, CapturePolicy, capture_policy
from etl_pipeline.extract_plan import SourceColumnPlan, TablePlan
from etl_pipeline.models import Watermark
from etl_pipeline.source_reader import DateRange, choose_mode

_TYPE_SQL = {
    "TIMESTAMP": "timestamp without time zone",
    "DATE": "date",
    "NUMERIC": "numeric(18,4)",
}


def _ident(prefix: str) -> st.SearchStrategy[str]:
    return st.text(alphabet="abcdefghijklmnop", min_size=1, max_size=6).map(lambda s: prefix + s)


@st.composite
def _table_plans(draw: st.DrawFn) -> TablePlan:
    wm_type = draw(st.sampled_from(sorted(_TYPE_SQL)))
    wm_col = "c_wm_" + draw(_ident(""))
    bk_col = "c_bk_" + draw(_ident(""))
    columns = [SourceColumnPlan(wm_col, _TYPE_SQL[wm_type]), SourceColumnPlan(bk_col, "bigint")]
    grain = None
    if draw(st.booleans()):
        grain = "c_gr_" + draw(_ident(""))
        columns.append(SourceColumnPlan(grain, "date"))
    change = None
    if draw(st.booleans()):
        change = "c_ch_" + draw(_ident(""))
        columns.append(SourceColumnPlan(change, "timestamp without time zone"))
    return TablePlan(
        logical=draw(_ident("t_")),
        schema=draw(_ident("s_")),
        table=draw(_ident("t_")),
        columns=tuple(columns),
        watermark_column=wm_col,
        watermark_type=wm_type,  # type: ignore[arg-type]
        fact_grain_date=grain,
        business_key=(bk_col,),
        change_column=change,
    )


_days = st.integers(min_value=0, max_value=MAX_LOOKBACK_DAYS)

# Có Watermark: Watermark có value, hoặc giá trị thô (chuỗi/ngày/số) như caller Phase 3 truyền.
_present_wm = st.one_of(
    st.builds(
        Watermark,
        table_name=_ident("t_"),
        column=_ident("c_"),
        value=st.text(alphabet="0123456789-:T .", min_size=1, max_size=20),
        wm_type=st.sampled_from(sorted(_TYPE_SQL)),
    ),
    st.dates().map(lambda d: d.isoformat()),
    st.dates(),
    st.integers(min_value=0, max_value=10**9),
)
_absent_wm = st.one_of(
    st.none(),
    st.builds(
        Watermark,
        table_name=_ident("t_"),
        column=_ident("c_"),
        value=st.none(),
        wm_type=st.sampled_from(sorted(_TYPE_SQL)),
    ),
)


@st.composite
def _date_ranges(draw: st.DrawFn) -> Any:
    start = draw(st.dates(min_value=date(2000, 1, 1), max_value=date(2100, 1, 1)))
    end = start + timedelta(days=draw(st.integers(min_value=0, max_value=3650)))
    return draw(st.sampled_from([DateRange(start, end), (start, end)]))


@settings(max_examples=100, deadline=None)
@given(tp=_table_plans(), days=_days)
def test_capture_policy_enabled_iff_change_column_or_lookback(tp: TablePlan, days: int) -> None:
    policy = capture_policy(tp, days)
    assert isinstance(policy, CapturePolicy)
    assert policy.change_column == tp.change_column
    assert policy.lookback_applies == (tp.fact_grain_date is not None and days > 0)
    assert policy.enabled == (
        tp.change_column is not None or (tp.fact_grain_date is not None and days > 0)
    )


@settings(max_examples=100, deadline=None)
@given(
    tp=_table_plans(),
    days=_days,
    has_wm=st.booleans(),
    data=st.data(),
    date_range=st.none() | _date_ranges(),
)
def test_choose_mode_follows_policy(
    tp: TablePlan, days: int, has_wm: bool, data: st.DataObject, date_range: Any
) -> None:
    watermark = data.draw(_present_wm if has_wm else _absent_wm)
    policy = capture_policy(tp, days)
    mode = choose_mode(watermark, date_range, policy)

    if date_range is not None:
        expected = "RANGE"
    elif not has_wm:
        expected = "FULL"
    elif policy.enabled:
        expected = "CAPTURE"
    else:
        expected = "INCREMENTAL"
    assert mode == expected

    # Không truyền policy: kết quả như Phase 3 (không bao giờ CAPTURE).
    legacy = choose_mode(watermark, date_range)
    assert legacy == ("INCREMENTAL" if expected == "CAPTURE" else expected)
