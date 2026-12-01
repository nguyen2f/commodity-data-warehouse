"""Retry_Policy: dãy backoff và quyết định retry (Req 4.1–4.4, design D4).

Hàm thuần, không chờ và không đọc đồng hồ; ``executor.execute_chain`` gọi ``sleep`` tiêm vào với
giá trị lấy từ ``backoff_delays``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # tránh vòng import: job_def dùng backoff_delays cho worst_case_seconds
    from .job_def import RetryPolicy

__all__ = ["backoff_delays", "should_retry"]


def backoff_delays(policy: RetryPolicy) -> tuple[int, ...]:
    """Dãy khoảng chờ (giây) trước Attempt thứ 2, 3, ... (thuần).

    Độ dài bằng ``max_retries`` (âm coi như 0); phần tử thứ ``k`` (bắt đầu từ 1) bằng
    ``min(base_delay_s × factor^(k−1), max_delay_s)`` (Req 4.2).
    """
    count = max(0, int(policy.max_retries))
    base = int(policy.base_delay_s)
    factor = int(policy.factor)
    cap = int(policy.max_delay_s)
    return tuple(min(base * factor ** (k - 1), cap) for k in range(1, count + 1))


def should_retry(policy: RetryPolicy, exit_code: int | None, timed_out: bool, retries_used: int) -> bool:
    """Có chạy Attempt mới sau Attempt vừa kết thúc không (thuần).

    Chỉ retry khi Attempt không timeout (Req 3.6), có mã thoát thuộc ``on_exit_codes`` và số retry đã
    dùng nhỏ hơn ``max_retries`` (Req 4.1, 4.3, 4.4).
    """
    if timed_out or exit_code is None or isinstance(exit_code, bool):
        return False
    if exit_code not in policy.on_exit_codes:
        return False
    return retries_used < policy.max_retries
