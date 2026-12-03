"""Unit test cho ``etl_pipeline.capture`` (dwh-etl-update-capture, task 3.5).

Ví dụ cụ thể cho Lookback_Bound, kiểm tham số Lookback_Window và Capture_Policy.
Tên bảng/cột là tên tổng hợp dựng lúc chạy, không phải tên nguồn thật.

Requirements: 3.2, 3.3, 3.4, 3.5, 8.1
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from etl_pipeline.capture import (
    DEFAULT_LOOKBACK_DAYS,
    MAX_LOOKBACK_DAYS,
    CapturePolicy,
    capture_policy,
    lookback_bound,
    validate_lookback_days,
)
from etl_pipeline.extract_plan import SourceColumnPlan, TablePlan

PREFIX = "syn_"
SCHEMA = PREFIX + "src"
TS_TYPE = "timestamp without time zone"
ICT = timezone(timedelta(hours=7))


def _col(suffix: str) -> str:
    return PREFIX + "c_" + suffix


def _dim_plan() -> TablePlan:
    """Bảng Dimension mẫu: Watermark_Column là cột cập nhật, không Fact_Grain_Date, không Change_Column."""
    name = PREFIX + "dim_uc"
    return TablePlan(
        logical=name,
        schema=SCHEMA,
        table=name,
        columns=(
            SourceColumnPlan(name=_col("code"), type_sql="character varying(32)"),
            SourceColumnPlan(name=_col("chg"), type_sql=TS_TYPE),
        ),
        watermark_column=_col("chg"),
        watermark_type="TIMESTAMP",
        fact_grain_date=None,
        business_key=(_col("code"),),
    )


def _fact_plan(*, change_column: bool) -> TablePlan:
    name = PREFIX + "fact_uc"
    cols = [
        SourceColumnPlan(name=_col("id"), type_sql="bigint"),
        SourceColumnPlan(name=_col("created"), type_sql=TS_TYPE),
        SourceColumnPlan(name=_col("grain"), type_sql="date"),
    ]
    if change_column:
        cols.append(SourceColumnPlan(name=_col("upd"), type_sql=TS_TYPE))
    return TablePlan(
        logical=name,
        schema=SCHEMA,
        table=name,
        columns=tuple(cols),
        watermark_column=_col("created"),
        watermark_type="TIMESTAMP",
        fact_grain_date=_col("grain"),
        business_key=(_col("id"),),
        change_column=_col("upd") if change_column else None,
    )


# ---------------------------------------------------------------------------
# Lookback_Bound (Req 3.3, 3.4)
# ---------------------------------------------------------------------------


def test_defaults():
    assert DEFAULT_LOOKBACK_DAYS == 7
    assert MAX_LOOKBACK_DAYS == 90


def test_lookback_bound_seven_days_uses_utc_date():
    # 2026-12-02T01:00+07:00 là 2026-12-01T18:00Z → ngày UTC 2026-12-01, trừ 7 → 2026-11-24.
    now = datetime(2026, 12, 2, 1, 0, tzinfo=ICT)
    assert lookback_bound(now, 7) == date(2026, 11, 24)


def test_lookback_bound_zero_disables():
    now = datetime(2026, 12, 2, 1, 0, tzinfo=ICT)
    assert lookback_bound(now, 0) is None


def test_lookback_bound_naive_now_is_utc():
    assert lookback_bound(datetime(2026, 12, 2, 1, 0), 7) == date(2026, 11, 25)


def test_lookback_bound_max_days():
    now = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
    assert lookback_bound(now, 90) == date(2026, 12, 2) - timedelta(days=90)


# ---------------------------------------------------------------------------
# validate_lookback_days (Req 3.2)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", [0, 1, 7, 90])
def test_validate_accepts_range(value):
    assert validate_lookback_days(value) == value


@pytest.mark.parametrize("value", [True, False, -1, 91, "7", 7.0, None])
def test_validate_rejects(value):
    with pytest.raises(ValueError):
        validate_lookback_days(value)


@pytest.mark.parametrize("value", [True, -1, 91, "7"])
def test_lookback_bound_rejects_invalid_days(value):
    with pytest.raises(ValueError):
        lookback_bound(datetime(2026, 12, 2, tzinfo=timezone.utc), value)


@pytest.mark.parametrize("value", [True, -1, 91, "7"])
def test_capture_policy_rejects_invalid_days(value):
    with pytest.raises(ValueError):
        capture_policy(_dim_plan(), value)


# ---------------------------------------------------------------------------
# Capture_Policy (Req 3.5, 8.1)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("days", [0, 7, 90])
def test_dimension_policy_disabled(days):
    policy = capture_policy(_dim_plan(), days)
    assert policy == CapturePolicy(change_column=None, lookback_applies=False)
    assert policy.enabled is False


def test_fact_with_change_column_and_zero_days_still_enabled():
    tp = _fact_plan(change_column=True)
    policy = capture_policy(tp, 0)
    assert policy.change_column == tp.change_column
    assert policy.lookback_applies is False
    assert policy.enabled is True


def test_fact_without_change_column_lookback_only():
    tp = _fact_plan(change_column=False)
    on = capture_policy(tp, 7)
    assert on.change_column is None and on.lookback_applies is True and on.enabled is True
    off = capture_policy(tp, 0)
    assert off.lookback_applies is False and off.enabled is False


def test_fact_with_change_column_and_lookback():
    policy = capture_policy(_fact_plan(change_column=True), DEFAULT_LOOKBACK_DAYS)
    assert policy.change_column is not None
    assert policy.lookback_applies is True
    assert policy.enabled is True
