"""Kiểu dữ liệu dùng chung của Ops_Tool (design mục 5, 7 và Data Models).

Mọi dataclass là bất biến (``frozen=True``). Không kiểu nào chứa Secret hay giá trị Env_File.
``AttemptResult``, ``StepResult``, ``ChainResult`` và ``LockInfo`` đặt ở đây để generator của test
dùng chung; ``executor.py`` và ``lock.py`` re-export.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

__all__ = [
    "AttemptResult",
    "ChainResult",
    "HygieneFinding",
    "HygieneResult",
    "InternalCheck",
    "LockInfo",
    "StepResult",
    "Watermark",
]

IC_MEMBER_CURRENT = "IC_MEMBER_CURRENT"


@dataclass(frozen=True)
class Watermark:
    """Một dòng ``etl.etl_watermark`` (``table_name`` là tên bảng nguồn logic, Local_Only)."""

    table_name: str
    column: str
    value: str | None
    wm_type: str
    updated_at: datetime | None


@dataclass(frozen=True)
class InternalCheck:
    """Kết quả một DWH_Internal_Check (Req 10) với giá trị hai phía.

    ``IC_MEMBER_CURRENT``: ``left`` là số ``member_code`` không có đúng một phiên bản hiện hành,
    ``right = 0``; đạt khi ``left == 0``. Các kiểm tra khác đạt khi ``left == right``.
    """

    code: str
    left: int
    right: int

    @property
    def ok(self) -> bool:
        if self.code == IC_MEMBER_CURRENT:
            return self.left == 0
        return self.left == self.right


@dataclass(frozen=True)
class HygieneFinding:
    """Vi phạm vệ sinh công bố: chỉ file, dòng và loại; không kèm giá trị bị phát hiện (Req 15.5)."""

    file: str
    line: int | None
    kind: str

    def render(self) -> str:
        return f"{self.file}:{'' if self.line is None else self.line}:{self.kind}"


@dataclass(frozen=True)
class HygieneResult:
    """Kết quả ``hygiene``: finding, mục đã append và kết quả ``git check-ignore``."""

    findings: tuple[HygieneFinding, ...]
    appended: tuple[str, ...]
    ignored_ok: bool

    @property
    def clean(self) -> bool:
        return not self.findings and self.ignored_ok


@dataclass(frozen=True)
class AttemptResult:
    """Một Attempt của một Step (Req 4.5).

    ``exit_code`` là ``None`` khi Attempt bị kết thúc vì timeout. ``log_relpath``: đường dẫn Step_Log
    tương đối Git_Repo (POSIX). ``waited_s``: khoảng backoff đã chờ trước Attempt này.
    """

    exit_code: int | None
    timed_out: bool
    started_at: str
    duration_s: float
    log_relpath: str
    waited_s: int


@dataclass(frozen=True)
class StepResult:
    """Kết quả một Step: Ops_Status và các Attempt (rỗng khi ``SKIPPED``)."""

    step_id: str
    status: str
    attempts: tuple[AttemptResult, ...]

    @property
    def final_exit_code(self) -> int | None:
        return self.attempts[-1].exit_code if self.attempts else None


@dataclass(frozen=True)
class ChainResult:
    """Kết quả một Chain_Run."""

    run_id: str
    job: str
    started_at: str
    finished_at: str
    status: str
    steps: tuple[StepResult, ...]


@dataclass(frozen=True)
class LockInfo:
    """Nội dung Run_Lock (Req 5.1): PID, thời điểm tạo tiến trình, ``run_id``, thời điểm bắt đầu."""

    pid: int
    create_time: float
    run_id: str
    started_at: str
