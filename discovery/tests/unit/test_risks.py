"""Unit test ``risks`` (Req 4.4, 5.8, 6.6, 7.4, 8.9, 9.5, 10.4, 10.5, 15.6; task 21).

Tên schema/bảng/cột, số liệu và giá trị trong file này là dữ liệu bịa, không lấy từ DB.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from dwh_discovery.models import (
    AllcodeSnapshot,
    BusinessFieldMapping,
    CandidateKeySearch,
    ColumnCodeMapping,
    ColumnInfo,
    ColumnProfile,
    ConstraintInfo,
    DbSnapshot,
    KeyCheckResult,
    MissingTableFinding,
    RelationInfo,
    Relationship,
    TableInfo,
    TableStats,
    WatermarkRecommendation,
)
from dwh_discovery.risks import (
    IMPACTS,
    RISK_CODES,
    allcode_usable,
    build_risks,
    core_table_not_in_fcom_risks,
    count_by_code,
    missing_fk_risks,
    missing_pk_risks,
    no_watermark_risks,
    nullable_business_key_risks,
    sort_risks,
    stale_stats_risks,
    storage_anomaly_risks,
    unmapped_code_risks,
)

NOW = datetime(2026, 1, 31, 12, 0, tzinfo=timezone.utc)
SCHEMA = "zz_src"


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------


def _col(name: str, ordinal: int = 1, *, nullable: bool = False, null_count: int | None = 0,
         is_pk: bool = False, is_pii: bool = False, min_value: str | None = None) -> ColumnInfo:
    return ColumnInfo(
        name=name, ordinal=ordinal, data_type="character varying", udt_name=None,
        char_max_len=20, num_precision=None, num_scale=None, is_nullable=nullable,
        default=None, is_identity=False, comment=None, is_pk=is_pk, is_fk=False,
        is_pii=is_pii, pii_reason="x" if is_pii else None, value_class=None, source_tag="LIVE",
        profile=ColumnProfile(
            total_rows=10, null_count=null_count,
            null_ratio=None if null_count is None else null_count / 10,
            distinct_count=5, distinct_na=False, min_value=min_value, max_value=min_value,
            minmax_status="VALUE", method="FULL", pg_stats=None, observed_values=None,
            observed_truncated=False,
        ),
        meaning=None,
    )


def _table(name: str, cols: list[ColumnInfo], *, pk: list[str] | None = None,
           row_count: int | None = 10) -> TableInfo:
    constraints = [] if pk is None else [ConstraintInfo(
        name=f"pk_{name}", type="p", columns=pk, definition=f"PRIMARY KEY ({', '.join(pk)})",
        ref_schema=None, ref_table=None, ref_columns=[],
    )]
    return TableInfo(
        schema=SCHEMA, name=name, comment=None, source_tag="LIVE", size_class="SMALL",
        row_count=row_count, row_count_method="EXACT", columns=cols, attributes=[],
        constraints=constraints, indexes=[], sequences=[],
    )


def _stats(total: int, *, analyze: datetime | None = NOW, autoanalyze: datetime | None = None,
           heap: int = 1, index: int = 2) -> TableStats:
    return TableStats(
        total_bytes=total, heap_bytes=heap, index_bytes=index, n_live_tup=10, n_dead_tup=3,
        n_tup_ins=100, n_tup_upd=20, n_tup_del=90, last_vacuum=None, last_autovacuum=None,
        last_analyze=analyze, last_autoanalyze=autoanalyze, storage_per_row=None,
    )


def _rel(name: str, stats: TableStats | None, *, row_count: int | None = 10,
         is_core: bool = True, reltuples: int = 10) -> RelationInfo:
    return RelationInfo(
        relid=abs(hash(name)) % 10_000, schema=SCHEMA, name=name, kind="table",
        partition_of=None, partkey=None, reltuples=reltuples, has_stats=stats is not None,
        row_count=row_count, row_count_method="EXACT" if row_count is not None else "UNKNOWN",
        size_class="SMALL", stats=stats, has_pk=None, is_core=is_core, is_related=False,
    )


def _relship(ft: str, fc: str, tt: str, tc: str, *, kind: str = "INFERRED", key_side: bool = True,
             orphan_rows: int | None = 2, method: str = "FULL") -> Relationship:
    return Relationship(
        from_table=ft, from_columns=[fc], to_table=tt, to_columns=[tc],
        kind=kind, source_tag="LIVE" if kind == "FK" else "INFERRED",  # type: ignore[arg-type]
        match_rule="PHYSICAL_FK" if kind == "FK" else "EXACT",
        key_side=key_side, key_side_kind="PK" if key_side else None, composite_key=False,
        child_rows=20, non_null_rows=18, orphan_rows=orphan_rows,
        orphan_ratio=None if orphan_rows is None else orphan_rows / 18,
        orphan_method=method if key_side else "NOT_APPLICABLE",  # type: ignore[arg-type]
        note=None,
    )


def _mapping(table: str, col: str, status: str = "UNMAPPED_CODE",
             observed: list[str] | None = None) -> ColumnCodeMapping:
    return ColumnCodeMapping(
        table=table, column=col, status=status,  # type: ignore[arg-type]
        cdname=None if status == "UNMAPPED_CODE" else col.upper(),
        cdtypes=[] if status == "UNMAPPED_CODE" else ["T1"],
        observed_values=observed, observed_unmapped=None,
    )


def _allcode_ok() -> AllcodeSnapshot:
    return AllcodeSnapshot(
        location=(SCHEMA, "allcode"), columns=["cdtype", "cdname", "cdval", "cdcontent"],
        names=[("T1", "XSTATUS")], values=[], note=None,
    )


def _allcode_absent() -> AllcodeSnapshot:
    return AllcodeSnapshot(
        location=None, columns=[], names=[], values=[],
        note=f"Bảng allcode không tồn tại trong schema {SCHEMA}",
    )


def _cks(table: str, keys: list[tuple[str, ...]]) -> CandidateKeySearch:
    results = [KeyCheckResult(columns=k, total=10, distinct=10, null_rows=0, duplicate_ratio=0.0,
                              is_candidate_key=True, timed_out=False) for k in keys]
    return CandidateKeySearch(table=table, candidate_columns=[c for k in keys for c in k],
                              excluded_columns=[], checks=list(results), candidate_keys=results,
                              best_non_key=None)


def _rec(table: str, strategy: str) -> WatermarkRecommendation:
    return WatermarkRecommendation(
        table=table, strategy=strategy,  # type: ignore[arg-type]
        primary="txtime" if strategy == "INCREMENTAL" else None, fallback=None, rationale="r",
    )


# ---------------------------------------------------------------------------
# MISSING_PK
# ---------------------------------------------------------------------------


def test_missing_pk_only_for_tables_without_primary_key():
    tables = {
        "aa_with_pk": _table("aa_with_pk", [_col("kid", is_pk=True)], pk=["kid"]),
        "bb_no_pk": _table("bb_no_pk", [_col("xcode")]),
    }
    risks = missing_pk_risks(tables, {"bb_no_pk": _cks("bb_no_pk", [("xcode",)])})
    assert [(r.code, r.table) for r in risks] == [("MISSING_PK", "bb_no_pk")]
    assert "Q05" in risks[0].evidence and "(xcode)" in risks[0].evidence
    assert risks[0].impact == IMPACTS["MISSING_PK"]


def test_missing_pk_without_candidate_key_says_not_found():
    risks = missing_pk_risks([_table("bb_no_pk", [_col("xcode")])],
                             {"bb_no_pk": _cks("bb_no_pk", [])})
    assert "chưa tìm được khóa nghiệp vụ ứng viên" in risks[0].evidence


# ---------------------------------------------------------------------------
# MISSING_FK
# ---------------------------------------------------------------------------


def test_missing_fk_for_key_side_inferred_only_and_merges_both_directions():
    rels = [
        _relship("aa", "kid", "bb", "kid"),
        _relship("bb", "kid", "aa", "kid", orphan_rows=0),  # chiều ngược của cùng cặp
        _relship("aa", "status", "cc", "status", key_side=False),  # không phía nào là khóa
        _relship("dd", "ref", "ee", "ref", kind="FK"),  # FK vật lý
    ]
    risks = missing_fk_risks(rels)
    assert len(risks) == 1
    r = risks[0]
    assert (r.code, r.table, r.column) == ("MISSING_FK", "aa", "kid")
    assert "aa.kid → bb.kid" in r.evidence and "bb.kid → aa.kid" in r.evidence
    assert "match_rule EXACT" in r.evidence and "[FULL]" in r.evidence


def test_missing_fk_skipped_when_physical_fk_covers_pair():
    rels = [_relship("aa", "kid", "bb", "kid", kind="FK"), _relship("aa", "kid", "bb", "kid")]
    assert missing_fk_risks(rels) == []


# ---------------------------------------------------------------------------
# NULLABLE_BUSINESS_KEY
# ---------------------------------------------------------------------------


def test_nullable_business_key_from_candidate_key_and_business_map():
    t = _table("bb_no_pk", [
        _col("xcode", 1, nullable=True, null_count=0),     # Candidate_Business_Key, nullable
        _col("acct", 2, nullable=False, null_count=3),     # business_map, có null
        _col("free", 3, nullable=True, null_count=5),      # không phải khóa nghiệp vụ
        _col("yid", 4, nullable=False, null_count=0),      # khóa nghiệp vụ sạch
    ])
    bmap = [BusinessFieldMapping(
        entity="bb_no_pk", business_field="account_no", status="MAPPED", table="bb_no_pk",
        column="acct", match_method="NAME", source_tag="INFERRED", needs_confirmation=True,
    )]
    risks = nullable_business_key_risks([t], {"bb_no_pk": _cks("bb_no_pk", [("xcode", "yid")])}, bmap)
    assert [(r.code, r.column) for r in risks] == [
        ("NULLABLE_BUSINESS_KEY", "xcode"), ("NULLABLE_BUSINESS_KEY", "acct"),
    ]
    assert "is_nullable = YES" in risks[0].evidence and "Candidate_Business_Key" in risks[0].evidence
    assert "null_count = 3/10 [FULL]" in risks[1].evidence


def test_nullable_business_key_evidence_has_no_pii_values():
    t = _table("aa", [_col("kid", nullable=True, null_count=1, is_pk=True, is_pii=True,
                           min_value="SECRETVALUE")], pk=["kid"])
    risks = nullable_business_key_risks([t])
    assert len(risks) == 1
    assert "SECRETVALUE" not in risks[0].evidence


# ---------------------------------------------------------------------------
# STORAGE_ANOMALY
# ---------------------------------------------------------------------------


def test_storage_anomaly_threshold_is_strict_and_evidence_complete():
    rels = [
        _rel("aa", _stats(102_400 * 10), row_count=10),        # đúng ngưỡng → không
        _rel("bb", _stats(102_401 * 10), row_count=10),        # vượt ngưỡng
        _rel("cc", _stats(500_000), row_count=0),              # max(0, 1) = 1 → vượt
        _rel("zz_other", _stats(10**9), row_count=1, is_core=False),  # ngoài Core_Tables
    ]
    risks = storage_anomaly_risks(rels)
    assert [r.table for r in risks] == ["bb", "cc"]
    ev = risks[0].evidence
    for token in ("số dòng = 10", "total_bytes = 1024010", "heap_bytes = 1", "index_bytes = 2",
                  "n_dead_tup = 3", "n_tup_ins = 100", "n_tup_upd = 20", "n_tup_del = 90",
                  "last_vacuum", "last_autovacuum", "last_analyze", "last_autoanalyze",
                  "bloat", "di chuyển"):
        assert token in ev


def test_storage_anomaly_uses_estimate_when_count_unknown():
    rel = _rel("aa", _stats(10**8), row_count=None, reltuples=5)
    risks = storage_anomaly_risks([rel])
    assert len(risks) == 1 and "số dòng = 5 [ESTIMATE]" in risks[0].evidence


# ---------------------------------------------------------------------------
# UNMAPPED_CODE
# ---------------------------------------------------------------------------


def test_unmapped_code_when_allcode_usable():
    mappings = [_mapping("aa", "xstatus", "MAPPED"), _mapping("aa", "ytype", observed=["A", "B"])]
    risks = unmapped_code_risks(mappings, _allcode_ok())
    assert [(r.table, r.column) for r in risks] == [("aa", "ytype")]
    assert "không khớp cdname" in risks[0].evidence
    assert "2 giá trị phân biệt" in risks[0].evidence
    assert "'A'" not in risks[0].evidence and "A, B" not in risks[0].evidence


def test_unmapped_code_cites_allcode_absence_for_every_code_column():
    allcode = _allcode_absent()
    assert not allcode_usable(allcode)
    mappings = [_mapping("aa", "xstatus"), _mapping("bb", "yflag", observed=[])]
    risks = unmapped_code_risks(mappings, allcode)
    assert len(risks) == 2
    assert all(allcode.note in r.evidence for r in risks)


def test_allcode_missing_cdval_is_not_usable():
    snap = AllcodeSnapshot(location=(SCHEMA, "allcode"), columns=["cdtype", "cdname"],
                           names=[], values=[], note="thiếu cột: cdval")
    assert not allcode_usable(snap)
    risks = unmapped_code_risks([_mapping("aa", "xstatus")], snap)
    assert "thiếu cột: cdval" in risks[0].evidence


# ---------------------------------------------------------------------------
# NO_WATERMARK
# ---------------------------------------------------------------------------


def test_no_watermark_only_for_non_incremental():
    risks = no_watermark_risks([_rec("aa", "INCREMENTAL"), _rec("bb", "FULL_LOAD"),
                                _rec("cc", "SNAPSHOT_DIFF")])
    assert [(r.code, r.table) for r in risks] == [("NO_WATERMARK", "bb"), ("NO_WATERMARK", "cc")]


# ---------------------------------------------------------------------------
# STALE_STATS
# ---------------------------------------------------------------------------


def test_stale_stats_30_day_boundary_and_missing():
    rels = [
        _rel("aa", _stats(1, analyze=NOW - timedelta(days=30))),                 # đúng 30 ngày → không
        _rel("bb", _stats(1, analyze=NOW - timedelta(days=31))),                 # cũ
        _rel("cc", _stats(1, analyze=None, autoanalyze=None)),                   # rỗng
        _rel("dd", _stats(1, analyze=NOW - timedelta(days=90),
                          autoanalyze=NOW - timedelta(days=1))),                 # autoanalyze mới
        _rel("ee", None),                                                        # không có thống kê
    ]
    risks = stale_stats_risks(rels, NOW)
    assert [r.table for r in risks] == ["bb", "cc", "ee"]
    assert "31 ngày" in risks[0].evidence


def test_stale_stats_handles_naive_timestamps():
    naive_now = NOW.replace(tzinfo=None)
    rels = [_rel("aa", _stats(1, analyze=naive_now - timedelta(days=40)))]
    assert [r.table for r in stale_stats_risks(rels, NOW)] == ["aa"]


# ---------------------------------------------------------------------------
# CORE_TABLE_NOT_IN_FCOM
# ---------------------------------------------------------------------------


def test_core_table_not_in_fcom_includes_q08_result():
    missing = [
        MissingTableFinding(table="aa", found_in=[("zz_other", "r"), ("zz_arch", "v")]),
        MissingTableFinding(table="bb", found_in=[]),
    ]
    risks = core_table_not_in_fcom_risks(missing, SCHEMA)
    assert [r.table for r in risks] == ["aa", "bb"]
    assert "zz_arch (view)" in risks[0].evidence and "zz_other (table)" in risks[0].evidence
    assert "không tìm thấy" in risks[1].evidence
    assert all(SCHEMA in r.evidence for r in risks)


# ---------------------------------------------------------------------------
# Tổng hợp: thứ tự xác định, impact template, count_by_code
# ---------------------------------------------------------------------------


def _snapshot() -> DbSnapshot:
    tables = {
        "aa": _table("aa", [_col("kid", is_pk=True)], pk=["kid"]),
        "bb": _table("bb", [_col("kid", nullable=True, null_count=0), _col("ytype", 2)]),
    }
    return DbSnapshot(
        env_label="DEV", host="<host>", port=1, dbname="zz_db", source_schema=SCHEMA,
        status="OK", server_version="16.6", discovered_at=NOW, is_superuser=False,
        session_settings={}, table_count=2, partition_child_count=0, baseline_diffs=[],
        relations=[_rel("aa", _stats(10**7)), _rel("bb", _stats(1, analyze=None))],
        core_tables=tables,
        missing_core=[MissingTableFinding(table="cc", found_in=[])],
        pk_baseline=[], candidate_keys={"bb": _cks("bb", [("kid",)])},
        relationships=[_relship("bb", "kid", "aa", "kid")],
        allcode=_allcode_absent(),
    )


def test_build_risks_covers_all_codes_in_deterministic_order():
    snap = _snapshot()
    kwargs = dict(watermarks=[_rec("aa", "INCREMENTAL"), _rec("bb", "FULL_LOAD")],
                  column_codes=[_mapping("bb", "ytype")])
    risks = build_risks(snap, **kwargs)
    assert {r.code for r in risks} == set(RISK_CODES)
    assert risks == sort_risks(reversed(risks))
    assert risks == build_risks(snap, **kwargs)
    ranks = [RISK_CODES.index(r.code) for r in risks]
    assert ranks == sorted(ranks)
    for r in risks:
        if r.code != "NO_WATERMARK":
            assert r.impact == IMPACTS[r.code]
        assert r.evidence and r.impact

    counts = count_by_code(risks)
    assert set(counts) == set(RISK_CODES)
    assert sum(counts.values()) == len(risks)
    assert counts["MISSING_PK"] == 1 and counts["CORE_TABLE_NOT_IN_FCOM"] == 1
