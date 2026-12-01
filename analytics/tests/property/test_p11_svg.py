"""Property 11: SVG hợp lệ và giữ nguyên nhãn.

**Validates: Requirements 12.5**
"""

from __future__ import annotations

import xml.etree.ElementTree as ET

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_analytics.mockup import svg_bars, svg_donut, svg_line, svg_scatter

_SVG_TEXT = "{http://www.w3.org/2000/svg}text"

# Ký tự biên: ký tự đặc biệt của XML, khoảng trắng bị parser chuẩn hóa, ký tự điều khiển,
# surrogate đơn lẻ và noncharacter (không hợp lệ trong XML 1.0), tiếng Việt và ngoài BMP.
_EDGE_CHARS = st.sampled_from(
    ["<", ">", "&", "'", '"', "\r", "\n", "\t", " ", "\x00", "\x01", "\x1f", "\x7f", "\ud800", "\udfff",
     "\ufffe", "\uffff", "\ufffd", "]]>", "&amp;", "Bán", "Mua", "\U0001f600", "\u0300"]
)
_LABEL = st.lists(st.one_of(st.characters(), _EDGE_CHARS), max_size=12).map("".join)
_VALUE = st.one_of(
    st.just(0.0),
    st.floats(min_value=0.0, max_value=1e12, allow_nan=False, allow_infinity=False),
    st.integers(min_value=0, max_value=10**9).map(float),
)


def _xml_valid(ch: str) -> bool:
    cp = ord(ch)
    return (
        cp in (0x9, 0xA, 0xD)
        or 0x20 <= cp <= 0xD7FF
        or 0xE000 <= cp <= 0xFFFD
        or 0x10000 <= cp <= 0x10FFFF
    )


def _expected(label: str) -> str:
    """Nhãn sau khi thay ký tự không biểu diễn được trong XML 1.0 bằng U+FFFD."""
    return "".join(ch if _xml_valid(ch) else "\ufffd" for ch in label)


def _labels(svg: str) -> list[str]:
    root = ET.fromstring(svg)
    return ["".join(el.itertext()) for el in root.iter(_SVG_TEXT) if el.get("class") == "label"]


def _check(svg: str, labels: list[str]) -> None:
    assert _labels(svg) == [_expected(x) for x in labels]


# Feature: dwh-phase4-analytics, Property 11: SVG hợp lệ và giữ nguyên nhãn
@settings(max_examples=100, deadline=None)
@given(
    items=st.lists(st.tuples(_LABEL, _VALUE, _VALUE, _VALUE), max_size=12),
    title=_LABEL,
    series=st.lists(_LABEL, max_size=3),
    all_zero=st.booleans(),
)
def test_svg_parses_and_round_trips_labels(
    items: list[tuple[str, float, float, float]], title: str, series: list[str], all_zero: bool
) -> None:
    if all_zero:
        items = [(label, 0.0, 0.0, 0.0) for label, _, _, _ in items]
    labels = [label for label, _, _, _ in items]

    _check(svg_line([(lb, a) for lb, a, _, _ in items], title=title), labels)
    _check(svg_donut([(lb, a) for lb, a, _, _ in items], title=title), labels)
    _check(svg_bars([(lb, [a, b, c][: max(1, len(series))]) for lb, a, b, c in items], series, title=title),
           labels)
    _check(svg_scatter([(lb, a, b) for lb, a, b, _ in items], title=title, x_label=title, y_label=title), labels)

    # Tiêu đề cũng đi qua escape và giữ nguyên sau khi phân tích.
    root = ET.fromstring(svg_line([], title=title))
    titles = ["".join(el.itertext()) for el in root.iter(_SVG_TEXT) if el.get("class") == "title"]
    assert titles == [_expected(title)]
