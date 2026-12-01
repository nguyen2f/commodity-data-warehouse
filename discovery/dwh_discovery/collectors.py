"""Metadata collectors: inventory, số dòng, kích thước, cột, comment, constraint, index, sequence.

Design component 6; Req 4.1–4.5, 5.1–5.7, 6.1–6.3.

- Module không import ``psycopg2``: mọi truy vấn đi qua ``session.query(qid, params, idents,
  fragments)`` (``ReadOnlySession`` khi chạy thật, ``FakeSession`` trong test). Tên schema/bảng
  chỉ đi qua bind param hoặc identifier (Req 3.3).
- Các hàm ``size_class``, ``size_class_for_rows``, ``plan_row_count``, ``storage_per_row``,
  ``effective_size_class`` là hàm thuần.
- Không có kế hoạch nào chứa ``ANALYZE`` (Req 5.7); Q10 (``count(*)``) chỉ chạy cho relation
  ``table``/``partitioned_table``.

Quy ước dữ liệu:
- ``RelationInfo.reltuples`` của ``partitioned_table`` là tổng ``reltuples`` của partition con
  (Q04P, cộng dồn) khi bảng có partition; ``TableStats`` của bảng đó cộng kích thước partition con.
- ``RelationInfo.size_class`` ban đầu tính từ ước lượng (``size_class``); sau khi
  ``apply_exact_counts`` đếm chính xác thành công, được tính lại từ số đếm chính xác.
- ``TableInfo.size_class`` là size_class **hiệu lực cho profiling** (``effective_size_class``):
  Core_Tables có Q10 ``TIMEOUT`` được coi là ``LARGE``.
- ``RelationInfo.partition_of`` không được điền: Q01/Q04P không trả tên bảng cha cho từng
  partition con (chỉ ``relispartition`` và số liệu cộng dồn theo bảng cha).
- ``ColumnInfo.profile`` ban đầu là ``empty_profile()`` (chưa đo: ``method = TIMEOUT``,
  ``minmax_status = TIMEOUT``); profiler ghi đè. ``is_pii`` ban đầu ``False``; PII classifier
  chạy sau collector.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Protocol

from .errors import QueryTimeout
from .models import (
    AttributeInfo,
    ColumnInfo,
    ColumnProfile,
    ConstraintInfo,
    IndexInfo,
    MissingTableFinding,
    RelationInfo,
    RelationKind,
    RowCountMethod,
    SequenceLink,
    SizeClass,
    TableInfo,
    TableStats,
)
from .pg_array import parse_pg_array

__all__ = [
    "CORE_TABLES",
    "LARGE_TABLE_THRESHOLD",
    "RELATED_TABLES",
    "SMALL_TABLE_MAX",
    "STORAGE_ANOMALY_BYTES",
    "UNKNOWN_ESTIMATE_LABEL",
    "QID_COLUMNS",
    "QID_ATTRIBUTES",
    "QID_COMMENTS",
    "QID_CONSTRAINTS",
    "QID_EXACT_COUNT",
    "QID_INDEXES",
    "QID_OTHER_SCHEMAS",
    "QID_PARTITION_ROLLUP",
    "QID_RELATIONS",
    "QID_SEQUENCES",
    "QID_TABLE_STATS",
    "RowCountPlan",
    "Session",
    "apply_exact_counts",
    "collect_core_tables",
    "collect_inventory",
    "effective_size_class",
    "empty_profile",
    "estimated_rows_display",
    "is_large_table",
    "locate_missing",
    "plan_row_count",
    "plan_row_counts",
    "related_tables_found",
    "size_class",
    "size_class_for_rows",
    "split_core_tables",
    "storage_per_row",
    "sync_table_counts",
]

# ---------------------------------------------------------------------------
# Hằng số
# ---------------------------------------------------------------------------

CORE_TABLES: tuple[str, ...] = (
    "orders", "ordershist", "matchorders", "commodity",
    "instruments", "members", "fcm_members", "accounts",
)
RELATED_TABLES: tuple[str, ...] = ("pnl_position", "cash_trans")

SMALL_TABLE_MAX = 100_000  # Small_Table: 0 ≤ est ≤ 100.000
LARGE_TABLE_THRESHOLD = 1_000_000  # Large_Table: est > 1.000.000
STORAGE_ANOMALY_BYTES = 100 * 1024  # Req 5.8, dùng bởi risks.py

UNKNOWN_ESTIMATE_LABEL = "UNKNOWN (chưa ANALYZE)"  # Req 5.7

QID_RELATIONS = "Q01_relations"
QID_COLUMNS = "Q02_columns"
QID_ATTRIBUTES = "Q02D_attributes"
QID_COMMENTS = "Q03_comments"
QID_TABLE_STATS = "Q04_table_stats"
QID_PARTITION_ROLLUP = "Q04P_partition_rollup"
QID_CONSTRAINTS = "Q05_constraints"
QID_INDEXES = "Q06_indexes"
QID_SEQUENCES = "Q07_sequences"
QID_OTHER_SCHEMAS = "Q08_find_other_schemas"
QID_EXACT_COUNT = "Q10_exact_count"

_RELKIND_TO_KIND: dict[str, RelationKind] = {
    "r": "table",
    "p": "partitioned_table",
    "v": "view",
    "m": "matview",
    "f": "foreign_table",
}
_COUNTABLE_KINDS = frozenset({"table", "partitioned_table"})
_NO_COUNT_KINDS = frozenset({"view", "foreign_table"})
_CONSTRAINT_ORDER = {"p": 0, "u": 1, "c": 2, "f": 3}
_NEXTVAL_RE = re.compile(r"^\s*nextval\(\s*'((?:[^']|'')+)'", re.IGNORECASE)


class Session(Protocol):
    """API tối thiểu collector cần (``ReadOnlySession``/``FakeSession``)."""

    def query(
        self,
        qid: str,
        params: Mapping[str, Any] | None = None,
        idents: Mapping[str, Any] | None = None,
        fragments: Mapping[str, Any] | None = None,
    ) -> list[dict[str, Any]]: ...


# ---------------------------------------------------------------------------
# Chuyển đổi giá trị
# ---------------------------------------------------------------------------


def _int(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, Decimal)):
        return int(value)
    if isinstance(value, float):
        return int(value)
    return int(str(value).strip())


def _int0(value: Any) -> int:
    v = _int(value)
    return 0 if v is None else v


def _str(value: Any) -> str | None:
    return None if value is None else str(value)


def _bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, str):
        return value.strip().upper() in ("YES", "Y", "TRUE", "T", "ON", "1")
    return bool(value)


def _dt(value: Any) -> datetime | None:
    if value is None or isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value))


def _char(value: Any) -> str:
    """Giá trị kiểu ``"char"`` của catalog (có thể là ``str``, ``bytes`` hoặc ``None``)."""
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("ascii", "replace")
    return str(value).strip("\x00 ").strip()


def _name_list(value: Any) -> list[str | None]:
    """Mảng ``name[]`` từ driver: list (đã typecast) hoặc literal ``{a,b}``."""
    if value is None:
        return []
    if isinstance(value, str):
        return parse_pg_array(value)
    return [None if v is None else str(v) for v in value]


def _names(value: Any) -> list[str]:
    return [v for v in _name_list(value) if v is not None]


# ---------------------------------------------------------------------------
# Hàm thuần: size_class, kế hoạch đếm dòng, storage_per_row
# ---------------------------------------------------------------------------


def size_class_for_rows(rows: int) -> SizeClass:
    """Phân loại theo số dòng đã biết (≥ 0): SMALL ≤ 100.000 < REGULAR ≤ 1.000.000 < LARGE."""
    if rows < 0:
        return "UNKNOWN"
    if rows <= SMALL_TABLE_MAX:
        return "SMALL"
    if rows <= LARGE_TABLE_THRESHOLD:
        return "REGULAR"
    return "LARGE"


def size_class(rel: RelationInfo) -> SizeClass:
    """``UNKNOWN`` khi ``reltuples = -1`` (âm) hoặc không có thống kê; ngược lại theo ``reltuples``.

    Với ``partitioned_table``, ``reltuples`` đã là giá trị cộng dồn partition (``collect_inventory``).
    """
    if rel.reltuples < 0 or not rel.has_stats:
        return "UNKNOWN"
    return size_class_for_rows(rel.reltuples)


@dataclass(frozen=True)
class RowCountPlan:
    """Kế hoạch đếm dòng của một relation. ``run_exact`` đúng thì chạy Q10 (``count(*)``)."""

    method: RowCountMethod
    run_exact: bool


def plan_row_count(rel: RelationInfo, is_core: bool) -> RowCountPlan:
    """Bảng quyết định của design (component 6; Req 5.4–5.7). Không bao giờ chứa ``ANALYZE``.

    | relation | điều kiện | method | Q10 |
    | view, foreign table | — | NOT_APPLICABLE | không |
    | matview | UNKNOWN | UNKNOWN | không |
    | matview | còn lại | ESTIMATE | không |
    | Core_Tables | SMALL, REGULAR, UNKNOWN | EXACT | có |
    | Core_Tables | LARGE | ESTIMATE | không |
    | ngoài Core_Tables | SMALL | EXACT | có |
    | ngoài Core_Tables | REGULAR, LARGE | ESTIMATE | không |
    | ngoài Core_Tables | UNKNOWN | UNKNOWN | không |
    """
    if rel.kind in _NO_COUNT_KINDS:
        return RowCountPlan("NOT_APPLICABLE", False)
    sc = size_class(rel)
    if rel.kind == "matview":
        return RowCountPlan("UNKNOWN" if sc == "UNKNOWN" else "ESTIMATE", False)
    if rel.kind not in _COUNTABLE_KINDS:  # pragma: no cover - RelationKind đã giới hạn
        return RowCountPlan("NOT_APPLICABLE", False)
    if is_core:
        if sc == "LARGE":
            return RowCountPlan("ESTIMATE", False)
        return RowCountPlan("EXACT", True)
    if sc == "SMALL":
        return RowCountPlan("EXACT", True)
    if sc == "UNKNOWN":
        return RowCountPlan("UNKNOWN", False)
    return RowCountPlan("ESTIMATE", False)


def plan_row_counts(inventory: Iterable[RelationInfo]) -> dict[int, RowCountPlan]:
    """Kế hoạch cho mọi relation, khóa theo ``relid``."""
    return {rel.relid: plan_row_count(rel, rel.is_core) for rel in inventory}


def storage_per_row(total_bytes: int, row_count: int) -> float:
    """Storage_Per_Row = ``total_bytes / max(row_count, 1)`` (Req 5.8)."""
    return total_bytes / max(row_count, 1)


def effective_size_class(rel: RelationInfo) -> SizeClass:
    """size_class dùng cho profiling.

    - Đếm chính xác thành công: tính lại từ ``row_count``.
    - Core_Tables có Q10 ``TIMEOUT``: ``LARGE`` (design: xử lý như Large_Table ở profiling).
    - Còn lại: ``rel.size_class`` (hoặc tính từ ước lượng).
    """
    if rel.row_count_method == "EXACT" and rel.row_count is not None:
        return size_class_for_rows(rel.row_count)
    if rel.row_count_method == "TIMEOUT" and rel.is_core:
        return "LARGE"
    return rel.size_class if rel.size_class is not None else size_class(rel)


def is_large_table(table: TableInfo | RelationInfo) -> bool:
    """Bảng được xử lý như Large_Table ở profiling (gồm Core_Tables có Q10 ``TIMEOUT``)."""
    if isinstance(table, RelationInfo):
        return effective_size_class(table) == "LARGE"
    return table.size_class == "LARGE" or table.row_count_method == "TIMEOUT"


def estimated_rows_display(rel: RelationInfo) -> str:
    """Số dòng ước lượng để hiển thị; ``UNKNOWN (chưa ANALYZE)`` khi không có ước lượng (Req 5.7)."""
    if rel.kind in _NO_COUNT_KINDS:
        return "N/A"
    if size_class(rel) == "UNKNOWN":
        return UNKNOWN_ESTIMATE_LABEL
    return str(rel.reltuples)


def empty_profile() -> ColumnProfile:
    """Profile chưa đo; profiler ghi đè. Mặc định thận trọng: ``TIMEOUT`` (chưa có số đo)."""
    return ColumnProfile(
        total_rows=None, null_count=None, null_ratio=None, distinct_count=None,
        distinct_na=False, min_value=None, max_value=None, minmax_status="TIMEOUT",
        method="TIMEOUT", pg_stats=None, observed_values=None, observed_truncated=False,
    )


# ---------------------------------------------------------------------------
# Inventory (Q01 + Q04 + Q04P [+ Q05 cho trạng thái PK])
# ---------------------------------------------------------------------------


def _stats_from_row(row: Mapping[str, Any]) -> TableStats:
    return TableStats(
        total_bytes=_int0(row.get("total_bytes")),
        heap_bytes=_int0(row.get("heap_bytes")),
        index_bytes=_int0(row.get("index_bytes")),
        n_live_tup=_int(row.get("n_live_tup")),
        n_dead_tup=_int(row.get("n_dead_tup")),
        n_tup_ins=_int(row.get("n_tup_ins")),
        n_tup_upd=_int(row.get("n_tup_upd")),
        n_tup_del=_int(row.get("n_tup_del")),
        last_vacuum=_dt(row.get("last_vacuum")),
        last_autovacuum=_dt(row.get("last_autovacuum")),
        last_analyze=_dt(row.get("last_analyze")),
        last_autoanalyze=_dt(row.get("last_autoanalyze")),
        storage_per_row=None,
    )


def collect_inventory(s: Session, schema: str, *, with_pk: bool = True) -> list[RelationInfo]:
    """Mọi relation trong ``schema`` (Req 4.1, 4.5, 5.1–5.3), sắp theo tên.

    - Q01: danh sách relation (``r, p, v, m, f``), ``reltuples``, ``partkey``.
    - Q04: kích thước và thống kê cho ``r, p, m`` (``has_stats`` từ ``pg_stat_user_tables``).
    - Q04P: cộng dồn số dòng ước lượng và kích thước partition con cho bảng ``p`` có partition.
    - Q05 (``with_pk``): trạng thái có PK cho mọi bảng ``r``/``p`` (Req 15.3).

    ``row_count_method`` ban đầu theo ``plan_row_count``; số dòng ước lượng được điền cho
    ``ESTIMATE``. Q10 chỉ chạy trong ``apply_exact_counts``.
    """
    rel_rows = s.query(QID_RELATIONS, {"schema": schema})
    stat_rows = s.query(QID_TABLE_STATS, {"schema": schema})
    stats_by_relid = {_int(r.get("relid")): r for r in stat_rows}

    core = set(CORE_TABLES)
    related = set(RELATED_TABLES)
    inventory: list[RelationInfo] = []
    for row in rel_rows:
        relkind = _char(row.get("relkind"))
        kind = _RELKIND_TO_KIND.get(relkind)
        if kind is None:
            continue  # Q01 chỉ trả r/p/v/m/f; phòng thủ cho giá trị lạ
        relid = _int0(row.get("relid"))
        name = str(row.get("rel_name"))
        stat = stats_by_relid.get(relid)
        reltuples = _int(row.get("reltuples"))
        if reltuples is None and stat is not None:
            reltuples = _int(stat.get("reltuples"))
        has_stats = bool(stat is not None and _bool(stat.get("has_stats")))
        inventory.append(RelationInfo(
            relid=relid,
            schema=str(row.get("schema_name") or schema),
            name=name,
            kind=kind,
            partition_of=None,
            partkey=_str(row.get("partkey")),
            reltuples=-1 if reltuples is None else reltuples,
            has_stats=has_stats,
            row_count=None,
            row_count_method="UNKNOWN",
            size_class=None,
            stats=_stats_from_row(stat) if stat is not None else None,
            has_pk=None,
            is_core=name in core,
            is_related=name in related,
        ))

    partitioned = [r for r in inventory if r.kind == "partitioned_table"]
    if partitioned:
        rollup_rows = s.query(QID_PARTITION_ROLLUP, {"relids": [r.relid for r in partitioned]})
        rollup = {_int(r.get("parent_relid")): r for r in rollup_rows}
        for rel in partitioned:
            agg = rollup.get(rel.relid)
            if agg is None or _int0(agg.get("n_partitions")) == 0:
                continue
            rel.reltuples = _int0(agg.get("est_rows"))
            rel.has_stats = True
            base = rel.stats or _stats_from_row({})
            base.total_bytes += _int0(agg.get("total_bytes"))
            base.heap_bytes += _int0(agg.get("heap_bytes"))
            base.index_bytes += _int0(agg.get("index_bytes"))
            rel.stats = base

    if with_pk:
        tables = [r.name for r in inventory if r.kind in _COUNTABLE_KINDS]
        if tables:
            con_rows = s.query(QID_CONSTRAINTS, {"schema": schema, "tables": tables})
            with_pk_names = {
                str(r.get("table_name")) for r in con_rows if _char(r.get("contype")) == "p"
            }
            for rel in inventory:
                if rel.kind in _COUNTABLE_KINDS:
                    rel.has_pk = rel.name in with_pk_names

    for rel in inventory:
        if rel.kind in _NO_COUNT_KINDS:
            rel.size_class = None
        else:
            rel.size_class = size_class(rel)
        plan = plan_row_count(rel, rel.is_core)
        rel.row_count_method = plan.method
        rel.row_count = rel.reltuples if plan.method == "ESTIMATE" else None

    inventory.sort(key=lambda r: r.name)
    return inventory


def related_tables_found(inventory: Iterable[RelationInfo]) -> list[RelationInfo]:
    """Related_Tables có trong schema (tên và loại đối tượng, Req 4.5), theo thứ tự ``RELATED_TABLES``."""
    by_name = {r.name: r for r in inventory if r.is_related}
    return [by_name[n] for n in RELATED_TABLES if n in by_name]


def split_core_tables(inventory: Iterable[RelationInfo]) -> tuple[list[str], list[str]]:
    """(Core_Tables có trong schema, Core_Tables vắng mặt), theo thứ tự ``CORE_TABLES``."""
    names = {r.name for r in inventory}
    present = [t for t in CORE_TABLES if t in names]
    missing = [t for t in CORE_TABLES if t not in names]
    return present, missing


# ---------------------------------------------------------------------------
# Đếm chính xác (Q10)
# ---------------------------------------------------------------------------


def apply_exact_counts(
    s: Session,
    inventory: Sequence[RelationInfo],
    plans: Mapping[int, RowCountPlan] | None = None,
) -> None:
    """Áp kế hoạch đếm dòng (Req 5.4–5.7) và tính Storage_Per_Row cho Core_Tables.

    - ``run_exact``: chạy Q10; thành công → ``EXACT`` và ``size_class`` tính lại từ số đếm;
      ``QueryTimeout`` → ``TIMEOUT``, ``row_count = None`` (Core_Tables được xử lý như
      Large_Table ở profiling, xem ``effective_size_class``). Lỗi khác được raise lên.
    - Không ``run_exact``: ``row_count_method`` theo kế hoạch; ``ESTIMATE`` dùng ``reltuples``.
    - Q10 không bao giờ chạy cho view, foreign table, matview (raise ``ValueError`` nếu kế hoạch
      truyền vào yêu cầu như vậy).
    """
    plans = dict(plans) if plans is not None else {}
    for rel in inventory:
        plan = plans.get(rel.relid) or plan_row_count(rel, rel.is_core)
        if not plan.run_exact:
            rel.row_count_method = plan.method
            rel.row_count = rel.reltuples if plan.method == "ESTIMATE" else None
            continue
        if rel.kind not in _COUNTABLE_KINDS:
            raise ValueError(f"Q10 chỉ chạy cho bảng (table/partitioned_table), nhận {rel.kind}")
        try:
            rows = s.query(QID_EXACT_COUNT, None, {"schema": rel.schema, "table": rel.name})
        except QueryTimeout:
            rel.row_count = None
            rel.row_count_method = "TIMEOUT"
            continue
        n = _int(rows[0].get("n")) if rows else None
        if n is None:
            rel.row_count = None
            rel.row_count_method = "TIMEOUT"
            continue
        rel.row_count = n
        rel.row_count_method = "EXACT"
        rel.size_class = size_class_for_rows(n)

    for rel in inventory:
        if rel.is_core and rel.stats is not None:
            rows_known = rel.row_count
            if rows_known is None and size_class(rel) != "UNKNOWN":
                rows_known = rel.reltuples
            rel.stats.storage_per_row = (
                None if rows_known is None else storage_per_row(rel.stats.total_bytes, rows_known)
            )


# ---------------------------------------------------------------------------
# Core_Tables (Q02, Q02D, Q03, Q05, Q06, Q07)
# ---------------------------------------------------------------------------


def _group(rows: Iterable[Mapping[str, Any]]) -> dict[str, list[Mapping[str, Any]]]:
    out: dict[str, list[Mapping[str, Any]]] = {}
    for r in rows:
        out.setdefault(str(r.get("table_name")), []).append(r)
    return out


def _attribute(row: Mapping[str, Any]) -> AttributeInfo:
    identity = _char(row.get("attidentity"))
    generated = _char(row.get("attgenerated"))
    return AttributeInfo(
        attnum=_int0(row.get("attnum")),
        name=str(row.get("attname")),
        type_sql=str(row.get("type_sql")),
        not_null=_bool(row.get("attnotnull")),
        identity=identity if identity in ("a", "d") else "",  # type: ignore[arg-type]
        generated="s" if generated == "s" else "",
        default_expr=_str(row.get("default_expr")),
    )


def _constraint(row: Mapping[str, Any]) -> ConstraintInfo | None:
    contype = _char(row.get("contype"))
    if contype not in _CONSTRAINT_ORDER:
        return None
    return ConstraintInfo(
        name=str(row.get("conname")),
        type=contype,  # type: ignore[arg-type]
        columns=_names(row.get("columns")),
        definition=str(row.get("definition") or ""),
        ref_schema=_str(row.get("ref_schema")),
        ref_table=_str(row.get("ref_table")),
        ref_columns=_names(row.get("ref_columns")),
    )


def _index(row: Mapping[str, Any]) -> IndexInfo:
    columns = _name_list(row.get("columns"))
    n_key = _int(row.get("indnkeyatts"))
    return IndexInfo(
        name=str(row.get("index_name")),
        columns=columns,
        n_key_columns=len(columns) if n_key is None else n_key,
        is_unique=_bool(row.get("indisunique")),
        is_primary=_bool(row.get("indisprimary")),
        method=str(row.get("method") or ""),
        definition=str(row.get("definition") or ""),
        constraint_name=_str(row.get("constraint_name")),
    )


def _nextval_sequence(default: str | None) -> str | None:
    if not default:
        return None
    m = _NEXTVAL_RE.match(default)
    if m is None:
        return None
    return m.group(1).replace("''", "'")


def _is_nextval(default: str | None) -> bool:
    return bool(default) and default.strip().lower().startswith("nextval(")  # type: ignore[union-attr]


def _sequences(
    columns: Sequence[ColumnInfo], seq_rows: Iterable[Mapping[str, Any]]
) -> list[SequenceLink]:
    """Sequence gắn cột (Req 6.3): Q07 (OWNED/IDENTITY), ``is_identity``, default ``nextval(``."""
    by_col: dict[str, list[SequenceLink]] = {}
    for r in seq_rows:
        col = str(r.get("column_name"))
        deptype = _char(r.get("deptype"))
        kind = "IDENTITY" if deptype == "i" else "OWNED"
        link = SequenceLink(column=col, sequence_name=_str(r.get("sequence_name")), kind=kind)
        if link not in by_col.setdefault(col, []):
            by_col[col].append(link)
    for c in columns:
        links = by_col.setdefault(c.name, [])
        if c.is_identity and not any(l.kind == "IDENTITY" for l in links):
            links.append(SequenceLink(column=c.name, sequence_name=None, kind="IDENTITY"))
        if _is_nextval(c.default):
            seq = _nextval_sequence(c.default)
            known = {l.sequence_name for l in links if l.sequence_name}
            short = seq.split(".")[-1].strip('"') if seq else None
            if not links or (seq and seq not in known and short not in known):
                links.append(SequenceLink(column=c.name, sequence_name=seq, kind="DEFAULT_NEXTVAL"))
    order = {c.name: c.ordinal for c in columns}
    kind_order = {"OWNED": 0, "IDENTITY": 1, "DEFAULT_NEXTVAL": 2}
    out = [l for links in by_col.values() for l in links]
    out.sort(key=lambda l: (order.get(l.column, 1 << 30), l.column, kind_order[l.kind],
                            l.sequence_name or ""))
    return out


def collect_core_tables(
    s: Session,
    schema: str,
    present: Sequence[str],
    *,
    inventory: Iterable[RelationInfo] | None = None,
) -> dict[str, TableInfo]:
    """Metadata chi tiết của các Core_Tables có trong ``schema`` (Req 4.2, 4.3, 6.1–6.3).

    Mỗi query chạy một lần cho cả danh sách ``present``. ``inventory`` (nếu có) cung cấp
    ``row_count``, ``row_count_method`` và size_class hiệu lực; gọi ``sync_table_counts`` để cập
    nhật lại sau ``apply_exact_counts``. Kết quả theo thứ tự ``present``.
    """
    tables = list(dict.fromkeys(present))
    if not tables:
        return {}
    params = {"schema": schema, "tables": tables}
    col_rows = _group(s.query(QID_COLUMNS, params))
    attr_rows = _group(s.query(QID_ATTRIBUTES, params))
    comment_rows = _group(s.query(QID_COMMENTS, params))
    con_rows = _group(s.query(QID_CONSTRAINTS, params))
    idx_rows = _group(s.query(QID_INDEXES, params))
    seq_rows = _group(s.query(QID_SEQUENCES, params))

    rel_by_name = {r.name: r for r in (inventory or ()) if r.schema == schema}
    out: dict[str, TableInfo] = {}
    for name in tables:
        attributes = sorted((_attribute(r) for r in attr_rows.get(name, [])), key=lambda a: a.attnum)
        attnum_to_name = {a.attnum: a.name for a in attributes}

        table_comment: str | None = None
        col_comments: dict[str, str] = {}
        for r in comment_rows.get(name, []):
            attnum = _int0(r.get("attnum"))
            text = _str(r.get("description"))
            if attnum == 0:
                table_comment = text
            else:
                col = _str(r.get("column_name")) or attnum_to_name.get(attnum)
                if col is not None and text is not None:
                    col_comments[col] = text

        constraints = [c for c in (_constraint(r) for r in con_rows.get(name, [])) if c is not None]
        constraints.sort(key=lambda c: (_CONSTRAINT_ORDER[c.type], c.name))
        pk_cols = {col for c in constraints if c.type == "p" for col in c.columns}
        fk_cols = {col for c in constraints if c.type == "f" for col in c.columns}

        indexes = sorted((_index(r) for r in idx_rows.get(name, [])), key=lambda i: i.name)

        columns: list[ColumnInfo] = []
        for r in col_rows.get(name, []):
            cname = str(r.get("column_name"))
            columns.append(ColumnInfo(
                name=cname,
                ordinal=_int0(r.get("ordinal_position")),
                data_type=str(r.get("data_type")),
                udt_name=_str(r.get("udt_name")),
                char_max_len=_int(r.get("character_maximum_length")),
                num_precision=_int(r.get("numeric_precision")),
                num_scale=_int(r.get("numeric_scale")),
                is_nullable=_bool(r.get("is_nullable")),
                default=_str(r.get("column_default")),
                is_identity=_bool(r.get("is_identity")),
                comment=col_comments.get(cname),
                is_pk=cname in pk_cols,
                is_fk=cname in fk_cols,
                is_pii=False,
                pii_reason=None,
                value_class=None,
                source_tag="LIVE",
                profile=empty_profile(),
                meaning=None,
            ))
        columns.sort(key=lambda c: c.ordinal)

        rel = rel_by_name.get(name)
        out[name] = TableInfo(
            schema=schema,
            name=name,
            comment=table_comment,
            source_tag="LIVE",
            size_class=effective_size_class(rel) if rel is not None else "UNKNOWN",
            row_count=rel.row_count if rel is not None else None,
            row_count_method=rel.row_count_method if rel is not None else "UNKNOWN",
            columns=columns,
            attributes=attributes,
            constraints=constraints,
            indexes=indexes,
            sequences=_sequences(columns, seq_rows.get(name, [])),
        )
    return out


def sync_table_counts(tables: Mapping[str, TableInfo], inventory: Iterable[RelationInfo]) -> None:
    """Chép ``row_count``, ``row_count_method`` và size_class hiệu lực từ inventory sang ``TableInfo``."""
    by_key = {(r.schema, r.name): r for r in inventory}
    for t in tables.values():
        rel = by_key.get((t.schema, t.name))
        if rel is None:
            continue
        t.row_count = rel.row_count
        t.row_count_method = rel.row_count_method
        t.size_class = effective_size_class(rel)


# ---------------------------------------------------------------------------
# Core_Tables vắng mặt (Q08)
# ---------------------------------------------------------------------------


def locate_missing(s: Session, schema: str, missing: Sequence[str]) -> list[MissingTableFinding]:
    """Tìm relation cùng tên ở schema khác (Req 4.4). Không khảo sát bảng tìm được."""
    findings: list[MissingTableFinding] = []
    for name in dict.fromkeys(missing):
        rows = s.query(QID_OTHER_SCHEMAS, {"name": name, "schema": schema})
        found = sorted({(str(r.get("schema_name")), _char(r.get("relkind"))) for r in rows})
        findings.append(MissingTableFinding(table=name, found_in=found))
    return findings
