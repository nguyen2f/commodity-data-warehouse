"""Property test cho ``dwh_discovery.ddl_builder`` (DDL tái dựng phản ánh đúng catalog).

Kiểm DDL bằng chính tokenizer của ``sql_guard``: identifier được so theo giá trị ngữ nghĩa
(WORD chưa quote được fold ASCII lower-case như PostgreSQL, QIDENT đã unescape), string literal
so theo giá trị đã unescape. ``type_sql``, ``default_expr``, định nghĩa constraint/index lấy từ
một pool giống kết quả ``format_type``/``pg_get_expr``/``pg_get_constraintdef``/``pg_get_indexdef``
vì builder chép nguyên văn các chuỗi này. Tên bảng/cột là dữ liệu sinh ngẫu nhiên.
"""

from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_discovery.ddl_builder import build_ddl
from dwh_discovery.models import (
    AttributeInfo,
    ColumnInfo,
    ColumnProfile,
    ConstraintInfo,
    IndexInfo,
    TableInfo,
)
from dwh_discovery.sql_guard import Token, tokenize

# ---------------------------------------------------------------------------
# Pool chuỗi catalog (tokenize được, giống đầu ra thật của PostgreSQL)
# ---------------------------------------------------------------------------

TYPE_POOL = [
    "bigint", "integer", "smallint", "numeric", "numeric(20,4)", "character varying",
    "character varying(200)", "character(1)", "text", "date", "boolean", "double precision",
    "timestamp without time zone", "timestamp(6) without time zone", "timestamp with time zone",
    "interval", "jsonb", "bytea", "integer[]", "character varying(50)[]",
]
DEFAULT_POOL = [
    "nextval('fcom.seq_orders'::regclass)", "0", "(0)::numeric", "(-1)", "false", "now()",
    "CURRENT_TIMESTAMP", "'N'::character varying", "''::text", "'{}'::integer[]",
    "'A,B''C'::text", "'2020-01-01 00:00:00'::timestamp without time zone",
]
GENERATED_POOL = ["(qty * price)", "(lower((code)::text))", "(amount + (1)::numeric)"]
PARTKEY_POOL = ["RANGE (txdate)", "LIST (status)", "HASH (orderid)"]
CLAUSE_WORDS = {"generated", "always", "as", "identity", "by", "default", "stored", "not", "null"}

# Từ khóa reserved đã biết, dùng để sinh tên và kiểm builder không để chúng ở dạng chưa quote.
KNOWN_RESERVED = [
    "select", "order", "user", "table", "from", "group", "left", "join", "check", "default",
    "all", "column", "limit", "offset", "primary", "unique", "constraint", "null", "not", "is",
    "like",
]


def _pool_words() -> set[str]:
    words = set(CLAUSE_WORDS)
    for text in TYPE_POOL + DEFAULT_POOL + GENERATED_POOL:
        words.update(t.folded for t in tokenize(text) if t.kind == "WORD")
    return words


# Tên cột trùng một word trong pool/mệnh đề sẽ làm phép đếm "đúng một lần" mất ý nghĩa.
POOL_WORDS = _pool_words()


def _q(name: str) -> str:
    """Luôn quote (cách độc lập với builder) để dựng định nghĩa constraint/index đầu vào."""
    return '"' + name.replace('"', '""') + '"'


def _ident_value(tok: Token) -> str | None:
    """Giá trị ngữ nghĩa của identifier theo PostgreSQL; ``None`` nếu không phải identifier."""
    if tok.kind == "QIDENT":
        return tok.value
    if tok.kind == "WORD":
        return tok.folded
    return None


# ---------------------------------------------------------------------------
# Generator
# ---------------------------------------------------------------------------

_any_char = st.characters(blacklist_categories=("Cs",), blacklist_characters="\x00")

names = st.one_of(
    st.from_regex(r"[a-z_][a-z0-9_$]{0,10}", fullmatch=True),
    st.sampled_from(KNOWN_RESERVED),
    st.sampled_from(KNOWN_RESERVED).map(str.upper),
    st.from_regex(r"[A-Za-z][A-Za-z0-9_]{0,8}", fullmatch=True),
    st.text(alphabet=_any_char, min_size=1, max_size=10),
    st.sampled_from(['a"b', '"', "tên_cột", "Đơn giá", "x;--y", "a b", "1abc", "col,1", "(x)",
                     "e", "a\nb"]),
)

comments = st.one_of(
    st.none(),
    st.text(alphabet=_any_char, max_size=20),
    st.sampled_from(["Bảng 'mẫu'", "a''b", "x\\y", "line1\nline2", "--not comment", "/* x */"]),
)

_profile = ColumnProfile(
    total_rows=None, null_count=None, null_ratio=None, distinct_count=None, distinct_na=False,
    min_value=None, max_value=None, minmax_status="TIMEOUT", method="TIMEOUT", pg_stats=None,
    observed_values=None, observed_truncated=False,
)


def _column(name: str, ordinal: int, comment: str | None) -> ColumnInfo:
    return ColumnInfo(
        name=name, ordinal=ordinal, data_type="text", udt_name=None, char_max_len=None,
        num_precision=None, num_scale=None, is_nullable=True, default=None, is_identity=False,
        comment=comment, is_pk=False, is_fk=False, is_pii=False, pii_reason=None,
        value_class=None, source_tag="LIVE", profile=_profile, meaning=None,
    )


@st.composite
def attributes(draw, name: str, attnum: int) -> AttributeInfo:
    mode = draw(st.sampled_from(["none", "default", "identity_a", "identity_d", "generated"]))
    identity, generated, default_expr = "", "", None
    if mode == "default":
        default_expr = draw(st.sampled_from(DEFAULT_POOL))
    elif mode == "identity_a":
        identity = "a"
    elif mode == "identity_d":
        identity = "d"
    elif mode == "generated":
        generated, default_expr = "s", draw(st.sampled_from(GENERATED_POOL))
    return AttributeInfo(
        attnum=attnum, name=name, type_sql=draw(st.sampled_from(TYPE_POOL)),
        not_null=draw(st.booleans()), identity=identity, generated=generated,
        default_expr=default_expr,
    )


@st.composite
def table_infos(draw) -> tuple[TableInfo, str | None]:
    schema = draw(names)
    table = draw(names)
    col_names = draw(st.lists(names.filter(lambda n: n not in POOL_WORDS), unique=True, max_size=8))
    attnums = draw(st.lists(st.integers(1, 500), unique=True,
                            min_size=len(col_names), max_size=len(col_names)))
    attrs = [draw(attributes(n, a)) for n, a in zip(col_names, attnums)]
    cols = [_column(n, a, draw(comments)) for n, a in zip(col_names, attnums)]

    constraints: list[ConstraintInfo] = []
    indexes: list[IndexInfo] = []
    if col_names:
        con_names = draw(st.lists(names, unique=True, max_size=4))
        has_pk = False
        for cname in con_names:
            ctype = draw(st.sampled_from(["p", "u", "c", "f"]))
            if ctype == "p" and has_pk:
                ctype = "u"
            has_pk = has_pk or ctype == "p"
            ccols = draw(st.lists(st.sampled_from(col_names), min_size=1, max_size=3, unique=True))
            collist = ", ".join(_q(c) for c in ccols)
            if ctype == "p":
                definition = f"PRIMARY KEY ({collist})"
            elif ctype == "u":
                definition = f"UNIQUE ({collist})"
            elif ctype == "c":
                c0 = _q(ccols[0])
                definition = draw(st.sampled_from([
                    f"CHECK (({c0} > 0))", f"CHECK (({c0} IS NOT NULL))",
                    f"CHECK ((({c0})::text <> ''::text))",
                ]))
            else:
                definition = (f"FOREIGN KEY ({_q(ccols[0])}) REFERENCES {_q(schema)}.{_q('other')}"
                              f"({_q('id')}) ON DELETE CASCADE")
            constraints.append(ConstraintInfo(
                name=cname, type=ctype, columns=ccols, definition=definition,
                ref_schema=None, ref_table=None, ref_columns=[],
            ))
            if ctype in ("p", "u") and draw(st.booleans()):
                indexes.append(IndexInfo(
                    name=cname, columns=list(ccols), n_key_columns=len(ccols), is_unique=True,
                    is_primary=ctype == "p", method="btree",
                    definition=f"CREATE UNIQUE INDEX {_q(cname)} ON {_q(schema)}.{_q(table)} "
                               f"USING btree ({collist})",
                    constraint_name=cname,
                ))
        idx_names = draw(st.lists(names.filter(lambda n: n not in con_names), unique=True,
                                  max_size=3))
        for iname in idx_names:
            icol = draw(st.sampled_from(col_names))
            uniq = draw(st.booleans())
            method = draw(st.sampled_from(["btree", "hash", "gin"]))
            indexes.append(IndexInfo(
                name=iname, columns=[icol], n_key_columns=1, is_unique=uniq, is_primary=False,
                method=method,
                definition=f"CREATE {'UNIQUE ' if uniq else ''}INDEX {_q(iname)} ON "
                           f"{_q(schema)}.{_q(table)} USING {method} ({_q(icol)})",
                constraint_name=None,
            ))

    info = TableInfo(
        schema=schema, name=table, comment=draw(comments), source_tag="LIVE", size_class="SMALL",
        row_count=None, row_count_method="EXACT",
        columns=draw(st.permutations(cols)), attributes=draw(st.permutations(attrs)),
        constraints=draw(st.permutations(constraints)), indexes=draw(st.permutations(indexes)),
        sequences=[],
    )
    return info, draw(st.one_of(st.none(), st.sampled_from(PARTKEY_POOL)))


# ---------------------------------------------------------------------------
# Phân tích DDL bằng tokenizer
# ---------------------------------------------------------------------------


def _assert_identifier(tok: Token, expected: str) -> None:
    assert tok.kind in ("WORD", "QIDENT"), tok
    assert _ident_value(tok) == expected, (tok, expected)
    if tok.kind == "WORD":
        # Chỉ tên lower-case ASCII, không reserved mới được để chưa quote.
        assert tok.value == expected and tok.folded not in KNOWN_RESERVED, tok


def _split_create_table(ddl: str) -> tuple[list[Token], list[list[Token]], list[Token]]:
    """Trả (token đầu ``CREATE TABLE s.t (``, các phần tử cấp 1 tách theo ``,``, token sau ``)``)."""
    toks = tokenize(ddl)
    head = toks[:6]
    assert head[0].is_word("create") and head[1].is_word("table")
    assert head[3].is_punct(".") and head[5].is_punct("(")
    elems: list[list[Token]] = [[]]
    depth = 1
    i = 6
    while True:
        t = toks[i]
        if t.is_punct("("):
            depth += 1
        elif t.is_punct(")"):
            depth -= 1
            if depth == 0:
                break
        if depth == 1 and t.is_punct(","):
            elems.append([])
        else:
            elems[-1].append(t)
        i += 1
    return head, [e for e in elems if e], toks[i + 1:]


def _text_of(ddl: str, elem: list[Token]) -> str:
    return ddl[elem[0].pos:elem[-1].pos + len(elem[-1].raw)]


def _expected_column_tail(a: AttributeInfo) -> str:
    parts = [a.type_sql]
    if a.identity == "a":
        parts.append("GENERATED ALWAYS AS IDENTITY")
    elif a.identity == "d":
        parts.append("GENERATED BY DEFAULT AS IDENTITY")
    elif a.generated == "s":
        parts.append(f"GENERATED ALWAYS AS ({a.default_expr}) STORED")
    elif a.default_expr is not None:
        parts.append(f"DEFAULT {a.default_expr}")
    if a.not_null:
        parts.append("NOT NULL")
    return " " + " ".join(parts)


_CON_ORDER = {"p": 0, "u": 1, "c": 2, "f": 3}


# Feature: dwh-phase1-database-discovery, Property 18: DDL tái dựng phản ánh đúng catalog
@settings(max_examples=100, deadline=None)
@given(data=table_infos())
def test_p18_ddl_reflects_catalog(data: tuple[TableInfo, str | None]) -> None:
    """**Validates: Requirements 11.2, 11.3, 16.4**"""
    table, partkey = data
    bundle = build_ddl(table, partkey=partkey)
    assert bundle.table == table.name and bundle.source_tag == "LIVE"
    ddl = bundle.create_table

    head, elems, tail = _split_create_table(ddl)
    _assert_identifier(head[2], table.schema)
    _assert_identifier(head[4], table.name)
    if partkey is None:
        assert [t.value for t in tail] == [";"] and ddl.endswith(");")
    else:
        assert ddl.endswith(f") PARTITION BY {partkey};")

    col_elems = [e for e in elems if not e[0].is_word("constraint")]
    con_elems = [e for e in elems if e[0].is_word("constraint")]
    # Cột đứng trước mọi constraint.
    assert elems[:len(col_elems)] == col_elems

    # (a) Mỗi cột đúng một phần tử, theo attnum tăng dần, identifier unescape bằng tên gốc;
    #     trong phần định nghĩa cột, identifier của mỗi cột xuất hiện đúng một lần.
    attrs = sorted(table.attributes, key=lambda a: a.attnum)
    assert len(col_elems) == len(attrs)
    for elem, a in zip(col_elems, attrs):
        _assert_identifier(elem[0], a.name)
    col_tokens = [t for e in col_elems for t in e]
    for a in attrs:
        assert sum(1 for t in col_tokens if _ident_value(t) == a.name) == 1, a.name

    # (b) Dòng cột: type_sql nguyên văn, mệnh đề default/identity/generated, NOT NULL ⇔ attnotnull.
    for elem, a in zip(col_elems, attrs):
        rest = _text_of(ddl, elem)[len(elem[0].raw):]
        assert rest == _expected_column_tail(a), (rest, a)
        assert rest.endswith(" NOT NULL") == a.not_null
        assert a.type_sql in rest
        if a.default_expr is not None and not a.identity:
            assert a.default_expr in rest

    # (c) Mỗi pg_get_constraintdef nguyên văn đúng một lần, theo thứ tự p, u, c, f rồi tên.
    cons = sorted(table.constraints, key=lambda c: (_CON_ORDER[c.type], c.name))
    assert len(con_elems) == len(cons)
    for elem, c in zip(con_elems, cons):
        _assert_identifier(elem[1], c.name)
        end = elem[-1].pos + len(elem[-1].raw)
        assert ddl[elem[1].pos + len(elem[1].raw):end] == " " + c.definition
    for c in cons:
        assert sum(1 for e in con_elems
                   if _text_of(ddl, e).endswith(" " + c.definition)
                   and _ident_value(e[1]) == c.name) == 1

    # (d) Index thường: câu CREATE ... INDEX nguyên văn; index do constraint tạo: chỉ là comment.
    idxs = sorted(table.indexes, key=lambda i: i.name)
    assert len(bundle.indexes) == len(idxs)
    for stmt, idx in zip(bundle.indexes, idxs):
        if idx.constraint_name is None:
            assert stmt == idx.definition + ";"
            toks = tokenize(stmt)
            words = [t.folded for t in toks[:3] if t.kind == "WORD"]
            assert words[0] == "create" and "index" in words[1:3]
            assert toks[-1].is_punct(";")
        else:
            assert tokenize(stmt) == []
            assert all(line.startswith("-- ") for line in stmt.split("\n"))
            assert "tạo bởi constraint" in stmt

    # (e) Mỗi comment thành đúng một COMMENT ON; string literal unescape bằng nội dung gốc.
    expected: list[tuple[str | None, str]] = []
    if table.comment is not None:
        expected.append((None, table.comment))
    for col in sorted((c for c in table.columns if c.comment is not None), key=lambda c: c.ordinal):
        expected.append((col.name, col.comment))  # type: ignore[arg-type]
    assert len(bundle.comments) == len(expected)
    for stmt, (col_name, text) in zip(bundle.comments, expected):
        toks = tokenize(stmt)
        assert toks[0].is_word("comment") and toks[1].is_word("on")
        _assert_identifier(toks[3], table.schema)
        assert toks[4].is_punct(".")
        _assert_identifier(toks[5], table.name)
        if col_name is None:
            assert toks[2].is_word("table") and len(toks) == 9
            rest = toks[6:]
        else:
            assert toks[2].is_word("column") and len(toks) == 11
            assert toks[6].is_punct(".")
            _assert_identifier(toks[7], col_name)
            rest = toks[8:]
        assert rest[0].is_word("is") and rest[2].is_punct(";")
        assert rest[1].kind == "STRING" and rest[1].value == text
