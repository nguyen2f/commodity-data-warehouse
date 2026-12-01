"""Unit test cho ``dwh_warehouse.sql_lexer`` (Req 16.5, 22.5)."""

from __future__ import annotations

import pytest

from dwh_warehouse.sql_lexer import (
    SqlLexError,
    render_string_literal,
    split_statements,
    string_literals,
    tokenize,
)


def kinds_values(sql: str) -> list[tuple[str, str]]:
    return [(t.kind, t.value) for t in tokenize(sql)]


def test_comments_are_skipped_including_nested_block_comments() -> None:
    sql = "CREATE /* a /* DROP */ still comment */ TABLE -- DELETE here\nx;"
    assert kinds_values(sql) == [
        ("WORD", "CREATE"), ("WORD", "TABLE"), ("WORD", "x"), ("SEMICOLON", ";"),
    ]


def test_line_comment_inside_block_and_block_inside_line_comment() -> None:
    assert kinds_values("/* -- */ a -- /* \n b") == [("WORD", "a"), ("WORD", "b")]


def test_standard_string_unescape_and_backslash_is_literal() -> None:
    toks = tokenize(r"SELECT 'it''s \n', 'DROP';")
    strings = [t for t in toks if t.kind == "STRING"]
    assert [s.value for s in strings] == ["it's \\n", "DROP"]
    assert strings[0].text == r"'it''s \n'"
    assert not any(t.is_word("drop") for t in toks)


def test_escape_string() -> None:
    toks = tokenize(r"e'a\'b\n\x41\101\u00e9' E'x''y'")
    assert [(t.kind, t.value) for t in toks] == [("STRING", "a'b\nAAé"), ("STRING", "x'y")]


def test_quoted_identifier() -> None:
    toks = tokenize('"Drop ""x""".col')
    assert toks[0].kind == "QUOTED_IDENT" and toks[0].value == 'Drop "x"'
    assert [t.kind for t in toks] == ["QUOTED_IDENT", "OTHER", "WORD"]


def test_dollar_quote_is_one_token_and_dollar_in_identifier_is_word() -> None:
    toks = tokenize("DO $body$ DROP TABLE x; $body$; SELECT a$b, $1, $$$$;")
    assert [(t.kind, t.value) for t in toks] == [
        ("WORD", "DO"), ("DOLLAR", " DROP TABLE x; "), ("SEMICOLON", ";"),
        ("WORD", "SELECT"), ("WORD", "a$b"), ("OTHER", ","), ("DOLLAR", ""), ("OTHER", "1"),
        ("OTHER", ","), ("DOLLAR", ""), ("SEMICOLON", ";"),
    ]
    assert toks[-2].text == "$$$$"


def test_backslash_meta_command_is_own_statement() -> None:
    sql = "CREATE TABLE a (x int)\n\\i other.sql; DROP\nSELECT 1;"
    stmts = split_statements(tokenize(sql))
    assert [[t.kind for t in s] for s in stmts] == [
        ["WORD", "WORD", "WORD", "OTHER", "WORD", "WORD", "OTHER"],
        ["BACKSLASH"],
        ["WORD", "OTHER"],
    ]
    assert stmts[1][0].value == "i other.sql; DROP"
    assert stmts[1][0].line == 2


def test_split_statements_drops_empty_statements() -> None:
    stmts = split_statements(tokenize(";; CREATE SCHEMA IF NOT EXISTS dwh ;\n; COMMENT ON x IS 'a;b';"))
    assert [[t.value for t in s] for s in stmts] == [
        ["CREATE", "SCHEMA", "IF", "NOT", "EXISTS", "dwh"],
        ["COMMENT", "ON", "x", "IS", "a;b"],
    ]


def test_line_numbers() -> None:
    sql = "/* c\n c */ a\r\n'multi\nline' b\n\n  c"
    assert [(t.value, t.line) for t in tokenize(sql)] == [("a", 2), ("multi\nline", 3), ("b", 4), ("c", 6)]


def test_string_literals_skip_comments_and_identifiers() -> None:
    sql = "-- 'B'\nINSERT INTO dwh.t (\"S\") VALUES ('B', /* 'x' */ E'S', $q$Z$q$)"
    assert string_literals(sql) == [(2, "B"), (2, "S"), (2, "Z")]


def test_render_round_trip_examples() -> None:
    values = ["", "'", "''", "-- x", "/* y", ";", "a\nb", "Không xác định", "\\"]
    sql = "\n/* c */ ".join(render_string_literal(v) for v in values)
    assert [v for _, v in string_literals(sql)] == values
    assert render_string_literal("it's") == "'it''s'"


@pytest.mark.parametrize(
    ("sql", "code"),
    [
        ("SELECT 'abc", "UNTERMINATED_STRING"),
        ("SELECT E'abc\\'", "UNTERMINATED_STRING"),
        ("a /* b /* c */", "UNTERMINATED_COMMENT"),
        ('SELECT "abc', "UNTERMINATED_QUOTED_IDENTIFIER"),
        ('SELECT ""', "EMPTY_QUOTED_IDENTIFIER"),
        ("DO $x$ body $y$", "UNTERMINATED_DOLLAR_QUOTE"),
        ("SELECT E'\\u12'", "INVALID_UNICODE_ESCAPE"),
    ],
)
def test_lex_errors(sql: str, code: str) -> None:
    with pytest.raises(SqlLexError) as exc_info:
        tokenize(sql)
    assert exc_info.value.code == code


def test_lex_error_reports_start_line() -> None:
    with pytest.raises(SqlLexError) as exc_info:
        tokenize("a\nb\n'open\n\n")
    assert exc_info.value.line == 3
