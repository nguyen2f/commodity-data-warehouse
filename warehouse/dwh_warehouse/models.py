"""Kiểu dữ liệu dùng chung của Warehouse_Tool (mục "Kiểu dữ liệu Python" của design).

Không lớp nào giữ mật khẩu trong ``repr``: ``EmbeddedTarget.token`` và các giá trị của
``ScanSecrets`` bị loại khỏi ``repr``/``str``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

__all__ = [
    "AppliedFile",
    "CatalogSnapshot",
    "CheckResult",
    "ColumnSpec",
    "ConstraintSpec",
    "EmbeddedTarget",
    "HygieneFinding",
    "IndexSpec",
    "ManifestDiff",
    "MigrationFile",
    "ScanSecrets",
    "ServerInfo",
    "TableSpec",
]

ConstraintKind = Literal["p", "u", "f", "c"]
DiffKind = Literal["MISSING", "EXTRA", "CHANGED"]
AppliedStatus = Literal["APPLIED", "FAILED", "NOT_RUN"]
CheckStatus = Literal["PASSED", "FAILED", "SKIPPED", "INFO"]
Severity = Literal["ERROR", "INFO"]


@dataclass(frozen=True)
class MigrationFile:
    number: int
    name: str
    path: Path
    sql: str
    sha256: str


@dataclass(frozen=True)
class EmbeddedTarget:
    """Đích kết nối do Embedded_PG_Manager tạo; ``token`` để runner xác nhận nguồn gốc."""

    host: str
    port: int
    user: str
    dbname: str
    token: str = field(repr=False)


@dataclass(frozen=True)
class ServerInfo:
    version: str
    server_version: str
    server_version_num: int
    listen_addresses: tuple[str, ...]
    hba_addresses: tuple[str | None, ...]


@dataclass(frozen=True)
class ColumnSpec:
    name: str
    type: str
    not_null: bool
    identity: str
    default: str | None
    comment: str | None


@dataclass(frozen=True)
class ConstraintSpec:
    name: str
    kind: ConstraintKind
    columns: tuple[str, ...]
    ref_table: str | None
    ref_columns: tuple[str, ...]


@dataclass(frozen=True)
class IndexSpec:
    name: str
    columns: tuple[str, ...]
    unique: bool
    predicate: str | None


@dataclass(frozen=True)
class TableSpec:
    schema: str
    name: str
    comment: str | None
    columns: tuple[ColumnSpec, ...]
    constraints: tuple[ConstraintSpec, ...]
    indexes: tuple[IndexSpec, ...]


@dataclass(frozen=True)
class CatalogSnapshot:
    schemas: frozenset[str]
    tables: dict[str, TableSpec]  # khóa "schema.table"


@dataclass(frozen=True)
class ManifestDiff:
    kind: DiffKind
    object_type: str
    key: str
    expected: object
    observed: object


@dataclass(frozen=True)
class AppliedFile:
    name: str
    sha256: str
    status: AppliedStatus
    pgcode: str | None
    message: str | None


@dataclass(frozen=True)
class CheckResult:
    check_id: str  # ví dụ V09_DIM_DATE_CONTENT
    status: CheckStatus
    expected: object | None
    observed: object | None
    details: tuple[dict, ...] = ()  # tối đa 200 mục; không chứa Secret


@dataclass(frozen=True)
class HygieneFinding:
    file: str
    line: int | None
    kind: str
    severity: Severity


@dataclass
class ScanSecrets:
    """Giá trị mật khẩu và host chỉ nằm trong bộ nhớ để so khớp (Req 22.3)."""

    passwords: list[str] = field(default_factory=list, repr=False)
    hosts: list[str] = field(default_factory=list, repr=False)

    def __repr__(self) -> str:  # dataclass không ghi đè __repr__ đã khai báo
        return f"ScanSecrets(passwords=<{len(self.passwords)} masked>, hosts=<{len(self.hosts)} masked>)"

    __str__ = __repr__
