"""Property 2: Lint phát hiện đúng câu lệnh cấm (Req 16.5, 18.5).

Văn bản SQL ghép ngẫu nhiên từ câu lệnh được phép (``CREATE ... IF NOT EXISTS`` có tiền tố schema,
``COMMENT ON``, ``INSERT ... ON CONFLICT (...) DO NOTHING``, ``SELECT``) và câu lệnh cấm (từ khóa
cấm, ``START TRANSACTION``, ``CONCURRENTLY``, dollar-quote hoặc ``$`` lẻ, meta-command ``\\``), với
hoa/thường ngẫu nhiên, comment ``--``/``/* */`` lồng nhau, string literal và quoted identifier chứa
từ khóa cấm, ``$`` và ``\\`` chèn giữa mọi token. ``lint`` phải trả đúng một finding cho mỗi câu
lệnh cấm (ưu tiên ``PSQL_META`` > ``DOLLAR_QUOTE`` > ``FORBIDDEN_KEYWORD``, đúng dòng, đúng thứ tự)
và không finding nào khác. Khi văn bản kết thúc bằng cấu trúc không đóng, ``lint`` chỉ trả một
finding ``LEX_ERROR``.
"""

from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_warehouse.migrations import lint
from dwh_warehouse.sql_lexer import render_string_literal

# (văn bản, là vị trí finding mong đợi)
Frag = tuple[str, bool]

FILE_NAME = "007_lint_property.sql"

# ---------------------------------------------------------------------------
# Văn bản "bẫy": từ khóa cấm, dollar, meta-command, nháy, dấu chấm phẩy
# ---------------------------------------------------------------------------

_TRAP_PIECES = [
    "DROP TABLE dwh.t", "drop", "TRUNCATE", "Delete From", "BEGIN", "start transaction",
    "START TRANSACTION", "COMMIT", "rollback", "SAVEPOINT s", "release", "VACUUM", "copy",
    "CONCURRENTLY", "$$", "$1", "$tag$", "\\i other.sql", "\\", ";", "'", "''", '"', "--",
    "/*", "*/", "\n", "\r\n", "\t", " ", "Không xác định",
]

_trap_text = st.lists(
    st.one_of(st.sampled_from(_TRAP_PIECES), st.text(max_size=4)), max_size=5
).map("".join)

# Comment dòng: thân không có "\n", kết thúc bằng "\n" hoặc "\r\n".
_line_body = st.lists(
    st.one_of(
        st.sampled_from([p for p in _TRAP_PIECES if "\n" not in p]),
        st.text(alphabet=st.characters(exclude_characters="\n"), max_size=4),
    ),
    max_size=4,
).map("".join)
_line_comment = st.tuples(_line_body, st.sampled_from(["\n", "\r\n"])).map(lambda t: "--" + t[0] + t[1])

# Comment khối lồng nhau: phần chữ không có "/" và "*" để cấu trúc lồng chỉ do generator quyết định.
_block_text = st.lists(
    st.one_of(
        st.sampled_from([p for p in _TRAP_PIECES if "/" not in p and "*" not in p]),
        st.text(alphabet=st.characters(exclude_characters="/*"), max_size=4),
    ),
    max_size=3,
).map("".join)
_block_comment = st.recursive(
    _block_text.map(lambda t: "/*" + t + "*/"),
    lambda inner: st.tuples(_block_text, st.lists(inner, max_size=3), _block_text).map(
        lambda t: "/*" + t[0] + "".join(t[1]) + t[2] + "*/"
    ),
    max_leaves=5,
)

_whitespace = st.sampled_from([" ", "\t", "\n", "\r\n", "\f", "\v", "  \n\n", "\n \t"])

# Phân cách giữa hai token: luôn khác rỗng.
_separator = st.lists(
    st.one_of(_whitespace, _line_comment, _block_comment), min_size=1, max_size=3
).map("".join)


def _render_escape_string(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


_string_literal = st.one_of(
    _trap_text.map(render_string_literal),
    st.tuples(st.sampled_from(["E", "e"]), _trap_text.map(_render_escape_string)).map("".join),
)

_quoted_ident = st.one_of(
    st.sampled_from(['"drop"', '"BEGIN"', '"$$"', '"\\i"', '"a;b"', '"start transaction"']),
    st.text(min_size=1, max_size=6).map(lambda t: '"' + t.replace('"', '""') + '"'),
    _trap_text.filter(bool).map(lambda t: '"' + t.replace('"', '""') + '"'),
)

# Dollar-quote: thân không chứa "$" nên không chứa delimiter.
_dollar_body = st.lists(
    st.one_of(
        st.sampled_from([p for p in _TRAP_PIECES if "$" not in p]),
        st.text(alphabet=st.characters(exclude_characters="$"), max_size=4),
    ),
    max_size=4,
).map("".join)
_dollar_quoted = st.tuples(st.sampled_from(["$$", "$fn$", "$_1$", "$Body$"]), _dollar_body).map(
    lambda t: t[0] + t[1] + t[0]
)


@st.composite
def _cased(draw: st.DrawFn, word: str) -> str:
    """``word`` với hoa/thường ASCII ngẫu nhiên từng ký tự."""
    flags = draw(st.lists(st.booleans(), min_size=len(word), max_size=len(word)))
    return "".join(c.upper() if f else c.lower() for c, f in zip(word, flags))


# Từ không bị cấm dù chứa từ khóa cấm như một phần (identifier ``$`` bên trong thuộc identifier).
_SAFE_WORDS = [
    "t", "fact_trade", "dim_date", "member_key", "begin_date", "dropped_at", "commit_ts",
    "deleted$flag", "a$b", "starts", "transaction_id", "copy_no",
]

_safe_word = st.sampled_from(_SAFE_WORDS).flatmap(_cased)
_ident = st.one_of(_safe_word, _quoted_ident)
_schema = st.sampled_from(["dwh", "etl"]).flatmap(_cased)
_qname = st.tuples(_schema, _ident).map(lambda t: t[0] + "." + t[1])


def _kw(draw: st.DrawFn, *words: str) -> list[Frag]:
    return [(draw(_cased(w)), False) for w in words]


def _raw(*texts: str) -> list[Frag]:
    return [(t, False) for t in texts]


# ---------------------------------------------------------------------------
# Câu lệnh được phép: lint không được báo finding nào
# ---------------------------------------------------------------------------


@st.composite
def _allowed_statement(draw: st.DrawFn) -> list[Frag]:
    kind = draw(st.integers(0, 7))
    if kind == 0:
        return _kw(draw, "CREATE", "SCHEMA", "IF", "NOT", "EXISTS") + [(draw(_schema), False)]
    if kind == 1:
        frags = _kw(draw, "CREATE")
        if draw(st.booleans()):
            frags += _kw(draw, "UNLOGGED")
        frags += _kw(draw, "TABLE", "IF", "NOT", "EXISTS") + [(draw(_qname), False)] + _raw("(")
        frags += [(draw(_ident), False)] + _kw(draw, "bigint") + _raw(",")
        frags += [(draw(_ident), False)] + _kw(draw, "text", "DEFAULT") + [(draw(_string_literal), False)]
        frags += _raw(",") + _kw(draw, "CHECK") + _raw("(") + [(draw(_ident), False)]
        frags += _raw("<", ">") + [(draw(_string_literal), False)] + _raw(")")
        if draw(st.booleans()):
            frags += _raw(",") + [(draw(_ident), False)] + _kw(draw, "bigint", "REFERENCES")
            frags += [(draw(_qname), False)] + _raw("(") + [(draw(_ident), False)] + _raw(")")
        return frags + _raw(")")
    if kind == 2:
        frags = _kw(draw, "CREATE")
        if draw(st.booleans()):
            frags += _kw(draw, "UNIQUE")
        frags += _kw(draw, "INDEX", "IF", "NOT", "EXISTS") + [(draw(_ident), False)] + _kw(draw, "ON")
        if draw(st.booleans()):
            frags += _kw(draw, "ONLY")
        return frags + [(draw(_qname), False)] + _raw("(") + [(draw(_ident), False)] + _raw(")")
    if kind == 3:
        return _kw(draw, "COMMENT", "ON", "TABLE") + [(draw(_qname), False)] + _kw(draw, "IS") + [
            (draw(_string_literal), False)
        ]
    if kind == 4:
        column = draw(_qname) + "." + draw(_ident)
        return _kw(draw, "COMMENT", "ON", "COLUMN") + [(column, False)] + _kw(draw, "IS") + [
            (draw(_string_literal), False)
        ]
    if kind == 5:
        return _kw(draw, "COMMENT", "ON", "SCHEMA") + [(draw(_schema), False)] + _kw(draw, "IS") + [
            (draw(_string_literal), False)
        ]
    if kind == 6:
        frags = _kw(draw, "INSERT", "INTO") + [(draw(_qname), False)] + _raw("(")
        frags += [(draw(_ident), False)] + _raw(",") + [(draw(_ident), False)] + _raw(")")
        frags += _kw(draw, "VALUES") + _raw("(", "1", ",") + [(draw(_string_literal), False)] + _raw(")")
        frags += _kw(draw, "ON", "CONFLICT") + _raw("(") + [(draw(_ident), False)] + _raw(")")
        return frags + _kw(draw, "DO", "NOTHING")
    return _kw(draw, "SELECT") + [(draw(_quoted_ident), False)] + _raw(",") + [
        (draw(_string_literal), False)
    ] + _kw(draw, "FROM") + [(draw(_qname), False)]


# ---------------------------------------------------------------------------
# Câu lệnh cấm: (fragment, mã, detail) với đúng một fragment đánh dấu vị trí finding
# ---------------------------------------------------------------------------


@st.composite
def _keyword_statement(draw: st.DrawFn) -> tuple[list[Frag], str, str]:
    def mark(word: str) -> Frag:
        return (draw(_cased(word)), True)

    kind = draw(st.integers(0, 13))
    if kind == 0:
        frags = [mark("DROP")] + _kw(draw, "TABLE", "IF", "EXISTS") + [(draw(_qname), False)]
        if draw(st.booleans()):
            frags += _kw(draw, "CASCADE")
        return frags, "FORBIDDEN_KEYWORD", "DROP"
    if kind == 1:
        frags = [mark("TRUNCATE")] + (_kw(draw, "TABLE") if draw(st.booleans()) else [])
        return frags + [(draw(_qname), False)], "FORBIDDEN_KEYWORD", "TRUNCATE"
    if kind == 2:
        frags = [mark("DELETE")] + _kw(draw, "FROM") + [(draw(_qname), False)] + _kw(draw, "WHERE")
        frags += [(draw(_ident), False)] + _raw("=") + [(draw(_string_literal), False)]
        return frags, "FORBIDDEN_KEYWORD", "DELETE"
    if kind == 3:
        frags = [mark("BEGIN")] + (_kw(draw, "TRANSACTION") if draw(st.booleans()) else [])
        return frags, "FORBIDDEN_KEYWORD", "BEGIN"
    if kind == 4:
        frags = [mark("START")] + _kw(draw, "TRANSACTION")
        if draw(st.booleans()):
            frags += _kw(draw, "ISOLATION", "LEVEL", "SERIALIZABLE")
        return frags, "FORBIDDEN_KEYWORD", "START TRANSACTION"
    if kind == 5:
        return [mark("COMMIT")], "FORBIDDEN_KEYWORD", "COMMIT"
    if kind == 6:
        frags = [mark("ROLLBACK")]
        if draw(st.booleans()):
            frags += _kw(draw, "TO", "SAVEPOINT") + [(draw(_safe_word), False)]
        return frags, "FORBIDDEN_KEYWORD", "ROLLBACK"
    if kind == 7:
        return [mark("SAVEPOINT"), (draw(_safe_word), False)], "FORBIDDEN_KEYWORD", "SAVEPOINT"
    if kind == 8:
        return [mark("RELEASE")] + _kw(draw, "SAVEPOINT") + [(draw(_safe_word), False)], "FORBIDDEN_KEYWORD", "RELEASE"
    if kind == 9:
        return [mark("VACUUM"), (draw(_qname), False)], "FORBIDDEN_KEYWORD", "VACUUM"
    if kind == 10:
        frags = [mark("COPY"), (draw(_qname), False)] + _kw(draw, "FROM", "stdin")
        return frags, "FORBIDDEN_KEYWORD", "COPY"
    if kind == 11:
        frags = _kw(draw, "CREATE") + (_kw(draw, "UNIQUE") if draw(st.booleans()) else [])
        frags += _kw(draw, "INDEX") + [mark("CONCURRENTLY")] + _kw(draw, "IF", "NOT", "EXISTS")
        frags += [(draw(_ident), False)] + _kw(draw, "ON") + [(draw(_qname), False)]
        frags += _raw("(") + [(draw(_ident), False)] + _raw(")")
        return frags, "FORBIDDEN_KEYWORD", "CONCURRENTLY"
    if kind == 12:
        # Câu lệnh có nhiều từ khóa cấm: finding ở từ khóa đầu tiên.
        frags = [mark("BEGIN")] + _kw(draw, "ISOLATION", "LEVEL") + [(draw(_safe_word), False)]
        frags += _kw(draw, "COMMIT", "DROP")
        return frags, "FORBIDDEN_KEYWORD", "BEGIN"
    # Từ khóa cấm sau phần câu lệnh được phép (chuỗi chứa từ khóa đứng trước).
    frags = _kw(draw, "COMMENT", "ON", "TABLE") + [(draw(_qname), False)] + _kw(draw, "IS")
    frags += [(draw(_string_literal), False), mark("DELETE")]
    return frags, "FORBIDDEN_KEYWORD", "DELETE"


@st.composite
def _dollar_statement(draw: st.DrawFn) -> tuple[list[Frag], str, str]:
    kind = draw(st.integers(0, 5))
    lone = (draw(st.sampled_from(["$1", "$2", "$10"])), True)
    if kind == 0:
        return _kw(draw, "DO") + [(draw(_dollar_quoted), True)], "DOLLAR_QUOTE", "$"
    if kind == 1:
        return _kw(draw, "SELECT") + [lone], "DOLLAR_QUOTE", "$"
    if kind == 2:
        # DOLLAR_QUOTE được ưu tiên hơn FORBIDDEN_KEYWORD trong cùng câu lệnh.
        frags = _kw(draw, "DELETE", "FROM") + [(draw(_qname), False)] + _kw(draw, "WHERE")
        return frags + [(draw(_ident), False)] + _raw("=") + [lone], "DOLLAR_QUOTE", "$"
    if kind == 3:
        return _kw(draw, "COMMENT", "ON", "TABLE") + [(draw(_qname), False)] + _kw(draw, "IS") + [
            (draw(_dollar_quoted), True)
        ], "DOLLAR_QUOTE", "$"
    if kind == 4:
        frags = _kw(draw, "CREATE", "FUNCTION") + [(draw(_schema) + ".f", False)] + _raw("(", ")")
        frags += _kw(draw, "RETURNS", "int", "LANGUAGE", "sql", "AS") + [(draw(_dollar_quoted), True)]
        return frags, "DOLLAR_QUOTE", "$"
    # Câu lệnh được phép có ``$`` lẻ ở cuối: finding ở ``$`` đầu tiên.
    frags = _kw(draw, "INSERT", "INTO") + [(draw(_qname), False)] + _raw("(") + [(draw(_ident), False)]
    frags += _raw(")") + _kw(draw, "VALUES") + _raw("(") + [lone] + _raw(",") + [("$3", False)] + _raw(")")
    frags += _kw(draw, "ON", "CONFLICT") + _raw("(") + [(draw(_ident), False)] + _raw(")")
    return frags + _kw(draw, "DO", "NOTHING"), "DOLLAR_QUOTE", "$"


_meta_command = st.sampled_from(
    ["\\i other.sql", "\\set ON_ERROR_STOP on", "\\connect dwh", "\\echo DROP TABLE x; $$ 'open",
     "\\copy dwh.t from 'x.csv'", "\\", "\\gexec", "\\ir ./a.sql -- BEGIN"]
)

# Đuôi không đóng: (văn bản, mã SqlLexError).
_LEX_TAILS = [
    ("'chưa đóng DROP;\n", "UNTERMINATED_STRING"),
    ("E'mở \\' COMMIT", "UNTERMINATED_STRING"),
    ("/* mở /* lồng */ vẫn mở\nDROP", "UNTERMINATED_COMMENT"),
    ('"drop\n;', "UNTERMINATED_QUOTED_IDENTIFIER"),
    ("$body$ BEGIN; DROP TABLE x;", "UNTERMINATED_DOLLAR_QUOTE"),
]

_statement = st.one_of(
    _allowed_statement().map(lambda f: ("allowed", f, None, None)),
    _allowed_statement().map(lambda f: ("allowed", f, None, None)),
    _keyword_statement().map(lambda t: ("forbidden", t[0], t[1], t[2])),
    _dollar_statement().map(lambda t: ("forbidden", t[0], t[1], t[2])),
    _meta_command.map(lambda m: ("meta", [(m, True)], "PSQL_META", "\\")),
)


@st.composite
def sql_documents(draw: st.DrawFn) -> tuple[str, list[tuple[int, str, str]]]:
    """Trả (văn bản SQL, danh sách (dòng, mã, detail) finding mong đợi theo thứ tự)."""
    statements = draw(st.lists(_statement, max_size=8))
    parts: list[str] = []
    expected: list[tuple[int, str, str]] = []

    def line_now() -> int:
        return "".join(parts).count("\n") + 1

    if draw(st.booleans()):
        parts.append(draw(_separator))
    for index, (kind, frags, code, detail) in enumerate(statements):
        if kind == "meta":
            # Meta-command phủ tới hết dòng nên không có ``;`` phía sau.
            expected.append((line_now(), code, detail))
            parts.append(frags[0][0] + draw(st.sampled_from(["\n", "\r\n"])))
        else:
            for k, (text, is_marker) in enumerate(frags):
                if k > 0:
                    parts.append(draw(_separator))
                if is_marker:
                    expected.append((line_now(), code, detail))
                parts.append(text)
            if draw(st.booleans()):
                parts.append(draw(_separator))
            is_last = index == len(statements) - 1
            if not (is_last and draw(st.booleans())):
                parts.append(";" * draw(st.integers(1, 2)))
        if draw(st.booleans()):
            parts.append(draw(_separator))

    if draw(st.integers(0, 4)) == 0:
        tail, lex_code = draw(st.sampled_from(_LEX_TAILS))
        parts.append(" ")
        expected = [(line_now(), "LEX_ERROR", lex_code)]
        parts.append(tail)
    return "".join(parts), expected


# Feature: dwh-phase2-star-schema, Property 2: Lint phát hiện đúng câu lệnh cấm
@settings(max_examples=500, deadline=None)
@given(sql_documents())
def test_p02_lint_reports_exactly_forbidden_statements(doc: tuple[str, list[tuple[int, str, str]]]) -> None:
    """**Validates: Requirements 16.5, 18.5**"""
    sql, expected = doc
    findings = lint(FILE_NAME, sql)
    assert all(f.file == FILE_NAME for f in findings)
    assert [(f.line, f.code, f.detail) for f in findings] == expected
