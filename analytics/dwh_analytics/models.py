"""Kiểu dữ liệu dùng chung của Analytics_Tool (Design Phase 4, mục Data Models).

Mọi dataclass là bất biến (``frozen=True``). Không kiểu nào chứa mật khẩu; ``Endpoint`` chỉ dùng
để sinh Local_Power_BI_Guide (Local_Only_Artifact) và không được ghi vào Phase4_Committable_File.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

__all__ = [
    "DroppedKpi",
    "Endpoint",
    "HygieneFinding",
    "HygieneResult",
    "MartApplyResult",
    "ReconcileResult",
    "ViewDiff",
    "ViewStatus",
]

ViewStatus = Literal["MATCHED", "MISMATCHED"]


@dataclass(frozen=True)
class Endpoint:
    """Điểm kết nối của Persistent_DWH (host phải là loopback). Không có mật khẩu."""

    host: str
    port: int
    dbname: str
    user: str

    def __repr__(self) -> str:  # không đưa host/cổng vào log hay thông báo lỗi
        return "Endpoint(<loopback>)"


@dataclass(frozen=True)
class MartApplyResult:
    """Kết quả ``mart-apply``: trạng thái từng Migration_File, khác biệt manifest và số dòng.

    ``status``: ``SUCCEEDED`` hoặc ``FAILED``. ``files``: dãy ``(tên file, trạng thái)``.
    """

    status: str
    files: tuple[tuple[str, str], ...]
    schema_diff: tuple[str, ...]
    view_diff: tuple[str, ...]
    counts_before: Mapping[str, int]
    counts_after: Mapping[str, int]

    @property
    def counts_changed(self) -> tuple[str, ...]:
        """Bảng có số dòng trước và sau khác nhau (kể cả bảng chỉ có ở một phía)."""
        names = sorted(set(self.counts_before) | set(self.counts_after))
        return tuple(n for n in names if self.counts_before.get(n) != self.counts_after.get(n))

    @property
    def ok(self) -> bool:
        return self.status == "SUCCEEDED"


@dataclass(frozen=True)
class ViewDiff:
    """Kết quả so một Analytics_View với KPI_Reference theo khóa grain.

    ``samples``: tối đa 5 khóa grain dạng văn bản của dòng lệch; không chứa host.
    """

    view: str
    view_rows: int
    ref_rows: int
    missing: int
    extra: int
    mismatched: int
    samples: tuple[str, ...] = ()

    @property
    def status(self) -> ViewStatus:
        if self.missing == 0 and self.extra == 0 and self.mismatched == 0:
            return "MATCHED"
        return "MISMATCHED"

    def to_dict(self) -> dict[str, Any]:
        return {
            "view": self.view,
            "view_rows": self.view_rows,
            "ref_rows": self.ref_rows,
            "missing": self.missing,
            "extra": self.extra,
            "mismatched": self.mismatched,
            "status": self.status,
            "samples": list(self.samples),
        }


@dataclass(frozen=True)
class ReconcileResult:
    """Kết quả ``reconcile``: Anchor_Date, khác biệt từng view và dòng đọc từ view."""

    anchor_date_key: int | None
    diffs: tuple[ViewDiff, ...]
    view_rows: Mapping[str, list[dict[str, Any]]] = field(default_factory=dict)

    @property
    def all_matched(self) -> bool:
        return bool(self.diffs) and all(d.status == "MATCHED" for d in self.diffs)


@dataclass(frozen=True)
class HygieneFinding:
    """Vi phạm vệ sinh công bố: chỉ file, dòng và loại; không kèm giá trị bị phát hiện (Req 13.5)."""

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
class DroppedKpi:
    """KPI hay thành phần dashboard của kế hoạch gốc không xây (``status``: LOẠI, THAY THẾ...)."""

    item: str
    status: str
    evidence: str
