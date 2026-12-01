"""Data models của Discovery_Tool (Phase 1) và hàm serialize/deserialize JSON.

Quy ước serialize:
- ``datetime``/``date`` -> chuỗi ISO-8601; ``Decimal`` -> chuỗi; ``tuple``/``set`` -> list.
- Field có tên thuộc ``NEVER_SERIALIZE`` (password, user) của mọi dataclass không bao giờ
  được ghi ra JSON. Khi deserialize, field này nhận chuỗi rỗng.
- Deserialize kiểm tra kiểu theo type hint: ``Literal`` ngoài tập giá trị, khóa lạ hoặc
  thiếu field bắt buộc đều raise ``ValueError``/``TypeError``.
"""

from __future__ import annotations

import dataclasses
import json
import types
import typing
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal, Union, get_args, get_origin

# ---------------------------------------------------------------------------
# Literal types
# ---------------------------------------------------------------------------

SourceTag = Literal["LIVE", "INFERRED"]
DbStatus = Literal["OK", "UNREACHABLE", "CONNECT_FAILED", "READONLY_NOT_CONFIRMED"]
SizeClass = Literal["SMALL", "REGULAR", "LARGE", "UNKNOWN"]
RowCountMethod = Literal["EXACT", "ESTIMATE", "UNKNOWN", "TIMEOUT", "NOT_APPLICABLE"]
ProfilingMethod = Literal["FULL", "SAMPLED", "TIMEOUT"]
MinMaxStatus = Literal["VALUE", "N/A", "SKIPPED_PII", "TIMEOUT"]
KeySideKind = Literal["PK", "UNIQUE", "UNIQUE_INDEX"]
MatchRule = Literal["EXACT", "UNDERSCORE_INSENSITIVE", "KEY_SUFFIX", "ALIAS", "PHYSICAL_FK"]
ValueClass = Literal["PII", "CODE", "ACCOUNT_NO", "BUSINESS_ID", "FREE_TEXT", "OTHER"]
MinMaxDisplay = Literal["VALUE", "N/A", "SKIPPED_PII", "LOCAL_ONLY", "TIMEOUT"]
MeaningSource = Literal["DB_COMMENT", "ALLCODE", "INFERRED_GENERIC", "DATA_ENGINEER", "NONE"]
OrphanMethod = Literal["FULL", "SAMPLED", "TIMEOUT", "NOT_APPLICABLE"]
RelationKind = Literal["table", "partitioned_table", "view", "matview", "foreign_table"]
BaselineStatus = Literal["MATCH", "DIFF", "BASELINE_NOT_SET"]
RiskCode = Literal[
    "MISSING_PK", "MISSING_FK", "NULLABLE_BUSINESS_KEY", "STORAGE_ANOMALY",
    "UNMAPPED_CODE", "NO_WATERMARK", "STALE_STATS", "CORE_TABLE_NOT_IN_FCOM",
]
SecretKind = Literal["PASSWORD_VALUE", "CONNECTION_URI", "PASSWORD_ASSIGNMENT"]
PublicationKind = Literal[
    "PRIVATE_IP", "PASSWORD_VALUE", "CONNECTION_URI", "PASSWORD_ASSIGNMENT",
    "NOT_IGNORED", "TRACKED", "STAGED", "UNTRACKED_VISIBLE",
    "ENV_EXAMPLE_IGNORED", "GIT_UNAVAILABLE",
]

SNAPSHOT_SCHEMA_VERSION = 2

# Tên field không bao giờ được serialize (Req 1.7, 14.3, 15.1).
NEVER_SERIALIZE = frozenset({"password", "user"})

_MASK = "***"

# ---------------------------------------------------------------------------
# Kết nối, môi trường, baseline
# ---------------------------------------------------------------------------


@dataclass
class DbTarget:
    """Target kết nối. ``password``/``user`` không bao giờ được serialize; repr che password."""

    host: str
    port: int
    dbname: str
    user: str
    password: str = field(repr=False)

    def __repr__(self) -> str:
        parts = []
        for f in dataclasses.fields(self):
            value = getattr(self, f.name)
            shown = _MASK if f.name in ("password",) else repr(value)
            parts.append(f"{f.name}={shown}")
        return f"{type(self).__name__}({', '.join(parts)})"

    __str__ = __repr__


@dataclass
class Baseline:
    table_count: int | None
    pg_version: str | None
    pk: dict[str, list[str]] | None


@dataclass
class BaselineDiff:
    metric: Literal["TABLE_COUNT", "PG_VERSION"]
    status: BaselineStatus
    observed: str | None
    baseline: str | None
    note: str | None


@dataclass
class ConnectionStatus:
    """``connection_status.json``, ghi cả khi thất bại (không chứa Secret)."""

    status: DbStatus
    detail_masked: str | None
    attempted_at: datetime


# ---------------------------------------------------------------------------
# Inventory, bảng, cột
# ---------------------------------------------------------------------------


@dataclass
class TableStats:
    """Kích thước và thống kê (Req 5.2, 5.3)."""

    total_bytes: int
    heap_bytes: int
    index_bytes: int
    n_live_tup: int | None
    n_dead_tup: int | None
    n_tup_ins: int | None
    n_tup_upd: int | None
    n_tup_del: int | None
    last_vacuum: datetime | None
    last_autovacuum: datetime | None
    last_analyze: datetime | None
    last_autoanalyze: datetime | None
    storage_per_row: float | None  # chỉ tính cho Core_Tables


@dataclass
class RelationInfo:
    relid: int
    schema: str
    name: str
    kind: RelationKind
    partition_of: str | None
    partkey: str | None
    reltuples: int
    has_stats: bool
    row_count: int | None
    row_count_method: RowCountMethod
    size_class: SizeClass | None
    stats: TableStats | None
    has_pk: bool | None
    is_core: bool
    is_related: bool
    source_tag: SourceTag = "LIVE"


@dataclass
class PgStatsInfo:
    null_frac: float | None
    n_distinct: float | None
    n_distinct_abs: float | None
    most_common_vals: list[str | None] | None  # None khi is_pii


@dataclass
class ColumnProfile:
    total_rows: int | None
    null_count: int | None
    null_ratio: float | None
    distinct_count: int | None
    distinct_na: bool
    min_value: str | None
    max_value: str | None
    minmax_status: MinMaxStatus
    method: ProfilingMethod  # Req 8.8
    pg_stats: PgStatsInfo | None  # Req 8.4, tách riêng
    observed_values: list[str] | None  # Q14 <= 50, luôn None khi is_pii
    observed_truncated: bool
    # Ghi chú đo (ví dụ "mẫu rỗng" khi TABLESAMPLE trả 0 dòng). Có default để snapshot cũ
    # và lời gọi hiện có không cần đổi.
    note: str | None = None


@dataclass
class ColumnMeaning:
    source: MeaningSource
    text: str | None
    hint: str | None  # gợi ý business_map khi source = NONE
    source_tag: SourceTag  # DB_COMMENT/ALLCODE -> LIVE; INFERRED_GENERIC -> INFERRED
    confirmed_by: str | None
    confirmed_at: str | None


@dataclass
class ColumnInfo:
    """Cột từ ``information_schema.columns`` (Req 4.2)."""

    name: str
    ordinal: int
    data_type: str
    udt_name: str | None
    char_max_len: int | None
    num_precision: int | None
    num_scale: int | None
    is_nullable: bool
    default: str | None
    is_identity: bool
    comment: str | None
    is_pk: bool
    is_fk: bool
    is_pii: bool
    pii_reason: str | None
    value_class: ValueClass | None  # điền ở bước phân tích
    source_tag: SourceTag
    profile: ColumnProfile
    meaning: ColumnMeaning | None  # điền ở bước phân tích


@dataclass
class AttributeInfo:
    """Cột từ ``pg_attribute`` dùng cho DDL (Req 11.2)."""

    attnum: int
    name: str
    type_sql: str
    not_null: bool
    identity: Literal["", "a", "d"]
    generated: Literal["", "s"]
    default_expr: str | None


@dataclass
class ConstraintInfo:
    name: str
    type: Literal["p", "f", "u", "c"]
    columns: list[str]
    definition: str
    ref_schema: str | None
    ref_table: str | None
    ref_columns: list[str]


@dataclass
class IndexInfo:
    name: str
    columns: list[str | None]  # None: phần tử biểu thức
    n_key_columns: int
    is_unique: bool
    is_primary: bool
    method: str
    definition: str
    constraint_name: str | None


@dataclass
class SequenceLink:
    column: str
    sequence_name: str | None
    kind: Literal["OWNED", "IDENTITY", "DEFAULT_NEXTVAL"]


@dataclass
class TableInfo:
    schema: str
    name: str
    comment: str | None
    source_tag: SourceTag
    size_class: SizeClass
    row_count: int | None
    row_count_method: RowCountMethod
    columns: list[ColumnInfo]
    attributes: list[AttributeInfo]
    constraints: list[ConstraintInfo]
    indexes: list[IndexInfo]
    sequences: list[SequenceLink]


@dataclass
class MissingTableFinding:
    table: str
    found_in: list[tuple[str, str]]  # (schema, relkind)


# ---------------------------------------------------------------------------
# Khóa, quan hệ
# ---------------------------------------------------------------------------


@dataclass
class PkBaselineDiff:
    """Req 6.4, 6.5."""

    table: str
    actual: list[str] | None
    baseline: list[str] | None
    status: BaselineStatus


@dataclass
class KeyCheckResult:
    columns: tuple[str, ...]
    total: int | None
    distinct: int | None
    null_rows: int | None
    duplicate_ratio: float | None
    is_candidate_key: bool
    timed_out: bool


@dataclass
class CandidateKeySearch:
    """Req 6.7-6.9."""

    table: str
    candidate_columns: list[str]
    excluded_columns: list[str]
    checks: list[KeyCheckResult]
    candidate_keys: list[KeyCheckResult]  # tag INFERRED
    best_non_key: KeyCheckResult | None  # khi candidate_keys rỗng
    source_tag: SourceTag = "INFERRED"
    # Cột khớp tiêu chí ứng viên nhưng kiểu không đo được count(DISTINCT) (DISTINCT_UNSUPPORTED
    # hoặc mảng), lý do "kiểu không hỗ trợ DISTINCT". Có default để snapshot cũ vẫn đọc được.
    unsupported_columns: list[str] = field(default_factory=list)


@dataclass
class Relationship:
    from_table: str
    from_columns: list[str]  # phía con
    to_table: str
    to_columns: list[str]  # phía cha (khi key_side)
    kind: Literal["FK", "INFERRED"]
    source_tag: SourceTag
    match_rule: MatchRule
    key_side: bool
    key_side_kind: KeySideKind | None
    composite_key: bool
    child_rows: int | None
    non_null_rows: int | None
    orphan_rows: int | None
    orphan_ratio: float | None
    orphan_method: OrphanMethod
    note: str | None


# ---------------------------------------------------------------------------
# Watermark, lịch sử
# ---------------------------------------------------------------------------


@dataclass
class WatermarkCandidate:
    column: str
    kind: Literal["TIMESTAMP", "DATE", "SEQUENCE"]
    leading_index: bool
    null_ratio: float | None
    min_value: str | None
    max_value: str | None
    method: ProfilingMethod
    score: int
    score_reasons: list[str]


@dataclass
class WatermarkRecommendation:
    table: str
    strategy: Literal["INCREMENTAL", "FULL_LOAD", "SNAPSHOT_DIFF"]
    primary: str | None
    fallback: str | None
    rationale: str
    source_tag: SourceTag = "INFERRED"


@dataclass
class HistoryPairAnalysis:
    """Req 9.6."""

    current: str
    history: str
    common_columns: list[str]
    only_current: list[str]
    only_history: list[str]
    evidence: dict[str, str]
    description: str
    source_tag: SourceTag = "INFERRED"


# ---------------------------------------------------------------------------
# Allcode, giá trị mã, business map
# ---------------------------------------------------------------------------


@dataclass
class CodeValue:
    cdtype: str | None
    cdname: str
    cdval: str
    cdcontent: str | None
    en_cdcontent: str | None
    lstodr: int | None


@dataclass
class AllcodeSnapshot:
    location: tuple[str, str] | None  # (schema, relname)
    columns: list[str]
    names: list[tuple[str, str]]  # (cdtype, cdname)
    values: list[CodeValue]
    note: str | None


@dataclass
class ColumnCodeMapping:
    table: str
    column: str
    status: Literal["MAPPED", "UNMAPPED_CODE", "AMBIGUOUS"]
    cdname: str | None
    cdtypes: list[str]
    observed_values: list[str] | None
    observed_unmapped: list[str] | None


@dataclass
class BusinessFieldMapping:
    entity: str
    business_field: str
    status: Literal["MAPPED", "NOT_FOUND"]
    table: str | None
    column: str | None
    match_method: Literal["NAME", "COMMENT"] | None
    source_tag: SourceTag
    needs_confirmation: bool


# ---------------------------------------------------------------------------
# Meanings, Confirmed_Meanings_File
# ---------------------------------------------------------------------------


@dataclass
class SampleValue:
    """Loại duy nhất renderer giá trị chấp nhận (Req 13.3).

    BUSINESS_ID: giá trị cột mã định danh nghiệp vụ; ACCOUNT_NO: số tài khoản;
    CODE_VALUE: giá trị allcode hoặc giá trị phân biệt quan sát của Code_Column.
    """

    kind: Literal["BUSINESS_ID", "ACCOUNT_NO", "CODE_VALUE"]
    value: str
    table: str
    column: str


@dataclass
class NeedsConfirmationItem:
    """Req 17.5, 20.3."""

    table: str
    column: str
    data_type: str
    null_ratio: float | None
    distinct_count: int | None
    method: ProfilingMethod
    samples: list[SampleValue]
    hint: str | None


@dataclass
class ConfirmedMeaningEntry:
    meaning: str
    is_pii: bool
    note: str | None
    confirmed_by: str
    confirmed_at: str


@dataclass
class ConfirmedMeanings:
    version: int
    confirmed_by: str
    confirmed_at: str
    columns: dict[str, ConfirmedMeaningEntry]  # khóa "table.column" đã lower-case
    # Cảnh báo khi parse (trường lạ bị bỏ qua). Không tham gia so sánh bằng, để
    # ``parse(render(cm)) == cm`` không phụ thuộc cảnh báo; có default để lời gọi cũ không đổi.
    warnings: list[str] = field(default_factory=list, compare=False)


@dataclass
class RegenerationResult:
    """``regeneration_result.json``."""

    applied: list[str]
    skipped_empty: list[str]
    unknown_refs: list[str]
    pii_added: list[str]
    pii_unset_ignored: list[str]
    warnings: list[str]


# ---------------------------------------------------------------------------
# Snapshot
# ---------------------------------------------------------------------------


@dataclass
class DbSnapshot:
    """``ccp_snapshot.json``: không có user/password; cột PII không có giá trị."""

    env_label: str
    host: str
    port: int
    dbname: str
    source_schema: str
    status: DbStatus
    server_version: str | None
    discovered_at: datetime
    is_superuser: bool
    session_settings: dict[str, str]
    table_count: int
    partition_child_count: int
    baseline_diffs: list[BaselineDiff]
    relations: list[RelationInfo]
    core_tables: dict[str, TableInfo]
    missing_core: list[MissingTableFinding]
    pk_baseline: list[PkBaselineDiff]
    candidate_keys: dict[str, CandidateKeySearch]  # chỉ bảng không có PK
    relationships: list[Relationship]  # đã có kết quả orphan
    allcode: AllcodeSnapshot
    schema_version: int = field(default=SNAPSHOT_SCHEMA_VERSION, kw_only=True)


# ---------------------------------------------------------------------------
# Phân tích, rủi ro, DDL
# ---------------------------------------------------------------------------


@dataclass
class DdlBundle:
    table: str
    create_table: str
    indexes: list[str]
    comments: list[str]
    source_tag: SourceTag = "LIVE"


@dataclass
class Risk:
    code: RiskCode
    table: str | None
    column: str | None
    evidence: str
    impact: str


@dataclass
class DecisionImpact:
    """Req 18.3."""

    code: Literal["CD-1", "CD-2", "CD-3", "CD-4", "CD-5"]
    statement: str
    affected_tables: int
    affected_relationships: int
    detail: str


# ---------------------------------------------------------------------------
# Secret scan, Publication_Check
# ---------------------------------------------------------------------------


@dataclass
class SecretFinding:
    file: str
    line: int
    kind: SecretKind


@dataclass
class SecretScanResult:
    passed: bool
    findings: list[SecretFinding]
    skipped_files: list[str]


@dataclass
class StatusEntry:
    index_status: str
    worktree_status: str
    path: str
    orig_path: str | None


@dataclass
class PublicationFinding:
    file: str
    line: int | None
    kind: PublicationKind
    severity: Literal["ERROR", "WARN"]


@dataclass
class PublicationInputs:
    committable_files: list[str]
    content_findings: list[PublicationFinding]
    local_only_present: list[str]
    ignored: set[str]
    tracked: list[str]
    status: list[StatusEntry]
    git_ok: bool


@dataclass
class PublicationResult:
    passed: bool
    findings: list[PublicationFinding]
    committable_scanned: int
    local_only_confirmed: int
    gitignore_added: list[str]


@dataclass
class DiscoveryModel:
    """Đầu vào duy nhất của docgen; dựng lại được từ DbSnapshot + ConfirmedMeanings."""

    snapshot: DbSnapshot
    ddl: dict[str, DdlBundle]
    watermarks: list[WatermarkRecommendation]
    history_pairs: list[HistoryPairAnalysis]
    column_codes: list[ColumnCodeMapping]
    business_map: list[BusinessFieldMapping]
    needs_confirmation: list[NeedsConfirmationItem]
    risks: list[Risk]
    decision_impacts: list[DecisionImpact]
    regeneration: RegenerationResult | None


# ---------------------------------------------------------------------------
# Serialize / deserialize
# ---------------------------------------------------------------------------


def to_jsonable(obj: Any) -> Any:
    """Chuyển object (dataclass, list, dict, ...) thành cấu trúc JSON thuần.

    Field có tên thuộc ``NEVER_SERIALIZE`` của dataclass bị bỏ qua.
    """
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {
            f.name: to_jsonable(getattr(obj, f.name))
            for f in dataclasses.fields(obj)
            if f.name not in NEVER_SERIALIZE
        }
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, date):
        return obj.isoformat()
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, dict):
        return {str(k): to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_jsonable(v) for v in obj]
    if isinstance(obj, (set, frozenset)):
        return [to_jsonable(v) for v in sorted(obj, key=str)]
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    raise TypeError(f"Không serialize được kiểu {type(obj).__name__}")


def to_json(obj: Any, *, indent: int | None = 2) -> str:
    """Serialize thành chuỗi JSON có thứ tự xác định (theo thứ tự field/khóa)."""
    return json.dumps(to_jsonable(obj), ensure_ascii=False, indent=indent)


_HINTS_CACHE: dict[type, dict[str, Any]] = {}


def _hints(cls: type) -> dict[str, Any]:
    hints = _HINTS_CACHE.get(cls)
    if hints is None:
        hints = typing.get_type_hints(cls)
        _HINTS_CACHE[cls] = hints
    return hints


def _dataclass_from(cls: type, data: Any) -> Any:
    if not isinstance(data, dict):
        raise TypeError(f"{cls.__name__}: cần object JSON, nhận {type(data).__name__}")
    hints = _hints(cls)
    init_fields = [f for f in dataclasses.fields(cls) if f.init]
    known = {f.name for f in init_fields}
    unknown = sorted(set(data) - known)
    if unknown:
        raise ValueError(f"{cls.__name__}: khóa không hợp lệ {unknown}")
    kwargs: dict[str, Any] = {}
    for f in init_fields:
        if f.name in data:
            kwargs[f.name] = from_jsonable(hints[f.name], data[f.name])
        elif f.name in NEVER_SERIALIZE:
            kwargs[f.name] = ""
        elif f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING:
            raise ValueError(f"{cls.__name__}: thiếu khóa '{f.name}'")
    return cls(**kwargs)


def from_jsonable(tp: Any, data: Any) -> Any:
    """Dựng lại giá trị có kiểu ``tp`` từ cấu trúc JSON thuần, kiểm tra kiểu chặt."""
    if tp is Any:
        return data
    origin = get_origin(tp)

    if origin is Literal:
        allowed = get_args(tp)
        if data not in allowed or type(data) not in {type(a) for a in allowed}:
            raise ValueError(f"Giá trị {data!r} không thuộc {list(allowed)}")
        return data

    if origin is Union or origin is types.UnionType:
        args = get_args(tp)
        if data is None:
            if type(None) in args:
                return None
            raise TypeError(f"Không chấp nhận null cho {tp}")
        last_error: Exception | None = None
        for arg in args:
            if arg is type(None):
                continue
            try:
                return from_jsonable(arg, data)
            except (TypeError, ValueError) as exc:
                last_error = exc
        raise last_error if last_error else TypeError(f"Không khớp {tp}")

    if origin is list:
        if not isinstance(data, list):
            raise TypeError(f"Cần list, nhận {type(data).__name__}")
        (item_tp,) = get_args(tp)
        return [from_jsonable(item_tp, v) for v in data]

    if origin is tuple:
        if not isinstance(data, list):
            raise TypeError(f"Cần list cho tuple, nhận {type(data).__name__}")
        args = get_args(tp)
        if len(args) == 2 and args[1] is Ellipsis:
            return tuple(from_jsonable(args[0], v) for v in data)
        if len(args) != len(data):
            raise ValueError(f"Tuple cần {len(args)} phần tử, nhận {len(data)}")
        return tuple(from_jsonable(a, v) for a, v in zip(args, data))

    if origin in (set, frozenset):
        if not isinstance(data, list):
            raise TypeError(f"Cần list cho set, nhận {type(data).__name__}")
        (item_tp,) = get_args(tp)
        return origin(from_jsonable(item_tp, v) for v in data)

    if origin is dict:
        if not isinstance(data, dict):
            raise TypeError(f"Cần object, nhận {type(data).__name__}")
        key_tp, val_tp = get_args(tp)
        return {from_jsonable(key_tp, k): from_jsonable(val_tp, v) for k, v in data.items()}

    if isinstance(tp, type) and dataclasses.is_dataclass(tp):
        return _dataclass_from(tp, data)

    if tp is datetime:
        if not isinstance(data, str):
            raise TypeError("Cần chuỗi ISO-8601 cho datetime")
        return datetime.fromisoformat(data)
    if tp is date:
        if not isinstance(data, str):
            raise TypeError("Cần chuỗi ISO-8601 cho date")
        return date.fromisoformat(data)
    if tp is Decimal:
        if isinstance(data, bool) or not isinstance(data, (str, int, float)):
            raise TypeError("Cần chuỗi hoặc số cho Decimal")
        return Decimal(str(data))
    if tp is float:
        if isinstance(data, bool):
            raise TypeError("Cần số, nhận bool")
        if isinstance(data, (int, float)):
            return float(data)
        if isinstance(data, str):
            return float(data)
        raise TypeError(f"Cần số, nhận {type(data).__name__}")
    if tp is int:
        if isinstance(data, bool) or not isinstance(data, int):
            raise TypeError(f"Cần số nguyên, nhận {type(data).__name__}")
        return data
    if tp is bool:
        if not isinstance(data, bool):
            raise TypeError(f"Cần boolean, nhận {type(data).__name__}")
        return data
    if tp is str:
        if not isinstance(data, str):
            raise TypeError(f"Cần chuỗi, nhận {type(data).__name__}")
        return data
    if tp is type(None):
        if data is not None:
            raise TypeError("Cần null")
        return None
    raise TypeError(f"Kiểu không hỗ trợ: {tp!r}")


def from_json(cls: Any, text: str) -> Any:
    """Parse chuỗi JSON và dựng lại object kiểu ``cls``."""
    return from_jsonable(cls, json.loads(text))
