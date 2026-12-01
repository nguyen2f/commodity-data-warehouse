"""Property test cho ``dwh_discovery.code_values.observed_unmapped``.

Giá trị quan sát không có diễn giải là hiệu tập hợp giữa giá trị quan sát (Q14) và tập
``cdval`` của ``cdname`` khớp: mỗi giá trị đúng một lần, theo thứ tự xuất hiện đầu tiên.
"""

from __future__ import annotations

from hypothesis import example, given, settings
from hypothesis import strategies as st

from dwh_discovery.code_values import observed_unmapped

# Bảng chữ cái nhỏ để giá trị quan sát và cdval hay trùng nhau; thêm chuỗi tự do để phủ Unicode,
# khoảng trắng và giá trị chỉ khác hoa/thường (so khớp phải phân biệt chính xác từng ký tự).
code_value = st.one_of(
    st.text(alphabet="AaBb01 ", max_size=3),
    st.text(max_size=6),
)


def _reference(observed: list[str], mapped: list[str]) -> list[str]:
    known = set(mapped)
    return [v for v in dict.fromkeys(observed) if v not in known]


# Feature: dwh-phase1-database-discovery, Property 16: Giá trị quan sát không có diễn giải là hiệu tập hợp
@settings(max_examples=100, deadline=None)
@given(
    observed=st.lists(code_value, max_size=30),
    mapped=st.lists(code_value, max_size=20),
    as_iterators=st.booleans(),
)
@example(observed=[], mapped=["A"], as_iterators=False)
@example(observed=["A", "B", "A", "C"], mapped=[], as_iterators=False)
@example(observed=["A", "a", "A ", "B"], mapped=["A"], as_iterators=False)
@example(observed=["X", "X"], mapped=["X"], as_iterators=True)
def test_p16_observed_unmapped_is_ordered_set_difference(
    observed: list[str], mapped: list[str], as_iterators: bool
) -> None:
    """**Validates: Requirements 10.3**"""
    obs_in = iter(observed) if as_iterators else list(observed)
    map_in = iter(mapped) if as_iterators else list(mapped)

    result = observed_unmapped(obs_in, map_in)

    assert result == _reference(observed, mapped)
    known = set(mapped)
    # Giá trị có trong allcode không bao giờ xuất hiện.
    assert not (set(result) & known)
    # Mỗi giá trị đúng một lần.
    assert len(result) == len(set(result))
    # Đúng tập hiệu, không thừa không thiếu.
    assert set(result) == set(observed) - known
    # Theo thứ tự xuất hiện đầu tiên trong danh sách quan sát.
    first_pos = [observed.index(v) for v in result]
    assert first_pos == sorted(first_pos)
