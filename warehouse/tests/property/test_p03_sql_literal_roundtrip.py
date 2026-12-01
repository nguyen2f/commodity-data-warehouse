"""Property 3: Round trip literal chuỗi SQL (Req 22.5).

Mọi chuỗi (gồm ``'``, ``''``, ``--``, ``/*``, ``;``, xuống dòng, Unicode, NUL, chuỗi rỗng) được render
bằng ``render_string_literal`` rồi chèn vào văn bản SQL có comment, khoảng trắng và token nhiễu ngẫu
nhiên thì ``string_literals`` trả đúng danh sách chuỗi ban đầu theo thứ tự, kèm số dòng bắt đầu.
"""

from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_warehouse.sql_lexer import render_string_literal, string_literals

# Mảnh chuỗi dễ làm lexer nhầm: nháy, comment, dấu chấm phẩy, xuống dòng, backslash (ký tự thường
# trong standard string), dollar, tiền tố E, NUL, Unicode tiếng Việt và ngoài BMP.
_TRICKY_PIECES = [
    "'", "''", "'''", "--", "/*", "*/", "/* /* */", ";", "\n", "\r\n", "\r", "\\", "\\'", "\\n",
    "$$", "$tag$", "E'", "e'", '"', '""', "\x00", "\t", "Không xác định", "\U0001F600", " ",
]

_literal_values = st.lists(
    st.one_of(st.sampled_from(_TRICKY_PIECES), st.text(max_size=6)),
    max_size=6,
).map("".join)

_whitespace = st.sampled_from([" ", "\t", "\n", "\r\n", "\f", "\v", "  \n\n", "\n \t"])

# Comment dòng: phần thân không có "\n", kết thúc bằng "\n" hoặc "\r\n".
_line_comment = st.tuples(
    st.text(alphabet=st.characters(exclude_characters="\n"), max_size=10),
    st.sampled_from(["\n", "\r\n"]),
).map(lambda t: "--" + t[0] + t[1])

# Comment khối lồng nhau: phần chữ không có "/" và "*" để cấu trúc lồng chỉ do generator quyết định.
_block_text = st.text(alphabet=st.characters(exclude_characters="/*"), max_size=8)
_block_comment = st.recursive(
    _block_text.map(lambda t: "/*" + t + "*/"),
    lambda inner: st.tuples(_block_text, st.lists(inner, max_size=3), _block_text).map(
        lambda t: "/*" + t[0] + "".join(t[1]) + t[2] + "*/"
    ),
    max_leaves=6,
)

_separator = st.lists(
    st.one_of(_whitespace, _line_comment, _block_comment), min_size=1, max_size=4
).map("".join)

# Token nhiễu không phải string literal: từ (gồm "E"/"e" đứng riêng trước literal), số, dấu câu,
# tham số "$1", quoted identifier chứa nháy đơn.
_quoted_ident = st.text(min_size=1, max_size=6).map(lambda t: '"' + t.replace('"', '""') + '"')
_noise = st.one_of(
    st.sampled_from(["E", "e", "SELECT", "INSERT", "VALUES", "a$b", ";", ",", "(", ")", "=", "1", "1.5", "$1"]),
    st.from_regex(r"[A-Za-z_][A-Za-z0-9_$]{0,6}", fullmatch=True),
    _quoted_ident,
)


@st.composite
def sql_documents(draw: st.DrawFn) -> tuple[str, list[tuple[int, str]]]:
    """Trả (văn bản SQL, danh sách (dòng, giá trị) mong đợi của literal theo thứ tự)."""
    values = draw(st.lists(_literal_values, max_size=8))
    elements: list[tuple[str, str]] = []
    for value in values:
        elements.extend(("noise", n) for n in draw(st.lists(_noise, max_size=2)))
        elements.append(("lit", value))
    elements.extend(("noise", n) for n in draw(st.lists(_noise, max_size=2)))

    parts: list[str] = []
    expected: list[tuple[int, str]] = []
    if draw(st.booleans()):
        parts.append(draw(_separator))
    for index, (kind, payload) in enumerate(elements):
        if index > 0:
            parts.append(draw(_separator))
        if kind == "lit":
            line = "".join(parts).count("\n") + 1
            expected.append((line, payload))
            parts.append(render_string_literal(payload))
        else:
            parts.append(payload)
    tail = draw(st.sampled_from(["", "\n", "-- cuối file không xuống dòng", "/* cuối */"]))
    if tail and elements:
        parts.append(" " + tail)
    return "".join(parts), expected


# Feature: dwh-phase2-star-schema, Property 3: Round trip literal chuỗi SQL
@settings(max_examples=200, deadline=None)
@given(sql_documents())
def test_p03_string_literals_round_trip(doc: tuple[str, list[tuple[int, str]]]) -> None:
    """**Validates: Requirements 22.5**"""
    sql, expected = doc
    assert string_literals(sql) == expected
