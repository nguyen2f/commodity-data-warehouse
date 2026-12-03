"""Property test cho ``dashboard_model.fmt_number``, ``csv_number``, ``round6`` (design Property 12,
Req 10.8, 8.3).

Generator riêng của file: ``strategies_hd.finite_floats`` (``[-1e12, 1e12]``, ≤ 6 chữ số thập phân),
số thực bất kỳ có ``|x| < 1e15`` (giá trị nhị phân tùy ý), điểm hòa chính xác của ``toFixed(6)``
dạng ``n ± c/128`` với ``c`` lẻ (chữ số thập phân thứ 7 là ``5`` trên giá trị nhị phân chính xác),
và số rất nhỏ quanh ``±5e-7`` (kiểm ``-0`` thành ``0``).

Kỳ vọng độc lập: ``Decimal(x).quantize(0.000001, ROUND_HALF_UP)`` theo design, đối chiếu thêm với
phép tính bằng ``Fraction`` (``floor(|x|·1e6 + 1/2)``, nửa xa số 0 trên giá trị chính xác, như
``Number.prototype.toFixed``). NULL và số không hữu hạn: ``fmt_number`` -> ``—``, ``csv_number`` -> ``""``.
"""

# Feature: dwh-html-dashboard, Property 12: Định dạng số kiểu Việt Nam đúng và đọc ngược được

from __future__ import annotations

import math
import re
from decimal import ROUND_HALF_UP, Decimal
from fractions import Fraction

from hypothesis import example, given, settings
from hypothesis import strategies as st

from dwh_analytics.dashboard_model import csv_number, fmt_number, round6
from tests.property.strategies_hd import finite_floats

_LIMIT = 1e15
_QUANT = Decimal("0.000001")

_FMT_RE = re.compile(r"^-?\d{1,3}(?:\.\d{3})*(?:,\d{1,6})?$")
_CSV_RE = re.compile(r"^-?\d+(?:\.\d{1,6})?$")


@st.composite
def _ties(draw: st.DrawFn) -> float:
    """``n ± c/128`` với ``c`` lẻ: biểu diễn nhị phân chính xác, chữ số thập phân thứ 7 là 5."""
    n = draw(st.integers(min_value=0, max_value=10**9))
    c = draw(st.integers(min_value=0, max_value=63).map(lambda k: 2 * k + 1))
    x = n + c / 128
    return -x if draw(st.booleans()) else x


_floats = st.one_of(
    finite_floats(),
    st.floats(min_value=-_LIMIT, max_value=_LIMIT, exclude_min=True, exclude_max=True,
              allow_nan=False, allow_infinity=False),
    _ties(),
    st.floats(min_value=-1e-6, max_value=1e-6, allow_nan=False, allow_infinity=False),
)

_non_numbers = st.sampled_from([None, math.nan, math.inf, -math.inf])


def _expected(x: float) -> Decimal:
    """Giá trị chuẩn hóa của ``toFixed(6)``; ``-0`` thành ``0``."""
    d = Decimal(x).quantize(_QUANT, rounding=ROUND_HALF_UP)
    # Đối chiếu độc lập trên giá trị nhị phân chính xác: nửa xa số 0.
    f = Fraction(x)
    m = math.floor(abs(f) * 10**6 + Fraction(1, 2))
    exact = Decimal(-m if f < 0 else m).scaleb(-6)
    assert d == exact
    return Decimal(0) if d == 0 else d


def _parse_fmt(text: str) -> Decimal:
    return Decimal(text.replace(".", "").replace(",", "."))


@settings(max_examples=100, deadline=None)
@given(x=_floats, other=_non_numbers)
@example(x=0.0078125, other=None)
@example(x=-0.0078125, other=None)
@example(x=0.0234375, other=None)
@example(x=1234567.9921875, other=None)
@example(x=-0.0000004, other=None)
@example(x=-0.0, other=math.nan)
@example(x=0.0000005, other=math.inf)
@example(x=999999.9999995, other=-math.inf)
@example(x=1e15 - 1, other=None)
def test_number_format_vietnamese_and_reversible(x: float, other: float | None) -> None:
    """**Validates: Requirements 10.8, 8.3**"""
    assert math.isfinite(x) and abs(x) < _LIMIT
    want = _expected(x)

    text = fmt_number(x)
    assert _FMT_RE.fullmatch(text), text
    whole, _, frac = text.lstrip("-").partition(",")
    assert not frac.endswith("0"), text
    assert whole == "0" or not whole.startswith("0"), text
    assert text != "-0", text
    got = _parse_fmt(text)
    assert got == want, (x, text, want)
    assert text.startswith("-") == (want < 0), (x, text)

    csv_text = csv_number(x)
    assert _CSV_RE.fullmatch(csv_text), csv_text
    assert csv_text == text.replace(".", "").replace(",", "."), (text, csv_text)
    assert Decimal(csv_text) == want

    assert fmt_number(other) == "—"
    assert csv_number(other) == ""

    r = round6(x)
    assert r == math.floor(x * 1e6 + 0.5) / 1e6
    assert abs(r - x) <= 5e-7 + abs(x) * 1e-15 + 1e-9
