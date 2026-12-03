"""Property test cho ``dashboard_model.to_csv`` (design Property 11, Req 10.3, 10.4).

Generator riêng của file: bảng có số cột cố định 1..5 (một cột để phủ trường hợp dòng chỉ có một
ô NULL), tiêu đề là chuỗi và ô dữ liệu lấy từ ``strategies_hd.csv_cells`` (NULL, số hữu hạn, chuỗi
Unicode có ``,``, ``"``, CR, LF, ký tự kích hoạt công thức).

Kỳ vọng độc lập: đọc lại bằng ``csv.reader`` của thư viện chuẩn; ô số so bằng ``Decimal`` với giá
trị làm tròn 6 chữ số nửa xa 0 (như ``toFixed(6)``), ô chuỗi kích hoạt có tiền tố ``'``.
"""

from __future__ import annotations

import csv
import io
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from hypothesis import example, given, settings
from hypothesis import strategies as st

from dwh_analytics.dashboard_model import to_csv
from tests.property.strategies_hd import csv_cells

_BOM = "\ufeff"
_TRIGGERS = ("=", "+", "-", "@", "\t", "\r")
_QUANT = Decimal("0.000001")


@st.composite
def _tables(draw: st.DrawFn) -> tuple[list[str], list[list[Any]]]:
    ncols = draw(st.integers(min_value=1, max_value=5))
    # Tiêu đề luôn là chuỗi: ô không phải chuỗi của ``csv_cells`` đổi thành chuỗi (không lọc bỏ).
    header_cell = csv_cells().map(lambda v: v if isinstance(v, str) else ("" if v is None else repr(v)))
    headers = draw(st.lists(header_cell, min_size=ncols, max_size=ncols))
    rows = draw(st.lists(st.lists(csv_cells(), min_size=ncols, max_size=ncols), max_size=8))
    return headers, rows


def _check_cell(got: str, want: Any) -> None:
    if want is None:
        assert got == "", (got, want)
    elif isinstance(want, str):
        if want.startswith(_TRIGGERS):
            assert got.startswith("'"), (got, want)
            assert got[1:] == want, (got, want)
        else:
            assert got == want, (got, want)
    else:
        expected = Decimal(want).quantize(_QUANT, ROUND_HALF_UP)
        assert Decimal(got) == expected, (got, want)


# Feature: dwh-html-dashboard, Property 11: CSV_Export round-trip và chặn công thức
@settings(max_examples=300, deadline=None)
@given(_tables())
@example((["h"], [[None]]))
@example((["=SUM(A1)"], [["-1"], ["@x"], ["\tA"], ["\rB"], ["+"], [""]]))
@example((["a", "b"], [[0.0078125, 'x"y,\r\nz'], [-0.0000005, None], [None, None]]))
def test_to_csv_round_trip_and_formula_guard(table: tuple[list[str], list[list[Any]]]) -> None:
    """**Validates: Requirements 10.3, 10.4**"""
    headers, rows = table
    text = to_csv(headers, rows)

    assert text.startswith(_BOM)
    assert text.endswith("\r\n")

    parsed = list(csv.reader(io.StringIO(text[len(_BOM):], newline="")))
    expected = [headers] + rows
    assert len(parsed) == len(expected), (parsed, expected)
    for got_row, want_row in zip(parsed, expected):
        assert len(got_row) == len(want_row), (got_row, want_row)
        for got, want in zip(got_row, want_row):
            _check_cell(got, want)
