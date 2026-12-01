"""Property test cho ``dwh_discovery.pg_array`` (round trip literal mảng một chiều).

Mảng lồng nằm ngoài phạm vi round trip: ``render_pg_array`` chỉ sinh mảng một chiều,
nên generator chỉ sinh phần tử ``str`` hoặc ``None``.
"""

from __future__ import annotations

from hypothesis import example, given, settings
from hypothesis import strategies as st

from dwh_discovery.pg_array import parse_pg_array, render_pg_array

# Ký tự có ý nghĩa đặc biệt trong literal mảng, khoảng trắng theo array_isspace() và Unicode.
SPECIAL_ALPHABET = ',;"\\{} \t\n\r\v\fNnUuLlaz0éđ日'

null_like = st.sampled_from(["NULL", "null", "Null", "nUlL", " NULL", "NULL ", "NULLx", "\\N"])

element_text = st.one_of(
    st.just(""),
    null_like,
    st.text(alphabet=SPECIAL_ALPHABET, max_size=10),
    st.text(max_size=10),
)

elements = st.one_of(st.none(), element_text)


# Feature: dwh-phase1-database-discovery, Property 8: Round trip literal mảng PostgreSQL
@settings(max_examples=100, deadline=None)
@given(xs=st.lists(elements, max_size=12), delimiter=st.sampled_from([",", ";"]))
@example(xs=[], delimiter=",")
@example(xs=[""], delimiter=",")
@example(xs=[None], delimiter=",")
@example(xs=["NULL", None, "null"], delimiter=",")
@example(xs=['a,b', '"', "\\", "{x}", " lead", "trail ", "c d"], delimiter=",")
@example(xs=["a;b", "a,b"], delimiter=";")
def test_p08_pg_array_round_trip(xs: list[str | None], delimiter: str) -> None:
    """**Validates: Requirements 8.4**"""
    text = render_pg_array(xs, delimiter)
    assert text.startswith("{") and text.endswith("}")
    parsed = parse_pg_array(text, delimiter)
    assert parsed == xs
    # None chỉ đến từ NULL không quote; chuỗi "NULL" (mọi kiểu hoa/thường) vẫn là chuỗi.
    assert [v is None for v in parsed] == [v is None for v in xs]
    # Render lại kết quả parse cho đúng literal ban đầu (dạng chuẩn ổn định).
    assert render_pg_array(parsed, delimiter) == text
