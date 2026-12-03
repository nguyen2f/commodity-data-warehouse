"""Property 9: Tìm thành viên lọc đúng và không đổi hạng.

**Validates: Requirements 7.7**
"""
from __future__ import annotations

from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_analytics.dashboard_model import Range, member_rows
from tests.property.strategies_hd import dashboard_data, search_alphabet, search_text

_SPACES = st.text(alphabet=" ", max_size=2)


@st.composite
def _ranges(draw: st.DrawFn, data: dict[str, Any]) -> Range:
    """Range "tất cả" (gồm ``-1``) hoặc ``[lo, hi]`` lấy từ ngày có trong ``member_days``."""
    keys = sorted({r[0] for r in data["member_days"] if r[0] != -1})
    if not keys or draw(st.booleans()):
        return Range(None, None, True)
    lo, hi = sorted((draw(st.sampled_from(keys)), draw(st.sampled_from(keys))))
    return Range(lo, hi, False)


@st.composite
def _needles(draw: st.DrawFn, data: dict[str, Any]) -> str:
    """Chuỗi tìm: ngẫu nhiên trên ``search_alphabet``, hoặc chuỗi con của mã/tên đã đổi hoa thường và đệm khoảng trắng."""
    texts = [t for m in data["members"] for t in (m[0], m[1]) if t]
    if not texts or draw(st.booleans()):
        return draw(search_text())
    src = draw(st.sampled_from(texts))
    i = draw(st.integers(min_value=0, max_value=len(src)))
    j = draw(st.integers(min_value=i, max_value=len(src)))
    part = src[i:j]
    if all(ch in search_alphabet for ch in part):
        part = draw(st.sampled_from((part, part.upper(), part.lower(), part.swapcase())))
    return draw(_SPACES) + part + draw(_SPACES)


@st.composite
def _cases(draw: st.DrawFn) -> tuple[dict[str, Any], Range, str]:
    data = draw(dashboard_data())
    return data, draw(_ranges(data)), draw(_needles(data))


def _expected_match(code: str | None, name: str | None, needle: str) -> bool:
    n = needle.strip().lower()
    return n == "" or n in (code or "").lower() or n in (name or "").lower()


# Feature: dwh-html-dashboard, Property 9: Tìm thành viên lọc đúng và không đổi hạng
@settings(max_examples=100, deadline=None)
@given(_cases())
def test_search_filters_without_changing_rank(case: tuple[dict[str, Any], Range, str]) -> None:
    data, r, needle = case
    members = data["members"]
    full = member_rows(data["member_days"], members, r, "")
    found = member_rows(data["member_days"], members, r, needle)

    expected = [row for row in full if _expected_match(members[row["idx"]][0], members[row["idx"]][1], needle)]
    # Giữ đúng các dòng khớp, cùng thứ tự; mỗi dòng giữ nguyên hạng, thị phần và số đo.
    assert found == expected
    if needle.strip() == "":
        assert found == full
