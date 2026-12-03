"""Kiểu dữ liệu dùng chung của ETL_Tool (mục "Kiểu dữ liệu Python" của Design Phase 3).

- ``DqEvent.record_key`` chỉ chứa khóa nghiệp vụ của dòng, không chứa nội dung dòng hay giá trị
  PII_Column (L9).
- ``DwhDbConfig`` mang mật khẩu DWH_Target: ``repr``/``str`` che mật khẩu và host để giá trị không
  lọt vào log, traceback hay báo cáo.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "JOB_STATUSES",
    "MASKED",
    "RULE_CODES",
    "WATERMARK_TYPES",
    "ChangeWatermark",
    "DimRow",
    "DqEvent",
    "DwhDbConfig",
    "FactRow",
    "JobResult",
    "UpsertCounts",
    "Watermark",
]

MASKED = "***"

JOB_STATUSES: tuple[str, ...] = ("RUNNING", "SUCCEEDED", "FAILED")
WATERMARK_TYPES: tuple[str, ...] = ("TIMESTAMP", "DATE", "NUMERIC")
RULE_CODES: tuple[str, ...] = (
    "DATE_OUT_OF_RANGE",
    "ORPHAN_LOOKUP",
    "EMPTY_NATURAL_KEY",
    "DUPLICATE_SOURCE_KEY",
    "MEMBER_BEFORE_FIRST_VERSION",
    "EMPTY_BUSINESS_KEY",
)


@dataclass(frozen=True)
class Watermark:
    """Một dòng ``etl.etl_watermark``: giá trị lưu dạng text kèm ``wm_type`` (D16)."""

    table_name: str
    column: str
    value: str | None
    wm_type: str


@dataclass(frozen=True)
class ChangeWatermark:
    """Một dòng ``etl.etl_change_watermark``: giá trị Change_Column lớn nhất đã trích xuất, dạng text
    như bind param (D16), kèm ``change_type`` (``TIMESTAMP``/``DATE``/``NUMERIC``)."""

    table_name: str
    column: str
    value: str | None
    change_type: str


@dataclass(frozen=True)
class DqEvent:
    """Ngoại lệ chất lượng dữ liệu sẽ ghi vào ``etl.data_quality_log``."""

    rule_code: str
    table_name: str
    record_key: str | None
    message: str


@dataclass(frozen=True)
class DimRow:
    """Dòng Dimension đã biến đổi, sẵn sàng đưa vào Staging_Table."""

    dwh_table: str
    natural_key: str
    values: dict[str, Any]


@dataclass(frozen=True)
class FactRow:
    """Dòng Fact đã biến đổi, sẵn sàng đưa vào Staging_Table."""

    fact_table: str
    business_key: str
    values: dict[str, Any]


@dataclass(frozen=True)
class UpsertCounts:
    inserted: int
    updated: int


@dataclass(frozen=True)
class JobResult:
    """Tóm tắt một Job_Run (Req 16.4)."""

    status: str
    job_id: int | None
    rows_extracted: int = 0
    rows_loaded: int = 0
    rows_excluded: int = 0
    dq_counts: dict[str, int] = field(default_factory=dict)
    row_counts: dict[str, int] = field(default_factory=dict)
    watermarks: dict[str, str | None] = field(default_factory=dict)
    error_message: str | None = None
    # dwh-etl-update-capture: Change_Watermark mỗi bảng nguồn sau Job_Run (``etl.etl_change_watermark``),
    # chế độ trích xuất đã dùng (``FULL``/``INCREMENTAL``/``CAPTURE``/``RANGE``) và mô tả Capture_Policy.
    change_watermarks: dict[str, str | None] = field(default_factory=dict)
    capture_modes: dict[str, str] = field(default_factory=dict)
    capture_policies: dict[str, str] = field(default_factory=dict)
    # PA-UC-15: số dòng ``fact_daily_trading_summary`` mồ côi đã xóa trong Job_Run.
    summary_orphans_deleted: int = 0


@dataclass(frozen=True)
class DwhDbConfig:
    """Cấu hình DWH_Target ngoài (biến ``DWH_DB_*``). ``repr`` che ``password`` và ``host``."""

    host: str
    port: int
    dbname: str
    user: str
    password: str = field(repr=False)

    def __repr__(self) -> str:
        return (
            f"DwhDbConfig(host={MASKED!r}, port={self.port!r}, dbname={self.dbname!r}, "
            f"user={self.user!r}, password={MASKED!r})"
        )

    __str__ = __repr__
