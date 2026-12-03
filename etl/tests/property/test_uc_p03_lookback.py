"""Property 3: Lookback_Bound và kiểm tham số.

Feature: dwh-etl-update-capture, Property 3: Lookback_Bound và kiểm tham số

*Với mọi* thời điểm ``now`` (có hoặc không múi giờ) và mọi giá trị đầu vào,
``validate_lookback_days`` chấp nhận đúng các số nguyên 0..90 (không bool); với N hợp lệ,
``lookback_bound(now, N)`` là ``None`` khi N = 0 và bằng ngày UTC của ``now`` trừ N ngày khi N > 0.

**Validates: Requirements 3.2, 3.3, 3.4**
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from etl_pipeline.capture import MAX_LOOKBACK_DAYS, lookback_bound, validate_lookback_days

# Múi giờ cố định từ -14h đến +14h, bước phút; tránh múi giờ IANA để không phụ thuộc tzdata.
_offsets = st.integers(min_value=-14 * 60, max_value=14 * 60).map(
    lambda m: timezone(timedelta(minutes=m))
)
# Giới hạn năm để phép trừ 90 ngày và đổi múi giờ không tràn khỏi phạm vi date.
_naive_now = st.datetimes(min_value=datetime(1900, 1, 1), max_value=datetime(9000, 12, 31))
_aware_now = st.datetimes(
    min_value=datetime(1900, 1, 1), max_value=datetime(9000, 12, 31), timezones=_offsets
)
_any_now = st.one_of(_naive_now, _aware_now)
_valid_days = st.integers(min_value=0, max_value=MAX_LOOKBACK_DAYS)

# Đầu vào bất kỳ: số nguyên rộng (gồm ngoài khoảng), bool, float, Decimal, chuỗi, None, list.
_any_value = st.one_of(
    st.integers(min_value=-1000, max_value=1000),
    st.booleans(),
    st.floats(allow_nan=True, allow_infinity=True),
    st.decimals(allow_nan=False, allow_infinity=False, places=0, min_value=-200, max_value=200),
    st.text(max_size=4),
    st.none(),
    st.lists(st.integers(min_value=0, max_value=9), max_size=2),
)


def _expected_utc_date(now: datetime) -> date:
    if now.tzinfo is None:
        return now.date()
    return (now - now.utcoffset()).replace(tzinfo=None).date()  # type: ignore[operator]


@settings(max_examples=100, deadline=None)
@given(value=_any_value)
def test_validate_accepts_exactly_int_0_to_90(value: object) -> None:
    accepted = (
        isinstance(value, int)
        and not isinstance(value, bool)
        and 0 <= value <= MAX_LOOKBACK_DAYS
    )
    if accepted:
        assert validate_lookback_days(value) == value
    else:
        with pytest.raises(ValueError):
            validate_lookback_days(value)


@settings(max_examples=100, deadline=None)
@given(now=_any_now, days=_valid_days)
def test_lookback_bound_is_utc_date_minus_days(now: datetime, days: int) -> None:
    result = lookback_bound(now, days)
    if days == 0:
        assert result is None
    else:
        assert isinstance(result, date) and not isinstance(result, datetime)
        assert result == _expected_utc_date(now) - timedelta(days=days)


@settings(max_examples=100, deadline=None)
@given(now=_any_now, days=st.one_of(
    st.integers(max_value=-1), st.integers(min_value=MAX_LOOKBACK_DAYS + 1), st.booleans(),
    st.just(Decimal(7)), st.just("7"), st.just(7.0),
))
def test_lookback_bound_rejects_invalid_days(now: datetime, days: object) -> None:
    with pytest.raises(ValueError):
        lookback_bound(now, days)  # type: ignore[arg-type]
