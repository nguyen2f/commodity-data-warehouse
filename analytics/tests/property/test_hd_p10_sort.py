"""Property test cho ``dashboard_model.sort_rows`` (design Property 10, Req 10.1).

Generator riêng của file: bảng dòng có vài cột, mỗi ô trộn số nguyên, số thực hữu hạn, chuỗi
Unicode (gồm ký tự ngoài BMP để phân biệt thứ tự UTF-16 với thứ tự code point) và giá trị được
coi là NULL (``None``, NaN, ±∞, ``bool``). Cột cuối của mỗi dòng là số thứ tự ban đầu, dùng để
kiểm hoán vị và độ ổn định; cột được sắp chọn ngẫu nhiên trong các cột dữ liệu.

Kỳ vọng độc lập: khóa (loại, giá trị) với số trước chuỗi, số theo giá trị, chuỗi theo byte
UTF-16-BE; ``desc`` đảo thứ tự các giá trị khác NULL (chuỗi đứng trước số), NULL luôn cuối theo
thứ tự ban đầu, phần tử bằng khóa giữ thứ tự ban đầu ở cả hai chiều.
"""

from __future__ import annotations

import math
from typing import Any

from hypothesis import example, given, settings
from hypothesis import strategies as st

from dwh_analytics.dashboard_model import sort_rows

_DATA_COLS = 3

# Bảng chữ nhỏ để có nhiều chuỗi trùng và tiền tố chung; gồm ký tự gần ranh giới BMP/ngoài BMP.
_ALPHABET = st.sampled_from(["a", "B", "z", "é", "Đ", "ư", " ", "\ufb01", "\uffff", "\U00010000", "\U0001f600"])

_numbers = st.one_of(
    st.integers(min_value=-5, max_value=5),
    st.integers(min_value=-(10**12), max_value=10**12),
    st.sampled_from([0.0, -0.0, 1.0, -1.5, 2.5, 1e-6]),
    st.floats(min_value=-1e12, max_value=1e12, allow_nan=False, allow_infinity=False),
)
_strings = st.text(alphabet=_ALPHABET, max_size=4)
_nulls = st.sampled_from([None, math.nan, math.inf, -math.inf, True, False])
_cells = st.one_of(_numbers, _strings, _nulls)


@st.composite
def _tables(draw: st.DrawFn) -> tuple[list[list[Any]], int, bool]:
    n = draw(st.integers(min_value=0, max_value=30))
    rows = [[draw(_cells) for _ in range(_DATA_COLS)] + [i] for i in range(n)]
    col = draw(st.integers(min_value=0, max_value=_DATA_COLS - 1))
    desc = draw(st.booleans())
    return rows, col, desc


def _kind(v: Any) -> int:
    if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
        return 0
    if isinstance(v, str):
        return 1
    return 2


def _key(v: Any) -> tuple:
    k = _kind(v)
    if k == 0:
        return (0, v, b"")
    return (1, 0, v.encode("utf-16-be"))


def _expected(rows: list[list[Any]], col: int, desc: bool) -> list[list[Any]]:
    non_null = [r for r in rows if _kind(r[col]) != 2]
    nulls = [r for r in rows if _kind(r[col]) == 2]
    # sorted(reverse=True) của Python vẫn ổn định với khóa bằng nhau.
    return sorted(non_null, key=lambda r: _key(r[col]), reverse=desc) + nulls


# Feature: dwh-html-dashboard, Property 10: Sắp xếp ổn định, NULL cuối, đảo chiều
@settings(max_examples=300, deadline=None)
@given(_tables())
@example(([["\uffff", 0, 0, 0], ["\U00010000", 0, 0, 1]], 0, False))
@example(([[1, 0, 0, 0], [1.0, 0, 0, 1], ["1", 0, 0, 2], [None, 0, 0, 3], [True, 0, 0, 4]], 0, True))
@example(([[math.nan, 0, 0, 0], [-0.0, 0, 0, 1], [0, 0, 0, 2], ["", 0, 0, 3]], 0, True))
def test_sort_rows_stable_nulls_last_reversible(table: tuple[list[list[Any]], int, bool]) -> None:
    """**Validates: Requirements 10.1**"""
    rows, col, desc = table
    out = sort_rows(rows, col, desc)

    # Đầu vào giữ nguyên thứ tự; kết quả là hoán vị của đầu vào (cùng đối tượng dòng).
    assert [r[-1] for r in rows] == list(range(len(rows)))
    assert sorted(r[-1] for r in out) == list(range(len(rows)))
    assert {id(r) for r in out} == {id(r) for r in rows}

    # NULL ở cuối theo thứ tự ban đầu.
    kinds = [_kind(r[col]) for r in out]
    first_null = kinds.index(2) if 2 in kinds else len(kinds)
    assert all(k == 2 for k in kinds[first_null:])
    null_ids = [r[-1] for r in out[first_null:]]
    assert null_ids == sorted(null_ids)

    # Phần khác NULL: đơn điệu theo khóa, bằng khóa thì giữ thứ tự ban đầu.
    head = out[:first_null]
    for a, b in zip(head, head[1:]):
        ka, kb = _key(a[col]), _key(b[col])
        if ka == kb:
            assert a[-1] < b[-1]
        elif desc:
            assert ka > kb
        else:
            assert ka < kb

    # Bằng đúng kỳ vọng độc lập (so theo số thứ tự ban đầu để tránh NaN != NaN).
    assert [r[-1] for r in out] == [r[-1] for r in _expected(rows, col, desc)]
