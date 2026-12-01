"""Risk engine (design component 18; Req 4.4, 5.8, 6.6, 7.4, 8.9, 9.5, 10.4, 10.5, 15.6).

Mỗi ``Risk`` gồm ``code, table, column, evidence, impact``. ``impact`` lấy từ ``IMPACTS``
theo mã (template cố định). ``evidence`` chỉ chứa tên bảng/cột, số đếm, kích thước, thời điểm
thống kê, phương pháp đo và ghi chú catalog; không bao giờ chứa giá trị dữ liệu của cột (kể cả
giá trị mã hay giá trị PII). Danh sách giá trị mã quan sát được nằm trong ``DATA_DICTIONARY.md``
(Req 10.5), không lặp lại ở đây.

| Mã | Điều kiện |
|---|---|
| ``MISSING_PK`` | Core_Tables không có constraint ``p`` (Q05) |
| ``MISSING_FK`` | Quan hệ ``INFERRED`` có ``key_side = True`` không có FK vật lý (một risk cho mỗi cặp cột không thứ tự) |
| ``NULLABLE_BUSINESS_KEY`` | Cột thuộc ``meanings.business_key_columns`` có ``is_nullable`` hoặc ``null_count > 0`` |
| ``STORAGE_ANOMALY`` | Core_Tables có ``total_bytes / max(row_count, 1) > 102.400`` |
| ``UNMAPPED_CODE`` | ``ColumnCodeMapping.status = UNMAPPED_CODE``; khi ``allcode`` không dùng được, bằng chứng nêu ``AllcodeSnapshot.note`` |
| ``NO_WATERMARK`` | Đề xuất watermark không phải ``INCREMENTAL`` (``watermark.no_watermark_risk``) |
| ``STALE_STATS`` | Core_Tables có ``max(last_analyze, last_autoanalyze)`` rỗng hoặc cũ hơn 30 ngày so với ``discovered_at`` |
| ``CORE_TABLE_NOT_IN_FCOM`` | Core_Tables vắng mặt trong ``SOURCE_SCHEMA``, kèm kết quả Q08 |

Thứ tự kết quả xác định: theo ``RISK_CODES``, rồi ``table``, ``column``, ``evidence``.
Module là phân tích thuần: không kết nối DB, không ghi file.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta

from .code_values import resolve_allcode_columns
from .collectors import CORE_TABLES, STORAGE_ANOMALY_BYTES, size_class, storage_per_row
from .meanings import business_key_columns
from .models import (
    AllcodeSnapshot,
    BusinessFieldMapping,
    CandidateKeySearch,
    ColumnCodeMapping,
    DbSnapshot,
    DiscoveryModel,
    MissingTableFinding,
    RelationInfo,
    Relationship,
    Risk,
    RiskCode,
    TableInfo,
    WatermarkRecommendation,
)
from .watermark import no_watermark_risk

__all__ = [
    "IMPACTS",
    "RISK_CODES",
    "STALE_STATS_DAYS",
    "STORAGE_ANOMALY_BYTES",
    "allcode_usable",
    "build_risks",
    "core_table_not_in_fcom_risks",
    "count_by_code",
    "missing_fk_risks",
    "missing_pk_risks",
    "no_watermark_risks",
    "nullable_business_key_risks",
    "risks_for_model",
    "sort_risks",
    "stale_stats_risks",
    "storage_anomaly_risks",
    "unmapped_code_risks",
]

RISK_CODES: tuple[RiskCode, ...] = (
    "MISSING_PK", "MISSING_FK", "NULLABLE_BUSINESS_KEY", "STORAGE_ANOMALY",
    "UNMAPPED_CODE", "NO_WATERMARK", "STALE_STATS", "CORE_TABLE_NOT_IN_FCOM",
)
_CODE_RANK = {c: i for i, c in enumerate(RISK_CODES)}

STALE_STATS_DAYS = 30

# Template tác động tới DWH theo mã (Req 15.6).
IMPACTS: dict[str, str] = {
    "MISSING_PK": (
        "Không có khóa vật lý xác định grain: DWH phải dùng Candidate_Business_Key (cần xác nhận) "
        "hoặc surrogate key, và kiểm tra trùng dòng khi nạp"
    ),
    "MISSING_FK": (
        "Quan hệ chỉ là suy luận, DB không bảo đảm toàn vẹn tham chiếu: ETL cần kiểm tra orphan "
        "và gán unknown member cho dimension khi không tìm thấy bản ghi cha"
    ),
    "NULLABLE_BUSINESS_KEY": (
        "Khóa nghiệp vụ có thể null: dòng null không ghép được với dimension/fact, cần quy tắc "
        "làm sạch hoặc unknown member trước khi nạp"
    ),
    "STORAGE_ANOMALY": (
        "Kích thước không tương xứng số dòng: quét toàn bảng và incremental load tốn I/O hơn dự "
        "kiến; số dòng hiện tại có thể không phản ánh khối lượng dữ liệu thật (dữ liệu đã bị "
        "xóa/chuyển đi), cần điều tra trước khi chọn chiến lược nạp"
    ),
    "UNMAPPED_CODE": (
        "Không có diễn giải giá trị mã: dimension/thuộc tính mã thiếu mô tả nghiệp vụ, cần "
        "Data_Engineer hoặc business cung cấp bảng mã"
    ),
    "NO_WATERMARK": "Không tải incremental được; phải dùng FULL_LOAD hoặc SNAPSHOT_DIFF",
    "STALE_STATS": (
        "Thống kê planner cũ hoặc chưa có: số dòng ước lượng và pg_stats kém tin cậy, truy vấn "
        "trích xuất có thể chọn kế hoạch kém"
    ),
    "CORE_TABLE_NOT_IN_FCOM": (
        "Bảng cốt lõi không có trong schema nguồn: thiếu nguồn cho fact/dimension tương ứng, cần "
        "xác nhận vị trí bảng trước Phase 2"
    ),
}

_RELKIND_LABEL = {
    "r": "table", "p": "partitioned_table", "v": "view", "m": "matview", "f": "foreign_table",
}
_TABLE_KINDS = frozenset({"table", "partitioned_table"})


# ---------------------------------------------------------------------------
# Tiện ích
# ---------------------------------------------------------------------------


def _risk(code: RiskCode, table: str | None, column: str | None, evidence: str) -> Risk:
    return Risk(code=code, table=table, column=column, evidence=evidence, impact=IMPACTS[code])


def _s(value: object) -> str:
    if value is None:
        return "chưa có"
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _tables_of(tables: Mapping[str, TableInfo] | Iterable[TableInfo]) -> list[TableInfo]:
    items = list(tables.values()) if isinstance(tables, Mapping) else list(tables)
    return sorted(items, key=lambda t: (t.name, t.schema))


def sort_risks(risks: Iterable[Risk]) -> list[Risk]:
    """Thứ tự xác định: mã (theo ``RISK_CODES``), bảng, cột, bằng chứng."""
    return sorted(
        risks,
        key=lambda r: (_CODE_RANK.get(r.code, len(RISK_CODES)), r.table or "", r.column or "", r.evidence),
    )


def count_by_code(risks: Iterable[Risk]) -> dict[str, int]:
    """Số risk theo từng mã, đủ mọi mã trong ``RISK_CODES`` (mã không có risk → 0)."""
    counter = Counter(r.code for r in risks)
    return {code: counter.get(code, 0) for code in RISK_CODES}


# ---------------------------------------------------------------------------
# MISSING_PK (Req 6.6)
# ---------------------------------------------------------------------------


def _has_pk(table: TableInfo) -> bool:
    return any(c.type == "p" for c in table.constraints)


def missing_pk_risks(
    tables: Mapping[str, TableInfo] | Iterable[TableInfo],
    candidate_keys: Mapping[str, CandidateKeySearch] | None = None,
) -> list[Risk]:
    """``MISSING_PK`` cho mỗi bảng không có constraint ``p``."""
    candidate_keys = candidate_keys or {}
    out: list[Risk] = []
    for t in _tables_of(tables):
        if _has_pk(t):
            continue
        parts = ["Q05: không có constraint PRIMARY KEY (contype = 'p')"]
        search = candidate_keys.get(t.name)
        if search is not None:
            if search.candidate_keys:
                keys = "; ".join("(" + ", ".join(k.columns) + ")" for k in search.candidate_keys)
                parts.append(f"Candidate_Business_Key (INFERRED): {keys}")
            else:
                parts.append("chưa tìm được khóa nghiệp vụ ứng viên")
        out.append(_risk("MISSING_PK", t.name, None, "; ".join(parts)))
    return out


# ---------------------------------------------------------------------------
# MISSING_FK (Req 7.4)
# ---------------------------------------------------------------------------


def _end(table: str, columns: Sequence[str]) -> tuple[str, tuple[str, ...]]:
    return table, tuple(columns)


def _fmt_end(end: tuple[str, tuple[str, ...]]) -> str:
    return f"{end[0]}.{', '.join(end[1])}" if len(end[1]) == 1 else f"{end[0]}.({', '.join(end[1])})"


def _fmt_orphan(rel: Relationship) -> str:
    if rel.orphan_method == "NOT_APPLICABLE":
        return "chưa kiểm tra orphan"
    if rel.orphan_method == "TIMEOUT":
        return "orphan: TIMEOUT"
    ratio = "N/A" if rel.orphan_ratio is None else f"{rel.orphan_ratio:.4f}"
    return (
        f"orphan {_s(rel.orphan_rows)}/{_s(rel.non_null_rows)} dòng khác null "
        f"(tỷ lệ {ratio}, tổng {_s(rel.child_rows)} dòng) [{rel.orphan_method}]"
    )


def missing_fk_risks(rels: Iterable[Relationship]) -> list[Risk]:
    """``MISSING_FK``: một risk cho mỗi cặp cột không thứ tự có quan hệ ``key_side = True``
    mà không có FK vật lý. Hai quan hệ ngược chiều của cùng cặp gộp thành một risk.
    """
    rels = list(rels)
    fk_pairs = {
        frozenset({_end(r.from_table, r.from_columns), _end(r.to_table, r.to_columns)})
        for r in rels if r.kind == "FK"
    }
    groups: dict[frozenset, list[Relationship]] = {}
    for r in rels:
        if r.kind == "FK" or not r.key_side:
            continue
        pair = frozenset({_end(r.from_table, r.from_columns), _end(r.to_table, r.to_columns)})
        if pair in fk_pairs:
            continue
        groups.setdefault(pair, []).append(r)

    out: list[Risk] = []
    for group in groups.values():
        group.sort(key=lambda r: (r.from_table, r.from_columns, r.to_table, r.to_columns))
        first = group[0]
        directions = []
        for r in group:
            kind = r.key_side_kind or "?"
            composite = ", khóa ghép" if r.composite_key else ""
            directions.append(
                f"{_fmt_end(_end(r.from_table, r.from_columns))} → {_fmt_end(_end(r.to_table, r.to_columns))} "
                f"(phía khóa {kind}{composite}; {_fmt_orphan(r)})"
            )
        evidence = (
            f"Quan hệ INFERRED theo match_rule {first.match_rule}, không có FK vật lý: "
            + "; ".join(directions)
        )
        out.append(_risk("MISSING_FK", first.from_table, ", ".join(first.from_columns), evidence))
    return out


# ---------------------------------------------------------------------------
# NULLABLE_BUSINESS_KEY (Req 8.9)
# ---------------------------------------------------------------------------


def nullable_business_key_risks(
    tables: Mapping[str, TableInfo] | Iterable[TableInfo],
    candidate_keys: Mapping[str, CandidateKeySearch] | None = None,
    business_map: Iterable[BusinessFieldMapping] = (),
) -> list[Risk]:
    """Cột thuộc ``business_key_columns`` khai báo nullable hoặc có ``null_count > 0``."""
    candidate_keys = candidate_keys or {}
    bmap = list(business_map)
    out: list[Risk] = []
    for t in _tables_of(tables):
        search = candidate_keys.get(t.name)
        bk = business_key_columns(t, search, bmap)
        if not bk:
            continue
        pk_cols = {c.name for c in t.columns if c.is_pk}
        for con in t.constraints:
            if con.type == "p":
                pk_cols.update(con.columns)
        cbk_cols = {c for k in (search.candidate_keys if search else []) for c in k.columns}
        for col in sorted(t.columns, key=lambda c: c.ordinal):
            if col.name not in bk:
                continue
            null_count = col.profile.null_count
            has_nulls = null_count is not None and null_count > 0
            if not (col.is_nullable or has_nulls):
                continue
            if col.name in pk_cols:
                reason = "PK"
            elif col.name in cbk_cols:
                reason = "Candidate_Business_Key"
            else:
                reason = "business_map (INFERRED)"
            parts = [f"Khóa nghiệp vụ theo {reason}"]
            parts.append(f"is_nullable = {'YES' if col.is_nullable else 'NO'}")
            if null_count is not None:
                total = col.profile.total_rows
                parts.append(f"null_count = {null_count}/{_s(total)} [{col.profile.method}]")
            else:
                parts.append(f"null_count = chưa đo [{col.profile.method}]")
            out.append(_risk("NULLABLE_BUSINESS_KEY", t.name, col.name, "; ".join(parts)))
    return out


# ---------------------------------------------------------------------------
# STORAGE_ANOMALY (Req 5.8)
# ---------------------------------------------------------------------------


def _core_relations(
    relations: Iterable[RelationInfo], core_names: set[str],
) -> list[RelationInfo]:
    return sorted(
        (r for r in relations if (r.is_core or r.name in core_names) and r.kind in _TABLE_KINDS
         and r.partition_of is None),
        key=lambda r: (r.name, r.schema),
    )


def _row_count_for(rel: RelationInfo, table: TableInfo | None) -> tuple[int | None, str]:
    if rel.row_count is not None:
        return rel.row_count, rel.row_count_method
    if table is not None and table.row_count is not None:
        return table.row_count, table.row_count_method
    if size_class(rel) != "UNKNOWN":
        return rel.reltuples, "ESTIMATE"
    return None, rel.row_count_method


def storage_anomaly_risks(
    relations: Iterable[RelationInfo],
    core_tables: Mapping[str, TableInfo] | None = None,
) -> list[Risk]:
    """Core_Tables có Storage_Per_Row = ``total_bytes / max(row_count, 1)`` > 102.400 byte."""
    core_tables = core_tables or {}
    out: list[Risk] = []
    for rel in _core_relations(relations, set(CORE_TABLES) | set(core_tables)):
        st = rel.stats
        if st is None:
            continue
        rows, method = _row_count_for(rel, core_tables.get(rel.name))
        if rows is None:
            continue
        spr = storage_per_row(st.total_bytes, rows)
        if spr <= STORAGE_ANOMALY_BYTES:
            continue
        evidence = (
            f"Storage_Per_Row = {spr:.0f} byte (> {STORAGE_ANOMALY_BYTES}); "
            f"số dòng = {rows} [{method}]; "
            f"total_bytes = {st.total_bytes}, heap_bytes = {st.heap_bytes}, index_bytes = {st.index_bytes}; "
            f"n_dead_tup = {_s(st.n_dead_tup)}, n_tup_ins = {_s(st.n_tup_ins)}, "
            f"n_tup_upd = {_s(st.n_tup_upd)}, n_tup_del = {_s(st.n_tup_del)}; "
            f"last_vacuum = {_s(st.last_vacuum)}, last_autovacuum = {_s(st.last_autovacuum)}, "
            f"last_analyze = {_s(st.last_analyze)}, last_autoanalyze = {_s(st.last_autoanalyze)}; "
            f"cần điều tra khả năng bloat hoặc dữ liệu đã được di chuyển khỏi bảng"
        )
        out.append(_risk("STORAGE_ANOMALY", rel.name, None, evidence))
    return out


# ---------------------------------------------------------------------------
# UNMAPPED_CODE (Req 10.4, 10.5)
# ---------------------------------------------------------------------------


def allcode_usable(allcode: AllcodeSnapshot | None) -> bool:
    """``allcode`` có trong ``SOURCE_SCHEMA`` và có đủ cột ``cdname``/``cdval``."""
    if allcode is None or allcode.location is None:
        return False
    return resolve_allcode_columns(allcode.columns) is not None


def unmapped_code_risks(
    mappings: Iterable[ColumnCodeMapping], allcode: AllcodeSnapshot | None,
) -> list[Risk]:
    """``UNMAPPED_CODE`` cho mỗi cột mã không có ánh xạ ``allcode``.

    Khi ``allcode`` không dùng được (vắng mặt hoặc thiếu cột), bằng chứng của mọi cột nêu
    ``AllcodeSnapshot.note`` (Req 10.4). Bằng chứng chỉ có số lượng giá trị quan sát, không có
    giá trị (danh sách nằm trong ``DATA_DICTIONARY.md``).
    """
    usable = allcode_usable(allcode)
    if usable:
        cause = "cột mã không khớp cdname nào trong allcode"
    else:
        note = allcode.note if allcode is not None and allcode.note else "Bảng allcode không dùng được"
        cause = f"allcode không dùng được: {note}"
    out: list[Risk] = []
    for m in mappings:
        if m.status != "UNMAPPED_CODE":
            continue
        parts = [cause]
        if m.observed_values is None:
            parts.append("chưa có giá trị phân biệt quan sát (Q14)")
        else:
            n = len(m.observed_values)
            suffix = " (danh sách có thể đã cắt ở 50 giá trị)" if n >= 50 else ""
            parts.append(f"{n} giá trị phân biệt quan sát (Q14){suffix}, xem DATA_DICTIONARY.md")
        out.append(_risk("UNMAPPED_CODE", m.table, m.column, "; ".join(parts)))
    return out


# ---------------------------------------------------------------------------
# NO_WATERMARK (Req 9.5)
# ---------------------------------------------------------------------------


def no_watermark_risks(recs: Iterable[WatermarkRecommendation]) -> list[Risk]:
    out: list[Risk] = []
    for rec in recs:
        risk = no_watermark_risk(rec)
        if risk is not None:
            out.append(risk)
    return out


# ---------------------------------------------------------------------------
# STALE_STATS
# ---------------------------------------------------------------------------


def _age(discovered_at: datetime, ts: datetime) -> timedelta:
    """Khoảng cách ``discovered_at - ts``; khi một phía không có timezone thì coi cùng timezone."""
    if (discovered_at.tzinfo is None) != (ts.tzinfo is None):
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=discovered_at.tzinfo)
        else:
            ts = ts.replace(tzinfo=None)
            discovered_at = discovered_at.replace(tzinfo=None)
    return discovered_at - ts


def stale_stats_risks(
    relations: Iterable[RelationInfo],
    discovered_at: datetime,
    core_tables: Mapping[str, TableInfo] | None = None,
    *,
    days: int = STALE_STATS_DAYS,
) -> list[Risk]:
    """Core_Tables có lần analyze gần nhất rỗng hoặc cũ hơn ``days`` ngày so với ``discovered_at``."""
    core_tables = core_tables or {}
    relations = list(relations)
    core_names = set(CORE_TABLES) | set(core_tables)
    rels = _core_relations(relations, core_names)
    out: list[Risk] = []
    seen: set[str] = set()
    for rel in rels:
        seen.add(rel.name)
        st = rel.stats
        stamps = [] if st is None else [t for t in (st.last_analyze, st.last_autoanalyze) if t is not None]
        if not stamps:
            out.append(_risk(
                "STALE_STATS", rel.name, None,
                "last_analyze và last_autoanalyze đều rỗng (pg_stat_user_tables)",
            ))
            continue
        latest = min(stamps, key=lambda t: _age(discovered_at, t))
        age = _age(discovered_at, latest)
        if age > timedelta(days=days):
            out.append(_risk(
                "STALE_STATS", rel.name, None,
                f"Lần analyze gần nhất {latest.isoformat()} cũ hơn {days} ngày so với thời điểm "
                f"khám phá {discovered_at.isoformat()} ({age.days} ngày)",
            ))
    for name in sorted(set(core_tables) - seen):
        out.append(_risk(
            "STALE_STATS", name, None,
            "Không có thống kê trong pg_stat_user_tables (bảng không có trong inventory Q04)",
        ))
    return out


# ---------------------------------------------------------------------------
# CORE_TABLE_NOT_IN_FCOM (Req 4.4)
# ---------------------------------------------------------------------------


def core_table_not_in_fcom_risks(missing: Iterable[MissingTableFinding], schema: str) -> list[Risk]:
    out: list[Risk] = []
    for f in missing:
        if f.found_in:
            where = ", ".join(
                f"{sch} ({_RELKIND_LABEL.get(kind, kind)})" for sch, kind in sorted(f.found_in)
            )
            found = f"Q08: tìm thấy relation cùng tên ở schema khác: {where} (không khảo sát)"
        else:
            found = "Q08: không tìm thấy relation cùng tên ở schema nào khác"
        out.append(_risk(
            "CORE_TABLE_NOT_IN_FCOM", f.table, None,
            f"Không có trong schema {schema}; {found}",
        ))
    return out


# ---------------------------------------------------------------------------
# Tổng hợp
# ---------------------------------------------------------------------------


def build_risks(
    snapshot: DbSnapshot,
    *,
    watermarks: Iterable[WatermarkRecommendation] = (),
    column_codes: Iterable[ColumnCodeMapping] = (),
    business_map: Iterable[BusinessFieldMapping] = (),
) -> list[Risk]:
    """Mọi risk của snapshot + kết quả phân tích, theo thứ tự xác định."""
    core = snapshot.core_tables
    risks: list[Risk] = []
    risks += missing_pk_risks(core, snapshot.candidate_keys)
    risks += missing_fk_risks(snapshot.relationships)
    risks += nullable_business_key_risks(core, snapshot.candidate_keys, business_map)
    risks += storage_anomaly_risks(snapshot.relations, core)
    risks += unmapped_code_risks(column_codes, snapshot.allcode)
    risks += no_watermark_risks(watermarks)
    risks += stale_stats_risks(snapshot.relations, snapshot.discovered_at, core)
    risks += core_table_not_in_fcom_risks(snapshot.missing_core, snapshot.source_schema)
    return sort_risks(risks)


def risks_for_model(model: DiscoveryModel) -> list[Risk]:
    """Tính lại risk từ các phần đã có của ``DiscoveryModel`` (bỏ qua ``model.risks``)."""
    return build_risks(
        model.snapshot,
        watermarks=model.watermarks,
        column_codes=model.column_codes,
        business_map=model.business_map,
    )
