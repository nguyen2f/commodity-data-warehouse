"""Mô hình tham chiếu cho ``dwh.dim_date`` và ``dwh.dim_time`` (Req 6, 7, 19.3–19.5, 25.6).

Mô hình dùng ``datetime`` của Python, độc lập với SQL của ``005_seed_dim_date.sql`` và
``006_seed_dim_time.sql``:

- ``dim_date``: một dòng cho mỗi ngày từ ``DATE_RANGE_START`` (= Load_Start_Date) tới
  ``DATE_RANGE_END``; ``date_key = year*10000 + month*100 + day_of_month``; ``quarter = (month-1)//3 + 1``;
  ``day_of_week`` theo ISO 8601 (1 = thứ Hai, 7 = Chủ nhật); ``is_weekend`` khi ``day_of_week`` là 6, 7.
- ``dim_time``: một dòng cho mỗi giây 0..86399; ``time_key = hour*10000 + minute*100 + second``;
  ``full_time`` chính xác tới giây.
- Unknown_Member: khóa ``-1``, Natural_Key (``full_date``/``full_time``) và mọi thuộc tính ``NULL``.

``check_dim_date``/``check_dim_time`` là hàm thuần. Mỗi sai lệch đơn lẻ (bỏ một ngày/giây, nhân đôi
một dòng, thêm ngày ngoài Date_Range, sai một thuộc tính, dòng ``-1`` có thuộc tính khác ``NULL``,
thêm một dòng ``-1``) sinh đúng một finding:

1. Mỗi dòng được định danh bằng ngày (giây) mà ít nhất hai trong ba cách mã hóa thống nhất:
   khóa (``date_key``/``time_key``), Natural_Key (``full_date``/``full_time``) và bộ thuộc tính
   (``year, month, day_of_month`` / ``hour, minute, second``). Nhờ vậy sai một cột (kể cả khóa
   hoặc Natural_Key) chỉ sinh một ``WRONG_ATTRIBUTE`` cho đúng cột đó.
2. Không có đa số mà khóa bằng ``-1`` thì dòng là ứng viên Unknown_Member. Không có đa số và khóa
   khác ``-1`` thì định danh theo thứ tự ưu tiên Natural_Key, khóa, bộ thuộc tính; không định danh
   được thì báo ``UNKNOWN_ROW``.
3. ``ROW_COUNT`` là lưới an toàn: chỉ báo khi số dòng khác số mong đợi mà không có finding cấp dòng
   nào. Với phân loại ở trên, mọi lệch số dòng đều đã được giải thích bằng finding cấp dòng, nên
   số dòng quan sát được nằm ở ``CheckResult`` (expected/observed) của bước kiểm tra.

So sánh giá trị là so khớp nghiêm ngặt theo kiểu (``True`` khác ``1``, ``datetime`` khác ``date``),
đúng với kiểu psycopg2 trả về cho ``integer``/``smallint``/``boolean``/``date``/``time``.
Finding không chứa dữ liệu nào ngoài dữ liệu lịch do DWH tự sinh.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, fields
from datetime import date, time, timedelta

__all__ = [
    "CalendarFinding",
    "DATE_COLUMNS",
    "DATE_RANGE_END",
    "DATE_RANGE_START",
    "DateRow",
    "EXPECTED_DATE_TABLE_ROWS",
    "EXPECTED_DAY_COUNT",
    "EXPECTED_SECOND_COUNT",
    "EXPECTED_TIME_TABLE_ROWS",
    "TIME_COLUMNS",
    "TimeRow",
    "UNKNOWN_DATE_ROW",
    "UNKNOWN_KEY",
    "UNKNOWN_TIME_ROW",
    "check_dim_date",
    "check_dim_time",
    "date_key_of",
    "expected_date_row",
    "expected_date_rows",
    "expected_time_row",
    "expected_time_rows",
    "time_key_of",
]

DATE_RANGE_START = date(2026, 1, 1)  # = Load_Start_Date (Req 25.6)
DATE_RANGE_END = date(2035, 12, 31)
EXPECTED_DAY_COUNT = 3652  # 10 * 365 + 2 năm nhuận (2028, 2032)
EXPECTED_DATE_TABLE_ROWS = EXPECTED_DAY_COUNT + 1  # + Unknown_Member
EXPECTED_SECOND_COUNT = 86_400
EXPECTED_TIME_TABLE_ROWS = EXPECTED_SECOND_COUNT + 1
UNKNOWN_KEY = -1

assert (DATE_RANGE_END - DATE_RANGE_START).days + 1 == EXPECTED_DAY_COUNT


@dataclass(frozen=True, slots=True)
class DateRow:
    """Một dòng ``dwh.dim_date`` (thứ tự cột như ``002``/``005``)."""

    date_key: int
    full_date: date | None
    day_of_month: int | None
    month: int | None
    quarter: int | None
    year: int | None
    day_of_week: int | None
    is_weekend: bool | None


@dataclass(frozen=True, slots=True)
class TimeRow:
    """Một dòng ``dwh.dim_time`` (thứ tự cột như ``002``/``006``)."""

    time_key: int
    full_time: time | None
    hour: int | None
    minute: int | None
    second: int | None


DATE_COLUMNS: tuple[str, ...] = tuple(f.name for f in fields(DateRow))
TIME_COLUMNS: tuple[str, ...] = tuple(f.name for f in fields(TimeRow))

UNKNOWN_DATE_ROW = DateRow(UNKNOWN_KEY, None, None, None, None, None, None, None)
UNKNOWN_TIME_ROW = TimeRow(UNKNOWN_KEY, None, None, None, None)


@dataclass(frozen=True, slots=True)
class CalendarFinding:
    """Một sai lệch của ``dim_date``/``dim_time``.

    ``code``: ``UNKNOWN_ROW``, ``MISSING_DATE``/``MISSING_TIME``, ``DUPLICATE_DATE``/``DUPLICATE_TIME``,
    ``OUT_OF_RANGE`` (chỉ ``dim_date``), ``WRONG_ATTRIBUTE``, ``ROW_COUNT``.
    ``key``: khóa quan sát được của dòng (khóa mong đợi với ``MISSING_*``).
    ``value``: ngày (``date``) hoặc giờ (``time``) đã định danh của dòng, ``None`` nếu không có.
    ``column``: cột sai lệch (``None`` khi finding nói về cả dòng).
    """

    code: str
    key: int | None
    value: date | time | None
    column: str | None
    expected: object
    observed: object

    def as_detail(self) -> dict:
        """Dạng JSON được (``date``/``time`` → ISO 8601) cho ``CheckResult.details``."""
        return {
            "code": self.code,
            "key": _jsonable(self.key),
            "value": _jsonable(self.value),
            "column": self.column,
            "expected": _jsonable(self.expected),
            "observed": _jsonable(self.observed),
        }


# ---------------------------------------------------------------------------
# Mô hình tham chiếu
# ---------------------------------------------------------------------------


def date_key_of(d: date) -> int:
    return d.year * 10000 + d.month * 100 + d.day


def time_key_of(hour: int, minute: int, second: int) -> int:
    return hour * 10000 + minute * 100 + second


def expected_date_row(d: date) -> DateRow:
    """Dòng ``dim_date`` đúng của ngày ``d`` (không giới hạn trong Date_Range)."""
    if type(d) is not date:
        raise TypeError(f"cần datetime.date, nhận {type(d).__name__}")
    dow = d.isoweekday()
    return DateRow(
        date_key=date_key_of(d),
        full_date=d,
        day_of_month=d.day,
        month=d.month,
        quarter=(d.month - 1) // 3 + 1,
        year=d.year,
        day_of_week=dow,
        is_weekend=dow in (6, 7),
    )


def expected_time_row(second_of_day: int) -> TimeRow:
    """Dòng ``dim_time`` đúng của giây thứ ``second_of_day`` (0..86399) trong ngày."""
    if not _is_int(second_of_day):
        raise TypeError(f"cần int, nhận {type(second_of_day).__name__}")
    if not 0 <= second_of_day < EXPECTED_SECOND_COUNT:
        raise ValueError(f"giây trong ngày phải trong 0..{EXPECTED_SECOND_COUNT - 1}: {second_of_day}")
    hour, rem = divmod(second_of_day, 3600)
    minute, second = divmod(rem, 60)
    return TimeRow(
        time_key=time_key_of(hour, minute, second),
        full_time=time(hour, minute, second),
        hour=hour,
        minute=minute,
        second=second,
    )


def expected_date_rows() -> Iterator[DateRow]:
    """Các dòng ngày của Date_Range theo thứ tự tăng dần (không gồm Unknown_Member)."""
    for offset in range(EXPECTED_DAY_COUNT):
        yield expected_date_row(DATE_RANGE_START + timedelta(days=offset))


def expected_time_rows() -> Iterator[TimeRow]:
    """Các dòng giây 0..86399 theo thứ tự tăng dần (không gồm Unknown_Member)."""
    for s in range(EXPECTED_SECOND_COUNT):
        yield expected_time_row(s)


# ---------------------------------------------------------------------------
# Kiểm tra
# ---------------------------------------------------------------------------


def check_dim_date(rows: Iterable[DateRow]) -> list[CalendarFinding]:
    """So các dòng ``dim_date`` quan sát được với mô hình tham chiếu; rỗng nghĩa là đạt."""
    return _check_calendar(list(rows), _DATE_SPEC)


def check_dim_time(rows: Iterable[TimeRow]) -> list[CalendarFinding]:
    """So các dòng ``dim_time`` quan sát được với mô hình tham chiếu; rỗng nghĩa là đạt."""
    return _check_calendar(list(rows), _TIME_SPEC)


# ---------------------------------------------------------------------------
# Nội bộ
# ---------------------------------------------------------------------------


def _is_int(v: object) -> bool:
    return type(v) is int


def _same(expected: object, observed: object) -> bool:
    if expected is None:
        return observed is None
    return type(expected) is type(observed) and expected == observed


def _jsonable(v: object) -> object:
    if isinstance(v, (date, time)):
        return v.isoformat()
    if isinstance(v, tuple):
        return [_jsonable(x) for x in v]
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    return repr(v)


def _date_from_parts(year: object, month: object, day: object) -> date | None:
    if not (_is_int(year) and _is_int(month) and _is_int(day)):
        return None
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _date_candidates(row: DateRow) -> tuple[date | None, date | None, date | None]:
    """(theo Natural_Key, theo khóa, theo bộ thuộc tính)."""
    by_natural = row.full_date if type(row.full_date) is date else None
    by_key = None
    if _is_int(row.date_key) and row.date_key > 0:
        year, rem = divmod(row.date_key, 10000)
        month, day = divmod(rem, 100)
        by_key = _date_from_parts(year, month, day)
    by_parts = _date_from_parts(row.year, row.month, row.day_of_month)
    return by_natural, by_key, by_parts


def _second_from_parts(hour: object, minute: object, second: object) -> int | None:
    if not (_is_int(hour) and _is_int(minute) and _is_int(second)):
        return None
    if 0 <= hour < 24 and 0 <= minute < 60 and 0 <= second < 60:
        return hour * 3600 + minute * 60 + second
    return None


def _time_candidates(row: TimeRow) -> tuple[int | None, int | None, int | None]:
    """(theo Natural_Key, theo khóa, theo bộ thuộc tính), đơn vị giây trong ngày."""
    ft = row.full_time
    by_natural = None
    if type(ft) is time and ft.tzinfo is None and ft.microsecond == 0:
        by_natural = ft.hour * 3600 + ft.minute * 60 + ft.second
    by_key = None
    if _is_int(row.time_key) and row.time_key >= 0:
        hour, rem = divmod(row.time_key, 10000)
        minute, second = divmod(rem, 100)
        by_key = _second_from_parts(hour, minute, second)
    by_parts = _second_from_parts(row.hour, row.minute, row.second)
    return by_natural, by_key, by_parts


@dataclass(frozen=True)
class _Spec:
    key_column: str
    natural_column: str
    columns: tuple[str, ...]
    expected_table_rows: int
    candidates: Callable[[object], tuple[object, object, object]]
    expected_row: Callable[[object], object]
    domain: Callable[[], Iterable[object]]  # các định danh mong đợi, tăng dần
    in_domain: Callable[[object], bool]
    display: Callable[[object], date | time]  # định danh → giá trị hiển thị
    missing_code: str
    duplicate_code: str


def _seconds_to_time(s: int) -> time:
    hour, rem = divmod(s, 3600)
    minute, second = divmod(rem, 60)
    return time(hour, minute, second)


_DATE_SPEC = _Spec(
    key_column="date_key",
    natural_column="full_date",
    columns=DATE_COLUMNS,
    expected_table_rows=EXPECTED_DATE_TABLE_ROWS,
    candidates=_date_candidates,
    expected_row=expected_date_row,
    domain=lambda: (DATE_RANGE_START + timedelta(days=i) for i in range(EXPECTED_DAY_COUNT)),
    in_domain=lambda d: DATE_RANGE_START <= d <= DATE_RANGE_END,
    display=lambda d: d,
    missing_code="MISSING_DATE",
    duplicate_code="DUPLICATE_DATE",
)

_TIME_SPEC = _Spec(
    key_column="time_key",
    natural_column="full_time",
    columns=TIME_COLUMNS,
    expected_table_rows=EXPECTED_TIME_TABLE_ROWS,
    candidates=_time_candidates,
    expected_row=expected_time_row,
    domain=lambda: range(EXPECTED_SECOND_COUNT),
    in_domain=lambda s: 0 <= s < EXPECTED_SECOND_COUNT,
    display=_seconds_to_time,
    missing_code="MISSING_TIME",
    duplicate_code="DUPLICATE_TIME",
)


def _identify(row: object, spec: _Spec) -> tuple[str, object]:
    """Trả ``("DATED", định danh)``, ``("UNKNOWN", None)`` hoặc ``("UNIDENTIFIED", None)``."""
    by_natural, by_key, by_parts = spec.candidates(row)
    valid = [c for c in (by_natural, by_key, by_parts) if c is not None]
    for c in valid:
        if valid.count(c) >= 2:
            return "DATED", c
    if _is_int(getattr(row, spec.key_column)) and getattr(row, spec.key_column) == UNKNOWN_KEY:
        return "UNKNOWN", None
    if valid:
        return "DATED", valid[0]  # thứ tự ưu tiên: Natural_Key, khóa, bộ thuộc tính
    return "UNIDENTIFIED", None


def _wrong_columns(row: object, expected: object, spec: _Spec) -> list[tuple[str, object, object]]:
    out = []
    for col in spec.columns:
        exp, obs = getattr(expected, col), getattr(row, col)
        if not _same(exp, obs):
            out.append((col, exp, obs))
    return out


def _non_null_columns(row: object, spec: _Spec) -> list[tuple[str, object]]:
    return [(c, getattr(row, c)) for c in spec.columns if c != spec.key_column and getattr(row, c) is not None]


def _check_calendar(rows: list, spec: _Spec) -> list[CalendarFinding]:
    findings: list[CalendarFinding] = []
    unknown: list = []
    out_of_range: list[tuple[object, object]] = []
    groups: dict[object, list] = {}

    for row in rows:
        kind, ident = _identify(row, spec)
        if kind == "UNKNOWN":
            unknown.append(row)
        elif kind == "UNIDENTIFIED":
            findings.append(CalendarFinding(
                "UNKNOWN_ROW", getattr(row, spec.key_column), None, spec.key_column,
                UNKNOWN_KEY, getattr(row, spec.key_column),
            ))
        elif spec.in_domain(ident):
            groups.setdefault(ident, []).append(row)
        else:
            out_of_range.append((ident, row))

    # Unknown_Member: đúng một dòng khóa -1, mọi cột khác NULL.
    if not unknown:
        findings.append(CalendarFinding("UNKNOWN_ROW", UNKNOWN_KEY, None, None, 1, 0))
    else:
        primary = next((r for r in unknown if not _non_null_columns(r, spec)), unknown[0])
        for col, obs in _non_null_columns(primary, spec):
            findings.append(CalendarFinding("UNKNOWN_ROW", UNKNOWN_KEY, None, col, None, obs))
        extra = len(unknown) - 1
        for _ in range(extra):
            findings.append(CalendarFinding("UNKNOWN_ROW", UNKNOWN_KEY, None, None, 1, len(unknown)))

    # Dòng ngoài Date_Range (chỉ dim_date có thể có).
    out_of_range.sort(key=lambda item: item[0])
    for ident, row in out_of_range:
        findings.append(CalendarFinding(
            "OUT_OF_RANGE", getattr(row, spec.key_column), spec.display(ident), spec.natural_column,
            (DATE_RANGE_START, DATE_RANGE_END), spec.display(ident),
        ))

    # Mỗi định danh trong miền: đúng một dòng với mọi thuộc tính đúng.
    for ident in spec.domain():
        found = groups.get(ident)
        expected = spec.expected_row(ident)
        expected_key = getattr(expected, spec.key_column)
        shown = spec.display(ident)
        if not found:
            findings.append(CalendarFinding(spec.missing_code, expected_key, shown, None, 1, 0))
            continue
        primary_idx = next((i for i, r in enumerate(found) if not _wrong_columns(r, expected, spec)), 0)
        primary = found[primary_idx]
        for col, exp, obs in _wrong_columns(primary, expected, spec):
            findings.append(CalendarFinding(
                "WRONG_ATTRIBUTE", getattr(primary, spec.key_column), shown, col, exp, obs,
            ))
        for i, row in enumerate(found):
            if i != primary_idx:
                findings.append(CalendarFinding(
                    spec.duplicate_code, getattr(row, spec.key_column), shown, None, 1, len(found),
                ))

    if not findings and len(rows) != spec.expected_table_rows:
        findings.append(CalendarFinding("ROW_COUNT", None, None, None, spec.expected_table_rows, len(rows)))
    return findings
