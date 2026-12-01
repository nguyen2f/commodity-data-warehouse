"""Unit test cho ``etl_pipeline.transform.cast`` (Req 7.3, 8.2–8.6).

Property 3 (công thức Date_Key/Time_Key trên toàn miền) nằm ở
``tests/property/test_p03_date_key.py``; file này chỉ gồm ví dụ, biên và đối chiếu với Phase 2.
"""

from __future__ import annotations

import importlib
import sys
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

import pytest

from etl_pipeline.models import DqEvent
from etl_pipeline.paths import WAREHOUSE_DIR
from etl_pipeline.transform import cast


def _calendar_model():
    sys.dont_write_bytecode = True
    entry = str(WAREHOUSE_DIR.resolve())
    if entry not in sys.path:
        sys.path.append(entry)
    return importlib.import_module("dwh_warehouse.calendar_model")


# ---------------------------------------------------------------------------
# Date_Key / Time_Key
# ---------------------------------------------------------------------------


def test_constants_match_phase2_calendar_model():
    cm = _calendar_model()
    assert cast.DATE_RANGE_START == cm.DATE_RANGE_START == date(2026, 1, 1)
    assert cast.DATE_RANGE_END == cm.DATE_RANGE_END == date(2035, 12, 31)
    assert cast.UNKNOWN_KEY == cm.UNKNOWN_KEY == -1


def test_date_key_and_time_key_match_phase2_formulas():
    cm = _calendar_model()
    for d in (date(2026, 1, 1), date(2028, 2, 29), date(2035, 12, 31), date(2030, 7, 15)):
        assert cast.to_date_key(d) == cm.date_key_of(d) == cm.expected_date_row(d).date_key
    for s in (0, 1, 59, 3600, 45296, 86399):
        row = cm.expected_time_row(s)
        assert cast.to_time_key(row.full_time) == cm.time_key_of(row.hour, row.minute, row.second)
        assert cast.to_time_key(row.full_time) == row.time_key


def test_to_date_key_examples():
    assert cast.to_date_key(date(2026, 3, 9)) == 20260309
    assert cast.to_date_key(datetime(2027, 12, 31, 23, 59, 59)) == 20271231
    assert cast.to_date_key(None) is None


def test_to_time_key_examples():
    assert cast.to_time_key(time(0, 0, 0)) == 0
    assert cast.to_time_key(time(23, 59, 59)) == 235959
    assert cast.to_time_key(datetime(2026, 5, 1, 9, 5, 7, 999999)) == 90507  # bỏ phần dưới giây
    assert cast.to_time_key(datetime(2026, 5, 1, 9, 5, 7, tzinfo=timezone(timedelta(hours=7)))) == 90507
    assert cast.to_time_key(None) is None


def test_key_functions_reject_wrong_types():
    with pytest.raises(TypeError):
        cast.to_date_key("2026-01-01")
    with pytest.raises(TypeError):
        cast.to_time_key(date(2026, 1, 1))


def test_date_key_or_unknown_null_is_unknown_without_event():
    assert cast.date_key_or_unknown(None) == (-1, None)  # L2a, Req 7.3


@pytest.mark.parametrize(
    "value, expected",
    [
        (date(2026, 1, 1), 20260101),
        (date(2035, 12, 31), 20351231),
        (datetime(2028, 8, 4, 10, 0, 0), 20280804),
    ],
)
def test_date_key_or_unknown_inside_range(value, expected):
    assert cast.date_key_or_unknown(value, date(2026, 1, 1), date(2035, 12, 31)) == (expected, None)


@pytest.mark.parametrize("value", [date(2025, 12, 31), date(2036, 1, 1), datetime(1999, 1, 1, 8, 0)])
def test_date_key_or_unknown_outside_range_logs_event(value):
    key, event = cast.date_key_or_unknown(
        value, table_name="fact_orders", record_key="ORD-1", column="trade_date_key"
    )
    assert key == -1
    assert isinstance(event, DqEvent)
    assert event.rule_code == "DATE_OUT_OF_RANGE"
    assert event.table_name == "fact_orders"
    assert event.record_key == "ORD-1"
    assert _as_date(value).isoformat() in event.message


def test_date_key_or_unknown_respects_custom_bounds():
    lsd, end = date(2026, 6, 1), date(2026, 6, 30)
    assert cast.date_key_or_unknown(date(2026, 6, 1), lsd, end) == (20260601, None)
    key, event = cast.date_key_or_unknown(date(2026, 7, 1), lsd, end)
    assert key == -1 and event is not None and event.rule_code == "DATE_OUT_OF_RANGE"


def _as_date(v):
    return v.date() if isinstance(v, datetime) else v


# ---------------------------------------------------------------------------
# Ép kiểu
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "fn", [cast.cast_numeric, cast.cast_integer, cast.cast_bool, cast.cast_timestamp, cast.cast_date,
           cast.cast_time, cast.cast_text],
)
def test_null_stays_null(fn):
    assert fn(None) is None  # Req 8.3


def test_cast_numeric():
    assert cast.cast_numeric(5) == Decimal(5)
    assert cast.cast_numeric("12.345") == Decimal("12.345")
    assert cast.cast_numeric(0.1) == Decimal("0.1")
    assert cast.cast_numeric(Decimal("1.0000005"), 6) == Decimal("1.000001")  # half-up
    assert cast.cast_numeric(Decimal("-2.5"), 0) == Decimal("-3")  # xa số 0
    assert cast.cast_numeric("   ") is None
    for bad in ("abc", "NaN", "Infinity"):
        with pytest.raises(ValueError):
            cast.cast_numeric(bad)
    with pytest.raises(TypeError):
        cast.cast_numeric(True)


def test_cast_integer():
    assert cast.cast_integer(7) == 7
    assert cast.cast_integer("42") == 42
    assert cast.cast_integer(Decimal("3.000")) == 3
    with pytest.raises(ValueError):
        cast.cast_integer("3.5")
    with pytest.raises(TypeError):
        cast.cast_integer(False)


def test_cast_bool():
    assert cast.cast_bool(True) is True
    assert cast.cast_bool("Y") is True
    assert cast.cast_bool("f") is False
    assert cast.cast_bool(0) is False
    with pytest.raises(ValueError):
        cast.cast_bool("maybe")
    with pytest.raises(ValueError):
        cast.cast_bool(2)


def test_cast_timestamp_and_date_and_time():
    ts = datetime(2026, 4, 6, 8, 30, 15, 123000)
    assert cast.cast_timestamp(ts) is ts
    assert cast.cast_timestamp(date(2026, 4, 6)) == datetime(2026, 4, 6)
    assert cast.cast_timestamp("2026-04-06 08:30:15") == datetime(2026, 4, 6, 8, 30, 15)
    assert cast.cast_date(ts) == date(2026, 4, 6)
    assert cast.cast_date("2026-04-06") == date(2026, 4, 6)
    assert cast.cast_time(ts) == time(8, 30, 15, 123000)
    assert cast.cast_time("08:30:15") == time(8, 30, 15)
    with pytest.raises(ValueError):
        cast.cast_timestamp("not a date")
    with pytest.raises(TypeError):
        cast.cast_timestamp(20260406)


def test_cast_text_keeps_string_price_unchanged():
    # Req 8.6: giá đặt của fact_order_events giữ kiểu chuỗi như nguồn, không chuyển sang số.
    for price in ("1234.50", "  99 ", "MKT", "0001"):
        out = cast.cast_text(price)
        assert out == price and isinstance(out, str)
    assert cast.cast_text(Decimal("1.50")) == "1.50"
    with pytest.raises(TypeError):
        cast.cast_text(b"x")


def test_parse_numeric_scale():
    assert cast.parse_numeric_scale("numeric(20,6)") == 6
    assert cast.parse_numeric_scale("numeric(10,0)") == 0
    assert cast.parse_numeric_scale("numeric(10)") == 0
    assert cast.parse_numeric_scale("numeric") is None
    with pytest.raises(ValueError):
        cast.parse_numeric_scale("integer")


@pytest.mark.parametrize(
    "value, dwh_type, expected",
    [
        ("12.3456789", "numeric(20,6)", Decimal("12.345679")),
        ("15", "numeric(20,0)", Decimal("15")),
        ("9", "bigint", 9),
        ("1", "smallint", 1),
        ("t", "boolean", True),
        ("2026-04-06", "date", date(2026, 4, 6)),
        ("2026-04-06 01:02:03", "timestamp without time zone", datetime(2026, 4, 6, 1, 2, 3)),
        ("01:02:03", "time(0) without time zone", time(1, 2, 3)),
        ("ABC", "character varying(20)", "ABC"),
        (None, "numeric(20,6)", None),
    ],
)
def test_cast_value_dispatch(value, dwh_type, expected):
    assert cast.cast_value(value, dwh_type) == expected


def test_cast_value_unknown_type():
    with pytest.raises(ValueError):
        cast.cast_value("x", "jsonb")
