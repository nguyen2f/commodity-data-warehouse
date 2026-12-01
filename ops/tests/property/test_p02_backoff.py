# Feature: dwh-phase5-operations, Property 2: Backoff có giới hạn và đơn điệu
"""Property test cho ``dwh_ops.retry.backoff_delays``.

Với mọi Retry_Policy hợp lệ (``max_retries`` 0..5, ``base_delay_s`` ≥ 1, ``factor`` ≥ 1,
``max_delay_s`` ≥ ``base_delay_s``), dãy backoff có đúng ``max_retries`` phần tử, phần tử thứ ``k``
bằng ``min(base × factor^(k−1), max)``, dãy không giảm, mọi phần tử thuộc [base, max] và tổng không
vượt ``max_retries × max_delay_s``.

**Validates: Requirements 4.2, 4.3**
"""

from __future__ import annotations

from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_ops.job_def import MAX_RETRIES, RETRYABLE_EXIT_CODES, RetryPolicy
from dwh_ops.retry import backoff_delays


@st.composite
def valid_policies(draw: Any) -> RetryPolicy:
    """Retry_Policy hợp lệ theo kiểm tra ``JD_RETRY_COUNT``/``JD_RETRY_DELAY`` của design mục 3.

    Khoảng giá trị rộng hơn Job_Definition thật (trần chờ tới 4 giờ, hệ số tới 10) để phủ cả nhánh
    chạm trần sớm lẫn nhánh không bao giờ chạm trần.
    """
    retries = draw(st.integers(min_value=0, max_value=MAX_RETRIES))
    base = draw(st.integers(min_value=1, max_value=3600))
    factor = draw(st.integers(min_value=1, max_value=10))
    cap = draw(st.integers(min_value=base, max_value=14400))
    codes = draw(st.sampled_from((frozenset(), RETRYABLE_EXIT_CODES)))
    return RetryPolicy(max_retries=retries, on_exit_codes=codes, base_delay_s=base, factor=factor, max_delay_s=cap)


def _expected_delay(base: int, factor: int, cap: int, k: int) -> int:
    """Mô hình tham chiếu: nhân dần từng bước, dừng ở trần (không dùng lũy thừa như mã được kiểm)."""
    value = base
    for _ in range(k - 1):
        value = min(value * factor, cap)
    return min(value, cap)


@settings(max_examples=100, deadline=None)
@given(policy=valid_policies())
def test_backoff_bounded_and_monotonic(policy: RetryPolicy) -> None:
    delays = backoff_delays(policy)

    assert isinstance(delays, tuple)
    assert len(delays) == policy.max_retries
    assert all(type(d) is int for d in delays)

    for k, delay in enumerate(delays, start=1):
        assert delay == _expected_delay(policy.base_delay_s, policy.factor, policy.max_delay_s, k)
        assert policy.base_delay_s <= delay <= policy.max_delay_s

    assert all(a <= b for a, b in zip(delays, delays[1:]))
    assert sum(delays) <= policy.max_retries * policy.max_delay_s

    # Hàm thuần: gọi lại cho cùng kết quả.
    assert backoff_delays(policy) == delays
