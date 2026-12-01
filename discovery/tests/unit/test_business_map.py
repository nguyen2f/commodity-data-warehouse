"""Unit test ``business_map`` (Req 12.1–12.5; task 18.1).

Tên bảng/cột và comment trong file này là giá trị minh họa, không lấy từ DB.
"""

from __future__ import annotations

from dwh_discovery.business_map import (
    BUSINESS_FIELDS,
    columns_for_fields,
    field_label,
    hint_for,
    map_business_fields,
    normalize_text,
)
from dwh_discovery.models import ColumnInfo, ColumnProfile, TableInfo


def _col(name: str, ordinal: int, comment: str | None = None) -> ColumnInfo:
    return ColumnInfo(
        name=name, ordinal=ordinal, data_type="character varying", udt_name=None,
        char_max_len=20, num_precision=None, num_scale=None, is_nullable=True, default=None,
        is_identity=False, comment=comment, is_pk=False, is_fk=False, is_pii=False,
        pii_reason=None, value_class=None, source_tag="LIVE",
        profile=ColumnProfile(
            total_rows=None, null_count=None, null_ratio=None, distinct_count=None,
            distinct_na=False, min_value=None, max_value=None, minmax_status="VALUE",
            method="FULL", pg_stats=None, observed_values=None, observed_truncated=False,
        ),
        meaning=None,
    )


def _table(name: str, cols: list[ColumnInfo]) -> TableInfo:
    return TableInfo(
        schema="zz_src", name=name, comment=None, source_tag="LIVE", size_class="SMALL",
        row_count=1, row_count_method="EXACT", columns=cols, attributes=[], constraints=[],
        indexes=[], sequences=[],
    )


def _by(result, entity: str, field: str):
    hits = [m for m in result if m.entity == entity and m.business_field == field]
    assert len(hits) == 1
    return hits[0]


def test_every_field_has_exactly_one_result_and_empty_input_is_not_found():
    result = map_business_fields([])
    expected = [(t, f.key) for t, fields in BUSINESS_FIELDS.items() for f in fields]
    assert [(m.entity, m.business_field) for m in result] == expected
    assert all(m.status == "NOT_FOUND" and m.column is None and m.table is None for m in result)


def test_name_match_is_underscore_and_case_insensitive_and_keeps_catalog_spelling():
    members = _table("members", [_col("Member_Code", 1), _col("status", 2)])
    result = map_business_fields({"members": members})
    m = _by(result, "members", "member_id")
    assert (m.status, m.table, m.column, m.match_method) == ("MAPPED", "members", "Member_Code", "NAME")
    assert m.source_tag == "INFERRED" and m.needs_confirmation is True
    assert _by(result, "members", "status").column == "status"
    nf = _by(result, "members", "account_no")
    assert (nf.status, nf.table, nf.column, nf.match_method) == ("NOT_FOUND", "members", None, None)


def test_name_hint_priority_wins_over_column_order():
    # "orderid" không phải hint của order_no; exorderid đứng sau exchangeorderid trong danh sách hint.
    orders = _table("orders", [_col("orderid", 1), _col("exorderid", 2), _col("exchangeorderid", 3)])
    result = map_business_fields([orders])
    assert _by(result, "orders", "order_id").column == "orderid"
    assert _by(result, "orders", "order_no").column == "exchangeorderid"


def test_comment_match_when_no_name_hint_and_accent_insensitive():
    commodity = _table("commodity", [_col("zz_a", 1), _col("zz_b", 2, comment="Bước giá tối thiểu")])
    m = _by(map_business_fields([commodity]), "commodity", "tick_size")
    assert (m.status, m.column, m.match_method) == ("MAPPED", "zz_b", "COMMENT")


def test_comment_keyword_requires_word_boundary():
    orders = _table("orders", [_col("zz_x", 1, comment="outside value")])
    assert _by(map_business_fields([orders]), "orders", "side").status == "NOT_FOUND"


def test_matchorders_without_buy_sell_columns_is_not_found():
    mo = _table("matchorders", [_col("tradeid", 1), _col("orderid", 2), _col("side", 3)])
    result = map_business_fields([mo])
    assert _by(result, "matchorders", "match_id").column == "tradeid"
    assert _by(result, "matchorders", "buy_order_id").status == "NOT_FOUND"
    assert _by(result, "matchorders", "sell_order_id").status == "NOT_FOUND"


def test_mapped_columns_always_exist_in_table():
    tables = [
        _table("orders", [_col("orderid", 1), _col("side", 2), _col("txdate", 3)]),
        _table("accounts", [_col("acctno", 1), _col("membercode", 2)]),
    ]
    names = {t.name: {c.name for c in t.columns} for t in tables}
    for m in map_business_fields(tables):
        if m.status == "MAPPED":
            assert m.column in names[m.table]


def test_helpers():
    accounts = _table("accounts", [_col("acctno", 1), _col("membercode", 2)])
    bmap = map_business_fields([accounts])
    assert columns_for_fields(bmap, "ACCOUNTS", {"account_no"}) == {"acctno"}
    assert hint_for(bmap, "accounts", "acctno") == field_label("account_no")
    assert hint_for(bmap, "accounts", "zz_none") is None
    assert normalize_text("  Đơn  VỊ giao dịch ") == "don vi giao dich"
