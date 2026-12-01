"""Property test cho ``dwh_discovery.docgen.markdown.md_table`` (bảng Markdown luôn hợp lệ).

Đọc ngược một ô: tách dòng theo ``|``, bỏ đúng một khoảng trắng đệm mỗi bên rồi ``md_unescape``
(không ``strip``, để khoảng trắng đầu/cuối trong dữ liệu được giữ nguyên).
"""

from __future__ import annotations

from hypothesis import example, given, settings
from hypothesis import strategies as st

from dwh_discovery.docgen.markdown import md_escape, md_table, md_unescape

# Ký tự gây vỡ bảng hoặc dễ va chạm với chuỗi escape, cùng mọi ký tự ngắt dòng của splitlines().
SPECIAL_ALPHABET = (
    "|`\\\n\r\t &;#<>br0123456789amptlg"
    "\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"
    "éđ日—"
)
# Chuỗi đã có dạng giống kết quả escape, để kiểm tra không bị unescape nhầm.
ESCAPE_LIKE = ["&amp;", "&lt;", "&gt;", "&#124;", "&#96;", "&#92;", "<br>", "&#13;", "&amp;#124;", "&&", " | "]

cell_text = st.one_of(
    st.sampled_from(ESCAPE_LIKE),
    st.text(alphabet=SPECIAL_ALPHABET, max_size=12),
    st.text(max_size=12),
    st.lists(st.sampled_from(ESCAPE_LIKE + ["|", "`", "\\", "\n", "\r\n", " "]), max_size=5).map("".join),
)

FORBIDDEN_RAW = ("|", "\n", "`", "\\")


def _read_cells(line: str) -> list[str]:
    assert line.startswith("| ") and line.endswith(" |"), line
    parts = line.split("|")
    # Phần tử đầu và cuối là chuỗi rỗng ngoài hai dấu | biên.
    assert parts[0] == "" and parts[-1] == ""
    cells = []
    for raw in parts[1:-1]:
        assert raw.startswith(" ") and raw.endswith(" ") and len(raw) >= 2, repr(raw)
        cells.append(raw[1:-1])
    return cells


@st.composite
def tables(draw):
    ncols = draw(st.integers(min_value=1, max_value=6))
    headers = draw(st.lists(cell_text, min_size=ncols, max_size=ncols))
    rows = draw(st.lists(st.lists(cell_text, min_size=ncols, max_size=ncols), max_size=6))
    return headers, rows


# Feature: dwh-phase1-database-discovery, Property 23: Bảng Markdown luôn hợp lệ
@settings(max_examples=100, deadline=None)
@given(data=tables())
@example(data=(["a"], []))
@example(data=([""], [[""]]))
@example(data=(["a|b", "c`d"], [["x\ny", "\\|"], [" lead", "trail "]]))
@example(data=(["&amp;", "<br>"], [["&#124;", "\r\n\u2028\x85"]]))
def test_p23_md_table_valid(data: tuple[list[str], list[list[str]]]) -> None:
    """**Validates: Requirements 15.3, 15.4, 15.6, 15.7, 16.2, 17.1**"""
    headers, rows = data
    ncols = len(headers)
    out = md_table(headers, rows)

    assert out.endswith("\n")
    lines = out[:-1].split("\n")
    # Không ký tự ngắt dòng nào khác trong dữ liệu làm tách thêm dòng.
    assert out.splitlines() == lines
    assert len(lines) == 2 + len(rows)

    # Dòng phân cách header.
    assert _read_cells(lines[1]) == ["---"] * ncols

    expected = [headers, *rows]
    actual_lines = [lines[0], *lines[2:]]
    for line, want in zip(actual_lines, expected):
        escaped = _read_cells(line)
        # Mọi dòng có số cột bằng số header.
        assert len(escaped) == ncols
        for esc, original in zip(escaped, want):
            assert esc == md_escape(original)
            for ch in FORBIDDEN_RAW:
                assert ch not in esc
            assert len(esc.splitlines()) <= 1
            # Văn bản ô sau khi unescape bằng chuỗi đầu vào.
            assert md_unescape(esc) == original
