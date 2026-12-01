"""Sinh ``DATABASE_DISCOVERY.md`` từ ``DiscoveryModel`` (design component 20).

Req 2.10, 4.4, 4.5, 5.2, 5.3, 6.5, 6.8, 6.9, 6.10, 6.11, 7.6, 7.7, 9.6, 15.1–15.7.

Module render thuần: không I/O, không kết nối DB, không đọc đồng hồ hệ thống. Cùng một model
luôn cho cùng một văn bản (D8). Tài liệu là Local_Only_Artifact nên được phép chứa host nội bộ
(Req 15.1); thông tin xác thực không có trong ``DbSnapshot`` và không bao giờ được render.

Các mục:

1. Môi trường khám phá (Req 15.1, 15.2, 2.5, 2.8–2.10).
2. Inventory schema + Related_Tables (Req 15.3, 4.5).
3. Kích thước và thống kê Core_Tables, Storage_Per_Row (Req 5.2, 5.3, 5.8).
4. Khóa: so sánh PK với Verified_PK_Baseline, Candidate_Business_Key, cột ứng viên bị loại
   (Req 15.4, 6.5, 6.8, 6.9, 6.11).
5. Quan hệ: FK vật lý, quan hệ ``INFERRED`` + orphan, sơ đồ ER, cặp cột chưa xác định khóa
   (Req 15.5, 6.10, 7.6, 7.7).
6. Rủi ro dữ liệu (Req 15.6).
7. Watermark_Column đề xuất (Req 15.7).
8. Cặp bảng hiện hành / lịch sử (Req 9.6).
9. Core_Tables vắng mặt trong schema khảo sát (``SOURCE_SCHEMA``) (Req 4.4).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime

from ..collectors import (
    CORE_TABLES,
    RELATED_TABLES,
    STORAGE_ANOMALY_BYTES,
    UNKNOWN_ESTIMATE_LABEL,
    estimated_rows_display,
    related_tables_found,
    size_class,
    storage_per_row,
)
from ..keys import EXCLUDED_REASON, NO_KEY_FOUND_TEXT, UNSUPPORTED_REASON
from ..models import (
    BaselineDiff,
    CandidateKeySearch,
    ColumnInfo,
    DbSnapshot,
    DiscoveryModel,
    HistoryPairAnalysis,
    KeyCheckResult,
    PkBaselineDiff,
    RelationInfo,
    Relationship,
    TableInfo,
    WatermarkRecommendation,
)
from ..relationships import FK_NOTE
from ..risks import RISK_CODES, count_by_code, sort_risks
from ..watermark import find_candidates, rank_candidates
from .markdown import (
    EMPTY_CELL,
    ORPHAN_METHODS,
    er_mermaid,
    fenced,
    fmt_count,
    fmt_ratio,
    md_escape,
    md_table,
    minmax_display,
    non_key_pairs_table,
    require_source_tag,
    with_method,
)

__all__ = [
    "DOC_NAME",
    "EXCHANGE_OUT_OF_SCOPE",
    "NEEDS_CONFIRMATION",
    "render",
]

DOC_NAME = "DATABASE_DISCOVERY.md"
EXCHANGE_OUT_OF_SCOPE = "Exchange_DB nằm ngoài phạm vi Phase 1 (CD-1)."
NEEDS_CONFIRMATION = "CẦN XÁC NHẬN"

# Chỉ hiển thị tham số session không liên quan tới thông tin xác thực.
_SENSITIVE_SETTING_TOKENS = ("password", "passwd", "pwd", "user", "secret", "token")

_CORE_RANK = {name: i for i, name in enumerate(CORE_TABLES)}


# ---------------------------------------------------------------------------
# Định dạng ô
# ---------------------------------------------------------------------------


def _txt(value: object) -> str:
    """Văn bản inline ngoài bảng (đã escape)."""
    return md_escape(value)


def _dt(value: datetime | None) -> str:
    return EMPTY_CELL if value is None else value.isoformat()


def _opt(value: object) -> str:
    return EMPTY_CELL if value is None or value == "" else str(value)


def _bool_vi(value: bool | None) -> str:
    if value is None:
        return "N/A"
    return "có" if value else "không"


def _human_bytes(n: float) -> str:
    units = ("B", "KB", "MB", "GB", "TB")
    v = float(n)
    i = 0
    while v >= 1024 and i < len(units) - 1:
        v /= 1024
        i += 1
    return f"{int(v)} {units[i]}" if i == 0 else f"{v:.1f} {units[i]}"


def _bytes(n: int | None) -> str:
    if n is None:
        return EMPTY_CELL
    return f"{n} ({_human_bytes(n)})"


def _cols(cols: Sequence[str | None] | None) -> str:
    if cols is None:
        return EMPTY_CELL
    return ", ".join(EMPTY_CELL if c is None else c for c in cols)


def _core_order(name: str) -> tuple[int, str]:
    return (_CORE_RANK.get(name, len(_CORE_RANK)), name)


# ---------------------------------------------------------------------------
# 1. Môi trường
# ---------------------------------------------------------------------------


def _baseline_rows(diffs: Iterable[BaselineDiff]) -> list[list[str]]:
    return [
        [d.metric, d.status, _opt(d.observed), _opt(d.baseline), _opt(d.note)]
        for d in diffs
    ]


def _section_environment(snap: DbSnapshot) -> str:
    rows = [
        ["Source_DB", "CCP_DB"],
        ["ENV_LABEL", snap.env_label],
        ["Host", snap.host],
        ["Port", str(snap.port)],
        ["Database", snap.dbname],
        ["Schema khảo sát (SOURCE_SCHEMA)", snap.source_schema],
        ["Phiên bản PostgreSQL (server_version)", _opt(snap.server_version)],
        ["is_superuser", "on" if snap.is_superuser else "off"],
        ["Thời điểm khám phá", _dt(snap.discovered_at)],
        ["Trạng thái kết nối", snap.status],
        ["Số bảng trong schema (relkind r, p)", str(snap.table_count)],
        ["Số partition con", str(snap.partition_child_count)],
    ]
    out = [
        "## 1. Môi trường khám phá",
        "",
        md_table(["Thuộc tính", "Giá trị"], rows),
        f"- {EXCHANGE_OUT_OF_SCOPE}",
        "- Tài liệu không ghi thông tin xác thực (tài khoản, mật khẩu) của kết nối.",
        "- Phiên kết nối chỉ đọc: `default_transaction_read_only = on`, xác nhận bằng "
        "`SHOW transaction_read_only`.",
        "",
    ]

    settings = [
        [k, v] for k, v in sorted(snap.session_settings.items())
        if not any(tok in k.lower() for tok in _SENSITIVE_SETTING_TOKENS)
    ]
    if settings:
        out += ["### 1.1. Tham số session", "", md_table(["Tham số", "Giá trị"], settings)]

    out += ["### 1.2. So sánh với mốc môi trường", ""]
    if snap.baseline_diffs:
        out.append(md_table(
            ["Chỉ số", "Trạng thái", "Quan sát", "Mốc", "Ghi chú"],
            _baseline_rows(snap.baseline_diffs),
        ))
    else:
        out += ["Chưa có kết quả so sánh mốc.", ""]
    diffs = [d for d in snap.baseline_diffs if d.status == "DIFF"]
    if diffs:
        out.append("Chênh lệch so với mốc (Req 2.10):")
        out.append("")
        for d in diffs:
            out.append(
                f"- {_txt(d.metric)}: quan sát {_txt(_opt(d.observed))}, mốc {_txt(_opt(d.baseline))}"
                + (f". {_txt(d.note)}" if d.note else "")
            )
        out.append("")
    elif snap.baseline_diffs:
        not_set = [d.metric for d in snap.baseline_diffs if d.status == "BASELINE_NOT_SET"]
        if not_set:
            out += [f"Không có chênh lệch; mốc chưa đặt cho: {_txt(', '.join(not_set))}.", ""]
        else:
            out += ["Không có chênh lệch so với mốc.", ""]
    return "\n".join(out)


# ---------------------------------------------------------------------------
# 2. Inventory
# ---------------------------------------------------------------------------


def _row_count_cell(rel: RelationInfo) -> str:
    m = rel.row_count_method
    if m == "EXACT":
        return fmt_count(rel.row_count)
    if m == "ESTIMATE":
        return fmt_count(rel.row_count if rel.row_count is not None else rel.reltuples)
    if m == "TIMEOUT":
        return f"{EMPTY_CELL} (ước lượng {estimated_rows_display(rel)})"
    if m == "UNKNOWN":
        return UNKNOWN_ESTIMATE_LABEL
    return "N/A"


def _section_inventory(snap: DbSnapshot) -> str:
    rels = sorted(snap.relations, key=lambda r: (r.name, r.schema))
    rows = [
        [
            r.name, r.kind, _row_count_cell(r), r.row_count_method,
            _bytes(r.stats.total_bytes) if r.stats is not None else EMPTY_CELL,
            _bool_vi(r.has_pk), "có" if r.is_core else "", "có" if r.is_related else "",
            require_source_tag(r, f"relation {r.name}"),
        ]
        for r in rels
    ]
    out = [
        "## 2. Inventory schema",
        "",
        f"Mọi relation (table, partitioned table, view, materialized view, foreign table) trong "
        f"schema `{_txt(snap.source_schema)}`: {len(rels)} relation, trong đó {snap.table_count} bảng.",
        "",
        "Phương pháp số dòng: `EXACT` = `count(*)` toàn bảng; `ESTIMATE` = `pg_class.reltuples`; "
        f"`UNKNOWN` = {UNKNOWN_ESTIMATE_LABEL}; `TIMEOUT` = `count(*)` vượt `statement_timeout`; "
        "`NOT_APPLICABLE` = view/foreign table.",
        "",
        md_table(
            ["Tên", "Loại", "Số dòng", "Phương pháp", "total_bytes", "Có PK", "Core_Tables",
             "Related_Tables", "Fact_Source_Tag"],
            rows,
        ),
        "### 2.1. Related_Tables",
        "",
    ]
    found = {r.name: r for r in related_tables_found(snap.relations)}
    rel_rows = [
        [name, found[name].kind, "có", "LIVE"] if name in found
        else [name, EMPTY_CELL, "không có trong schema", "LIVE"]
        for name in RELATED_TABLES
    ]
    out.append(md_table(["Bảng", "Loại đối tượng", "Có trong schema", "Fact_Source_Tag"], rel_rows))
    out.append("Related_Tables chỉ được ghi nhận tên và loại, không khảo sát chi tiết trong Phase 1.")
    out.append("")
    return "\n".join(out)


# ---------------------------------------------------------------------------
# 3. Thống kê Core_Tables
# ---------------------------------------------------------------------------


def _core_relations(snap: DbSnapshot) -> list[RelationInfo]:
    by_name: dict[str, RelationInfo] = {}
    for r in sorted(snap.relations, key=lambda r: (r.name, r.schema)):
        if (r.is_core or r.name in snap.core_tables) and r.name not in by_name:
            by_name[r.name] = r
    return [by_name[n] for n in sorted(by_name, key=_core_order)]


def _rows_for_spr(rel: RelationInfo) -> int | None:
    if rel.row_count is not None:
        return rel.row_count
    if size_class(rel) != "UNKNOWN":
        return rel.reltuples
    return None


def _spr_cell(rel: RelationInfo) -> str:
    st = rel.stats
    if st is None:
        return EMPTY_CELL
    spr = st.storage_per_row
    if spr is None:
        rows = _rows_for_spr(rel)
        if rows is None:
            return EMPTY_CELL
        spr = storage_per_row(st.total_bytes, rows)
    text = f"{spr:.0f} byte ({_human_bytes(spr)})"
    if spr > STORAGE_ANOMALY_BYTES:
        text += " > 100 KB: STORAGE_ANOMALY"
    return text


def _section_core_stats(snap: DbSnapshot) -> str:
    rels = _core_relations(snap)
    size_rows: list[list[str]] = []
    stat_rows: list[list[str]] = []
    for r in rels:
        st = r.stats
        size_rows.append([
            r.name, f"{_row_count_cell(r)} ({r.row_count_method})",
            _bytes(st.total_bytes) if st else EMPTY_CELL,
            _bytes(st.heap_bytes) if st else EMPTY_CELL,
            _bytes(st.index_bytes) if st else EMPTY_CELL,
            _spr_cell(r),
        ])
        stat_rows.append([
            r.name,
            fmt_count(st.n_live_tup) if st else EMPTY_CELL,
            fmt_count(st.n_dead_tup) if st else EMPTY_CELL,
            fmt_count(st.n_tup_ins) if st else EMPTY_CELL,
            fmt_count(st.n_tup_upd) if st else EMPTY_CELL,
            fmt_count(st.n_tup_del) if st else EMPTY_CELL,
            _dt(st.last_vacuum) if st else EMPTY_CELL,
            _dt(st.last_autovacuum) if st else EMPTY_CELL,
            _dt(st.last_analyze) if st else EMPTY_CELL,
            _dt(st.last_autoanalyze) if st else EMPTY_CELL,
        ])
    out = [
        "## 3. Kích thước và thống kê Core_Tables",
        "",
        "Nguồn: `pg_total_relation_size`, `pg_relation_size`, `pg_indexes_size`, "
        "`pg_stat_user_tables` (Fact_Source_Tag LIVE). Storage_Per_Row = total_bytes / "
        "max(số dòng, 1); ngưỡng `STORAGE_ANOMALY` là 100 KB (102400 byte).",
        "",
        "### 3.1. Kích thước",
        "",
        md_table(
            ["Bảng", "Số dòng (phương pháp)", "total_bytes", "heap_bytes", "index_bytes",
             "Storage_Per_Row"],
            size_rows,
        ),
        "### 3.2. Thống kê pg_stat_user_tables",
        "",
        md_table(
            ["Bảng", "n_live_tup", "n_dead_tup", "n_tup_ins", "n_tup_upd", "n_tup_del",
             "last_vacuum", "last_autovacuum", "last_analyze", "last_autoanalyze"],
            stat_rows,
        ),
    ]
    return "\n".join(out)


# ---------------------------------------------------------------------------
# 4. Khóa
# ---------------------------------------------------------------------------


def _pk_actual_cell(d: PkBaselineDiff) -> str:
    if d.actual is None:
        return "bảng vắng mặt"
    return _cols(d.actual) if d.actual else "không có PK"


def _pk_baseline_cell(d: PkBaselineDiff) -> str:
    if d.baseline is None:
        return "chưa đặt"
    return _cols(d.baseline) if d.baseline else "không có PK"


def _key_tuple(k: KeyCheckResult) -> str:
    return "(" + ", ".join(k.columns) + ")"


def _section_keys(snap: DbSnapshot) -> str:
    pk = sorted(snap.pk_baseline, key=lambda d: _core_order(d.table))
    out = [
        "## 4. Khóa",
        "",
        "### 4.1. So sánh PK thực tế với Verified_PK_Baseline",
        "",
        "PK thực tế lấy từ `pg_constraint` (contype = 'p', Fact_Source_Tag LIVE); mốc lấy từ biến "
        "`PK_BASELINE` trong `.env`.",
        "",
        md_table(
            ["Bảng", "PK thực tế", "PK trong Verified_PK_Baseline", "Trạng thái", "Fact_Source_Tag"],
            [[d.table, _pk_actual_cell(d), _pk_baseline_cell(d), d.status, "LIVE"] for d in pk],
        ),
    ]
    diffs = [d for d in pk if d.status == "DIFF"]
    if diffs:
        out += ["Chênh lệch so với Verified_PK_Baseline (Req 6.5):", ""]
        for d in diffs:
            out.append(
                f"- {_txt(d.table)}: PK thực tế {_txt(_pk_actual_cell(d))}; "
                f"PK baseline {_txt(_pk_baseline_cell(d))}"
            )
        out.append("")
    elif pk:
        out += ["Không có chênh lệch PK so với Verified_PK_Baseline.", ""]

    # 4.2 Candidate_Business_Key
    out += [
        "### 4.2. Candidate_Business_Key cho bảng không có PK",
        "",
        "Kiểm tra tính duy nhất trên toàn bảng (`count(*)`, `count(DISTINCT ...)`), không lấy mẫu. "
        f"Mọi khóa là suy luận (Fact_Source_Tag INFERRED, {NEEDS_CONFIRMATION}).",
        "",
    ]
    searches: list[CandidateKeySearch] = [
        snap.candidate_keys[n] for n in sorted(snap.candidate_keys, key=_core_order)
    ]
    found_rows: list[list[str]] = []
    none_rows: list[list[str]] = []
    for s in searches:
        tag = require_source_tag(s, f"Candidate_Business_Key {s.table}")
        timed_out = sum(1 for c in s.checks if c.timed_out)
        if s.candidate_keys:
            for k in s.candidate_keys:
                found_rows.append([
                    s.table, _key_tuple(k), fmt_count(k.total), fmt_count(k.distinct),
                    fmt_count(k.null_rows), tag, NEEDS_CONFIRMATION,
                ])
        else:
            b = s.best_non_key
            none_rows.append([
                s.table, NO_KEY_FOUND_TEXT,
                _key_tuple(b) if b is not None else EMPTY_CELL,
                fmt_count(b.total) if b else EMPTY_CELL,
                fmt_count(b.distinct) if b else EMPTY_CELL,
                fmt_count(b.null_rows) if b else EMPTY_CELL,
                fmt_ratio(b.duplicate_ratio) if b else EMPTY_CELL,
                str(timed_out), tag,
            ])
    no_pk_without_search = sorted(
        (n for n, t in snap.core_tables.items()
         if not any(c.type == "p" for c in t.constraints) and n not in snap.candidate_keys),
        key=_core_order,
    )
    if found_rows:
        out.append(md_table(
            ["Bảng", "Candidate_Business_Key", "Số dòng", "Số tổ hợp phân biệt", "Số dòng null",
             "Fact_Source_Tag", "Ghi chú"],
            found_rows,
        ))
    if none_rows:
        out.append(md_table(
            ["Bảng", "Kết quả", "Tổ hợp có tỷ lệ trùng thấp nhất", "Số dòng", "Số tổ hợp phân biệt",
             "Số dòng null", "Tỷ lệ trùng lặp", "Số phép kiểm tra TIMEOUT", "Fact_Source_Tag"],
            none_rows,
        ))
    for n in no_pk_without_search:
        out.append(f"- {_txt(n)}: không có PK, chưa có kết quả tìm Candidate_Business_Key.")
    if no_pk_without_search:
        out.append("")
    if not searches and not no_pk_without_search:
        out += ["Mọi Core_Tables có PK; không cần tìm Candidate_Business_Key.", ""]

    # 4.3 Cột ứng viên bị loại khỏi tổ hợp
    excl_rows: list[list[str]] = []
    for s in searches:
        excl_rows += [[s.table, c, EXCLUDED_REASON] for c in s.excluded_columns]
        excl_rows += [[s.table, c, UNSUPPORTED_REASON] for c in s.unsupported_columns]
    out += [
        "### 4.3. Cột ứng viên bị loại khỏi tổ hợp",
        "",
        "Tổ hợp 2–3 cột chỉ dựng từ 16 cột ứng viên đầu tiên (cột thuộc unique index trước, sau đó "
        "theo ordinal_position). Cột bị loại do vượt giới hạn vẫn được kiểm tra đơn lẻ.",
        "",
    ]
    if excl_rows:
        out.append(md_table(["Bảng", "Cột", "Lý do"], excl_rows))
    else:
        out += ["Không có cột ứng viên bị loại.", ""]
    return "\n".join(out)


# ---------------------------------------------------------------------------
# 5. Quan hệ
# ---------------------------------------------------------------------------


def _rel_order(r: Relationship) -> tuple:
    return (r.from_table, r.from_columns, r.to_table, r.to_columns)


def _section_relationships(snap: DbSnapshot) -> str:
    rels = list(snap.relationships)
    fks = sorted((r for r in rels if r.kind == "FK"), key=_rel_order)
    inferred = sorted((r for r in rels if r.kind == "INFERRED" and r.key_side), key=_rel_order)

    out = ["## 5. Quan hệ giữa Core_Tables", "", "### 5.1. FK vật lý", ""]
    if fks:
        out.append(md_table(
            ["Bảng con", "Cột", "Bảng cha", "Cột được tham chiếu", "Fact_Source_Tag", "Ghi chú"],
            [
                [r.from_table, _cols(r.from_columns), r.to_table, _cols(r.to_columns),
                 require_source_tag(r, f"FK {r.from_table} -> {r.to_table}"), r.note or FK_NOTE]
                for r in fks
            ],
        ))
        out += [
            f"Ghi chú: {FK_NOTE}. Kết quả kiểm tra trước đó ghi nhận Core_Tables không có foreign key.",
            "",
        ]
    else:
        out += [
            "Không có FK vật lý giữa Core_Tables (Fact_Source_Tag LIVE), khớp kết quả kiểm tra "
            "trước đó.",
            "",
        ]

    out += [
        "### 5.2. Quan hệ INFERRED có Key_Side_Column",
        "",
        "Quan hệ suy luận từ cột cùng tên hoặc tên tương tự, có ít nhất một phía là Key_Side_Column "
        f"(CD-2). Mọi quan hệ là `INFERRED` và {NEEDS_CONFIRMATION}. Orphan đo trên bảng con; "
        "bảng cha tra toàn bộ qua `NOT EXISTS`.",
        "",
    ]
    if inferred:
        rows = []
        for r in inferred:
            m = r.orphan_method
            rows.append([
                r.from_table, _cols(r.from_columns), r.to_table, _cols(r.to_columns),
                r.match_rule, _opt(r.key_side_kind), "có" if r.composite_key else "không",
                with_method(fmt_count(r.child_rows) if r.child_rows is not None else None, m,
                            allowed=ORPHAN_METHODS),
                with_method(fmt_count(r.non_null_rows) if r.non_null_rows is not None else None, m,
                            allowed=ORPHAN_METHODS),
                with_method(fmt_count(r.orphan_rows) if r.orphan_rows is not None else None, m,
                            allowed=ORPHAN_METHODS),
                with_method(fmt_ratio(r.orphan_ratio) if r.orphan_ratio is not None else None, m,
                            allowed=ORPHAN_METHODS),
                require_source_tag(r, f"quan hệ {r.from_table} -> {r.to_table}"),
                r.note or EMPTY_CELL,
            ])
        out.append(md_table(
            ["Bảng con", "Cột con", "Bảng cha", "Cột cha", "match_rule", "Loại khóa phía cha",
             "Khóa ghép", "Tổng dòng con", "Dòng khác null", "Dòng orphan", "Tỷ lệ orphan",
             "Fact_Source_Tag", "Ghi chú"],
            rows,
        ))
    else:
        out += ["Không có quan hệ INFERRED có Key_Side_Column.", ""]

    out += [
        "### 5.3. Sơ đồ ER",
        "",
        "Cạnh nét liền (`--`) là quan hệ LIVE (FK vật lý); cạnh nét đứt (`..`) là quan hệ INFERRED. "
        "Hai quan hệ ngược chiều của cùng cặp cột được gộp thành một cạnh `||..||`.",
        "",
        fenced(er_mermaid(rels), "mermaid"),
        "### 5.4. Cặp cột cùng tên chưa xác định khóa",
        "",
        "Cặp cột có tên khớp nhưng không phía nào là Key_Side_Column; không vẽ trong sơ đồ ER và "
        "không kiểm tra orphan (CD-2).",
        "",
        non_key_pairs_table(rels),
    ]
    return "\n".join(out)


# ---------------------------------------------------------------------------
# 6. Rủi ro
# ---------------------------------------------------------------------------


def _section_risks(model: DiscoveryModel) -> str:
    risks = sort_risks(model.risks)
    counts = count_by_code(risks)
    out = [
        "## 6. Rủi ro dữ liệu",
        "",
        md_table(["Mã rủi ro", "Số lượng"], [[c, str(counts[c])] for c in RISK_CODES]),
    ]
    if risks:
        out.append(md_table(
            ["Mã rủi ro", "Bảng", "Cột", "Bằng chứng", "Tác động tới DWH"],
            [[r.code, _opt(r.table), _opt(r.column), r.evidence, r.impact] for r in risks],
        ))
    else:
        out += ["Không phát hiện rủi ro.", ""]
    return "\n".join(out)


# ---------------------------------------------------------------------------
# 7. Watermark
# ---------------------------------------------------------------------------


def _find_column(table: TableInfo, name: str) -> ColumnInfo | None:
    return next((c for c in table.columns if c.name == name), None)


def _section_watermark(model: DiscoveryModel) -> str:
    snap = model.snapshot
    recs: list[WatermarkRecommendation] = sorted(model.watermarks, key=lambda w: _core_order(w.table))
    out = [
        "## 7. Watermark_Column đề xuất",
        "",
        f"Đề xuất là suy luận (Fact_Source_Tag INFERRED, {NEEDS_CONFIRMATION}).",
        "",
    ]
    if recs:
        out.append(md_table(
            ["Bảng", "Chiến lược", "Watermark_Column chính", "Phương án dự phòng", "Lý do",
             "Fact_Source_Tag"],
            [
                [w.table, w.strategy, _opt(w.primary), _opt(w.fallback), w.rationale,
                 require_source_tag(w, f"watermark {w.table}")]
                for w in recs
            ],
        ))
    else:
        out += ["Chưa có đề xuất watermark.", ""]

    cand_rows: list[list[str]] = []
    for name in sorted(snap.core_tables, key=_core_order):
        table = snap.core_tables[name]
        for c in rank_candidates(table, find_candidates(table)):
            col = _find_column(table, c.column)
            lo, hi = minmax_display(col) if col is not None else (EMPTY_CELL, EMPTY_CELL)
            cand_rows.append([
                name, c.column, c.kind, "có" if c.leading_index else "không",
                with_method(fmt_ratio(c.null_ratio) if c.null_ratio is not None else None, c.method),
                with_method(lo, c.method), with_method(hi, c.method), str(c.score),
            ])
    out += ["### 7.1. Watermark_Column ứng viên", ""]
    if cand_rows:
        out.append(md_table(
            ["Bảng", "Cột", "Loại", "Cột đầu của index", "Tỷ lệ null", "min", "max", "Điểm"],
            cand_rows,
        ))
    else:
        out += ["Không có Watermark_Column ứng viên.", ""]
    return "\n".join(out)


# ---------------------------------------------------------------------------
# 8. Cặp bảng lịch sử
# ---------------------------------------------------------------------------


def _section_history(pairs: Sequence[HistoryPairAnalysis]) -> str:
    out = ["## 8. Cặp bảng hiện hành / lịch sử", ""]
    if not pairs:
        out += ["Không có cặp bảng hiện hành / lịch sử đủ cả hai bảng để phân tích.", ""]
        return "\n".join(out)
    for p in sorted(pairs, key=lambda p: (_core_order(p.current), p.history)):
        tag = require_source_tag(p, f"cặp {p.current}/{p.history}")
        out += [
            f"### {_txt(p.current)} / {_txt(p.history)} ({tag})",
            "",
            _txt(p.description),
            "",
            md_table(
                ["Hạng mục", "Giá trị"],
                [
                    ["Cột chung", _cols(p.common_columns) if p.common_columns else EMPTY_CELL],
                    [f"Cột chỉ có ở {p.current}", _cols(p.only_current) if p.only_current else EMPTY_CELL],
                    [f"Cột chỉ có ở {p.history}", _cols(p.only_history) if p.only_history else EMPTY_CELL],
                ],
            ),
            md_table(["Bằng chứng", "Giá trị"], [[k, v] for k, v in p.evidence.items()]),
        ]
    return "\n".join(out)


# ---------------------------------------------------------------------------
# 9. Core_Tables vắng mặt
# ---------------------------------------------------------------------------


def _section_missing(snap: DbSnapshot) -> str:
    out = [f"## 9. Core_Tables vắng mặt trong schema khảo sát (`{_txt(snap.source_schema)}`)", ""]
    if not snap.missing_core:
        present = len(snap.core_tables)
        out += [
            f"Không có Core_Tables vắng mặt; {present}/{len(CORE_TABLES)} Core_Tables có trong "
            f"schema `{_txt(snap.source_schema)}`.",
            "",
        ]
        return "\n".join(out)
    rows = []
    for f in sorted(snap.missing_core, key=lambda f: _core_order(f.table)):
        where = ", ".join(f"{s} ({k})" for s, k in sorted(f.found_in)) if f.found_in else \
            "không tìm thấy ở schema khác"
        rows.append([f.table, where, "CORE_TABLE_NOT_IN_FCOM"])
    out += [
        "Kết quả tìm bảng cùng tên ở các schema khác của CCP_DB (Q08). Bảng tìm thấy không được "
        "khảo sát.",
        "",
        md_table(["Bảng", "Tìm thấy ở schema (relkind)", "Mã rủi ro"], rows),
    ]
    return "\n".join(out)


# ---------------------------------------------------------------------------
# Render
# ---------------------------------------------------------------------------


def render(model: DiscoveryModel) -> str:
    """Văn bản ``DATABASE_DISCOVERY.md``; cùng model luôn cho cùng văn bản."""
    snap = model.snapshot
    header = "\n".join([
        "# DATABASE_DISCOVERY",
        "",
        f"Báo cáo khám phá CCP_DB, schema `{_txt(snap.source_schema)}` "
        f"(ENV_LABEL `{_txt(snap.env_label)}`). Tài liệu là Local_Only_Artifact, không commit.",
        "",
        "Fact_Source_Tag: `LIVE` = lấy từ catalog hoặc dữ liệu CCP_DB; `INFERRED` = suy luận, "
        "chưa có ràng buộc vật lý hoặc comment DB xác nhận.",
        "",
    ])
    sections = [
        header,
        _section_environment(snap),
        _section_inventory(snap),
        _section_core_stats(snap),
        _section_keys(snap),
        _section_relationships(snap),
        _section_risks(model),
        _section_watermark(model),
        _section_history(model.history_pairs),
        _section_missing(snap),
    ]
    text = "\n".join(s.rstrip("\n") + "\n" for s in sections)
    return text
