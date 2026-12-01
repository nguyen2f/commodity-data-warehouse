"""Unit test cho ``dwh_warehouse.calendar_model`` (Req 6.2–6.5, 7.2, 7.3, 19.3–19.5, 25.6)."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, time

import pytest

from dwh_warehouse.calendar_model import (
    DATE_RANGE_END,
    DATE_RANGE_START,
    EXPECTED_DATE_TABLE_ROWS,
    EXPECTED_DAY_COUNT,
    EXPECTED_TIME_TABLE_ROWS,
    UNKNOWN_DATE_ROW,
    UNKNOWN_TIME_ROW,
    DateRow,
    TimeRow,
    check_dim_date,
    check_dim_time,
    expected_date_row,
    expected_date_rows,
    expected_time_row,
    expected_time_rows,
)


@pytest.fixture(scope="module")
def good_dates() -> list[DateRow]:
    return [UNKNOWN_DATE_ROW, *expected_date_rows()]


@pytest.fixture(scope="module")
def good_times() -> list[TimeRow]:
    return [UNKNOWN_TIME_ROW, *expected_time_rows()]


def codes(findings) -> list[tuple[str, str | None]]:
    return [(f.code, f.column) for f in findings]


# --- Mô hình tham chiếu -------------------------------------------------------


def test_range_constants() -> None:
    assert DATE_RANGE_START == date(2026, 1, 1)
    assert DATE_RANGE_END == date(2035, 12, 31)
    assert EXPECTED_DAY_COUNT == 3652
    assert EXPECTED_DATE_TABLE_ROWS == 3653
    assert EXPECTED_TIME_TABLE_ROWS == 86401


def test_expected_date_row_examples() -> None:
    # 2026-01-01 là thứ Năm; 2026-01-03 thứ Bảy; 2026-01-04 Chủ nhật; 2028-02-29 năm nhuận (thứ Ba).
    assert expected_date_row(date(2026, 1, 1)) == DateRow(20260101, date(2026, 1, 1), 1, 1, 1, 2026, 4, False)
    assert expected_date_row(date(2026, 1, 3)).is_weekend is True
    assert expected_date_row(date(2026, 1, 4)).day_of_week == 7
    assert expected_date_row(date(2028, 2, 29)) == DateRow(20280229, date(2028, 2, 29), 29, 2, 1, 2028, 2, False)
    assert expected_date_row(date(2035, 12, 31)).quarter == 4
    assert [expected_date_row(date(2026, m, 1)).quarter for m in (3, 4, 6, 7, 9, 10)] == [1, 2, 2, 3, 3, 4]


def test_expected_date_rows_cover_range() -> None:
    rows = list(expected_date_rows())
    assert len(rows) == EXPECTED_DAY_COUNT
    assert rows[0].full_date == DATE_RANGE_START and rows[-1].full_date == DATE_RANGE_END
    assert len({r.date_key for r in rows}) == EXPECTED_DAY_COUNT


def test_expected_time_row_examples() -> None:
    assert expected_time_row(0) == TimeRow(0, time(0, 0, 0), 0, 0, 0)
    assert expected_time_row(86399) == TimeRow(235959, time(23, 59, 59), 23, 59, 59)
    assert expected_time_row(3600 * 9 + 60 * 5 + 7).time_key == 90507
    with pytest.raises(ValueError):
        expected_time_row(86400)
    with pytest.raises(TypeError):
        expected_time_row(True)


def test_expected_date_row_rejects_datetime() -> None:
    from datetime import datetime

    with pytest.raises(TypeError):
        expected_date_row(datetime(2026, 1, 1))


# --- check_dim_date -----------------------------------------------------------


def test_check_dim_date_passes_on_model(good_dates) -> None:
    assert check_dim_date(good_dates) == []


def test_check_dim_date_missing_and_duplicate(good_dates) -> None:
    rows = list(good_dates)
    removed = rows.pop(10)
    assert codes(check_dim_date(rows)) == [("MISSING_DATE", None)]
    assert check_dim_date(rows)[0].key == removed.date_key

    rows = [*good_dates, good_dates[20]]
    findings = check_dim_date(rows)
    assert codes(findings) == [("DUPLICATE_DATE", None)]
    assert (findings[0].expected, findings[0].observed) == (1, 2)


def test_check_dim_date_out_of_range(good_dates) -> None:
    before = expected_date_row(date(2025, 12, 31))
    after = expected_date_row(date(2036, 1, 1))
    findings = check_dim_date([*good_dates, before, after])
    assert codes(findings) == [("OUT_OF_RANGE", "full_date"), ("OUT_OF_RANGE", "full_date")]
    assert findings[0].value == date(2025, 12, 31)


@pytest.mark.parametrize(
    "column, bad",
    [("date_key", 20260199), ("date_key", 20260106), ("date_key", -1), ("full_date", date(2026, 1, 9)),
     ("day_of_week", 3), ("quarter", 2), ("is_weekend", True), ("is_weekend", 0),
     ("day_of_month", 6), ("month", 2), ("year", 2027)],
)
def test_check_dim_date_single_wrong_attribute(good_dates, column, bad) -> None:
    rows = list(good_dates)
    i = 5  # 2026-01-05, thứ Hai
    rows[i] = replace(rows[i], **{column: bad})
    findings = check_dim_date(rows)
    assert codes(findings) == [("WRONG_ATTRIBUTE", column)]
    f = findings[0]
    assert f.value == date(2026, 1, 5)
    assert f.expected == getattr(good_dates[i], column) and f.observed == bad


def test_check_dim_date_unknown_row(good_dates) -> None:
    rows = list(good_dates)
    rows[0] = replace(UNKNOWN_DATE_ROW, month=1)
    assert codes(check_dim_date(rows)) == [("UNKNOWN_ROW", "month")]

    assert codes(check_dim_date(good_dates[1:])) == [("UNKNOWN_ROW", None)]
    assert codes(check_dim_date([*good_dates, UNKNOWN_DATE_ROW])) == [("UNKNOWN_ROW", None)]


def test_finding_as_detail_is_json_friendly(good_dates) -> None:
    import json

    rows = list(good_dates)
    rows[3] = replace(rows[3], full_date=date(2026, 2, 1))
    detail = check_dim_date(rows)[0].as_detail()
    assert detail["value"] == "2026-01-03"
    json.dumps(detail)


# --- check_dim_time -----------------------------------------------------------


def test_check_dim_time_passes_on_model(good_times) -> None:
    assert check_dim_time(good_times) == []


@pytest.mark.parametrize(
    "column, bad",
    [("time_key", 10101), ("time_key", 999999), ("full_time", time(1, 2, 4)),
     ("full_time", time(1, 2, 3, 500)), ("hour", 2), ("minute", 0), ("second", 59)],
)
def test_check_dim_time_single_wrong_attribute(good_times, column, bad) -> None:
    rows = list(good_times)
    i = 1 + 3600 + 120 + 3  # 01:02:03
    rows[i] = replace(rows[i], **{column: bad})
    findings = check_dim_time(rows)
    assert codes(findings) == [("WRONG_ATTRIBUTE", column)]
    assert findings[0].value == time(1, 2, 3)


def test_check_dim_time_missing_duplicate_unknown(good_times) -> None:
    rows = list(good_times)
    del rows[100]
    assert codes(check_dim_time(rows)) == [("MISSING_TIME", None)]
    assert codes(check_dim_time([*good_times, good_times[7]])) == [("DUPLICATE_TIME", None)]
    rows = list(good_times)
    rows[0] = replace(UNKNOWN_TIME_ROW, full_time=time(0, 0, 0))
    assert codes(check_dim_time(rows)) == [("UNKNOWN_ROW", "full_time")]
