"""Property 14: Kiểm tra nội dung ``dim_time``.

**Validates: Requirements 7.2, 7.3, 19.5**

Dựng tập dòng đúng từ mô hình tham chiếu (dòng ``-1`` + 86.400 giây) một lần khi import, rồi mỗi
ví dụ áp một tập đột biến ngẫu nhiên lên bản sao:

- đột biến trên giây (mỗi giây tối đa một đột biến): bỏ giây, nhân đôi, sai ``time_key``,
  ``full_time``, ``hour``, ``minute`` hoặc ``second`` (giá trị sai gồm cả khác kiểu: ``None``,
  ``bool``, ``time`` có microsecond);
- tối đa một đột biến trên Unknown_Member: bỏ dòng ``-1``, nhân đôi dòng ``-1``, hoặc gán giá trị
  khác ``NULL`` cho một cột thuộc tính của dòng ``-1``;
- xoay vòng thứ tự dòng (``check_dim_time`` không phụ thuộc thứ tự).

Kiểm tra: ``check_dim_time`` đạt khi và chỉ khi tập đột biến rỗng, và tập finding đúng bằng một
finding cho mỗi đột biến (mã, khóa, giá trị, cột, expected, observed); không có ``ROW_COUNT`` khi
đã có finding cấp dòng. Hàm thuần, không I/O.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import replace
from datetime import time

from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from dwh_warehouse.calendar_model import (
    EXPECTED_SECOND_COUNT,
    EXPECTED_TIME_TABLE_ROWS,
    UNKNOWN_KEY,
    UNKNOWN_TIME_ROW,
    CalendarFinding,
    TimeRow,
    check_dim_time,
    expected_time_rows,
)

# Dựng một lần: vị trí 0 là Unknown_Member, vị trí 1 + s là giây s.
BASE_ROWS: tuple[TimeRow, ...] = (UNKNOWN_TIME_ROW, *expected_time_rows())
assert len(BASE_ROWS) == EXPECTED_TIME_TABLE_ROWS

_SETTINGS = settings(
    max_examples=60,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)

ATTRIBUTE_COLUMNS = ("time_key", "full_time", "hour", "minute", "second")
SECOND_KINDS = ("drop", "dup", *ATTRIBUTE_COLUMNS)
UNKNOWN_ATTRIBUTE_COLUMNS = ("full_time", "hour", "minute", "second")


def _same(expected: object, observed: object) -> bool:
    if expected is None:
        return observed is None
    return type(expected) is type(observed) and expected == observed


def _value_strategy(column: str) -> st.SearchStrategy[object]:
    """Giá trị tùy ý (có thể đúng, sai, khác kiểu) cho một cột của ``dim_time``."""
    if column == "time_key":
        return st.one_of(st.integers(min_value=-2, max_value=999_999), st.none())
    if column == "full_time":
        return st.one_of(st.times(), st.none())
    return st.one_of(st.integers(min_value=-5, max_value=100), st.booleans(), st.none())


def _second_to_time(s: int) -> time:
    hour, rem = divmod(s, 3600)
    minute, second = divmod(rem, 60)
    return time(hour, minute, second)


@st.composite
def mutation_sets(draw: st.DrawFn) -> tuple[list[tuple], tuple | None, int]:
    """(đột biến giây, đột biến Unknown_Member hoặc None, độ xoay thứ tự)."""
    seconds = draw(st.lists(st.integers(0, EXPECTED_SECOND_COUNT - 1), unique=True, max_size=8))
    second_mutations: list[tuple] = []
    for s in seconds:
        kind = draw(st.sampled_from(SECOND_KINDS))
        if kind in ("drop", "dup"):
            second_mutations.append((s, kind, None))
            continue
        expected = getattr(BASE_ROWS[1 + s], kind)
        bad = draw(_value_strategy(kind).filter(lambda v, e=expected: not _same(e, v)))
        second_mutations.append((s, kind, bad))

    unknown_kind = draw(st.sampled_from((None, "drop", "dup", "attr")))
    unknown_mutation: tuple | None = None
    if unknown_kind in ("drop", "dup"):
        unknown_mutation = (unknown_kind, None, None)
    elif unknown_kind == "attr":
        column = draw(st.sampled_from(UNKNOWN_ATTRIBUTE_COLUMNS))
        value = draw(_value_strategy(column).filter(lambda v: v is not None))
        unknown_mutation = ("attr", column, value)

    rotation = draw(st.integers(0, EXPECTED_TIME_TABLE_ROWS - 1))
    return second_mutations, unknown_mutation, rotation


def _apply(second_mutations: list[tuple], unknown_mutation: tuple | None, rotation: int) -> list[TimeRow]:
    rows = list(BASE_ROWS)
    drops: list[int] = []
    extra: list[TimeRow] = []
    for s, kind, bad in second_mutations:
        i = 1 + s
        if kind == "drop":
            drops.append(i)
        elif kind == "dup":
            extra.append(BASE_ROWS[i])
        else:
            rows[i] = replace(rows[i], **{kind: bad})
    if unknown_mutation is not None:
        kind, column, value = unknown_mutation
        if kind == "drop":
            drops.append(0)
        elif kind == "dup":
            extra.append(UNKNOWN_TIME_ROW)
        else:
            rows[0] = replace(UNKNOWN_TIME_ROW, **{column: value})
    for i in sorted(drops, reverse=True):
        del rows[i]
    rows.extend(extra)
    if rows:
        k = rotation % len(rows)
        rows = rows[k:] + rows[:k]
    return rows


def _expected_findings(second_mutations: list[tuple], unknown_mutation: tuple | None) -> list[tuple]:
    out: list[tuple] = []
    for s, kind, bad in second_mutations:
        good = BASE_ROWS[1 + s]
        shown = _second_to_time(s)
        if kind == "drop":
            out.append(("MISSING_TIME", good.time_key, shown, None, 1, 0))
        elif kind == "dup":
            out.append(("DUPLICATE_TIME", good.time_key, shown, None, 1, 2))
        else:
            key = bad if kind == "time_key" else good.time_key
            out.append(("WRONG_ATTRIBUTE", key, shown, kind, getattr(good, kind), bad))
    if unknown_mutation is not None:
        kind, column, value = unknown_mutation
        if kind == "drop":
            out.append(("UNKNOWN_ROW", UNKNOWN_KEY, None, None, 1, 0))
        elif kind == "dup":
            out.append(("UNKNOWN_ROW", UNKNOWN_KEY, None, None, 1, 2))
        else:
            out.append(("UNKNOWN_ROW", UNKNOWN_KEY, None, column, None, value))
    return out


def _signature(t: tuple) -> tuple[str, ...]:
    """So khớp nghiêm ngặt theo kiểu: ``repr`` phân biệt ``True``/``1``, ``None``/giá trị."""
    return tuple(repr(x) for x in t)


def _as_tuple(f: CalendarFinding) -> tuple:
    return (f.code, f.key, f.value, f.column, f.expected, f.observed)


@_SETTINGS
@given(mutation_sets())
@example(([], None, 0))  # tập đột biến rỗng: mô hình đúng phải đạt
@example(([(0, "drop", None), (EXPECTED_SECOND_COUNT - 1, "dup", None)], ("drop", None, None), 0))
def test_check_dim_time_one_finding_per_mutation(case: tuple[list[tuple], tuple | None, int]) -> None:
    second_mutations, unknown_mutation, rotation = case
    rows = _apply(second_mutations, unknown_mutation, rotation)

    findings = check_dim_time(rows)

    mutation_count = len(second_mutations) + (unknown_mutation is not None)
    assert (findings == []) == (mutation_count == 0)
    assert len(findings) == mutation_count
    assert all(f.code != "ROW_COUNT" for f in findings)
    observed = Counter(_signature(_as_tuple(f)) for f in findings)
    expected = Counter(_signature(t) for t in _expected_findings(second_mutations, unknown_mutation))
    assert observed == expected
    # Đầu vào gốc không bị thay đổi.
    assert BASE_ROWS[0] == UNKNOWN_TIME_ROW and len(BASE_ROWS) == EXPECTED_TIME_TABLE_ROWS
