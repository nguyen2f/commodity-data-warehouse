"""Property test cho ``dashboard_model.nice_ticks`` (design Property 5, Req 16.5, 7.1, 10.1).

Đầu vào ``m`` từ ``strategies_ui.tick_max()`` (``m <= 0`` hoặc ``1e-9 <= m < 1e15``), ``count`` từ 2
đến 10. Kỳ vọng: phần tử đầu ``0``; phần tử thứ ``i`` bằng ``i · step`` với ``step > 0``; phần định trị
``step / 10^⌊log10 step⌋`` thuộc ``{1, 2, 2,5, 5}`` (sai số tương đối ``1e-9``); phần tử cuối ``>= m``;
độ dài từ 2 đến ``count + 2``. ``m <= 0`` -> ``[0, 1]``.
"""

# Feature: dwh-dashboard-ui, Property 5: Vạch trục đẹp phủ giá trị lớn nhất

from __future__ import annotations

import math

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_analytics.dashboard_model import nice_ticks
from tests.property.strategies_ui import tick_max

_NICE = (1.0, 2.0, 2.5, 5.0)
_REL_TOL = 1e-9


def _is_nice(step: float) -> bool:
    """``step = d · 10^k`` với ``d`` thuộc ``_NICE``, sai số tương đối ``1e-9``.

    Định trị gần ``10`` (``step`` nhỏ hơn lũy thừa 10 một chút do sai số nhị phân của ``mag``) được coi
    là ``1`` của bậc kế tiếp.
    """
    e = math.floor(math.log10(step))
    mant = step / (10.0 ** e)
    return any(abs(mant - d) <= _REL_TOL * d for d in (*_NICE, 10.0))


@settings(max_examples=300)
@given(m=tick_max(), count=st.integers(min_value=2, max_value=10))
def test_nice_ticks_cover_max(m: float, count: int) -> None:
    """**Validates: Requirements 16.5, 7.1, 10.1**"""
    ticks = nice_ticks(m, count)

    if m <= 0:
        assert ticks == [0.0, 1.0]
        return

    assert 2 <= len(ticks) <= count + 2, (m, count, ticks)
    assert ticks[0] == 0
    step = ticks[1]
    assert step > 0
    assert math.isfinite(step)
    for i, t in enumerate(ticks):
        assert t == i * step, (m, count, i, t, step)
    assert _is_nice(step), (m, count, step)
    assert ticks[-1] >= m, (m, count, ticks[-1])
