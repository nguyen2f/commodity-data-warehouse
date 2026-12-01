"""Mã thoát Phase 5 và Exit_Code_Map của ba module được Orchestrator gọi (Req 3.3, design D3).

Mã 6 mang nghĩa khác nhau giữa module: ``etl_pipeline`` và ``dwh_ops`` là CCP_DB không dùng được,
``dwh_analytics`` là Persistent_DWH không khởi chạy được. Mã không có trong bảng → ``FAILED``;
Attempt bị kết thúc vì timeout → ``TIMEOUT``.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

__all__ = [
    "EXIT_CCP_UNAVAILABLE",
    "EXIT_CHAIN",
    "EXIT_CHECKPOINT",
    "EXIT_CODE_MAP",
    "EXIT_DWH_UNAVAILABLE",
    "EXIT_GUARD",
    "EXIT_HEALTH",
    "EXIT_HYGIENE",
    "EXIT_INPUT",
    "EXIT_LOCKED",
    "EXIT_NOT_READY",
    "EXIT_OK",
    "EXIT_OTHER",
    "EXIT_RECON",
    "EXIT_TESTS",
    "STATUS_FAILED",
    "STATUS_SKIPPED",
    "STATUS_SUCCEEDED",
    "STATUS_TIMEOUT",
    "ops_status",
]

EXIT_OK = 0
EXIT_OTHER = 1
EXIT_INPUT = 2
EXIT_GUARD = 3
EXIT_HYGIENE = 4
EXIT_RECON = 5
EXIT_CCP_UNAVAILABLE = 6
EXIT_DWH_UNAVAILABLE = 7
EXIT_HEALTH = 8
EXIT_LOCKED = 9
EXIT_CHAIN = 10
EXIT_NOT_READY = 11
EXIT_CHECKPOINT = 12
EXIT_TESTS = 13

STATUS_SUCCEEDED = "SUCCEEDED"
STATUS_FAILED = "FAILED"
STATUS_TIMEOUT = "TIMEOUT"
STATUS_SKIPPED = "SKIPPED"


def _frozen(table: dict[int, str]) -> Mapping[int, str]:
    return MappingProxyType(dict(table))


EXIT_CODE_MAP: Mapping[str, Mapping[int, str]] = MappingProxyType(
    {
        "etl_pipeline": _frozen(
            {
                0: STATUS_SUCCEEDED,
                1: STATUS_FAILED,
                2: "FAILED_INPUT",
                3: "FAILED_GUARD",
                4: "FAILED_HYGIENE",
                5: "FAILED_NOT_IDEMPOTENT",
                6: "CCP_UNAVAILABLE",
                7: "DWH_UNAVAILABLE",
            }
        ),
        "dwh_analytics": _frozen(
            {
                0: STATUS_SUCCEEDED,
                1: STATUS_FAILED,
                2: "FAILED_LINT",
                3: "FAILED_REFUSED",
                4: "FAILED_MART_APPLY",
                5: "FAILED_MISMATCHED",
                6: "DWH_UNAVAILABLE",
                7: "FAILED_HYGIENE",
            }
        ),
        "dwh_ops": _frozen(
            {
                EXIT_OK: STATUS_SUCCEEDED,
                EXIT_OTHER: STATUS_FAILED,
                EXIT_INPUT: "FAILED_INPUT",
                EXIT_GUARD: "FAILED_GUARD",
                EXIT_HYGIENE: "FAILED_HYGIENE",
                EXIT_RECON: "FAILED_RECON",
                EXIT_CCP_UNAVAILABLE: "CCP_UNAVAILABLE",
                EXIT_DWH_UNAVAILABLE: "DWH_UNAVAILABLE",
                EXIT_HEALTH: "FAILED_HEALTH",
                EXIT_LOCKED: "LOCKED",
                EXIT_CHAIN: "FAILED_CHAIN",
                EXIT_NOT_READY: "NOT_READY",
                EXIT_CHECKPOINT: "CHECKPOINT_INCOMPLETE",
                EXIT_TESTS: "FAILED_TESTS",
            }
        ),
    }
)


def ops_status(module: str, exit_code: int | None, *, timed_out: bool) -> str:
    """Ops_Status của một Attempt (thuần).

    ``timed_out`` → ``TIMEOUT``. ``exit_code`` ``None`` (không timeout) hoặc không có trong bảng của
    ``module`` → ``FAILED``. Module lạ: chỉ mã 0 là ``SUCCEEDED``.
    """
    if timed_out:
        return STATUS_TIMEOUT
    if exit_code is None or isinstance(exit_code, bool):
        return STATUS_FAILED
    table = EXIT_CODE_MAP.get(module)
    if table is None:
        return STATUS_SUCCEEDED if exit_code == EXIT_OK else STATUS_FAILED
    return table.get(exit_code, STATUS_FAILED)
