"""Unit test ``meanings`` (Req 8.9, 13.3, 13.6, 13.7, 17.1, 17.3–17.5; task 19.1).

Tên bảng/cột, comment và giá trị trong file này là giá trị minh họa, không lấy từ DB.
"""

from __future__ import annotations

from dwh_discovery.meanings import (
    GENERIC_MEANINGS,
    NEEDS_CONFIRMATION_LABEL,
    annotate_tables,
    business_key_columns,
    display_text,
    needs_confirmation,
    needs_confirmation_summary,
    resolve,
    sample_values,
    source_label,
    value_class,
)
from dwh_discovery.models import (
    BusinessFieldMapping,
    CandidateKeySearch,
    ColumnCodeMapping,
    ColumnInfo,
    ColumnProfile,
    ConfirmedMeaningEntry,
    ConfirmedMeanings,
    ConstraintInfo,
    KeyCheckResult,
    PgStatsInfo,
    TableInfo,
)


def _col(name: str, ordinal: int = 1, *, data_type: str = "character varying",
         comment: str | None = None, is_pk: bool = False, is_pii: bool = False,
         char_max_len: int | None = 200, distinct: int | None = None,
         observed: list[str] | None = None, mcv: list[str | None] | None = None) -> ColumnInfo:
    return ColumnInfo(
        name=name, ordinal=ordinal, data_type=data_type, udt_name=None,
        char_max_len=char_max_len, num_precision=None, num_scale=None, is_nullable=True,
        default=None, is_identity=False, comment=comment, is_pk=is_pk, is_fk=False,
        is_pii=is_pii, pii_reason="x" if is_pii else None, value_class=None, source_tag="LIVE",
        profile=ColumnProfile(
            total_rows=10, null_count=1, null_ratio=0.1, distinct_count=distinct,
            distinct_na=False, min_value="a", max_value="z", minmax_status="VALUE",
            method="FULL",
            pg_stats=None if mcv is None else PgStatsInfo(
                null_frac=0.0, n_distinct=None, n_distinct_abs=None, most_common_vals=mcv),
            observed_values=observed, observed_truncated=False,
        ),
        meaning=None,
    )


def _table(name: str, cols: list[ColumnInfo], constraints: list[ConstraintInfo] | None = None) -> TableInfo:
    return TableInfo(
        schema="zz_src", name=name, comment=None, source_tag="LIVE", size_class="SMALL",
        row_count=10, row_count_method="EXACT", columns=cols, attributes=[],
        constraints=constraints or [], indexes=[], sequences=[],
    )


def _mapped(table: str, col: str, field: str) -> BusinessFieldMapping:
    return BusinessFieldMapping(
        entity=table, business_field=field, status="MAPPED", table=table, column=col,
        match_method="NAME", source_tag="INFERRED", needs_confirmation=True,
    )


def _code(table: str, col: str, status: str = "MAPPED", observed: list[str] | None = None) -> ColumnCodeMapping:
    return ColumnCodeMapping(
        table=table, column=col, status=status,  # type: ignore[arg-type]
        cdname=None if status == "UNMAPPED_CODE" else col.upper(),
        cdtypes=[] if status == "UNMAPPED_CODE" else (["T1", "T2"] if status == "AMBIGUOUS" else ["T1"]),
        observed_values=observed, observed_unmapped=None,
    )


# ---------------------------------------------------------------------------
# resolve: thứ tự ưu tiên
# ---------------------------------------------------------------------------


def test_priority_data_engineer_over_comment_over_allcode_over_generic():
    col = _col("lastchange", comment="Ghi chú DB")
    cm = _code("orders", "lastchange")
    confirmed = ConfirmedMeanings(version=1, confirmed_by="de", confirmed_at="2026-01-15", columns={
        "orders.lastchange": ConfirmedMeaningEntry(meaning="Đã xác nhận", is_pii=False, note=None,
                                                   confirmed_by="", confirmed_at=""),
    })
    m = resolve(col, "orders", cm, confirmed)
    assert (m.source, m.text, m.confirmed_by, m.confirmed_at) == ("DATA_ENGINEER", "Đã xác nhận", "de", "2026-01-15")
    assert source_label(m) == "Data_Engineer xác nhận"

    m = resolve(col, "orders", cm, None)
    assert (m.source, m.text, m.source_tag) == ("DB_COMMENT", "Ghi chú DB", "LIVE")

    col.comment = None
    m = resolve(col, "orders", cm)
    assert m.source == "ALLCODE" and m.source_tag == "LIVE"

    m = resolve(col, "orders", None)
    assert (m.source, m.text, m.source_tag) == ("INFERRED_GENERIC", GENERIC_MEANINGS["lastchange"], "INFERRED")


def test_confirmed_key_is_case_insensitive_and_empty_meaning_is_ignored():
    col = _col("XYZ")
    assert resolve(col, "Orders", confirmed={"orders.xyz": "Nghĩa"}).source == "DATA_ENGINEER"
    m = resolve(col, "orders", confirmed={"orders.xyz": "   "})
    assert m.source == "NONE" and needs_confirmation(m)


def test_unmapped_code_is_not_allcode_and_none_gets_business_map_hint():
    col = _col("ordqtty")
    bmap = [_mapped("orders", "ordqtty", "quantity")]
    m = resolve(col, "orders", _code("orders", "ordqtty", "UNMAPPED_CODE"), None, bmap)
    assert m.source == "NONE" and m.text is None and m.hint is not None
    assert display_text(m) == NEEDS_CONFIRMATION_LABEL
    assert display_text(resolve(_col("note"), "orders")) == GENERIC_MEANINGS["note"]


def test_existing_data_engineer_meaning_kept_when_no_file():
    col = _col("abc")
    col.meaning = resolve(col, "t", confirmed={"t.abc": "Nghĩa"})
    assert resolve(col, "t").text == "Nghĩa"


# ---------------------------------------------------------------------------
# business_key_columns, value_class
# ---------------------------------------------------------------------------


def test_business_key_columns_union_of_pk_cbk_and_business_map():
    t = _table("ordershist", [_col("orderid", 1), _col("Symbol", 2), _col("a", 3), _col("b", 4), _col("c", 5)],
               [ConstraintInfo(name="pk", type="p", columns=["c"], definition="PRIMARY KEY (c)",
                               ref_schema=None, ref_table=None, ref_columns=[])])
    cbk = CandidateKeySearch(table="ordershist", candidate_columns=["a", "b"], excluded_columns=[], checks=[],
                             candidate_keys=[KeyCheckResult(("a", "b"), 10, 10, 0, 0.0, True, False)],
                             best_non_key=None)
    bmap = [_mapped("ordershist", "orderid", "order_id"), _mapped("ordershist", "Symbol", "contract_symbol"),
            _mapped("ordershist", "b", "price")]
    assert business_key_columns(t, cbk, bmap) == {"orderid", "Symbol", "a", "b", "c"}
    assert business_key_columns(t) == {"c"}


def test_value_class_order():
    assert value_class(_col("phone", is_pii=True), _code("t", "phone"), ["phone"]) == "PII"
    assert value_class(_col("x"), _code("t", "x", "UNMAPPED_CODE"), []) == "CODE"
    assert value_class(_col("orderstatus"), None, []) == "CODE"
    assert value_class(_col("acct_no", char_max_len=None), None, ["acct_no"]) == "ACCOUNT_NO"
    bmap = [_mapped("t", "zz", "account_no")]
    assert value_class(_col("zz"), None, [], bmap, "t") == "ACCOUNT_NO"
    assert value_class(_col("orderid"), None, ["ORDERID"]) == "BUSINESS_ID"
    assert value_class(_col("remark", data_type="text"), None, []) == "FREE_TEXT"
    assert value_class(_col("qty", data_type="numeric"), None, []) == "OTHER"


# ---------------------------------------------------------------------------
# sample_values
# ---------------------------------------------------------------------------


def test_sample_values_kind_matches_class_limit_and_dedupe():
    col = _col("side", observed=["B", "S", "B"])
    got = sample_values(col, "CODE", None, table="orders")
    assert [(s.kind, s.value, s.table, s.column) for s in got] == [
        ("CODE_VALUE", "B", "orders", "side"), ("CODE_VALUE", "S", "orders", "side")]

    cm = _code("orders", "side", observed=[str(i) for i in range(10)])
    assert [s.value for s in sample_values(col, "CODE", cm)] == ["0", "1", "2", "3", "4"]

    acct = _col("acctno", mcv=[None, "A1", "A2"])
    assert [(s.kind, s.value) for s in sample_values(acct, "ACCOUNT_NO", table="t")] == [
        ("ACCOUNT_NO", "A1"), ("ACCOUNT_NO", "A2")]
    assert sample_values(_col("orderid", mcv=["O1"]), "BUSINESS_ID", table="t")[0].kind == "BUSINESS_ID"


def test_sample_values_empty_for_pii_free_text_other():
    for vclass in ("PII", "FREE_TEXT", "OTHER", None):
        assert sample_values(_col("x", observed=["v"], mcv=["v"]), vclass, table="t") == []
    assert sample_values(_col("x", is_pii=True, observed=["v"]), "CODE", table="t") == []


# ---------------------------------------------------------------------------
# annotate_tables + needs_confirmation_summary
# ---------------------------------------------------------------------------


def test_annotate_and_summary_contains_exactly_none_source_columns():
    t = _table("orders", [
        _col("orderid", 1, comment="Số hiệu lệnh", mcv=["O1"]),
        _col("zstate", 2, char_max_len=2, distinct=3, observed=["A", "B"]),
        _col("freetxt", 3, data_type="text", mcv=["secret-ish"]),
        _col("phone", 4, is_pii=True, mcv=None),
        _col("logtime", 5, data_type="timestamp without time zone"),
    ])
    mappings = [_code("orders", "zstate", "UNMAPPED_CODE", observed=["A", "B"])]
    annotate_tables({"orders": t}, mappings, None, [_mapped("orders", "orderid", "order_id")])

    by = {c.name: c for c in t.columns}
    assert by["orderid"].meaning.source == "DB_COMMENT" and by["orderid"].value_class == "BUSINESS_ID"
    assert by["zstate"].value_class == "CODE"
    assert by["freetxt"].value_class == "FREE_TEXT"
    assert by["phone"].value_class == "PII"
    assert by["logtime"].meaning.source == "INFERRED_GENERIC" and by["logtime"].value_class == "OTHER"

    summary = needs_confirmation_summary([t], mappings)
    assert [i.column for i in summary] == ["zstate", "freetxt", "phone"]
    items = {i.column: i for i in summary}
    assert [s.value for s in items["zstate"].samples] == ["A", "B"]
    assert items["freetxt"].samples == [] and items["phone"].samples == []
    assert items["zstate"].null_ratio == 0.1 and items["zstate"].method == "FULL"
