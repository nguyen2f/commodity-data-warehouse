"""Property test cho quy tắc risk và số liệu trong PROJECT_PLAN.md / Checkpoint_Report.

Design component 18 (``risks``), 20 (``docgen.project_plan_doc``, ``docgen.discovery_doc``) và 22
(``checkpoint``).

Mỗi kịch bản sinh một ``DiscoveryModel`` ngẫu nhiên:

- tập con Core_Tables có mặt (phần còn lại có thể vắng mặt, kèm kết quả Q08 ngẫu nhiên);
- cột với kiểu, nullability, ``null_count``, PK, PII và Profiling_Method ngẫu nhiên;
- Candidate_Business_Key cho bảng không có PK; ``business_map`` trỏ tới cột có thật hoặc không,
  trường khóa nghiệp vụ hoặc không, tên bảng khác hoa/thường;
- relation có/không có thống kê, số dòng chính xác hoặc chỉ ước lượng, ``total_bytes`` tập trung
  quanh ngưỡng 102.400 byte/dòng, ``last_analyze``/``last_autoanalyze`` quanh mốc 30 ngày;
- FK vật lý và quan hệ ``INFERRED`` có/không có Key_Side_Column;
- ``allcode`` dùng được, vắng mặt hoặc thiếu cột ``cdval``; ánh xạ cột mã dựng bằng
  ``code_values.match_columns`` như pipeline (``allcode`` không dùng được → danh sách cdname rỗng);
- watermark, Needs_Confirmation_Column, cột đã được Data_Engineer xác nhận;
- kết quả quét Secret và Publication_Check đạt/chưa đạt.

Kiểm tra (Property 22) bằng mô hình tham chiếu viết lại độc lập trong file này:

- mỗi mã risk xuất hiện đúng cho tập bảng/cột theo điều kiện của design (``MISSING_PK``,
  ``STORAGE_ANOMALY`` kèm đủ bằng chứng, ``NULLABLE_BUSINESS_KEY``, ``CORE_TABLE_NOT_IN_FCOM``,
  ``STALE_STATS``, ``MISSING_FK``, ``UNMAPPED_CODE``, ``NO_WATERMARK``);
- ``allcode`` không dùng được thì mọi cột mã (không PII) có ``UNMAPPED_CODE`` với bằng chứng là
  ``AllcodeSnapshot.note``;
- mỗi risk có đủ ``code, table, column, evidence, impact`` và được liệt kê trong mục rủi ro của
  ``DATABASE_DISCOVERY.md``;
- ``PROJECT_PLAN.md``: mỗi ``STORAGE_ANOMALY`` và mỗi Candidate_Business_Key có câu hỏi mở; số
  liệu CD-1..CD-5 bằng ``decision_impacts(model)`` và bằng số liệu tham chiếu;
- Checkpoint_Report: số risk theo mã bằng model, danh sách Needs_Confirmation_Column bằng
  ``model.needs_confirmation``, kết quả Publication_Check bằng ``PublicationResult.passed``.

Tên schema/bảng/cột, số liệu và giá trị trong file này là dữ liệu sinh ngẫu nhiên, không lấy từ DB.
"""

# Feature: dwh-phase1-database-discovery, Property 22: Quy tắc risk và số liệu trong PROJECT_PLAN/Checkpoint_Report

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_discovery import checkpoint
from dwh_discovery.business_map import BUSINESS_KEY_FIELDS
from dwh_discovery.code_values import is_code_column, match_columns
from dwh_discovery.collectors import CORE_TABLES
from dwh_discovery.docgen import discovery_doc, project_plan_doc
from dwh_discovery.docgen.markdown import EMPTY_CELL, md_unescape
from dwh_discovery.docgen.project_plan_doc import decision_impacts
from dwh_discovery.models import (
    AllcodeSnapshot,
    BusinessFieldMapping,
    CandidateKeySearch,
    ColumnInfo,
    ColumnMeaning,
    ColumnProfile,
    ConstraintInfo,
    DbSnapshot,
    DiscoveryModel,
    KeyCheckResult,
    MissingTableFinding,
    NeedsConfirmationItem,
    PublicationFinding,
    PublicationResult,
    RelationInfo,
    Relationship,
    SecretFinding,
    SecretScanResult,
    TableInfo,
    TableStats,
    WatermarkRecommendation,
)
from dwh_discovery.risks import IMPACTS, RISK_CODES, build_risks, count_by_code

SCHEMA = "zz_src"
NOW = datetime(2026, 1, 31, 12, 0, tzinfo=timezone.utc)
THRESHOLD = 102_400
METHODS = ("FULL", "SAMPLED", "TIMEOUT")
NAME_POOL = (
    "orderid", "acctno", "zzstatus", "side", "symbol", "txdate", "qty", "membercode",
    "note", "ztype", "price", "zzref", "lastchange", "custid",
)
DTYPES = ("character varying", "integer", "smallint", "numeric", "text", "timestamp without time zone")
NON_KEY_FIELDS = ("zz_price_field", "zz_quantity_field")
INFERRED_RULES = ("EXACT", "UNDERSCORE_INSENSITIVE", "KEY_SUFFIX", "ALIAS")
ALLCODE_ABSENT_NOTE = f"Bảng allcode không tồn tại trong schema {SCHEMA}"
ALLCODE_NO_CDVAL_NOTE = f"Bảng allcode trong schema {SCHEMA} thiếu cột: cdval"


# ---------------------------------------------------------------------------
# Generators
# ---------------------------------------------------------------------------


@st.composite
def case_variant(draw, text: str) -> str:
    flips = draw(st.lists(st.booleans(), min_size=len(text), max_size=len(text)))
    return "".join(ch.upper() if f else ch for ch, f in zip(text, flips))


@st.composite
def columns(draw, name: str, ordinal: int) -> ColumnInfo:
    dtype = draw(st.sampled_from(DTYPES))
    is_pii = draw(st.integers(0, 5)) == 0
    method = draw(st.sampled_from(METHODS))
    null_count = None if method == "TIMEOUT" else draw(st.integers(0, 3))
    meaning = draw(st.sampled_from((None, "NONE", "DATA_ENGINEER")))
    return ColumnInfo(
        name=name, ordinal=ordinal, data_type=dtype, udt_name=None,
        char_max_len=draw(st.sampled_from((None, 10, 30))) if dtype == "character varying" else None,
        num_precision=None, num_scale=None, is_nullable=draw(st.booleans()), default=None,
        is_identity=False, comment=None, is_pk=False, is_fk=False, is_pii=is_pii,
        pii_reason="token" if is_pii else None, value_class=None, source_tag="LIVE",
        profile=ColumnProfile(
            total_rows=None if null_count is None else 10, null_count=null_count,
            null_ratio=None if null_count is None else null_count / 10,
            distinct_count=draw(st.one_of(st.none(), st.integers(0, 60))), distinct_na=False,
            min_value=None, max_value=None,
            minmax_status="SKIPPED_PII" if is_pii else "VALUE",  # type: ignore[arg-type]
            method=method,  # type: ignore[arg-type]
            pg_stats=None, observed_values=None, observed_truncated=False,
        ),
        meaning=None if meaning is None else ColumnMeaning(
            source=meaning,  # type: ignore[arg-type]
            text="diễn giải minh họa" if meaning == "DATA_ENGINEER" else None, hint=None,
            source_tag="LIVE", confirmed_by="zz" if meaning == "DATA_ENGINEER" else None,
            confirmed_at="2026-01-15" if meaning == "DATA_ENGINEER" else None,
        ),
    )


@st.composite
def tables(draw, name: str) -> TableInfo:
    names = draw(st.lists(st.sampled_from(NAME_POOL), min_size=1, max_size=6, unique=True))
    cols = [draw(columns(n, i + 1)) for i, n in enumerate(names)]
    cons: list[ConstraintInfo] = []
    if draw(st.booleans()):
        k = draw(st.integers(1, min(2, len(cols))))
        pk_cols = cols[:k]
        for c in pk_cols:
            c.is_pk = True
        cons.append(ConstraintInfo(
            name=f"pk_{name}", type="p", columns=[c.name for c in pk_cols],
            definition="PRIMARY KEY (" + ", ".join(c.name for c in pk_cols) + ")",
            ref_schema=None, ref_table=None, ref_columns=[],
        ))
    row_count = draw(st.one_of(st.none(), st.integers(0, 20)))
    return TableInfo(
        schema=SCHEMA, name=name, comment=None, source_tag="LIVE", size_class="SMALL",
        row_count=row_count, row_count_method="EXACT" if row_count is not None else "TIMEOUT",
        columns=cols, attributes=[], constraints=cons, indexes=[], sequences=[],
    )


def _ts(draw) -> datetime | None:
    hours = draw(st.one_of(st.none(), st.sampled_from((0, 719, 720, 721, 2000)), st.integers(0, 2000)))
    return None if hours is None else NOW - timedelta(hours=hours)


@st.composite
def relation_for(draw, relid: int, table: TableInfo, *, core: bool) -> RelationInfo:
    has_stats = draw(st.integers(0, 6)) != 0
    rows_known = table.row_count is not None and draw(st.integers(0, 4)) != 0
    reltuples = draw(st.sampled_from((-1, 0, 1, 5, 20)))
    eff_rows = table.row_count if rows_known else (reltuples if has_stats and reltuples >= 0 else 1)
    base = max(eff_rows or 0, 1) * THRESHOLD
    total = draw(st.one_of(
        st.sampled_from((base - 1, base, base + 1)),
        st.integers(0, 3 * base),
    ))
    stats = TableStats(
        total_bytes=max(total, 0), heap_bytes=draw(st.integers(0, 1000)),
        index_bytes=draw(st.integers(0, 1000)), n_live_tup=None,
        n_dead_tup=draw(st.one_of(st.none(), st.integers(0, 50))),
        n_tup_ins=draw(st.one_of(st.none(), st.integers(0, 50))),
        n_tup_upd=draw(st.one_of(st.none(), st.integers(0, 50))),
        n_tup_del=draw(st.one_of(st.none(), st.integers(0, 50))),
        last_vacuum=None, last_autovacuum=None,
        last_analyze=_ts(draw), last_autoanalyze=_ts(draw), storage_per_row=None,
    ) if has_stats else None
    return RelationInfo(
        relid=relid, schema=SCHEMA, name=table.name, kind="table", partition_of=None, partkey=None,
        reltuples=reltuples, has_stats=has_stats,
        row_count=table.row_count if rows_known else None,
        row_count_method="EXACT" if rows_known else "ESTIMATE",
        size_class="SMALL", stats=stats, has_pk=None, is_core=core, is_related=False,
    )


@st.composite
def relationships(draw, tbls: list[TableInfo]) -> Relationship:
    t1, t2 = draw(st.permutations(tbls))[:2]
    c1 = draw(st.sampled_from(t1.columns)).name
    c2 = draw(st.sampled_from(t2.columns)).name
    kind = draw(st.sampled_from(("FK", "INF_KEY", "INF_KEY", "INF_NONKEY")))
    base = dict(from_table=t1.name, from_columns=[c1], to_table=t2.name, to_columns=[c2],
                composite_key=False, note=None)
    if kind == "FK":
        return Relationship(**base, kind="FK", source_tag="LIVE", match_rule="PHYSICAL_FK",
                            key_side=True, key_side_kind="PK", child_rows=None, non_null_rows=None,
                            orphan_rows=None, orphan_ratio=None, orphan_method="NOT_APPLICABLE")
    rule = draw(st.sampled_from(INFERRED_RULES))
    if kind == "INF_NONKEY":
        return Relationship(**base, kind="INFERRED", source_tag="INFERRED", match_rule=rule,
                            key_side=False, key_side_kind=None, child_rows=None, non_null_rows=None,
                            orphan_rows=None, orphan_ratio=None, orphan_method="NOT_APPLICABLE")
    method = draw(st.sampled_from(METHODS))
    orphan = None if method == "TIMEOUT" else draw(st.integers(0, 8))
    return Relationship(
        **base, kind="INFERRED", source_tag="INFERRED", match_rule=rule, key_side=True,
        key_side_kind=draw(st.sampled_from(("PK", "UNIQUE", "UNIQUE_INDEX"))),
        child_rows=None if orphan is None else 10, non_null_rows=None if orphan is None else 8,
        orphan_rows=orphan, orphan_ratio=None if orphan is None else orphan / 8,
        orphan_method=method,  # type: ignore[arg-type]
    )


def _key(cols: tuple[str, ...], *, ok: bool) -> KeyCheckResult:
    return KeyCheckResult(columns=cols, total=10, distinct=10 if ok else 7, null_rows=0 if ok else 1,
                          duplicate_ratio=0.0 if ok else 0.3, is_candidate_key=ok, timed_out=False)


@st.composite
def allcode_states(draw, tbls: list[TableInfo]) -> tuple[AllcodeSnapshot, list[tuple[str, str]]]:
    state = draw(st.sampled_from(("OK", "ABSENT", "NO_CDVAL")))
    if state == "ABSENT":
        return AllcodeSnapshot(location=None, columns=[], names=[], values=[],
                               note=ALLCODE_ABSENT_NOTE), []
    if state == "NO_CDVAL":
        return AllcodeSnapshot(location=(SCHEMA, "allcode"), columns=["cdtype", "cdname"], names=[],
                               values=[], note=ALLCODE_NO_CDVAL_NOTE), []
    pool = sorted({c.name.upper() for t in tbls for c in t.columns} | {"ZZ_UNUSED"})
    picked = draw(st.lists(st.sampled_from(pool), max_size=5, unique=True))
    names: list[tuple[str, str]] = []
    for cdname in picked:
        for cdtype in draw(st.lists(st.sampled_from(("OD", "SE", "CF")), min_size=1, max_size=2,
                                    unique=True)):
            names.append((cdtype, cdname))
    snap = AllcodeSnapshot(location=(SCHEMA, "allcode"), columns=["cdtype", "cdname", "cdval"],
                           names=sorted(names, key=lambda p: (p[1], p[0])), values=[], note=None)
    return snap, snap.names


@st.composite
def scenarios(draw):
    present = draw(st.lists(st.sampled_from(CORE_TABLES), min_size=2, max_size=5, unique=True))
    tbls = [draw(tables(n)) for n in present]
    core = {t.name: t for t in tbls}
    absent = [n for n in CORE_TABLES if n not in core]
    missing = [
        MissingTableFinding(
            table=n,
            found_in=draw(st.lists(st.tuples(st.sampled_from(("zz_arch", "zz_other")),
                                             st.sampled_from(("r", "v"))), max_size=2, unique=True)),
        )
        for n in draw(st.lists(st.sampled_from(absent), unique=True, max_size=3))
    ] if absent else []

    relations: list[RelationInfo] = []
    for i, t in enumerate(tbls):
        if draw(st.integers(0, 6)) != 0:  # đôi khi Core_Tables không có trong inventory Q04
            relations.append(draw(relation_for(i + 1, t, core=True)))
    # Bảng ngoài Core_Tables có Storage_Per_Row rất lớn và thống kê cũ: không được sinh risk.
    outsider = TableInfo(schema=SCHEMA, name="zz_outsider", comment=None, source_tag="LIVE",
                         size_class="SMALL", row_count=1, row_count_method="EXACT", columns=[],
                         attributes=[], constraints=[], indexes=[], sequences=[])
    rel_out = draw(relation_for(999, outsider, core=False))
    if rel_out.stats is not None:
        rel_out.stats.total_bytes = 10**9
    relations.append(rel_out)

    cks: dict[str, CandidateKeySearch] = {}
    for t in tbls:
        if any(c.type == "p" for c in t.constraints):
            continue
        names = [c.name for c in t.columns]
        keys = draw(st.lists(st.lists(st.sampled_from(names), min_size=1, max_size=2, unique=True)
                             .map(tuple), max_size=2, unique=True))
        best = None if keys else _key((names[0],), ok=False)
        cks[t.name] = CandidateKeySearch(
            table=t.name, candidate_columns=names, excluded_columns=[],
            checks=[_key(k, ok=True) for k in keys] + ([best] if best else []),
            candidate_keys=[_key(k, ok=True) for k in keys], best_non_key=best,
        )

    bmap: list[BusinessFieldMapping] = []
    for _ in range(draw(st.integers(0, 6))):
        t = draw(st.sampled_from(tbls))
        col = draw(st.one_of(st.sampled_from([c.name for c in t.columns]), st.just("zz_absent_col")))
        mapped = draw(st.integers(0, 4)) != 0
        bmap.append(BusinessFieldMapping(
            entity=t.name, business_field=draw(st.sampled_from(sorted(BUSINESS_KEY_FIELDS) + list(NON_KEY_FIELDS))),
            status="MAPPED" if mapped else "NOT_FOUND",
            table=draw(case_variant(t.name)) if mapped else None, column=col if mapped else None,
            match_method="NAME" if mapped else None, source_tag="INFERRED", needs_confirmation=True,
        ))

    rels = draw(st.lists(relationships(tbls), max_size=6))
    allcode, names = draw(allcode_states(tbls))
    mappings = match_columns(core, names)

    watermarks = [
        WatermarkRecommendation(
            table=t.name, strategy=draw(st.sampled_from(("INCREMENTAL", "FULL_LOAD", "SNAPSHOT_DIFF"))),
            primary=None, fallback=None, rationale="lý do minh họa",
        )
        for t in tbls if draw(st.booleans())
    ]
    for w in watermarks:
        if w.strategy == "INCREMENTAL":
            w.primary = core[w.table].columns[0].name

    pairs = sorted({(t.name, c.name, c.data_type) for t in tbls for c in t.columns})
    needs = [
        NeedsConfirmationItem(table=tn, column=cn, data_type=dt, null_ratio=None, distinct_count=None,
                              method="FULL", samples=[], hint=None)
        for tn, cn, dt in draw(st.lists(st.sampled_from(pairs), unique=True, max_size=6))
    ] if pairs else []

    snap = DbSnapshot(
        env_label="DEV", host="<host>", port=1, dbname="zzdb", source_schema=SCHEMA, status="OK",
        server_version="16.6", discovered_at=NOW, is_superuser=draw(st.booleans()),
        session_settings={"transaction_read_only": "on"}, table_count=len(relations),
        partition_child_count=0, baseline_diffs=[], relations=relations, core_tables=core,
        missing_core=missing, pk_baseline=[], candidate_keys=cks, relationships=rels, allcode=allcode,
    )
    model = DiscoveryModel(
        snapshot=snap, ddl={}, watermarks=watermarks, history_pairs=[], column_codes=mappings,
        business_map=bmap, needs_confirmation=needs, risks=[], decision_impacts=[], regeneration=None,
    )
    model.risks = build_risks(snap, watermarks=watermarks, column_codes=mappings, business_map=bmap)
    model.decision_impacts = decision_impacts(model)

    secret_ok = draw(st.booleans())
    pub_ok = draw(st.booleans())
    secret = SecretScanResult(
        passed=secret_ok,
        findings=[] if secret_ok else [SecretFinding(file="docs/X.md", line=3, kind="PASSWORD_VALUE")],
        skipped_files=[],
    )
    publication = PublicationResult(
        passed=pub_ok,
        findings=[] if pub_ok else [PublicationFinding(file="docs/X.md", line=None, kind="NOT_IGNORED",
                                                       severity="ERROR")],
        committable_scanned=draw(st.integers(0, 50)), local_only_confirmed=draw(st.integers(0, 10)),
        gitignore_added=[],
    )
    return model, secret, publication


# ---------------------------------------------------------------------------
# Mô hình tham chiếu
# ---------------------------------------------------------------------------


def _has_pk(t: TableInfo) -> bool:
    return any(c.type == "p" for c in t.constraints)


def _core_rel(rel: RelationInfo, core: dict[str, TableInfo]) -> bool:
    return (rel.is_core or rel.name in CORE_TABLES or rel.name in core) \
        and rel.kind in ("table", "partitioned_table") and rel.partition_of is None


def _ref_rows(rel: RelationInfo, table: TableInfo | None) -> int | None:
    if rel.row_count is not None:
        return rel.row_count
    if table is not None and table.row_count is not None:
        return table.row_count
    if rel.has_stats and rel.reltuples >= 0:
        return rel.reltuples
    return None


def _ref_business_keys(t: TableInfo, cks: CandidateKeySearch | None,
                       bmap: list[BusinessFieldMapping]) -> set[str]:
    out = {c.name.lower() for c in t.columns if c.is_pk}
    for con in t.constraints:
        if con.type == "p":
            out |= {c.lower() for c in con.columns}
    if cks is not None:
        out |= {c.lower() for k in cks.candidate_keys for c in k.columns}
    out |= {m.column.lower() for m in bmap
            if m.status == "MAPPED" and m.column and m.table and m.table.lower() == t.name.lower()
            and m.business_field in BUSINESS_KEY_FIELDS}
    return out


def expected_risk_targets(model: DiscoveryModel) -> dict[str, set[tuple[str | None, str | None]]]:
    snap = model.snapshot
    core = snap.core_tables
    out: dict[str, set[tuple[str | None, str | None]]] = {code: set() for code in RISK_CODES}

    out["MISSING_PK"] = {(t.name, None) for t in core.values() if not _has_pk(t)}

    for rel in snap.relations:
        if not _core_rel(rel, core) or rel.stats is None:
            continue
        rows = _ref_rows(rel, core.get(rel.name))
        if rows is not None and rel.stats.total_bytes / max(rows, 1) > THRESHOLD:
            out["STORAGE_ANOMALY"].add((rel.name, None))

    for t in core.values():
        bk = _ref_business_keys(t, snap.candidate_keys.get(t.name), model.business_map)
        for c in t.columns:
            nulls = c.profile.null_count is not None and c.profile.null_count > 0
            if c.name.lower() in bk and (c.is_nullable or nulls):
                out["NULLABLE_BUSINESS_KEY"].add((t.name, c.name))

    out["CORE_TABLE_NOT_IN_FCOM"] = {(f.table, None) for f in snap.missing_core}

    seen: set[str] = set()
    for rel in snap.relations:
        if not _core_rel(rel, core):
            continue
        seen.add(rel.name)
        st_ = rel.stats
        stamps = [] if st_ is None else [x for x in (st_.last_analyze, st_.last_autoanalyze) if x]
        if not stamps or snap.discovered_at - max(stamps) > timedelta(days=30):
            out["STALE_STATS"].add((rel.name, None))
    out["STALE_STATS"] |= {(n, None) for n in core if n not in seen}

    out["UNMAPPED_CODE"] = {(m.table, m.column) for m in model.column_codes if m.status == "UNMAPPED_CODE"}
    out["NO_WATERMARK"] = {(w.table, None) for w in model.watermarks if w.strategy != "INCREMENTAL"}
    return out


def _end(table: str, cols: list[str]) -> tuple[str, tuple[str, ...]]:
    return table, tuple(cols)


def expected_missing_fk_pairs(rels: list[Relationship]) -> set[frozenset]:
    fk = {frozenset({_end(r.from_table, r.from_columns), _end(r.to_table, r.to_columns)})
          for r in rels if r.kind == "FK"}
    return {
        frozenset({_end(r.from_table, r.from_columns), _end(r.to_table, r.to_columns)})
        for r in rels if r.kind == "INFERRED" and r.key_side
    } - fk


def _majority(t: TableInfo) -> str | None:
    counts = Counter(c.profile.method for c in t.columns)
    if not counts:
        return None
    best = max(counts.values())
    return next(m for m in METHODS if counts.get(m, 0) == best)


def check_decision_impacts(model: DiscoveryModel) -> None:
    snap = model.snapshot
    core = list(snap.core_tables.values())
    rels = snap.relationships
    impacts = {d.code: d for d in decision_impacts(model)}
    assert list(impacts) == ["CD-1", "CD-2", "CD-3", "CD-4", "CD-5"]

    cd1 = impacts["CD-1"]
    assert (cd1.affected_tables, cd1.affected_relationships) == (len(core), len(rels))
    assert f"{len(core)}/{len(CORE_TABLES)} Core_Tables" in cd1.detail
    assert f"{len(snap.relations)} relation trong inventory" in cd1.detail
    assert f"{len(snap.missing_core)} Core_Tables vắng mặt" in cd1.detail

    inferred = [r for r in rels if r.kind == "INFERRED"]
    keyed = sum(1 for r in inferred if r.key_side)
    cd2 = impacts["CD-2"]
    assert cd2.affected_relationships == len(inferred)
    assert cd2.affected_tables == len({r.from_table for r in inferred} | {r.to_table for r in inferred})
    assert f"{keyed} quan hệ INFERRED có Key_Side_Column" in cd2.detail
    assert f"{len(inferred) - keyed} cặp cột chưa xác định khóa" in cd2.detail
    assert f"{sum(1 for r in rels if r.kind == 'FK')} FK vật lý" in cd2.detail

    majority = Counter(m for t in core if (m := _majority(t)) is not None)
    orphan = [r for r in rels if r.key_side and r.orphan_method in METHODS]
    cd3 = impacts["CD-3"]
    assert (cd3.affected_tables, cd3.affected_relationships) == (sum(majority.values()), len(orphan))
    assert ", ".join(f"{m} {majority.get(m, 0)}" for m in METHODS) in cd3.detail

    def tags(items) -> str:
        c = Counter(x.source_tag for x in items)
        return f"LIVE {c.get('LIVE', 0)}, INFERRED {c.get('INFERRED', 0)}"

    cd4 = impacts["CD-4"]
    assert cd4.detail == (f"bảng: {tags(core)}; cột: {tags([c for t in core for c in t.columns])}; "
                          f"quan hệ: {tags(rels)}")

    confirmed_tables = {t.name for t in core for c in t.columns
                        if c.meaning is not None and c.meaning.source == "DATA_ENGINEER"}
    confirmed = sum(1 for t in core for c in t.columns
                    if c.meaning is not None and c.meaning.source == "DATA_ENGINEER")
    cd5 = impacts["CD-5"]
    assert cd5.detail == (f"{len(model.needs_confirmation)} Needs_Confirmation_Column; "
                          f"{confirmed} cột Data_Engineer đã xác nhận")
    assert cd5.affected_tables == len({i.table for i in model.needs_confirmation} | confirmed_tables)


# ---------------------------------------------------------------------------
# Parse Markdown
# ---------------------------------------------------------------------------


def _between(text: str, start: str, end: str | None = None) -> str:
    rest = text[text.index(start) + len(start):]
    if end is not None and end in rest:
        rest = rest[: rest.index(end)]
    return rest


def _cells(line: str) -> list[str]:
    return [md_unescape(seg[1:-1]) for seg in line[1:-1].split("|")]


def _rows(chunk: str) -> list[list[str]]:
    """Dòng dữ liệu của mọi bảng Markdown trong ``chunk`` (bỏ header và dòng phân cách)."""
    out: list[list[str]] = []
    pos = 0
    for line in chunk.splitlines():
        if line.startswith("|"):
            pos += 1
            if pos > 2:
                out.append(_cells(line))
        else:
            pos = 0
    return out


def _impact_rows(model: DiscoveryModel) -> list[list[str]]:
    return [[d.code, d.statement, str(d.affected_tables), str(d.affected_relationships), d.detail]
            for d in decision_impacts(model)]


# ---------------------------------------------------------------------------
# Property 22
# ---------------------------------------------------------------------------


@settings(max_examples=100, deadline=None)
@given(scenario=scenarios())
def test_p22_risk_rules_and_report_figures(scenario) -> None:
    """**Validates: Requirements 4.4, 5.8, 6.6, 8.9, 15.6, 18.3, 18.8, 20.2, 20.3**"""
    model, secret, publication = scenario
    snap = model.snapshot
    risks = model.risks

    # --- Quy tắc risk (Req 4.4, 5.8, 6.6, 8.9) ---------------------------------
    expected = expected_risk_targets(model)
    by_code: dict[str, list] = {code: [r for r in risks if r.code == code] for code in RISK_CODES}
    for code in RISK_CODES:
        if code == "MISSING_FK":
            continue
        got = [(r.table, r.column) for r in by_code[code]]
        assert len(got) == len(set(got)), (code, got)
        assert set(got) == expected[code], (code, set(got), expected[code])

    fk_pairs = expected_missing_fk_pairs(snap.relationships)
    assert len(by_code["MISSING_FK"]) == len(fk_pairs)
    endpoints = {(t, ", ".join(cols)) for pair in fk_pairs for t, cols in pair}
    assert {(r.table, r.column) for r in by_code["MISSING_FK"]} <= endpoints

    for r in by_code["STORAGE_ANOMALY"]:
        rel = next(x for x in snap.relations if x.name == r.table and _core_rel(x, snap.core_tables))
        st_ = rel.stats
        rows = _ref_rows(rel, snap.core_tables.get(rel.name))
        for token in (
            f"số dòng = {rows}", f"total_bytes = {st_.total_bytes}", f"heap_bytes = {st_.heap_bytes}",
            f"index_bytes = {st_.index_bytes}", f"n_dead_tup = {st_.n_dead_tup if st_.n_dead_tup is not None else 'chưa có'}",
            "n_tup_ins = ", "n_tup_upd = ", "n_tup_del = ",
        ):
            assert token in r.evidence, (token, r.evidence)
        for name in ("n_tup_ins", "n_tup_upd", "n_tup_del"):
            v = getattr(st_, name)
            assert f"{name} = {'chưa có' if v is None else v}" in r.evidence

    for f in snap.missing_core:
        r = next(r for r in by_code["CORE_TABLE_NOT_IN_FCOM"] if r.table == f.table)
        assert SCHEMA in r.evidence
        for sch, _ in f.found_in:
            assert sch in r.evidence

    # allcode không dùng được → mọi cột mã (không PII) là UNMAPPED_CODE, bằng chứng nêu note.
    if snap.allcode.note in (ALLCODE_ABSENT_NOTE, ALLCODE_NO_CDVAL_NOTE):
        code_cols = {(t.name, c.name) for t in snap.core_tables.values() for c in t.columns
                     if not c.is_pii and is_code_column(c)}
        assert {(r.table, r.column) for r in by_code["UNMAPPED_CODE"]} == code_cols
        assert all(snap.allcode.note in r.evidence for r in by_code["UNMAPPED_CODE"])
    else:
        assert all("không khớp cdname" in r.evidence for r in by_code["UNMAPPED_CODE"])

    # --- Mỗi risk đủ trường và nằm trong DATABASE_DISCOVERY.md (Req 15.6) -----
    counts = count_by_code(risks)
    assert counts == {code: len(by_code[code]) for code in RISK_CODES}
    for r in risks:
        assert r.code in RISK_CODES and r.evidence and r.impact
        if r.code != "NO_WATERMARK":
            assert r.impact == IMPACTS[r.code]
    disc = discovery_doc.render(model)
    risk_section = _between(disc, "## 6. Rủi ro dữ liệu", "\n## 7.")
    detail_rows = [row for row in _rows(risk_section) if len(row) == 5]
    assert sorted(tuple(row) for row in detail_rows) == sorted(
        (r.code, r.table or EMPTY_CELL, r.column or EMPTY_CELL, r.evidence, r.impact) for r in risks
    )
    count_rows = {row[0]: row[1] for row in _rows(risk_section) if len(row) == 2}
    assert count_rows == {code: str(counts[code]) for code in RISK_CODES}

    # --- PROJECT_PLAN.md (Req 18.3, 18.8) --------------------------------------
    check_decision_impacts(model)
    plan = project_plan_doc.render(model)
    decisions = [r for r in _rows(_between(plan, "## 4. Quyết định đã xác nhận", "\n## 5.")) if len(r) == 5]
    assert decisions == _impact_rows(model)

    questions = [r for r in _rows(_between(plan, "## 6. Câu hỏi mở", "\n## 7.")) if len(r) == 3]
    storage_q = [r[2] for r in questions if r[1] == "STORAGE_ANOMALY"]
    assert len(storage_q) == len(by_code["STORAGE_ANOMALY"])
    for r in by_code["STORAGE_ANOMALY"]:
        assert any(q.startswith(f"Bảng {r.table}: Storage_Per_Row") for q in storage_q), r.table
    cbk_q = [r[2] for r in questions if r[1] == "Candidate_Business_Key"]
    searches = snap.candidate_keys.values()
    assert len(cbk_q) == sum(max(len(s.candidate_keys), 1) for s in searches)
    for s in searches:
        for k in s.candidate_keys:
            needle = f"Xác nhận ({', '.join(k.columns)}): "
            assert any(q.startswith(needle) and f"của bảng {s.table} [INFERRED]" in q for q in cbk_q)
    plan_counts = {r[0]: r[1] for r in _rows(_between(plan, "## 7. Số rủi ro theo mã")) if len(r) == 2}
    assert plan_counts == {code: str(counts[code]) for code in RISK_CODES}

    # --- Checkpoint_Report (Req 20.2, 20.3) ------------------------------------
    assert checkpoint.should_generate(secret, publication) == (secret.passed and publication.passed)
    report = checkpoint.render(model, secret, publication)
    overall = "đạt" if secret.passed and publication.passed else "chưa đạt"
    assert f"Kết luận Phase 1: **{overall}**" in report

    sec4 = _between(report, "## 4. Rủi ro và Watermark_Column", "\n## 5.")
    cp_counts = {r[0]: r[1] for r in _rows(sec4) if len(r) == 2}
    assert cp_counts == {code: str(len(by_code[code])) for code in RISK_CODES}
    assert f"Tổng: {len(risks)} rủi ro." in sec4

    sec6 = [r for r in _rows(_between(report, "## 6. Confirmed_Decision", "\n## 7.")) if len(r) == 5]
    assert sec6 == _impact_rows(model)

    sec7 = _between(report, "## 7. Cột CẦN XÁC NHẬN", "\n## 8.")
    nc_rows = [r for r in _rows(sec7) if len(r) == 4]
    expected_nc = sorted(model.needs_confirmation, key=lambda i: (i.table, i.column))
    assert [(r[1], r[2], r[3]) for r in nc_rows] == [(i.table, i.column, i.data_type) for i in expected_nc]
    assert "confirmed_meanings.json" in sec7 and "--docs-only" in sec7

    sec9 = {r[0]: r[1] for r in _rows(_between(report, "## 9. Quét Secret", "\n## 10.")) if len(r) == 2}
    assert sec9["Publication_Check"] == ("đạt" if publication.passed else "chưa đạt")
    assert sec9["Quét Secret"] == ("đạt" if secret.passed else "chưa đạt")
    assert sec9["Committable_File đã quét"] == str(publication.committable_scanned)
    assert sec9["Local_Only_Artifact xác nhận bị ignore"] == str(publication.local_only_confirmed)
