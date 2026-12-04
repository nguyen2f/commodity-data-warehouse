"""Property test cho ``dashboard_model.fmt_percent`` (design Property 4, Req 16.4, 8.2).

Đầu vào: ``strategies_ui.num_or_none()`` (``None`` hoặc số hữu hạn trong ``[-1e12, 1e12]``) cộng số
thực bất kỳ có ``|x · 100| < 1e15`` và các điểm hòa của ``toFixed(1)`` qua ``@example``.

Kỳ vọng độc lập: bỏ dấu, ``%``, ``.`` nhóm và đổi ``,`` thành ``.`` phải cho ``Decimal`` bằng
``Decimal(|x · 100|).quantize(0.1, ROUND_HALF_UP)``; dấu theo dấu của ``x · 100`` khi giá trị làm
tròn khác 0; ``None`` -> ``—``.
"""

# Feature: dwh-dashboard-ui, Property 4: Định dạng phần trăm đọc ngược được

from __future__ import annotations

import re
from decimal import ROUND_HALF_UP, Decimal

from hypothesis import example, given, settings
from hypothesis import strategies as st

from dwh_analytics.dashboard_model import fmt_percent
from tests.property.strategies_ui import num_or_none

_LIMIT = 1e15
_QUANT = Decimal("0.1")

# Dấu đầu (trừ "0%"), chữ số nhóm 3 bằng ".", tối đa một "," theo sau đúng một chữ số khác 0, "%" cuối.
_FMT_RE = re.compile(r"^(?:0%|[+-]\d{1,3}(?:\.\d{3})*(?:,[1-9])?%)$")

_inputs = st.one_of(
    num_or_none(),
    st.floats(min_value=-_LIMIT / 100, max_value=_LIMIT / 100, exclude_min=True, exclude_max=True,
              allow_nan=False, allow_infinity=False),
)


@settings(max_examples=300)
@given(x=_inputs)
@example(x=0.00125)
@example(x=0.00375)
@example(x=-0.00125)
@example(x=0.0005)
@example(x=1e12)
@example(x=None)
@example(x=0.0)
@example(x=-0.0)
def test_fmt_percent_round_trip(x: float | None) -> None:
    out = fmt_percent(x)
    if x is None:
        assert out == "—"
        return
    v = x * 100
    if abs(v) >= _LIMIT:  # ngoài miền của property
        return

    assert _FMT_RE.match(out), out

    expected = Decimal(abs(v)).quantize(_QUANT, rounding=ROUND_HALF_UP)
    body = out[:-1]
    sign = ""
    if body[:1] in "+-" and body:
        sign, body = body[0], body[1:]
    parsed = Decimal(body.replace(".", "").replace(",", "."))
    assert parsed == expected, (out, expected)

    if expected == 0:
        assert out == "0%"
    elif v > 0:
        assert sign == "+", out
    else:
        assert v < 0 and sign == "-", out
