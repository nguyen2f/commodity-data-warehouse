"""Unit test ``docgen.data_dictionary_doc`` (Req 10.5, 13.2, 13.3, 13.7, 17.1–17.5, 17.9; task 23.6).

Tên bảng/cột, comment và giá trị trong file này là giá trị minh họa, không lấy từ DB.
"""

from __future__ import annotations

from datetime import datetime

import pytest

from dwh_discovery.docgen.data_dictionary_doc import GLOSSARY, render
from dwh_discovery.docgen.markdown import InvalidSampleValue
from dwh_discovery.meanings import NEEDS_CONFIRMATION_LABEL, annotate_tables, needs_confirmation_summary
from dwh_discovery.models import (
    AllcodeSnapshot,
    BusinessFieldMapping,
    CodeValue,
    ColumnCodeMapping,
    ColumnInfo,
    ColumnProfile,
    DbSnapshot,
    DiscoveryModel,
    PgStatsInfo,
    RegenerationResult,
    SampleValue,
    TableInfo,
)


def _col(name: str, ordinal: int, *, data_type: str = "character varying", comment: str | None = None,
         is_pk: bool = False, is_pii: bool = False, char_max_len: int | None = 200,
         distinct: int | None = 5, minv: str | None = "a", maxv: str | None = "z",
         observed: list[str] | None = None, mcv: list[str | None] | None = None,
         method: str = "FULL") -> ColumnInfo:
    return ColumnInfo(
        name=name, ordinal=ordinal, data_type=data_type, udt_name=None, char_max_len=char_max_len,
        num_precision=None, num_scale=None, is_nullable=True, default=None, is_identity=False,
        comment=comment, is_pk=is_pk, is_fk=False, is_pii=is_pii,
        pii_reason="token" if is_pii else None, value_class=None, source_tag="LIVE",
        profile=ColumnProfile(
            total_rows=10, null_count=1, null_ratio=0.1, distinct_count=distinct, distinct_na=False,
            min_value=None if is_pii else minv, max_value=None if is_pii else maxv,
            minmax_status="SKIPPED_PII" if is_pii else "VALUE", method=method,  # type: ignore[arg-type]
            pg_stats=None if mcv is None else PgStatsInfo(
                null_frac=0.1, n_distinct=None, n_distinct_abs=None, most_common_vals=mcv),
            observed_values=observed, observed_truncated=False,
        ),
        meaning=None,
    )


def _table(name: str, cols: list[ColumnInfo]) -> TableInfo:
    return TableInfo(
        schema="zz_src", name=name, comment="Bảng minh họa", source_tag="LIVE", size_class="SMALL",
        row_count=10, row_count_method="EXACT", columns=cols, attributes=[], constraints=[],
        indexes=[], sequences=[],
    )


def _model(*, regeneration: RegenerationResult | None = None) -> DiscoveryModel:
    orders = _table("orders", [
        _col("zzid", 1, is_pk=True, mcv=["ID-1", "ID-2"]),
        _col("zzside", 2, char_max_len=1, distinct=2, observed=["B", "S", "X"], minv="B", maxv="S"),
        _col("zzstate", 3, char_max_len=2, distinct=60, observed=[f"Q{i:02d}" for i in range(50)]),
        _col("zzremark", 4, data_type="text", minv="FREE-MIN-VALUE", maxv="FREE-MAX-VALUE",
             mcv=["FREE-MCV"]),
        _col("zzphone", 5, is_pii=True),
        _col("lastchange", 6, data_type="timestamp without time zone", minv="2020-01-01", maxv="2020-12-31"),
        _col("zzqty", 7, data_type="numeric", comment="Khối lượng đặt", minv="1", maxv="9"),
        _col("zzmystery", 8, data_type="integer", distinct=999, minv="1", maxv="99"),
    ])
    mappings = [
        ColumnCodeMapping(table="orders", column="zzside", status="MAPPED", cdname="ZZSIDE",
                          cdtypes=["OD"], observed_values=["B", "S", "X"], observed_unmapped=["X"]),
        ColumnCodeMapping(table="orders", column="zzstate", status="UNMAPPED_CODE", cdname=None,
                          cdtypes=[], observed_values=[f"Q{i:02d}" for i in range(50)],
                          observed_unmapped=None),
    ]
    allcode = AllcodeSnapshot(
        location=("zz_src", "allcode"), columns=["cdtype", "cdname", "cdval", "cdcontent"],
        names=[("OD", "ZZSIDE")],
        values=[
            CodeValue(cdtype="OD", cdname="ZZSIDE", cdval="S", cdcontent="Bán", en_cdcontent="Sell", lstodr=2),
            CodeValue(cdtype="OD", cdname="ZZSIDE", cdval="B", cdcontent="Mua", en_cdcontent="Buy", lstodr=1),
            CodeValue(cdtype="OT", cdname="OTHERCD", cdval="NOPE", cdcontent="Không dùng", en_cdcontent=None,
                      lstodr=None),
        ],
        note=None,
    )
    bmap = [BusinessFieldMapping(entity="orders", business_field="order_id", status="MAPPED", table="orders",
                                 column="zzid", match_method="NAME", source_tag="INFERRED",
                                 needs_confirmation=True)]
    tables = {"orders": orders}
    annotate_tables(tables, mappings, None, bmap)
    snap = DbSnapshot(
        env_label="DEV", host="<host>", port=1, dbname="zzdb", source_schema="zz_src", status="OK",
        server_version="16.6", discovered_at=datetime(2026, 1, 15, 8, 0, 0), is_superuser=True,
        session_settings={}, table_count=1, partition_child_count=0, baseline_diffs=[], relations=[],
        core_tables=tables, missing_core=[], pk_baseline=[], candidate_keys={}, relationships=[],
        allcode=allcode,
    )
    return DiscoveryModel(
        snapshot=snap, ddl={}, watermarks=[], history_pairs=[], column_codes=mappings, business_map=bmap,
        needs_confirmation=needs_confirmation_summary(tables, mappings), risks=[], decision_impacts=[],
        regeneration=regeneration,
    )


def _row(text: str, column: str) -> str:
    return next(line for line in text.splitlines() if line.startswith("| ") and f"| {column} |" in line)


def test_deterministic_and_has_all_sections():
    text = render(_model())
    assert text == render(_model())
    for heading in ("## 1. Bảng thuật ngữ", "## 2. Từ điển cột theo bảng", "## 3. Giá trị mã từ Allcode_Table",
                    "## 4. Cột mã chưa ánh xạ (UNMAPPED_CODE)",
                    "## 5. Tổng hợp cột cần xác nhận (Needs_Confirmation_Column)"):
        assert heading in text
    assert "\n\n\n" not in text and text.endswith("\n") and not text.endswith("\n\n")


def test_glossary_terms_present():
    text = render(_model())
    for term in ("commodity", "instrument / contract", "tick size", "multiplier", "order", "match",
                 "member", "FCM", "account"):
        assert f"| {term} |" in text
    assert len(GLOSSARY) == 9


def test_column_meaning_source_and_labels():
    text = render(_model())
    assert "comment DB (LIVE)" in _row(text, "zzqty")
    assert "Allcode_Table (LIVE)" in _row(text, "zzside")
    assert "suy luận (INFERRED)" in _row(text, "lastchange")
    mystery = _row(text, "zzmystery")
    assert NEEDS_CONFIRMATION_LABEL in mystery and "chưa có" in mystery
    zzid = _row(text, "zzid")
    assert "gợi ý (INFERRED)" in zzid and "PK" in zzid
    assert "PII" in _row(text, "zzphone")
    assert "UNMAPPED_CODE" in _row(text, "zzstate")
    # Thứ tự cột theo ordinal trong bảng từ điển.
    order = [line.split("|")[2].strip() for line in text.split("### orders", 1)[1].split("## 3.", 1)[0].splitlines()
             if line.startswith("| ") and line.split("|")[1].strip().isdigit()]
    assert order == ["zzid", "zzside", "zzstate", "zzremark", "zzphone", "lastchange", "zzqty", "zzmystery"]


def test_minmax_free_text_local_only_pii_skipped_and_method_shown():
    text = render(_model())
    assert "FREE-MIN-VALUE" not in text and "FREE-MAX-VALUE" not in text and "FREE-MCV" not in text
    assert _row(text, "zzremark").count("LOCAL_ONLY") == 2
    assert _row(text, "zzphone").count("SKIPPED_PII") == 2
    assert "2020-01-01 (FULL)" in _row(text, "lastchange")
    assert "10.00% (FULL)" in _row(text, "zzqty")


def test_code_values_table_and_observed_unmapped():
    text = render(_model())
    section = text.split("## 3.", 1)[1].split("## 4.", 1)[0]
    assert "### orders.zzside" in section
    b, s = section.index("| OD | B | Mua | Buy | 1 |"), section.index("| OD | S | Bán | Sell | 2 |")
    assert b < s
    assert "NOPE" not in text
    assert "không có diễn giải trong Allcode_Table: X" in section


def test_unmapped_code_lists_observed_values_limit_50():
    text = render(_model())
    section = text.split("## 4.", 1)[1].split("## 5.", 1)[0]
    line = _row(section, "zzstate")
    assert "Q00, Q01" in line and "Q49" in line and "đã cắt ở 50 giá trị" in line


def test_needs_confirmation_summary_samples_and_reasons():
    model = _model()
    section = render(model).split("## 5.", 1)[1]
    names = [i.column for i in model.needs_confirmation]
    for n in names:
        assert f"| {n} |" in section
    assert "zzqty" not in section and "lastchange" not in section
    assert "ID-1, ID-2" in _row(section, "zzid")
    assert "cột PII, không hiển thị giá trị" in _row(section, "zzphone")
    assert "Free_Text_Column" in _row(section, "zzremark")
    assert "10.00% (FULL)" in _row(section, "zzmystery")


def test_pii_samples_never_rendered_even_if_present_in_item():
    model = _model()
    for item in model.needs_confirmation:
        if item.column == "zzphone":
            item.samples = [SampleValue(kind="CODE_VALUE", value="PII-LEAK", table="orders", column="zzphone")]
    assert "PII-LEAK" not in render(model)


def test_mismatched_sample_kind_is_rejected():
    model = _model()
    for item in model.needs_confirmation:
        if item.column == "zzid":
            item.samples = [SampleValue(kind="CODE_VALUE", value="v", table="orders", column="zzid")]
    with pytest.raises(InvalidSampleValue):
        render(model)


def test_regeneration_section_and_data_engineer_source():
    regen = RegenerationResult(applied=["orders.zzmystery"], skipped_empty=[], unknown_refs=["nope.col"],
                               pii_added=[], pii_unset_ignored=["orders.zzphone"], warnings=[])
    model = _model(regeneration=regen)
    annotate_tables(model.snapshot.core_tables, model.column_codes, None, model.business_map,
                    {"orders.zzmystery": "Nghĩa đã xác nhận"})
    text = render(model)
    assert "## 6. Kết quả sinh lại" in text and "`nope.col`" in text and "`orders.zzphone`" in text
    row = _row(text, "zzmystery")
    assert "Nghĩa đã xác nhận" in row and "Data_Engineer xác nhận" in row
    assert NEEDS_CONFIRMATION_LABEL not in row


def test_no_sample_reason_for_identifier_without_mcv_points_to_minmax():
    from dataclasses import replace

    from dwh_discovery.docgen.data_dictionary_doc import no_sample_reason

    base = _col("zzid", 1, is_pk=True)
    for vclass in ("BUSINESS_ID", "ACCOUNT_NO"):
        reason = no_sample_reason(replace(base, value_class=vclass))
        assert "pg_stats.most_common_vals" in reason and "min/max" in reason
    assert no_sample_reason(replace(base, value_class="CODE")) == "không có giá trị quan sát"
