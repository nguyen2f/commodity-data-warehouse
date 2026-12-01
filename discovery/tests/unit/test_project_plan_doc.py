"""Unit test ``docgen.project_plan_doc`` (Req 18.1–18.8; task 23.7).

Tên schema/bảng/cột và số liệu trong file này là dữ liệu bịa, không lấy từ DB.
"""

from __future__ import annotations

from datetime import datetime, timezone

from dwh_discovery.docgen.project_plan_doc import DECISION_STATEMENTS, decision_impacts, render
from dwh_discovery.models import (
    AllcodeSnapshot,
    BaselineDiff,
    BusinessFieldMapping,
    CandidateKeySearch,
    ColumnInfo,
    ColumnMeaning,
    ColumnProfile,
    ConstraintInfo,
    DbSnapshot,
    DiscoveryModel,
    KeyCheckResult,
    NeedsConfirmationItem,
    PkBaselineDiff,
    RegenerationResult,
    Relationship,
    Risk,
    TableInfo,
    WatermarkRecommendation,
)

NOW = datetime(2026, 1, 31, 12, 0, tzinfo=timezone.utc)
SCHEMA = "zz_src"


def _col(name: str, ordinal: int = 1, *, method: str = "FULL", tag: str = "LIVE",
         meaning_source: str | None = None) -> ColumnInfo:
    meaning = None
    if meaning_source is not None:
        meaning = ColumnMeaning(source=meaning_source, text="x", hint=None, source_tag="LIVE",  # type: ignore[arg-type]
                                confirmed_by="de", confirmed_at="2026-01-30")
    return ColumnInfo(
        name=name, ordinal=ordinal, data_type="integer", udt_name=None, char_max_len=None,
        num_precision=32, num_scale=0, is_nullable=False, default=None, is_identity=False,
        comment=None, is_pk=False, is_fk=False, is_pii=False, pii_reason=None,
        value_class="OTHER", source_tag=tag,  # type: ignore[arg-type]
        profile=ColumnProfile(
            total_rows=10, null_count=0, null_ratio=0.0, distinct_count=10, distinct_na=False,
            min_value="1", max_value="10", minmax_status="VALUE", method=method,  # type: ignore[arg-type]
            pg_stats=None, observed_values=None, observed_truncated=False,
        ),
        meaning=meaning,
    )


def _table(name: str, cols: list[ColumnInfo], pk: list[str] | None) -> TableInfo:
    cons = [] if pk is None else [ConstraintInfo(
        name=f"pk_{name}", type="p", columns=pk, definition="PRIMARY KEY (x)",
        ref_schema=None, ref_table=None, ref_columns=[],
    )]
    return TableInfo(
        schema=SCHEMA, name=name, comment=None, source_tag="LIVE", size_class="SMALL",
        row_count=10, row_count_method="EXACT", columns=cols, attributes=[],
        constraints=cons, indexes=[], sequences=[],
    )


def _rel(ft: str, tt: str, *, key_side: bool, kind: str = "INFERRED", method: str = "FULL") -> Relationship:
    return Relationship(
        from_table=ft, from_columns=["kid"], to_table=tt, to_columns=["kid"],
        kind=kind, source_tag="LIVE" if kind == "FK" else "INFERRED",  # type: ignore[arg-type]
        match_rule="PHYSICAL_FK" if kind == "FK" else "EXACT",
        key_side=key_side, key_side_kind="PK" if key_side else None, composite_key=False,
        child_rows=10, non_null_rows=10, orphan_rows=0, orphan_ratio=0.0,
        orphan_method=method if key_side else "NOT_APPLICABLE",  # type: ignore[arg-type]
        note=None,
    )


def _key(cols: tuple[str, ...], *, total: int = 10, distinct: int = 10, nulls: int = 0) -> KeyCheckResult:
    ratio = (total - distinct) / total
    return KeyCheckResult(columns=cols, total=total, distinct=distinct, null_rows=nulls,
                          duplicate_ratio=ratio, is_candidate_key=distinct == total and nulls == 0,
                          timed_out=False)


def _model(*, regeneration: RegenerationResult | None = None) -> DiscoveryModel:
    tables = {
        "orders": _table("orders", [_col("kid"), _col("qty", 2, meaning_source="DATA_ENGINEER")], ["kid"]),
        "commodity": _table("commodity", [_col("kid", method="SAMPLED"), _col("cc", 2, method="SAMPLED")], None),
        "ordershist": _table("ordershist", [_col("kid")], None),
    }
    snap = DbSnapshot(
        env_label="DEV", host="<host>", port=1, dbname="zz_db", source_schema=SCHEMA,
        status="OK", server_version="16.6", discovered_at=NOW, is_superuser=True,
        session_settings={}, table_count=5, partition_child_count=0,
        baseline_diffs=[
            BaselineDiff(metric="TABLE_COUNT", status="BASELINE_NOT_SET", observed="5", baseline=None, note=None),
            BaselineDiff(metric="PG_VERSION", status="DIFF", observed="16.7", baseline="16.6", note=None),
        ],
        relations=[],
        core_tables=tables,
        missing_core=[],
        pk_baseline=[
            PkBaselineDiff(table="orders", actual=["kid"], baseline=["oid"], status="DIFF"),
            PkBaselineDiff(table="commodity", actual=None, baseline=None, status="BASELINE_NOT_SET"),
        ],
        candidate_keys={
            "commodity": CandidateKeySearch(
                table="commodity", candidate_columns=["kid", "cc"], excluded_columns=[],
                checks=[], candidate_keys=[_key(("cc",))], best_non_key=None,
            ),
            "ordershist": CandidateKeySearch(
                table="ordershist", candidate_columns=["kid"], excluded_columns=[],
                checks=[], candidate_keys=[], best_non_key=_key(("kid",), distinct=8),
            ),
        },
        relationships=[
            _rel("ordershist", "orders", key_side=True),
            _rel("orders", "ordershist", key_side=True, method="SAMPLED"),
            _rel("commodity", "orders", key_side=False),
        ],
        allcode=AllcodeSnapshot(location=None, columns=[], names=[], values=[], note="allcode vắng mặt"),
    )
    risks = [
        Risk(code="STORAGE_ANOMALY", table="orders", column=None,
             evidence="Storage_Per_Row = 500000 byte (> 102400); số dòng = 10 [EXACT]", impact="i"),
        Risk(code="MISSING_PK", table="commodity", column=None, evidence="e", impact="i"),
        Risk(code="MISSING_PK", table="ordershist", column=None, evidence="e", impact="i"),
    ]
    return DiscoveryModel(
        snapshot=snap, ddl={},
        watermarks=[
            WatermarkRecommendation(table="orders", strategy="INCREMENTAL", primary="kid", fallback=None,
                                    rationale="r"),
            WatermarkRecommendation(table="commodity", strategy="FULL_LOAD", primary=None, fallback=None,
                                    rationale="r"),
        ],
        history_pairs=[],
        column_codes=[],
        business_map=[
            BusinessFieldMapping(entity="orders", business_field="side", status="NOT_FOUND", table="orders",
                                 column=None, match_method=None, source_tag="INFERRED",
                                 needs_confirmation=True),
        ],
        needs_confirmation=[
            NeedsConfirmationItem(table="commodity", column="cc", data_type="integer", null_ratio=0.0,
                                  distinct_count=10, method="SAMPLED", samples=[], hint=None),
        ],
        risks=risks,
        decision_impacts=[],
        regeneration=regeneration,
    )


def test_decision_impacts_metrics():
    impacts = decision_impacts(_model())
    assert [d.code for d in impacts] == ["CD-1", "CD-2", "CD-3", "CD-4", "CD-5"]
    by = {d.code: d for d in impacts}
    assert all(by[c].statement == DECISION_STATEMENTS[c] for c in by)
    assert by["CD-1"].affected_tables == 3 and by["CD-1"].affected_relationships == 3
    assert by["CD-2"].affected_relationships == 3
    assert "2 quan hệ INFERRED có Key_Side_Column" in by["CD-2"].detail
    assert "1 cặp cột chưa xác định khóa" in by["CD-2"].detail
    assert by["CD-3"].affected_tables == 3 and by["CD-3"].affected_relationships == 2
    assert "FULL 2, SAMPLED 1, TIMEOUT 0" in by["CD-3"].detail
    assert "cột: LIVE 5, INFERRED 0" in by["CD-4"].detail
    assert "quan hệ: LIVE 0, INFERRED 3" in by["CD-4"].detail
    assert "1 Needs_Confirmation_Column; 1 cột Data_Engineer đã xác nhận" == by["CD-5"].detail
    assert by["CD-5"].affected_tables == 2


def test_render_has_required_sections_and_questions():
    text = render(_model())
    for heading in ("## 1. Trạng thái Phase 1", "## 2. Sản phẩm bàn giao",
                    "## 3. Điều chỉnh so với plan ban đầu", "## 4. Quyết định đã xác nhận",
                    "## 5. Định hướng Phase 2–5", "### Phase 2", "### Phase 3", "### Phase 4",
                    "### Phase 5", "## 6. Câu hỏi mở"):
        assert heading in text
    for doc in ("DATABASE_DISCOVERY.md", "SOURCE_SCHEMA.md", "DATA_DICTIONARY.md", "PROJECT_PLAN.md"):
        assert f"docs/{doc}" in text
    # Câu hỏi bắt buộc (Req 18.6, 18.7, 18.8)
    assert "orders và matchorders trên CCP_DB có phải bản sao được đồng bộ từ Exchange_DB" in text
    assert "Khảo sát Exchange_DB được hoãn sang phase sau" in text
    assert "Bảng orders: Storage_Per_Row = 500000 byte" in text
    assert "Xác nhận (cc): 10 dòng, 10 tổ hợp phân biệt, 0 dòng null là khóa nghiệp vụ của bảng commodity [INFERRED]" in text
    assert "Bảng ordershist: chưa tìm được khóa nghiệp vụ ứng viên" in text
    # Mốc chưa đặt / chênh lệch, PK baseline, role read-only
    assert "Mốc TABLE_COUNT chưa đặt" in text
    assert "PG_VERSION khác mốc: quan sát 16.7, mốc 16.6" in text
    assert "PK_BASELINE chưa đặt cho: commodity" in text
    assert "PK của orders khác Verified_PK_Baseline" in text
    assert "pg_read_all_data" in text and "STG/UAT" in text
    # Điều chỉnh (Req 18.2): NOT_FOUND, MISSING_PK, STORAGE_ANOMALY, NO_WATERMARK, allcode
    assert "NOT_FOUND" in text and "Chiều mua/bán (side)" in text
    assert "Bảng commodity không có PK (MISSING_PK)" in text
    assert "NO_WATERMARK" in text and "allcode không dùng được: allcode vắng mặt" in text
    # CD-1..CD-5 đều có trong tài liệu với số liệu của decision_impacts
    for d in decision_impacts(_model()):
        assert f"| {d.code} |" in text
        assert d.detail.split(";")[0] in text
    assert "<host>" not in text


def test_render_is_deterministic_and_reports_regeneration():
    assert render(_model()) == render(_model())
    regen = RegenerationResult(applied=["commodity.cc"], skipped_empty=[], unknown_refs=["x.y"],
                               pii_added=[], pii_unset_ignored=[], warnings=[])
    text = render(_model(regeneration=regen))
    assert "Đã sinh lại: 1 cột áp dụng, 1 tham chiếu không tồn tại" in text
    assert "Chưa sinh lại" in render(_model())
