"""Sampling_Fallback dùng chung cho profiling và orphan check (Req 7.5, 8.6, 8.7; design D10).

Chuỗi phương pháp của một phép đo:

- ``full`` là ``None`` (bảng là Large_Table) → chạy thẳng ``sampled``.
- ``full`` thành công → ``(kết quả, "FULL")``.
- ``full`` raise ``QueryTimeout`` → chạy ``sampled``.
- ``sampled`` thành công → ``(kết quả, "SAMPLED")``.
- ``sampled`` raise ``QueryTimeout`` → ``(None, "TIMEOUT")``.

Lỗi khác ``QueryTimeout`` (``GuardViolation``, ``QueryError``, ``SourceUnavailable``...) được
raise lên, không bị nuốt. Không thử lại với timeout lớn hơn: giới hạn ``statement_timeout``
giữ nguyên để bảo vệ DB nguồn.

Module không import ``psycopg2`` (chỉ dùng ``errors.QueryTimeout``).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TypeVar

from .errors import QueryTimeout
from .models import ProfilingMethod

__all__ = ["Method", "run_with_fallback"]

T = TypeVar("T")

Method = ProfilingMethod  # Literal["FULL", "SAMPLED", "TIMEOUT"]


def run_with_fallback(
    full: Callable[[], T] | None,
    sampled: Callable[[], T],
) -> tuple[T | None, Method]:
    """Chạy phép đo theo chuỗi FULL → SAMPLED → TIMEOUT."""
    if full is not None:
        try:
            return full(), "FULL"
        except QueryTimeout:
            pass
    try:
        return sampled(), "SAMPLED"
    except QueryTimeout:
        return None, "TIMEOUT"
