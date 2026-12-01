"""Unit test ``docgen.discovery_doc`` (DATABASE_DISCOVERY.md; Req 2.10, 4.4, 4.5, 5.2, 5.3, 6.5,
6.8–6.11, 7.6, 7.7, 9.6, 15.1–15.7; task 23.4).

Tên schema/bảng/cột, host và số liệu trong file này là dữ liệu bịa, không lấy từ DB.
"""

from __future__ import annotations

from datetime import datetime, timezone

from dwh_discovery.docgen.discovery_doc import EXCHANGE_OUT_OF_SCOPE, render
from dwh_discovery.keys import EXCLUDED_REASON, NO_KEY_FOUND_TEXT, UNSUPPORTED_REASON
from dwh_discovery.models import (
    AllcodeSnapshot,
    BaselineDiff,
    CandidateKeySearch,
    ColumnInfo,
    ColumnProfile,
    ConstraintInfo,
    DbSnapshot,
    DiscoveryModel,
    HistoryPairAnalysis,
    IndexInfo,
    KeyCheckResult,
    MissingTableFinding,
    PkBaselineDiff,
    RelationInfo,
    Relationship,
    Risk,
    TableInfo,
    TableStats,
    WatermarkRecommendation,
)
from dwh_discovery.relationships import FK_NOTE

NOW = datetime(2026, 1, 31, 12, 0, tzinfo=timezone.utc)
SCHEMA = "zz_src"
HOST = "db.example.invalid"


def _profile(null_count: int = 0, min_value: str | None = None) -> ColumnProfile:
    return ColumnProfile(
        total_rows=10, null_count=null_count, null_ratio=null_count / 10, distinct_count=10,
        distinct_na=False, min_value=min_value, max_value=min_value, minmax_status="VALUE",
        method="FULL", pg_stats=None, observed_values=None, observed_truncated=False,
    )


def _col(name: str, ordinal: int, data_type: str = "character varying", *, is_pk: bool = False,
         min_value: str | None = None, value_class: str | None = "OTHER") -> ColumnInfo:
    return ColumnInfo(
        name=name, ordinal=ordinal, data_type=data_type, udt_name=None, char_max_len=None,
        num_precision=None, num_scale=None, is_nullable=not is_pk, default=None,
        is_identity=False, comment=None, is_pk=is_pk, is_fk=False, is_pii=False, pii_reason=None,
        value_class=value_class, source_tag="LIVE", profile=_profile(min_value=min_value),
        meaning=None,
    )


def _table(name: str, cols: list[ColumnInfo], *, pk: list[str] | None = None,
           fk: ConstraintInfo | None = None, indexes: list[IndexInfo] | None = None) -> TableInfo:
    cons: list[ConstraintInfo] = []
    if pk:
        cons.append(ConstraintInfo(name=f"pk_{name}", type="p", columns=pk,
                                   definition=f"PRIMARY KEY ({', '.join(pk)})",
                                   ref_schema=None, ref_table=None, ref_columns=[]))
    if fk:
        cons.append(fk)
    return TableInfo(
        schema=SCHEMA, name=name, comment=None, source_tag="LIVE", size_class="SMALL",
        row_count=10, row_count_method="EXACT", columns=cols, attributes=[],
        constraints=cons, indexes=indexes or [], sequences=[],
    )


def _stats(total: int) -> TableStats:
    return TableStats(
        total_bytes=total, heap_bytes=total // 4, index_bytes=total // 2, n_live_tup=10,
        n_dead_tup=3, n_tup_ins=100, n_tup_upd=20, n_tup_del=90, last_vacuum=None,
        last_autovacuum=NOW, last_analyze=NOW, last_autoanalyze=None, storage_per_row=None,
    )


def _rel(relid: int, name: str, *, kind: str = "table", core: bool = False, related: bool = False,
         method: str = "EXACT", total: int = 8192, has_pk: bool | None = True) -> RelationInfo:
    return RelationInfo(
        relid=relid, schema=SCHEMA, name=name, kind=kind,  # type: ignore[arg-type]
        partition_of=None, partkey=None, reltuples=10, has_stats=method != "UNKNOWN",
        row_count=10 if method in ("EXACT", "ESTIMATE") else None,
        row_count_method=method,  # type: ignore[arg-type]
        size_class="SMALL", stats=None if kind == "view" else _stats(total), has_pk=has_pk,
        is_core=core, is_related=related,
    )


def _relship(ft, fc, tt, tc, *, kind="INFERRED", key_side=True, rule="EXACT",
             orphan_rows=1, method="FULL", note=None) -> Relationship:
    return Relationship(
        from_table=ft, from_columns=[fc], to_table=tt, to_columns=[tc], kind=kind,
        source_tag="LIVE" if kind == "FK" else "INFERRED", match_rule=rule, key_side=key_side,
        key_side_kind="PK" if key_side else None, composite_key=False,
        child_rows=10 if key_side else None, non_null_rows=8 if key_side else None,
        orphan_rows=orphan_rows if key_side else None,
        orphan_ratio=(orphan_rows / 8) if key_side else None,
        orphan_method=method if key_side else "NOT_APPLICABLE", note=note,
    )


def _model(*, with_fk: bool = False, missing: bool = False, excluded: bool = True) -> DiscoveryModel:
    orders = _table("orders", [_col("orderid", 1, is_pk=True), _col("acctno", 2),
                               _col("txdate", 3, "date", min_value="2026-01-01")],
                    pk=["orderid"],
                    indexes=[IndexInfo(name="ix_orders_txdate", columns=["txdate"], n_key_columns=1,
                                       is_unique=False, is_primary=False, method="btree",
                                       definition="CREATE INDEX ix_orders_txdate ON t (txdate)",
                                       constraint_name=None)])
    hist = _table("ordershist", [_col("orderid", 1), _col("status", 2),
                                 _col("txdate", 3, "date", min_value="2025-12-01")])
    fk = ConstraintInfo(name="fk_x", type="f", columns=["acctno"], definition="FOREIGN KEY ...",
                        ref_schema=SCHEMA, ref_table="accounts", ref_columns=["acctno"])
    accounts = _table("accounts", [_col("acctno", 1, is_pk=True), _col("status", 2)],
                      pk=["acctno"], fk=None)
    if with_fk:
        orders.constraints.append(fk)
    core = {"orders": orders, "ordershist": hist, "accounts": accounts}

    rels = [
        _rel(1, "accounts", core=True, total=4096),
        _rel(2, "orders", core=True, total=5_000_000),
        _rel(3, "ordershist", core=True, has_pk=False),
        _rel(4, "pnl_position", related=True, method="ESTIMATE"),
        _rel(5, "zz_view", kind="view", method="NOT_APPLICABLE", has_pk=None),
        _rel(6, "zz_nostats", method="UNKNOWN"),
    ]
    ok_key = KeyCheckResult(columns=("orderid", "txdate"), total=10, distinct=10, null_rows=0,
                            duplicate_ratio=0.0, is_candidate_key=True, timed_out=False)
    cks = {"ordershist": CandidateKeySearch(
        table="ordershist", candidate_columns=["orderid", "txdate"],
        excluded_columns=["zz_extra_no"] if excluded else [], checks=[ok_key],
        candidate_keys=[ok_key], best_non_key=None, unsupported_columns=["zz_json_id"],
    )}
    relationships = [
        _relship("orders", "acctno", "accounts", "acctno", rule="EXACT", orphan_rows=2),
        _relship("ordershist", "status", "accounts", "status", key_side=False),
    ]
    if with_fk:
        relationships.append(_relship("orders", "acctno", "accounts", "acctno", kind="FK",
                                      rule="PHYSICAL_FK", note=FK_NOTE))
    snap = DbSnapshot(
        env_label="DEV", host=HOST, port=5432, dbname="zz_db", source_schema=SCHEMA, status="OK",
        server_version="16.6 (fake)", discovered_at=NOW, is_superuser=True,
        session_settings={"transaction_read_only": "on", "statement_timeout": "30s"},
        table_count=5, partition_child_count=0,
        baseline_diffs=[
            BaselineDiff(metric="TABLE_COUNT", status="DIFF", observed="5", baseline="7",
                         note="Số bảng thực tế khác mốc (-2)."),
            BaselineDiff(metric="PG_VERSION", status="MATCH", observed="16.6", baseline="16.6",
                         note=None),
        ],
        relations=rels, core_tables=core,
        missing_core=[MissingTableFinding(table="members", found_in=[("zz_other", "r")])]
        if missing else [],
        pk_baseline=[
            PkBaselineDiff(table="orders", actual=["orderid"], baseline=["orderid"], status="MATCH"),
            PkBaselineDiff(table="accounts", actual=["acctno"], baseline=["acctno", "zz"],
                           status="DIFF"),
            PkBaselineDiff(table="ordershist", actual=[], baseline=[], status="MATCH"),
        ],
        candidate_keys=cks, relationships=relationships,
        allcode=AllcodeSnapshot(location=None, columns=[], names=[], values=[], note=None),
    )
    return DiscoveryModel(
        snapshot=snap, ddl={},
        watermarks=[WatermarkRecommendation(table="orders", strategy="INCREMENTAL",
                                            primary="txdate", fallback=None, rationale="r1"),
                    WatermarkRecommendation(table="accounts", strategy="FULL_LOAD", primary=None,
                                            fallback=None, rationale="r2")],
        history_pairs=[HistoryPairAnalysis(
            current="orders", history="ordershist", common_columns=["orderid", "txdate"],
            only_current=["acctno"], only_history=["status"],
            evidence={"orders.n_tup_del": "90"}, description="Suy luận (INFERRED) zz mô tả",
        )],
        column_codes=[], business_map=[], needs_confirmation=[],
        risks=[Risk(code="MISSING_PK", table="ordershist", column=None, evidence="Q05 zz",
                    impact="imp"),
               Risk(code="STORAGE_ANOMALY", table="orders", column=None, evidence="spr zz",
                    impact="imp2")],
        decision_impacts=[], regeneration=None,
    )


def _sec(text: str, n: int) -> str:
    """Nội dung mục `## n.` (tới mục cấp 2 tiếp theo)."""
    body = text.split(f"\n## {n}.")[1]
    return body.split("\n## ")[0]


def test_render_is_deterministic_and_has_all_sections():
    m = _model()
    text = render(m)
    assert text == render(_model())
    for heading in ("## 1. Môi trường khám phá", "## 2. Inventory schema",
                    "## 3. Kích thước và thống kê Core_Tables", "## 4. Khóa",
                    "## 5. Quan hệ giữa Core_Tables", "## 6. Rủi ro dữ liệu",
                    "## 7. Watermark_Column đề xuất", "## 8. Cặp bảng hiện hành / lịch sử",
                    f"## 9. Core_Tables vắng mặt trong schema khảo sát (`{SCHEMA}`)"):
        assert heading in text
    assert text.endswith("\n") and not text.endswith("\n\n\n")


def test_environment_section_has_host_status_baseline_diff_and_exchange_note():
    text = render(_model())
    env = text.split("\n## 2.")[0]
    for value in (HOST, "5432", "zz_db", "16.6 (fake)", "is_superuser", "DEV", "OK",
                  NOW.isoformat()):
        assert value in env
    assert EXCHANGE_OUT_OF_SCOPE in env
    assert "- TABLE_COUNT: quan sát 5, mốc 7" in env
    assert "password" not in text.lower()


def test_inventory_row_count_methods_pk_and_related_tables():
    text = render(_model())
    inv = _sec(text, 2)
    assert "| zz_nostats | table | UNKNOWN (chưa ANALYZE) | UNKNOWN |" in inv
    assert "| zz_view | view | N/A | NOT_APPLICABLE |" in inv
    assert "| ordershist | table | 10 | EXACT | 8192 (8.0 KB) | không |" in inv
    assert "| pnl_position | table | có | LIVE |" in inv
    assert "| cash_trans | — | không có trong schema | LIVE |" in inv


def test_core_stats_and_storage_anomaly_marker():
    text = render(_model())
    stats = _sec(text, 3)
    assert "STORAGE_ANOMALY" in stats.split("| orders |")[1].split("\n")[0]
    assert "STORAGE_ANOMALY" not in stats.split("| accounts |")[1].split("\n")[0]
    assert "n_tup_del" in stats and "last_autovacuum" in stats


def test_pk_baseline_diff_candidate_key_and_excluded_columns():
    text = render(_model())
    keys = _sec(text, 4)
    assert "| accounts | acctno | acctno, zz | DIFF | LIVE |" in keys
    assert "- accounts: PK thực tế acctno; PK baseline acctno, zz" in keys
    assert "| ordershist | (orderid, txdate) | 10 | 10 | 0 | INFERRED |" in keys
    assert f"| ordershist | zz_extra_no | {EXCLUDED_REASON} |" in keys
    assert f"| ordershist | zz_json_id | {UNSUPPORTED_REASON} |" in keys


def test_no_candidate_key_reports_best_combination():
    m = _model()
    best = KeyCheckResult(columns=("status",), total=10, distinct=7, null_rows=1,
                          duplicate_ratio=0.3, is_candidate_key=False, timed_out=False)
    s = m.snapshot.candidate_keys["ordershist"]
    s.candidate_keys, s.checks, s.best_non_key = [], [best], best
    keys = _sec(render(m), 4)
    assert f"| ordershist | {NO_KEY_FOUND_TEXT} | (status) | 10 | 7 | 1 | 30.00% | 0 | INFERRED |" in keys


def test_relationships_inferred_orphan_er_and_non_key_pairs():
    text = render(_model())
    rel = _sec(text, 5)
    assert "Không có FK vật lý" in rel
    assert "| orders | acctno | accounts | acctno | EXACT | PK | không | 10 (FULL) | 8 (FULL) | 2 (FULL) | 25.00% (FULL) | INFERRED |" in rel
    assert "```mermaid\nerDiagram\n" in rel
    assert "accounts ||..o{ orders" in rel
    non_key = rel.split("### 5.4.")[1]
    assert "| ordershist | status | accounts | status | EXACT | INFERRED |" in non_key
    assert "ordershist" not in rel.split("```mermaid")[1].split("```")[0]


def test_physical_fk_rendered_live_with_note():
    rel = _sec(render(_model(with_fk=True)), 5)
    fk_part = rel.split("### 5.2.")[0]
    assert f"| orders | acctno | accounts | acctno | LIVE | {FK_NOTE} |" in fk_part
    assert "accounts ||--" in rel


def test_risks_watermark_history_and_missing_core():
    text = render(_model(missing=True))
    risks = _sec(text, 6)
    assert "| MISSING_PK | 1 |" in risks and "| NO_WATERMARK | 0 |" in risks
    assert "| MISSING_PK | ordershist | — | Q05 zz | imp |" in risks
    wm = _sec(text, 7)
    assert wm.index("| orders | INCREMENTAL | txdate |") < wm.index("| accounts | FULL_LOAD |")
    assert "| orders | txdate | DATE | có | 0.00% (FULL) | 2026-01-01 (FULL) |" in wm
    hist = _sec(text, 8)
    assert "### orders / ordershist (INFERRED)" in hist and "zz mô tả" in hist
    assert "| orders.n_tup_del | 90 |" in hist
    missing = _sec(text, 9)
    assert "| members | zz_other (r) | CORE_TABLE_NOT_IN_FCOM |" in missing


def test_missing_core_none_message():
    text = render(_model())
    assert "Không có Core_Tables vắng mặt; 3/8 Core_Tables" in _sec(text, 9)
