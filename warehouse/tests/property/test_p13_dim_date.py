"""Property 13: Kiểm tra nội dung ``dim_date``.

**Validates: Requirements 6.2, 6.3, 6.4, 6.5, 19.3, 19.4, 25.6**

Bảng gốc dựng từ mô hình đúng (``expected_date_rows()`` của Date_Range 2026-01-01..2035-12-31 cộng
Unknown_Member ``-1``). Mỗi ví dụ áp một tập đột biến ngẫu nhiên rồi xáo thứ tự dòng:

- trên các ngày khác nhau trong Date_Range (mỗi ngày tối đa một đột biến): bỏ ngày, nhân đôi ngày,
  sai một cột trong ``date_key``, ``day_of_week``, ``quarter``, ``is_weekend``, ``day_of_month``,
  ``month``, ``year`` (giá trị sai khác giá trị đúng theo so khớp nghiêm ngặt kiểu: ``True`` khác
  ``1``, ``NULL`` khác mọi giá trị);
- thêm ngày trước 2026-01-01 hoặc sau 2035-12-31 (các ngày khác nhau, dòng đúng của ngày đó);
- dòng ``-1`` có một số cột khác NULL (không đồng thời đặt ``full_date`` và đủ bộ
  ``year, month, day_of_month``, vì khi đó dòng mã hóa một ngày cụ thể chứ không còn là
  Unknown_Member);
- thêm ``k`` dòng ``-1`` là bản sao dòng ``-1`` sau đột biến thuộc tính.

Kiểm tra: ``check_dim_date`` trả rỗng khi và chỉ khi tập đột biến rỗng; mỗi đột biến sinh đúng một
finding (so như multiset) với mã, khóa, ngày, cột, giá trị mong đợi và giá trị quan sát tương ứng;
không có ``ROW_COUNT`` khi đã có finding cấp dòng. Giá trị mong đợi của ``WRONG_ATTRIBUTE`` và dòng
ngoài Date_Range được tính bằng ``datetime`` trong test, độc lập với ``expected_date_row``.
"""

# Feature: dwh-phase2-star-schema, Property 13: Kiểm tra nội dung dim_date

from __future__ import annotations

import random
from collections import Counter
from dataclasses import dataclass, replace
from datetime import date, timedelta

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from dwh_warehouse.calendar_model import (
    UNKNOWN_DATE_ROW,
    CalendarFinding,
    DateRow,
    check_dim_date,
    expected_date_rows,
)

RANGE_START = date(2026, 1, 1)
RANGE_END = date(2035, 12, 31)
DAY_COUNT = (RANGE_END - RANGE_START).days + 1  # 3652

BASE_DATE_ROWS: list[DateRow] = list(expected_date_rows())

WRONG_COLUMNS = ("date_key", "day_of_week", "quarter", "is_weekend", "day_of_month", "month", "year")
UNKNOWN_ATTR_COLUMNS = ("full_date", "day_of_month", "month", "quarter", "year", "day_of_week", "is_weekend")
_PARTS = {"year", "month", "day_of_month"}

_SETTINGS = settings(
    max_examples=100,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)


def _reference_row(d: date) -> DateRow:
    """Dòng đúng của ``d`` tính độc lập với ``calendar_model`` (``weekday()`` 0 = thứ Hai)."""
    wd = d.weekday()
    return DateRow(
        date_key=int(f"{d.year:04d}{d.month:02d}{d.day:02d}"),
        full_date=d,
        day_of_month=d.day,
        month=d.month,
        quarter=(d.month + 2) // 3,
        year=d.year,
        day_of_week=wd + 1,
        is_weekend=wd >= 5,
    )


def _strict_equal(a: object, b: object) -> bool:
    return type(a) is type(b) and a == b


def _norm(v: object) -> object:
    """Giá trị kèm tên kiểu để multiset không gộp ``True`` với ``1``."""
    if isinstance(v, tuple):
        return tuple(_norm(x) for x in v)
    return (type(v).__name__, v)


def _finding_tuple(code: str, key: object, value: object, column: str | None,
                   expected: object, observed: object) -> tuple:
    return (code, _norm(key), _norm(value), column, _norm(expected), _norm(observed))


def _as_tuple(f: CalendarFinding) -> tuple:
    return _finding_tuple(f.code, f.key, f.value, f.column, f.expected, f.observed)


# ---------------------------------------------------------------------------
# Strategy: tập đột biến
# ---------------------------------------------------------------------------

_BOUNDARY_OFFSETS = [0, 1, 58, 59, 789, 790, DAY_COUNT - 2, DAY_COUNT - 1]  # 2028-02-29 = offset 789
_INT_BAD = st.one_of(
    st.integers(-1, 40),
    st.integers(2020, 2040),
    st.integers(-(2**31), 2**31 - 1),
    st.sampled_from([20260101, 20351231, 20280229, 20260230, 99991231]),
    st.none(),
    st.booleans(),
)
_BOOL_BAD = st.one_of(st.booleans(), st.none(), st.integers(0, 1))
_OUT_OF_RANGE_DATES = st.one_of(
    st.dates(max_value=RANGE_START - timedelta(days=1)),
    st.dates(min_value=RANGE_END + timedelta(days=1)),
    st.sampled_from([RANGE_START - timedelta(days=i) for i in (1, 2, 366)]
                    + [RANGE_END + timedelta(days=i) for i in (1, 2, 366)]),
)
_UNKNOWN_VALUE = {
    "full_date": st.dates(),
    "is_weekend": st.booleans(),
}
_UNKNOWN_INT = st.integers(-(2**31), 2**31 - 1)


@dataclass(frozen=True)
class Plan:
    dropped: tuple[date, ...]
    duplicated: tuple[date, ...]
    wrong: tuple[tuple[date, str, object], ...]
    out_of_range: tuple[date, ...]
    unknown_attrs: tuple[tuple[str, object], ...]
    extra_unknown: int

    def is_empty(self) -> bool:
        return not (self.dropped or self.duplicated or self.wrong or self.out_of_range
                    or self.unknown_attrs or self.extra_unknown)


def _unknown_cols_ok(cols: list[str]) -> bool:
    return not ("full_date" in cols and _PARTS <= set(cols))


@st.composite
def plans(draw: st.DrawFn) -> Plan:
    offsets = draw(st.lists(
        st.one_of(st.integers(0, DAY_COUNT - 1), st.sampled_from(_BOUNDARY_OFFSETS)),
        unique=True, max_size=8,
    ))
    dropped, duplicated, wrong = [], [], []
    for off in offsets:
        d = RANGE_START + timedelta(days=off)
        kind = draw(st.sampled_from(("drop", "dup", "wrong")))
        if kind == "drop":
            dropped.append(d)
        elif kind == "dup":
            duplicated.append(d)
        else:
            col = draw(st.sampled_from(WRONG_COLUMNS))
            exp = getattr(_reference_row(d), col)
            base = _BOOL_BAD if col == "is_weekend" else _INT_BAD
            bad = draw(base.filter(lambda v, exp=exp: not _strict_equal(v, exp)))
            wrong.append((d, col, bad))
    out_of_range = draw(st.lists(_OUT_OF_RANGE_DATES, unique=True, max_size=4))
    cols = draw(st.lists(st.sampled_from(UNKNOWN_ATTR_COLUMNS), unique=True, max_size=4).filter(_unknown_cols_ok))
    unknown_attrs = tuple((c, draw(_UNKNOWN_VALUE.get(c, _UNKNOWN_INT))) for c in cols)
    extra_unknown = draw(st.integers(0, 3))
    return Plan(tuple(dropped), tuple(duplicated), tuple(wrong), tuple(out_of_range), unknown_attrs, extra_unknown)


def _apply(plan: Plan) -> list[DateRow]:
    dropped = set(plan.dropped)
    duplicated = set(plan.duplicated)
    wrong = {d: (col, bad) for d, col, bad in plan.wrong}
    unknown_row = replace(UNKNOWN_DATE_ROW, **dict(plan.unknown_attrs))
    rows = [unknown_row]
    for row in BASE_DATE_ROWS:
        d = row.full_date
        if d in dropped:
            continue
        if d in wrong:
            col, bad = wrong[d]
            row = replace(row, **{col: bad})
        rows.append(row)
        if d in duplicated:
            rows.append(row)
    rows.extend(unknown_row for _ in range(plan.extra_unknown))
    rows.extend(_reference_row(d) for d in plan.out_of_range)
    return rows


def _expected_findings(plan: Plan) -> Counter:
    out = Counter()
    for d in plan.dropped:
        out[_finding_tuple("MISSING_DATE", _reference_row(d).date_key, d, None, 1, 0)] += 1
    for d in plan.duplicated:
        out[_finding_tuple("DUPLICATE_DATE", _reference_row(d).date_key, d, None, 1, 2)] += 1
    for d, col, bad in plan.wrong:
        ref = _reference_row(d)
        key = bad if col == "date_key" else ref.date_key
        out[_finding_tuple("WRONG_ATTRIBUTE", key, d, col, getattr(ref, col), bad)] += 1
    for d in plan.out_of_range:
        out[_finding_tuple("OUT_OF_RANGE", _reference_row(d).date_key, d, "full_date",
                           (RANGE_START, RANGE_END), d)] += 1
    for col, value in plan.unknown_attrs:
        out[_finding_tuple("UNKNOWN_ROW", -1, None, col, None, value)] += 1
    for _ in range(plan.extra_unknown):
        out[_finding_tuple("UNKNOWN_ROW", -1, None, None, 1, plan.extra_unknown + 1)] += 1
    return out


@_SETTINGS
@given(plan=plans(), shuffle_seed=st.integers(0, 2**32 - 1))
def test_check_dim_date_one_finding_per_mutation(plan: Plan, shuffle_seed: int) -> None:
    # Mô hình đúng khớp tham chiếu độc lập tại các ngày được đột biến.
    for d in (*plan.dropped, *plan.duplicated, *(w[0] for w in plan.wrong)):
        assert BASE_DATE_ROWS[(d - RANGE_START).days] == _reference_row(d)

    rows = _apply(plan)
    # Seed rút từ hypothesis: xáo ~3.650 dòng bằng st.randoms() làm ví dụ quá lớn để thu gọn.
    random.Random(shuffle_seed).shuffle(rows)
    findings = check_dim_date(rows)

    assert (findings == []) == plan.is_empty()
    assert all(f.code != "ROW_COUNT" for f in findings)
    assert Counter(_as_tuple(f) for f in findings) == _expected_findings(plan)
    mutation_count = (len(plan.dropped) + len(plan.duplicated) + len(plan.wrong) + len(plan.out_of_range)
                      + len(plan.unknown_attrs) + plan.extra_unknown)
    assert len(findings) == mutation_count
