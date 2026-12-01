"""Sinh ``PROJECT_PLAN.md`` (design component 20; Req 18.1–18.8).

Nội dung:

1. Trạng thái Phase 1 (Req 18.1).
2. Sản phẩm bàn giao (Req 18.1).
3. Điều chỉnh so với plan ban đầu: giả định → phát hiện → tác động (Req 18.2), sinh từ bảng
   thiếu PK, PK khác Verified_PK_Baseline, FK vật lý, Core_Tables vắng mặt, ``STORAGE_ANOMALY``,
   trường nghiệp vụ ``NOT_FOUND``, bảng không có watermark, ``allcode`` không dùng được và
   chênh lệch mốc môi trường.
4. Confirmed_Decision CD-1..CD-5 kèm số bảng/quan hệ chịu tác động (Req 18.3), lấy từ
   ``decision_impacts(model)``.
5. Ghi chú định hướng Phase 2–5 (Req 18.4). Đây chỉ là ghi chú, không phải thiết kế.
6. Câu hỏi mở (Req 18.5–18.8): đồng bộ ``orders``/``matchorders`` từ Exchange_DB, khảo sát
   Exchange_DB hoãn sang phase sau, mỗi ``STORAGE_ANOMALY``, mỗi Candidate_Business_Key, mốc
   chưa đặt hoặc chênh lệch, khuyến nghị role read-only riêng cho STG/UAT.

Module thuần: không I/O, không kết nối DB. Output có thứ tự xác định (D8). Tài liệu không chứa
user/password, host hay giá trị dữ liệu của cột; chỉ có tên bảng/cột, số đếm và nhãn.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Sequence

from ..business_map import field_label
from ..collectors import CORE_TABLES
from ..keys import NO_KEY_FOUND_TEXT
from ..models import (
    CandidateKeySearch,
    DecisionImpact,
    DiscoveryModel,
    KeyCheckResult,
    Relationship,
    TableInfo,
)
from ..risks import RISK_CODES, allcode_usable, count_by_code
from .markdown import EMPTY_CELL, md_escape, md_table, require_source_tag

__all__ = [
    "DECISION_STATEMENTS",
    "DOC_NAME",
    "decision_impacts",
    "render",
]

DOC_NAME = "PROJECT_PLAN.md"

# Nội dung Confirmed_Decision đã xác nhận (requirements, mục "Quyết định đã xác nhận").
DECISION_STATEMENTS: dict[str, str] = {
    "CD-1": (
        "Phase 1 chỉ khảo sát CCP_DB; 8 Core_Tables và bảng allcode đọc từ schema nguồn của "
        "CCP_DB. Không kết nối Exchange_DB; biến EXCHANGE_DB_* là Reserved_Variables cho phase sau"
    ),
    "CD-2": (
        "Quan hệ suy luận từ cột cùng tên hoặc tên tương tự; chỉ quan hệ có một phía là "
        "Key_Side_Column được vẽ ER và kiểm tra orphan, các cặp còn lại vào bảng riêng"
    ),
    "CD-3": (
        "Profiling toàn bảng cho mọi Core_Tables (kể cả accounts); Sampling_Fallback chỉ khi "
        "Large_Table hoặc vượt statement_timeout"
    ),
    "CD-4": (
        "Nguồn schema duy nhất là catalog CCP_DB; Fact_Source_Tag chỉ gồm LIVE và INFERRED; "
        "CCP_DB không kết nối được thì dừng với lỗi"
    ),
    "CD-5": (
        "Cột không có comment DB và không suy luận chắc chắn được gắn CẦN XÁC NHẬN; "
        "DATA_DICTIONARY.md được sinh lại khi Data_Engineer cung cấp giải nghĩa"
    ),
}

_METHOD_ORDER = ("FULL", "SAMPLED", "TIMEOUT")
_ORPHAN_ORDER = ("FULL", "SAMPLED", "TIMEOUT")

_DELIVERABLES: tuple[tuple[str, str, str], ...] = (
    ("Báo cáo khám phá", "docs/DATABASE_DISCOVERY.md", "Local_Only_Artifact"),
    ("Schema nguồn và DDL tái dựng", "docs/SOURCE_SCHEMA.md", "Local_Only_Artifact"),
    ("Từ điển dữ liệu", "docs/DATA_DICTIONARY.md", "Local_Only_Artifact"),
    ("Kế hoạch dự án (tài liệu này)", "docs/PROJECT_PLAN.md", "Local_Only_Artifact"),
    ("Kết quả khám phá thô (JSON, log)", "discovery/output/", "Local_Only_Artifact"),
    ("Checkpoint_Report", "discovery/output/checkpoint_report.md", "Local_Only_Artifact"),
    ("Template Confirmed_Meanings_File", "discovery/output/confirmed_meanings.template.json",
     "Local_Only_Artifact"),
    ("Mã nguồn Discovery_Tool", "discovery/dwh_discovery/", "Committable_File"),
    ("SQL catalog (chỉ truy vấn catalog + placeholder)", "discovery/sql/", "Committable_File"),
    ("Bộ test", "discovery/tests/", "Committable_File"),
    ("Hướng dẫn chạy Discovery_Tool (mục bổ sung)", "README.md", "Committable_File"),
    ("Mẫu ignore bắt buộc", ".gitignore", "Committable_File"),
    ("Biến cấu hình (placeholder)", ".env.example", "Committable_File"),
)


# ---------------------------------------------------------------------------
# Tiện ích
# ---------------------------------------------------------------------------


def _e(text: object) -> str:
    """Escape văn bản (tên bảng/cột) để chèn vào dòng Markdown ngoài bảng."""
    return md_escape(text)


def _cols(columns: Sequence[str] | None) -> str:
    if columns is None:
        return "chưa đặt"
    if not columns:
        return "không có PK"
    return "(" + ", ".join(columns) + ")"


def _core_tables(model: DiscoveryModel) -> list[TableInfo]:
    """Core_Tables có trong snapshot, theo thứ tự ``CORE_TABLES`` rồi theo tên."""
    rank = {name: i for i, name in enumerate(CORE_TABLES)}
    return sorted(
        model.snapshot.core_tables.values(),
        key=lambda t: (rank.get(t.name, len(rank)), t.name, t.schema),
    )


def _has_pk(table: TableInfo) -> bool:
    return any(c.type == "p" for c in table.constraints)


def _searches(model: DiscoveryModel) -> list[CandidateKeySearch]:
    return [model.snapshot.candidate_keys[k] for k in sorted(model.snapshot.candidate_keys)]


def _key_text(k: KeyCheckResult) -> str:
    return (
        f"({', '.join(k.columns)}): {k.total} dòng, {k.distinct} tổ hợp phân biệt, "
        f"{k.null_rows} dòng null"
    )


def _majority_method(table: TableInfo) -> str | None:
    counts = Counter(c.profile.method for c in table.columns)
    if not counts:
        return None
    return max(_METHOD_ORDER, key=lambda m: (counts.get(m, 0), -_METHOD_ORDER.index(m)))


def _inferred(rels: Iterable[Relationship]) -> list[Relationship]:
    return [r for r in rels if r.kind == "INFERRED"]


def _risks_of(model: DiscoveryModel, code: str) -> list:
    return sorted(
        (r for r in model.risks if r.code == code),
        key=lambda r: (r.table or "", r.column or "", r.evidence),
    )


# ---------------------------------------------------------------------------
# CD-1..CD-5 (Req 18.3)
# ---------------------------------------------------------------------------


def decision_impacts(model: DiscoveryModel) -> list[DecisionImpact]:
    """Số liệu tác động của CD-1..CD-5, tính từ ``model`` (hàm thuần, xác định).

    - CD-1: số Core_Tables khảo sát trên CCP_DB và số relation trong inventory; mọi quan hệ chỉ
      xét trong CCP_DB.
    - CD-2: số quan hệ ``INFERRED`` có Key_Side_Column (ER + orphan) và không có (bảng riêng).
    - CD-3: số Core_Tables theo Profiling_Method chiếm đa số; số quan hệ đã kiểm tra orphan.
    - CD-4: số bảng/cột/quan hệ theo Fact_Source_Tag ``LIVE``/``INFERRED``.
    - CD-5: số Needs_Confirmation_Column và số cột Data_Engineer đã xác nhận.
    """
    snap = model.snapshot
    core = _core_tables(model)
    rels = list(snap.relationships)

    # CD-1
    cd1 = DecisionImpact(
        code="CD-1", statement=DECISION_STATEMENTS["CD-1"],
        affected_tables=len(core), affected_relationships=len(rels),
        detail=(
            f"{len(core)}/{len(CORE_TABLES)} Core_Tables khảo sát trên CCP_DB; "
            f"{len(snap.relations)} relation trong inventory schema {snap.source_schema}; "
            f"{len(snap.missing_core)} Core_Tables vắng mặt; Exchange_DB: 0 bảng (ngoài phạm vi)"
        ),
    )

    # CD-2
    inferred = _inferred(rels)
    keyed = [r for r in inferred if r.key_side]
    non_key = [r for r in inferred if not r.key_side]
    cd2_tables = {r.from_table for r in inferred} | {r.to_table for r in inferred}
    cd2 = DecisionImpact(
        code="CD-2", statement=DECISION_STATEMENTS["CD-2"],
        affected_tables=len(cd2_tables), affected_relationships=len(inferred),
        detail=(
            f"{len(keyed)} quan hệ INFERRED có Key_Side_Column (ER + kiểm tra orphan); "
            f"{len(non_key)} cặp cột chưa xác định khóa (bảng riêng); "
            f"{sum(1 for r in rels if r.kind == 'FK')} FK vật lý"
        ),
    )

    # CD-3
    majority: Counter[str] = Counter()
    no_cols = 0
    for t in core:
        m = _majority_method(t)
        if m is None:
            no_cols += 1
        else:
            majority[m] += 1
    orphan_checked = [r for r in rels if r.key_side and r.orphan_method in _ORPHAN_ORDER]
    orphan_counts = Counter(r.orphan_method for r in orphan_checked)
    parts = ["Core_Tables theo method đa số: " + ", ".join(f"{m} {majority.get(m, 0)}" for m in _METHOD_ORDER)]
    if no_cols:
        parts.append(f"{no_cols} bảng không có cột để profiling")
    parts.append("kiểm tra orphan: " + ", ".join(f"{m} {orphan_counts.get(m, 0)}" for m in _ORPHAN_ORDER))
    cd3 = DecisionImpact(
        code="CD-3", statement=DECISION_STATEMENTS["CD-3"],
        affected_tables=sum(majority.values()), affected_relationships=len(orphan_checked),
        detail="; ".join(parts),
    )

    # CD-4
    tbl_tags = Counter(t.source_tag for t in core)
    col_tags = Counter(c.source_tag for t in core for c in t.columns)
    rel_tags = Counter(r.source_tag for r in rels)

    def _tags(c: Counter) -> str:
        return f"LIVE {c.get('LIVE', 0)}, INFERRED {c.get('INFERRED', 0)}"

    cd4 = DecisionImpact(
        code="CD-4", statement=DECISION_STATEMENTS["CD-4"],
        affected_tables=len(core), affected_relationships=len(rels),
        detail=f"bảng: {_tags(tbl_tags)}; cột: {_tags(col_tags)}; quan hệ: {_tags(rel_tags)}",
    )

    # CD-5
    needs = list(model.needs_confirmation)
    confirmed = sum(
        1 for t in core for c in t.columns
        if c.meaning is not None and c.meaning.source == "DATA_ENGINEER"
    )
    cd5_tables = {i.table for i in needs}
    for t in core:
        if any(c.meaning is not None and c.meaning.source == "DATA_ENGINEER" for c in t.columns):
            cd5_tables.add(t.name)
    cd5 = DecisionImpact(
        code="CD-5", statement=DECISION_STATEMENTS["CD-5"],
        affected_tables=len(cd5_tables), affected_relationships=0,
        detail=f"{len(needs)} Needs_Confirmation_Column; {confirmed} cột Data_Engineer đã xác nhận",
    )
    return [cd1, cd2, cd3, cd4, cd5]


# ---------------------------------------------------------------------------
# Các mục tài liệu
# ---------------------------------------------------------------------------


def _section_status(model: DiscoveryModel) -> str:
    snap = model.snapshot
    core = _core_tables(model)
    ok = snap.status == "OK"
    status = (
        "Đã hoàn thành khám phá và sinh tài liệu; chờ Data_Engineer nghiệm thu"
        if ok else f"Chưa đạt: trạng thái kết nối CCP_DB là {snap.status}"
    )
    regen = model.regeneration
    if regen is None:
        regen_text = "Chưa sinh lại (chưa có Confirmed_Meanings_File được áp dụng)"
    else:
        regen_text = (
            f"Đã sinh lại: {len(regen.applied)} cột áp dụng, {len(regen.unknown_refs)} tham chiếu "
            f"không tồn tại, {len(regen.pii_added)} PII mới, {len(regen.pii_unset_ignored)} yêu cầu "
            f"gỡ PII bị bỏ qua"
        )
    risk_counts = count_by_code(model.risks)
    rows = [
        ["Phase 1", status],
        ["Môi trường (ENV_LABEL)", snap.env_label],
        ["Source_DB", f"CCP_DB, database {snap.dbname}, schema {snap.source_schema}"],
        ["Thời điểm khám phá", snap.discovered_at.isoformat()],
        ["Trạng thái kết nối", snap.status],
        ["Core_Tables đã khảo sát", f"{len(core)}/{len(CORE_TABLES)}"],
        ["Relation trong inventory", str(len(snap.relations))],
        ["Tổng số rủi ro", str(sum(risk_counts.values()))],
        ["Needs_Confirmation_Column", str(len(model.needs_confirmation))],
        ["Sinh lại từ Confirmed_Meanings_File", regen_text],
        ["Phase 2", "Chưa bắt đầu; chỉ bắt đầu sau khi Data_Engineer nghiệm thu Phase 1"],
    ]
    return "## 1. Trạng thái Phase 1\n\n" + md_table(["Hạng mục", "Giá trị"], rows)


def _section_deliverables() -> str:
    table = md_table(["Sản phẩm", "Đường dẫn (tương đối Git_Repo)", "Loại"], [list(d) for d in _DELIVERABLES])
    return (
        "## 2. Sản phẩm bàn giao\n\n" + table + "\n"
        "Local_Only_Artifact bị `.gitignore` bỏ qua và không được commit. Discovery_Tool không "
        "chạy git add/commit/push; Data_Engineer tự quyết định commit và push Committable_File.\n"
    )


def _adjustments(model: DiscoveryModel) -> list[list[str]]:
    snap = model.snapshot
    rows: list[list[str]] = []
    core = _core_tables(model)

    # Phạm vi (CD-1)
    rows.append([
        "Khảo sát cả Exchange_DB và CCP_DB",
        "Phase 1 chỉ khảo sát CCP_DB (CD-1); orders và matchorders được đọc từ CCP_DB",
        "Chưa đối chiếu được dữ liệu CCP_DB với Exchange_DB; cần xác nhận nguồn chuẩn (xem câu hỏi mở)",
    ])

    # FK vật lý
    fks = [r for r in snap.relationships if r.kind == "FK"]
    inferred = _inferred(snap.relationships)
    if fks:
        finding = (
            f"Có {len(fks)} FK vật lý (LIVE), khác kết quả kiểm tra trước đó là Core_Tables không có FK; "
            f"{len(inferred)} quan hệ INFERRED"
        )
    else:
        finding = f"Core_Tables không có FK vật lý; {len(inferred)} quan hệ được suy luận (INFERRED)"
    rows.append([
        "Quan hệ giữa các bảng được khai báo bằng FK",
        finding,
        "Quan hệ trong DWH dựa trên suy luận cần xác nhận; ETL phải kiểm tra orphan",
    ])

    # Thiếu PK
    searches = model.snapshot.candidate_keys
    for t in core:
        if _has_pk(t):
            continue
        s = searches.get(t.name)
        if s is not None and s.candidate_keys:
            impact = "Grain dự kiến theo Candidate_Business_Key (INFERRED): " + "; ".join(
                "(" + ", ".join(k.columns) + ")" for k in s.candidate_keys
            )
        else:
            impact = f"{NO_KEY_FOUND_TEXT.capitalize()}; cần surrogate key hoặc xác nhận grain"
        rows.append([f"Bảng {t.name} có PK", f"Bảng {t.name} không có PK (MISSING_PK)", impact])

    # PK khác baseline
    for d in sorted(snap.pk_baseline, key=lambda d: d.table):
        if d.status != "DIFF":
            continue
        rows.append([
            f"PK của {d.table} theo Verified_PK_Baseline: {_cols(d.baseline)}",
            f"PK thực tế: {_cols(d.actual)}",
            "Grain và khóa ghép dimension/fact phải theo PK thực tế",
        ])

    # Core_Tables vắng mặt
    for f in sorted(snap.missing_core, key=lambda f: f.table):
        where = ", ".join(s for s, _ in sorted(f.found_in)) or "không có"
        rows.append([
            f"Bảng {f.table} nằm trong schema {snap.source_schema}",
            f"Không có trong schema {snap.source_schema}; schema khác có bảng cùng tên: {where}",
            "Thiếu nguồn cho fact/dimension tương ứng; cần xác nhận vị trí bảng",
        ])

    # STORAGE_ANOMALY
    for r in _risks_of(model, "STORAGE_ANOMALY"):
        rows.append([
            f"Kích thước bảng {r.table} tương xứng số dòng",
            "STORAGE_ANOMALY: " + r.evidence.split(";")[0].strip(),
            "Cần điều tra bloat hoặc dữ liệu đã chuyển khỏi bảng trước khi chọn chiến lược nạp",
        ])

    # Trường nghiệp vụ NOT_FOUND
    missing_fields: dict[str, list[str]] = {}
    for m in model.business_map:
        if m.status == "NOT_FOUND":
            missing_fields.setdefault(m.entity, []).append(field_label(m.business_field))
    for entity in sorted(missing_fields):
        rows.append([
            f"Bảng {entity} có các trường nghiệp vụ trong plan",
            "Không tìm thấy cột tương ứng (NOT_FOUND): " + "; ".join(missing_fields[entity]),
            "Cần xác nhận trường có nguồn khác, ánh xạ gián tiếp hoặc bỏ khỏi phạm vi DWH",
        ])

    # Không có watermark
    for w in sorted(model.watermarks, key=lambda w: w.table):
        if w.strategy == "INCREMENTAL":
            continue
        rows.append([
            f"Bảng {w.table} tải incremental được",
            f"Không có Watermark_Column ứng viên (NO_WATERMARK); đề xuất {w.strategy} (INFERRED)",
            "FULL_LOAD tốn tải khi bảng lớn dần; SNAPSHOT_DIFF cần lưu snapshot giữa các lần chạy",
        ])

    # allcode
    if not allcode_usable(snap.allcode):
        note = snap.allcode.note or "allcode không dùng được"
        rows.append([
            "Bảng allcode có trong schema nguồn và giải nghĩa được cột mã",
            f"allcode không dùng được: {note}",
            "Mọi cột mã là UNMAPPED_CODE; cần nguồn giải nghĩa mã khác",
        ])

    # Mốc môi trường
    for d in snap.baseline_diffs:
        if d.status != "DIFF":
            continue
        rows.append([
            f"Mốc {d.metric}: {d.baseline}",
            f"Thực tế: {d.observed}" + (f" ({d.note})" if d.note else ""),
            "Số liệu khám phá cần đối chiếu lại với mốc đã kiểm tra",
        ])
    return rows


def _section_adjustments(model: DiscoveryModel) -> str:
    rows = [[str(i), *row] for i, row in enumerate(_adjustments(model), start=1)]
    return (
        "## 3. Điều chỉnh so với plan ban đầu\n\n"
        + md_table(["#", "Giả định ban đầu", "Phát hiện thực tế", "Tác động"], rows)
    )


def _section_decisions(impacts: Sequence[DecisionImpact]) -> str:
    rows = [
        [d.code, d.statement, str(d.affected_tables), str(d.affected_relationships), d.detail]
        for d in impacts
    ]
    return (
        "## 4. Quyết định đã xác nhận (Confirmed_Decision)\n\n"
        + md_table(["Mã", "Nội dung đã xác nhận", "Số bảng chịu tác động",
                    "Số quan hệ chịu tác động", "Chi tiết"], rows)
    )


def _section_directions(model: DiscoveryModel) -> str:
    snap = model.snapshot
    core = _core_tables(model)
    counts = count_by_code(model.risks)
    with_pk = [t.name for t in core if _has_pk(t)]
    without_pk = [t.name for t in core if not _has_pk(t)]

    out = ["## 5. Định hướng Phase 2–5 (ghi chú, chưa phải thiết kế)\n"]
    out.append(
        "Các ghi chú dưới đây chỉ định hướng dựa trên phát hiện Phase 1. Thiết kế chi tiết làm "
        "ở từng phase sau khi Phase 1 được nghiệm thu.\n"
    )

    out.append("### Phase 2 – DWH star schema\n")
    out.append(f"- Bảng có PK làm căn cứ grain: {_e(', '.join(with_pk)) or EMPTY_CELL}.")
    if without_pk:
        items = []
        for name in without_pk:
            s = snap.candidate_keys.get(name)
            if s is not None and s.candidate_keys:
                require_source_tag(s, f"Candidate_Business_Key của {name}")
                keys = "; ".join("(" + ", ".join(k.columns) + ")" for k in s.candidate_keys)
                items.append(f"{name}: Candidate_Business_Key {keys} [{s.source_tag}]")
            else:
                items.append(f"{name}: {NO_KEY_FOUND_TEXT}")
        out.append("- Bảng không có PK, grain cần xác nhận: " + _e("; ".join(items)) + ".")
    out.append(
        f"- {counts['MISSING_FK']} quan hệ MISSING_FK: dimension cần unknown member cho bản ghi "
        "không tìm thấy bản ghi cha."
    )
    out.append(
        f"- {counts['UNMAPPED_CODE']} cột UNMAPPED_CODE và {counts['NULLABLE_BUSINESS_KEY']} rủi ro "
        "NULLABLE_BUSINESS_KEY cần quy tắc xử lý trước khi chốt dimension."
    )
    out.append("")

    out.append("### Phase 3 – ETL\n")
    if model.watermarks:
        rows = [
            [w.table, w.strategy, w.primary or EMPTY_CELL, w.fallback or EMPTY_CELL,
             require_source_tag(w, f"watermark {w.table}")]
            for w in sorted(model.watermarks, key=lambda w: w.table)
        ]
        out.append(md_table(
            ["Bảng", "Chiến lược đề xuất", "Watermark_Column chính", "Dự phòng", "Fact_Source_Tag"], rows,
        ))
    else:
        out.append("- Chưa có đề xuất watermark.")
    out.append(
        f"- {counts['NO_WATERMARK']} bảng NO_WATERMARK dùng FULL_LOAD hoặc SNAPSHOT_DIFF; "
        f"{counts['STORAGE_ANOMALY']} bảng STORAGE_ANOMALY cần điều tra trước khi ước lượng tải."
    )
    for h in sorted(model.history_pairs, key=lambda h: (h.current, h.history)):
        tag = require_source_tag(h, f"cặp lịch sử {h.current}/{h.history}")
        out.append(
            f"- Cặp bảng hiện hành/lịch sử {_e(h.current)}/{_e(h.history)}: ETL cần xử lý dữ liệu "
            f"di chuyển giữa hai bảng (xem DATABASE_DISCOVERY.md) [{tag}]."
        )
    out.append("- Truy vấn trích xuất giữ chế độ read-only và giới hạn statement_timeout như Phase 1.")
    out.append("")

    out.append("### Phase 4 – Power BI\n")
    out.append(
        "- Semantic model dùng bảng thuật ngữ và diễn giải trong DATA_DICTIONARY.md; "
        f"{len(model.needs_confirmation)} cột CẦN XÁC NHẬN cần được giải nghĩa trước khi đặt tên measure/thuộc tính."
    )
    out.append("- Cột PII không đưa vào báo cáo nếu chưa có quy định che dữ liệu.")
    out.append("")

    out.append("### Phase 5 – Airflow\n")
    out.append(
        "- Lịch chạy tách bảng tải incremental và bảng FULL_LOAD/SNAPSHOT_DIFF theo đề xuất watermark."
    )
    out.append("- Kết nối nguồn trên STG/UAT dùng role read-only riêng (xem câu hỏi mở).")
    out.append("")
    return "\n".join(out)


def _open_questions(model: DiscoveryModel) -> list[list[str]]:
    snap = model.snapshot
    q: list[list[str]] = []

    q.append([
        "Đồng bộ dữ liệu",
        "orders và matchorders trên CCP_DB có phải bản sao được đồng bộ từ Exchange_DB không? "
        "Nếu có, độ trễ và phạm vi đồng bộ là gì? Rủi ro: dữ liệu CCP_DB có thể khác Exchange_DB "
        "(thiếu lệnh, trễ trạng thái, khác cột), làm số liệu DWH lệch với sàn",
    ])
    q.append([
        "Phạm vi",
        "Khảo sát Exchange_DB được hoãn sang phase sau (CD-1). Cần xác nhận phase và phạm vi bảng "
        "sẽ khảo sát trên Exchange_DB",
    ])

    for r in _risks_of(model, "STORAGE_ANOMALY"):
        q.append([
            "STORAGE_ANOMALY",
            f"Bảng {r.table}: {r.evidence.split(';')[0].strip()}. Cần điều tra bloat (n_dead_tup, "
            "vacuum) hoặc dữ liệu đã được di chuyển/xóa khỏi bảng",
        ])

    for s in _searches(model):
        require_source_tag(s, f"Candidate_Business_Key của {s.table}")
        if s.candidate_keys:
            for k in s.candidate_keys:
                q.append([
                    "Candidate_Business_Key",
                    f"Xác nhận {_key_text(k)} là khóa nghiệp vụ của bảng {s.table} "
                    f"[{s.source_tag}]",
                ])
        else:
            best = s.best_non_key
            extra = ""
            if best is not None and best.duplicate_ratio is not None:
                extra = (
                    f"; tổ hợp tốt nhất ({', '.join(best.columns)}) có tỷ lệ trùng "
                    f"{best.duplicate_ratio:.4f}"
                )
            q.append([
                "Candidate_Business_Key",
                f"Bảng {s.table}: {NO_KEY_FOUND_TEXT}{extra}. Cần xác nhận grain hoặc khóa nghiệp vụ "
                f"[{s.source_tag}]",
            ])

    for d in snap.baseline_diffs:
        if d.status == "BASELINE_NOT_SET":
            q.append([
                "Mốc môi trường",
                f"Mốc {d.metric} chưa đặt trong .env (giá trị quan sát: {d.observed or EMPTY_CELL}). "
                "Cần điền mốc để so sánh giữa các môi trường",
            ])
        elif d.status == "DIFF":
            q.append([
                "Mốc môi trường",
                f"{d.metric} khác mốc: quan sát {d.observed}, mốc {d.baseline}. Cần xác nhận chênh lệch "
                "là thay đổi hợp lệ của môi trường",
            ])
    pk_not_set = sorted(d.table for d in snap.pk_baseline if d.status == "BASELINE_NOT_SET")
    if pk_not_set:
        q.append([
            "Mốc môi trường",
            "PK_BASELINE chưa đặt cho: " + ", ".join(pk_not_set) + ". Cần điền theo Verified_PK_Baseline",
        ])
    for d in sorted(snap.pk_baseline, key=lambda d: d.table):
        if d.status == "DIFF":
            q.append([
                "Mốc môi trường",
                f"PK của {d.table} khác Verified_PK_Baseline: thực tế {_cols(d.actual)}, "
                f"baseline {_cols(d.baseline)}. Cần xác nhận PK nào đúng",
            ])

    q.append([
        "Quyền truy cập",
        f"Role kết nối hiện tại có is_superuser = {'on' if snap.is_superuser else 'off'}. Khuyến nghị "
        "tạo role read-only riêng cho STG/UAT (ví dụ cấp pg_read_all_data, pg_read_all_stats) thay vì "
        "dùng superuser",
    ])

    if model.needs_confirmation:
        tables = sorted({i.table for i in model.needs_confirmation})
        q.append([
            "Giải nghĩa cột",
            f"{len(model.needs_confirmation)} Needs_Confirmation_Column thuộc {len(tables)} bảng "
            f"({', '.join(tables)}) cần Data_Engineer giải nghĩa qua confirmed_meanings.json",
        ])

    not_found = sum(1 for m in model.business_map if m.status == "NOT_FOUND")
    if not_found:
        q.append([
            "Trường nghiệp vụ",
            f"{not_found} trường nghiệp vụ trong plan là NOT_FOUND (xem mục 3). Cần xác nhận nguồn "
            "hoặc bỏ khỏi phạm vi",
        ])
    return q


def _section_questions(model: DiscoveryModel) -> str:
    rows = [[f"Q-{i:02d}", *row] for i, row in enumerate(_open_questions(model), start=1)]
    return (
        "## 6. Câu hỏi mở cần xác nhận trước Phase 2\n\n"
        + md_table(["#", "Nhóm", "Câu hỏi"], rows)
    )


def _section_risk_summary(model: DiscoveryModel) -> str:
    counts = count_by_code(model.risks)
    rows = [[code, str(counts[code])] for code in RISK_CODES]
    return "## 7. Số rủi ro theo mã\n\n" + md_table(["Mã rủi ro", "Số lượng"], rows)


# ---------------------------------------------------------------------------
# Render
# ---------------------------------------------------------------------------


def render(model: DiscoveryModel) -> str:
    """Nội dung ``PROJECT_PLAN.md`` (xác định: cùng ``model`` cho cùng văn bản)."""
    impacts = decision_impacts(model)
    parts = [
        "# PROJECT_PLAN – Commodity Exchange & CCP Data Warehouse\n",
        "> Local_Only_Artifact: tài liệu chứa kết quả khảo sát nội bộ, không commit lên repo public.\n",
        _section_status(model),
        _section_deliverables(),
        _section_adjustments(model),
        _section_decisions(impacts),
        _section_directions(model),
        _section_questions(model),
        _section_risk_summary(model),
    ]
    return "\n".join(p.rstrip("\n") + "\n" for p in parts)
