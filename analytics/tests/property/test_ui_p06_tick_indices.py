"""Property test cho ``dashboard_model.tick_indices`` (design Property 6, Req 16.6, 7.2).

Đầu vào ``n`` từ 0 đến 5000 (gồm biên 0, 1, 2, 11, 12, 13, 5000) và ``k`` từ 2 đến 12. Kỳ vọng: dãy
tăng ngặt, mọi phần tử nguyên trong ``[0, n)``, độ dài ``min(k, n)``; khi ``n > 0`` phần tử đầu ``0``
và phần tử cuối ``n − 1``. ``n = 0`` -> ``[]``.
"""

# Feature: dwh-dashboard-ui, Property 6: Chỉ số nhãn trục

from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_analytics.dashboard_model import tick_indices

_N_EDGES = (0, 1, 2, 3, 11, 12, 13, 4999, 5000)

_n = st.one_of(
    st.sampled_from(_N_EDGES),
    st.integers(min_value=0, max_value=30),
    st.integers(min_value=0, max_value=5000),
)
_k = st.integers(min_value=2, max_value=12)


@settings(max_examples=300)
@given(n=_n, k=_k)
def test_tick_indices_spread(n: int, k: int) -> None:
    """**Validates: Requirements 16.6, 7.2**"""
    idx = tick_indices(n, k)

    assert len(idx) == min(k, n), (n, k, idx)
    if n == 0:
        assert idx == []
        return

    assert all(type(i) is int for i in idx), (n, k, idx)
    assert all(0 <= i < n for i in idx), (n, k, idx)
    assert all(a < b for a, b in zip(idx, idx[1:])), (n, k, idx)
    assert idx[0] == 0
    assert idx[-1] == n - 1, (n, k, idx)
