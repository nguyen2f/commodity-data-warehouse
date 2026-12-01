"""Unit test cho ``ddl_builder`` (Req 11.2, 11.3, 16.4). Tên bảng/cột là dữ liệu tự đặt."""

from __future__ import annotations

import pytest

from dwh_discovery.ddl_builder import (
    RESERVED_KEYWORDS,
    build_comments,
    build_create_indexes,
    build_create_table,
    build_ddl,
    column_sql,
    quote_ident,
    quote_literal,
)
from dwh_discovery.models import (
    AttributeInfo,
    ColumnInfo,
    ColumnProfile,
    ConstraintInfo,
    IndexInfo,
    TableInfo,
)
from dwh_discovery.sql_guard import tokenize


def _attr(attnum: int, name: str, type_sql: str, *, not_null: bool = False, identity: str = "",
          generated: str = "", default_expr: str | None = None) -> AttributeInfo:
    return AttributeInfo(attnum=attnum, name=name, type_sql=type_sql, not_null=not_null,
                         identity=identity, generated=generated, default_expr=default_expr)


def _col(name: str, ordinal: int, comment: str | None = None) -> ColumnInfo:
    profile = ColumnProfile(
        total_rows=None, null_count=None, null_ratio=None, distinct_count=None, distinct_na=False,
        min_value=None, max_value=None, minmax_status="TIMEOUT", method="TIMEOUT", pg_stats=None,
        observed_values=None, observed_truncated=False,
    )
    return ColumnInfo(
        name=name, ordinal=ordinal, data_type="text", udt_name=None, char_max_len=None,
        num_precision=None, num_scale=None, is_nullable=True, default=None, is_identity=False,
        comment=comment, is_pk=False, is_fk=False, is_pii=False, pii_reason=None,
        value_class=None, source_tag="LIVE", profile=profile, meaning=None,
    )


def _con(name: str, ctype: str, definition: str) -> ConstraintInfo:
    return ConstraintInfo(name=name, type=ctype, columns=[], definition=definition,
                          ref_schema=None, ref_table=None, ref_columns=[])


def _idx(name: str, definition: str, constraint_name: str | None = None) -> IndexInfo:
    return IndexInfo(name=name, columns=["a"], n_key_columns=1, is_unique=constraint_name is not None,
                     is_primary=False, method="btree", definition=definition,
                     constraint_name=constraint_name)


def _table() -> TableInfo:
    attrs = [
        _attr(3, "Note", "character varying(200)"),
        _attr(1, "id", "bigint", not_null=True, default_expr="nextval('t_id_seq'::regclass)"),
        _attr(2, "order", "numeric(20,4)", not_null=True),
        _attr(4, "auto_no", "integer", not_null=True, identity="a"),
        _attr(5, "total", "numeric", generated="s", default_expr="(qty * price)"),
    ]
    return TableInfo(
        schema="sch", name="tbl", comment="Bảng 'mẫu'", source_tag="LIVE", size_class="SMALL",
        row_count=None, row_count_method="EXACT",
        columns=[_col("id", 1, "khóa"), _col("order", 2), _col("Note", 3, "a'b\nc")],
        attributes=attrs,
        constraints=[
            _con("z_fk", "f", "FOREIGN KEY (id) REFERENCES sch.other(id)"),
            _con("b_chk", "c", "CHECK (id > 0)"),
            _con("a_chk", "c", "CHECK ((\"order\" >= (0)::numeric))"),
            _con("tbl_uq", "u", "UNIQUE (\"order\")"),
            _con("tbl_pkey", "p", "PRIMARY KEY (id)"),
        ],
        indexes=[
            _idx("tbl_pkey", "CREATE UNIQUE INDEX tbl_pkey ON sch.tbl USING btree (id)", "tbl_pkey"),
            _idx("idx_b", "CREATE INDEX idx_b ON sch.tbl USING btree (\"Note\")"),
            _idx("idx_a", "CREATE INDEX idx_a ON sch.tbl USING btree (id, \"order\")"),
        ],
        sequences=[],
    )


def test_quote_ident_rules():
    assert quote_ident("orderid") == "orderid"
    assert quote_ident("a$b_1") == "a$b_1"
    assert quote_ident("_x") == "_x"
    assert quote_ident("Order") == '"Order"'
    assert quote_ident("order") == '"order"'
    assert quote_ident("left") == '"left"'  # reserved (can be function or type)
    assert quote_ident("1abc") == '"1abc"'
    assert quote_ident('a"b') == '"a""b"'
    assert quote_ident("tên") == '"tên"'
    assert {"select", "user", "table", "join"} <= RESERVED_KEYWORDS
    with pytest.raises(ValueError):
        quote_ident("")


def test_quote_literal_roundtrip_with_tokenizer():
    text = "it's a\\b\nline"
    lit = quote_literal(text)
    assert lit == "'it''s a\\b\nline'"
    tokens = tokenize(lit)
    assert len(tokens) == 1 and tokens[0].kind == "STRING" and tokens[0].value == text


def test_column_sql_clauses():
    t = _table()
    by_name = {a.name: a for a in t.attributes}
    assert column_sql(by_name["id"]) == "id bigint DEFAULT nextval('t_id_seq'::regclass) NOT NULL"
    assert column_sql(by_name["order"]) == '"order" numeric(20,4) NOT NULL'
    assert column_sql(by_name["Note"]) == '"Note" character varying(200)'
    assert column_sql(by_name["auto_no"]) == "auto_no integer GENERATED ALWAYS AS IDENTITY NOT NULL"
    assert column_sql(by_name["total"]) == "total numeric GENERATED ALWAYS AS ((qty * price)) STORED"
    by_default = _attr(1, "x", "bigint", not_null=True, identity="d")
    assert column_sql(by_default) == "x bigint GENERATED BY DEFAULT AS IDENTITY NOT NULL"


def test_create_table_order_and_constraints():
    ddl = build_create_table(_table())
    lines = ddl.splitlines()
    assert lines[0] == "CREATE TABLE sch.tbl ("
    assert lines[-1] == ");"
    body = [l.strip().rstrip(",") for l in lines[1:-1]]
    assert [b.split(" ")[0] for b in body[:5]] == ["id", '"order"', '"Note"', "auto_no", "total"]
    assert body[5:] == [
        "CONSTRAINT tbl_pkey PRIMARY KEY (id)",
        'CONSTRAINT tbl_uq UNIQUE ("order")',
        'CONSTRAINT a_chk CHECK (("order" >= (0)::numeric))',
        "CONSTRAINT b_chk CHECK (id > 0)",
        "CONSTRAINT z_fk FOREIGN KEY (id) REFERENCES sch.other(id)",
    ]
    # Văn bản DDL tokenize được và tên cột quoted unescape đúng.
    qidents = [t.value for t in tokenize(ddl) if t.kind == "QIDENT"]
    assert "order" in qidents and "Note" in qidents


def test_create_table_partition_by_and_empty():
    t = _table()
    assert build_create_table(t, partkey="RANGE (txdate)").endswith(") PARTITION BY RANGE (txdate);")
    t.attributes, t.constraints = [], []
    assert build_create_table(t) == "CREATE TABLE sch.tbl (\n);"


def test_indexes_constraint_index_only_comment():
    out = build_create_indexes(_table())
    assert out == [
        'CREATE INDEX idx_a ON sch.tbl USING btree (id, "order");',
        'CREATE INDEX idx_b ON sch.tbl USING btree ("Note");',
        "-- CREATE UNIQUE INDEX tbl_pkey ON sch.tbl USING btree (id); (tạo bởi constraint tbl_pkey)",
    ]
    # Comment không tạo token nào khi tokenize.
    assert tokenize(out[2]) == []


def test_comments_and_bundle():
    t = _table()
    comments = build_comments(t)
    assert comments == [
        "COMMENT ON TABLE sch.tbl IS 'Bảng ''mẫu''';",
        "COMMENT ON COLUMN sch.tbl.id IS 'khóa';",
        "COMMENT ON COLUMN sch.tbl.\"Note\" IS 'a''b\nc';",
    ]
    strings = [tok.value for tok in tokenize(comments[2]) if tok.kind == "STRING"]
    assert strings == ["a'b\nc"]
    bundle = build_ddl(t, partkey=None)
    assert bundle.table == "tbl" and bundle.source_tag == "LIVE"
    assert bundle.create_table == build_create_table(t)
    assert bundle.indexes == build_create_indexes(t) and bundle.comments == comments


def test_module_has_no_db_imports():
    import ast

    import dwh_discovery.ddl_builder as mod

    with open(mod.__file__, encoding="utf-8") as fh:
        tree = ast.parse(fh.read())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    assert imported == {"__future__", "re", "models"}
