"""Unit test ``docgen.render_all`` (Req 6.10, 6.11, 14.2, 15.2, 15.4, 15.7, 16.3, 17.2, 17.9,
18.1, 18.2, 18.4–18.7; task 23.14).

Model dùng chung được dựng từ builder của ``test_discovery_doc`` rồi bổ sung cột mã, allcode,
CHECK constraint và rủi ro STORAGE_ANOMALY để cả 4 renderer có dữ liệu. Tên schema/bảng/cột,
host và số liệu là dữ liệu bịa, không lấy từ DB.
"""

from __future__ import annotations

import dataclasses

import pytest

from dwh_discovery import docgen
from dwh_discovery.artifact_writer import DOC_NAMES
from dwh_discovery.docgen import render_all
from dwh_discovery.docgen.data_dictionary_doc import GLOSSARY
from dwh_discovery.docgen.discovery_doc import EXCHANGE_OUT_OF_SCOPE
from dwh_discovery.keys import EXCLUDED_REASON
from dwh_discovery.meanings import annotate_tables, needs_confirmation_summary
from dwh_discovery.models import (
    AllcodeSnapshot,
    CodeValue,
    ColumnCodeMapping,
    ConstraintInfo,
    DiscoveryModel,
    Risk,
)
from dwh_discovery.relationships import FK_NOTE
from tests.unit.test_discovery_doc import _col, _model as _discovery_model

DISC, SCHEMA_DOC, DICT, PLAN = "DATABASE_DISCOVERY.md", "SOURCE_SCHEMA.md", "DATA_DICTIONARY.md", "PROJECT_PLAN.md"
CHECK_DEF = "CHECK ((zzside)::text = ANY (ARRAY['B'::text, 'S'::text]))"
STORAGE_EVIDENCE = "Storage_Per_Row = 500000 byte; số dòng = 10 [EXACT]"


def _model() -> DiscoveryModel:
    """Model đủ dữ liệu cho cả 4 tài liệu; có FK vật lý giả lập và excluded_columns."""
    m = _discovery_model(with_fk=True, excluded=True)
    core = m.snapshot.core_tables
    orders = core["orders"]
    side = _col("zzside", 4, value_class="CODE")
    side.profile = dataclasses.replace(side.profile, observed_values=["B", "S", "X"])
    orders.columns.append(side)
    orders.constraints.append(ConstraintInfo(
        name="chk_orders_zzside", type="c", columns=["zzside"], definition=CHECK_DEF,
        ref_schema=None, ref_table=None, ref_columns=[],
    ))
    mappings = [ColumnCodeMapping(
        table="orders", column="zzside", status="MAPPED", cdname="ZZSIDE", cdtypes=["OD"],
        observed_values=["B", "S", "X"], observed_unmapped=["X"],
    )]
    m.snapshot.allcode = AllcodeSnapshot(
        location=(m.snapshot.source_schema, "allcode"),
        columns=["cdtype", "cdname", "cdval", "cdcontent"],
        names=[("OD", "ZZSIDE")],
        values=[
            CodeValue(cdtype="OD", cdname="ZZSIDE", cdval="B", cdcontent="Mua", en_cdcontent="Buy", lstodr=1),
            CodeValue(cdtype="OD", cdname="ZZSIDE", cdval="S", cdcontent="Bán", en_cdcontent="Sell", lstodr=2),
        ],
        note=None,
    )
    m.column_codes = mappings
    annotate_tables(core, mappings, None, m.business_map)
    m.needs_confirmation = needs_confirmation_summary(core, mappings)
    m.risks = [r for r in m.risks if r.code != "STORAGE_ANOMALY"] + [
        Risk(code="STORAGE_ANOMALY", table="orders", column=None, evidence=STORAGE_EVIDENCE, impact="imp2"),
    ]
    return m


@pytest.fixture(scope="module")
def docs() -> dict[str, str]:
    return render_all(_model())


def _sec(text: str, n: int) -> str:
    """Nội dung mục `## n.` (tới mục cấp 2 tiếp theo)."""
    return text.split(f"\n## {n}.")[1].split("\n## ")[0]


def test_render_all_returns_exactly_four_docs_in_order(docs):
    assert tuple(docs) == tuple(DOC_NAMES) == (DISC, SCHEMA_DOC, DICT, PLAN)
    assert all(isinstance(v, str) and v.strip() for v in docs.values())
    assert render_all(_model()) == docs


def test_render_all_rejects_renderer_mismatch(monkeypatch):
    monkeypatch.setattr(docgen, "_renderers", lambda: {DISC: lambda m: ""})
    with pytest.raises(RuntimeError, match="DOC_NAMES"):
        render_all(_model())


def test_discovery_exchange_out_of_scope(docs):
    assert EXCHANGE_OUT_OF_SCOPE in docs[DISC].split("\n## 2.")[0]


def test_discovery_pk_baseline_candidate_key_and_excluded_columns(docs):
    keys = _sec(docs[DISC], 4)
    assert "| orders | orderid | orderid | MATCH | LIVE |" in keys
    assert "| accounts | acctno | acctno, zz | DIFF | LIVE |" in keys
    assert "| ordershist | (orderid, txdate) | 10 | 10 | 0 | INFERRED |" in keys
    assert f"| ordershist | zz_extra_no | {EXCLUDED_REASON} |" in keys


def test_discovery_physical_fk_live_with_note(docs):
    rel = _sec(docs[DISC], 5)
    assert f"| orders | acctno | accounts | acctno | LIVE | {FK_NOTE} |" in rel.split("### 5.2.")[0]
    assert "Không có FK vật lý" not in rel


def test_discovery_watermark_table(docs):
    wm = _sec(docs[DISC], 7)
    assert "| orders | INCREMENTAL | txdate |" in wm
    assert "| accounts | FULL_LOAD |" in wm


def test_source_schema_constraints_and_indexes_with_definitions(docs):
    text = docs[SCHEMA_DOC]
    assert CHECK_DEF in text
    assert "PRIMARY KEY (orderid)" in text and "FOREIGN KEY ..." in text
    assert "CREATE INDEX ix_orders_txdate ON t (txdate)" in text


def test_data_dictionary_code_values_and_glossary(docs):
    text = docs[DICT]
    codes = text.split("## 3.", 1)[1].split("## 4.", 1)[0]
    assert "### orders.zzside" in codes
    assert codes.index("| OD | B | Mua | Buy | 1 |") < codes.index("| OD | S | Bán | Sell | 2 |")
    assert "không có diễn giải trong Allcode_Table: X" in codes
    glossary = text.split("## 1. Bảng thuật ngữ", 1)[1].split("## 2.", 1)[0]
    for term, *_ in GLOSSARY:
        assert f"| {term} |" in glossary
    for term in ("commodity", "tick size", "multiplier", "order", "match", "member", "FCM", "account"):
        assert f"| {term} |" in glossary


def test_project_plan_status_deliverables_adjustments_directions(docs):
    text = docs[PLAN]
    status = _sec(text, 1)
    assert "Đã hoàn thành khám phá và sinh tài liệu; chờ Data_Engineer nghiệm thu" in status
    deliverables = _sec(text, 2)
    for name in DOC_NAMES:
        assert f"docs/{name}" in deliverables
    adjustments = _sec(text, 3)
    assert "| Giả định ban đầu | Phát hiện thực tế | Tác động |" in adjustments
    assert "Có 1 FK vật lý (LIVE), khác kết quả kiểm tra trước đó là Core_Tables không có FK" in adjustments
    assert "Bảng ordershist không có PK (MISSING_PK)" in adjustments
    assert "STORAGE_ANOMALY: Storage_Per_Row = 500000 byte |" in adjustments
    directions = _sec(text, 5)
    for phase in ("### Phase 2", "### Phase 3", "### Phase 4", "### Phase 5"):
        assert phase in directions


def test_project_plan_required_open_questions(docs):
    questions = _sec(docs[PLAN], 6)
    assert "orders và matchorders trên CCP_DB có phải bản sao được đồng bộ từ Exchange_DB" in questions
    assert "dữ liệu CCP_DB có thể khác Exchange_DB" in questions
    assert "Khảo sát Exchange_DB được hoãn sang phase sau" in questions
    assert "Bảng orders: Storage_Per_Row = 500000 byte. Cần điều tra bloat" in questions
    assert ("Xác nhận (orderid, txdate): 10 dòng, 10 tổ hợp phân biệt, 0 dòng null là khóa nghiệp vụ "
            "của bảng ordershist [INFERRED]") in questions
