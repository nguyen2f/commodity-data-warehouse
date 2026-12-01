"""Property 3: Date_Key và Time_Key đúng công thức và đúng nhánh biên.

*Với mọi* ngày/thời điểm hợp lệ trong Date_Range, ``to_date_key`` bằng
``year*10000 + month*100 + day`` và ``to_time_key`` bằng ``hour*10000 + minute*100 + second``, và
tách ngược Date_Key cho lại đúng (năm, tháng, ngày); *với mọi* giá trị ngày là null thì
``date_key_or_unknown`` trả ``-1`` không kèm sự kiện chất lượng; *với mọi* ngày ngoài Date_Range thì
trả ``-1`` kèm đúng một sự kiện ``DATE_OUT_OF_RANGE``.

**Validates: Requirements 8.4, 7.3, 8.5**
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone

from hypothesis import given, settings
from hypothesis import strategies as st

from etl_pipeline.models import DqEvent
from etl_pipeline.transform.cast import (
    DATE_OUT_OF_RANGE,
    DATE_RANGE_END,
    DATE_RANGE_START,
    UNKNOWN_KEY,
    date_key_or_unknown,
    to_date_key,
    to_time_key,
)

_TZ = st.one_of(
    st.none(),
    st.integers(min_value=-14 * 60, max_value=14 * 60).map(
        lambda m: timezone(timedelta(minutes=m))
    ),
)

in_range_dates = st.dates(min_value=DATE_RANGE_START, max_value=DATE_RANGE_END)
out_of_range_dates = st.one_of(
    st.dates(max_value=DATE_RANGE_START - timedelta(days=1)),
    st.dates(min_value=DATE_RANGE_END + timedelta(days=1)),
)
in_range_datetimes = st.datetimes(
    min_value=datetime.combine(DATE_RANGE_START, time.min),
    max_value=datetime.combine(DATE_RANGE_END, time.max),
    timezones=_TZ,
)
times = st.times(timezones=_TZ)


def _split_date_key(key: int) -> tuple[int, int, int]:
    return key // 10000, (key // 100) % 100, key % 100


# ---------------------------------------------------------------------------
# Công thức Date_Key / Time_Key
# ---------------------------------------------------------------------------


@settings(max_examples=200)
@given(d=in_range_dates)
def test_date_key_formula_and_roundtrip(d: date) -> None:
    key = to_date_key(d)
    assert key == d.year * 10000 + d.month * 100 + d.day
    assert _split_date_key(key) == (d.year, d.month, d.day)
    assert date(*_split_date_key(key)) == d


@settings(max_examples=200)
@given(dt=in_range_datetimes)
def test_date_key_of_datetime_uses_own_date_fields(dt: datetime) -> None:
    # datetime (kể cả có tzinfo) lấy ngày theo trường của chính nó, không đổi múi giờ.
    assert to_date_key(dt) == dt.year * 10000 + dt.month * 100 + dt.day
    assert to_date_key(dt) == to_date_key(dt.date())


@settings(max_examples=200)
@given(t=times)
def test_time_key_formula_drops_fraction(t: time) -> None:
    key = to_time_key(t)
    assert key == t.hour * 10000 + t.minute * 100 + t.second
    assert 0 <= key <= 235959
    assert (key // 10000, (key // 100) % 100, key % 100) == (t.hour, t.minute, t.second)
    # Giây lẻ bị bỏ: cùng giây thì cùng Time_Key.
    assert to_time_key(t.replace(microsecond=0)) == key


@settings(max_examples=200)
@given(dt=in_range_datetimes)
def test_time_key_of_datetime_matches_time_part(dt: datetime) -> None:
    assert to_time_key(dt) == dt.hour * 10000 + dt.minute * 100 + dt.second
    assert to_time_key(dt) == to_time_key(dt.timetz())


def test_null_keys_are_none() -> None:
    assert to_date_key(None) is None
    assert to_time_key(None) is None


# ---------------------------------------------------------------------------
# Nhánh biên của date_key_or_unknown
# ---------------------------------------------------------------------------


@settings(max_examples=50)
@given(table=st.text(max_size=20), record_key=st.one_of(st.none(), st.text(max_size=20)))
def test_null_date_gives_unknown_without_event(table: str, record_key: str | None) -> None:
    assert date_key_or_unknown(None, table_name=table, record_key=record_key, column="c") == (
        UNKNOWN_KEY,
        None,
    )


@settings(max_examples=200)
@given(value=st.one_of(in_range_dates, in_range_datetimes))
def test_in_range_gives_key_without_event(value: date | datetime) -> None:
    key, event = date_key_or_unknown(value)
    assert event is None
    assert key == to_date_key(value)
    assert key != UNKNOWN_KEY


@settings(max_examples=200)
@given(
    d=out_of_range_dates,
    as_datetime=st.booleans(),
    table=st.sampled_from(["fact_orders", "fact_trades", "fact_order_events"]),
    record_key=st.one_of(st.none(), st.text(min_size=1, max_size=20)),
)
def test_out_of_range_gives_unknown_with_one_event(
    d: date, as_datetime: bool, table: str, record_key: str | None
) -> None:
    value: date | datetime = datetime.combine(d, time(12, 30, 45, 654321)) if as_datetime else d
    key, event = date_key_or_unknown(value, table_name=table, record_key=record_key, column="txdate")
    assert key == UNKNOWN_KEY
    assert isinstance(event, DqEvent)
    assert event.rule_code == DATE_OUT_OF_RANGE
    assert event.table_name == table
    assert event.record_key == record_key


@settings(max_examples=200)
@given(
    bounds=st.tuples(
        st.dates(min_value=date(2000, 1, 1), max_value=date(2100, 12, 31)),
        st.dates(min_value=date(2000, 1, 1), max_value=date(2100, 12, 31)),
    ).map(sorted),
    d=st.dates(min_value=date(1990, 1, 1), max_value=date(2110, 12, 31)),
)
def test_custom_range_branches(bounds: list[date], d: date) -> None:
    start, end = bounds
    key, event = date_key_or_unknown(d, start, end)
    if start <= d <= end:
        assert (key, event) == (to_date_key(d), None)
    else:
        assert key == UNKNOWN_KEY
        assert event is not None and event.rule_code == DATE_OUT_OF_RANGE


def test_range_boundaries() -> None:
    assert date_key_or_unknown(DATE_RANGE_START) == (20260101, None)
    assert date_key_or_unknown(DATE_RANGE_END) == (20351231, None)
    for d in (DATE_RANGE_START - timedelta(days=1), DATE_RANGE_END + timedelta(days=1)):
        key, event = date_key_or_unknown(d)
        assert key == UNKNOWN_KEY
        assert event is not None and event.rule_code == DATE_OUT_OF_RANGE
