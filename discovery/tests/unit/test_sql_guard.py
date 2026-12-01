"""Unit test ví dụ cho ``dwh_discovery.sql_guard`` (property test nằm ở P04, P05, P06)."""

from __future__ import annotations

import pytest

from dwh_discovery import sql_guard as g

ALLOWED = [
    "SHOW transaction_read_only;",
    "SHOW is_superuser",
    "SET default_transaction_read_only = on",
    "SET SESSION statement_timeout TO '30s'",
    "SET lock_timeout = 5000;",
    "SET application_name = 'dwh_phase1_discovery'",
    "SELECT version() AS version, current_database() AS db_name, now() AS discovered_at;",
    # Q05 rút gọn: array(...), unnest ... WITH ORDINALITY AS k(...), pg_catalog.<fn>(...)
    "SELECT c.relname, pg_catalog.pg_get_constraintdef(con.oid, true) AS definition,\n"
    "  array(SELECT a.attname FROM unnest(con.conkey) WITH ORDINALITY AS k(attnum, ord)\n"
    "        JOIN pg_catalog.pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = k.attnum\n"
    "        ORDER BY k.ord) AS columns\n"
    "FROM pg_catalog.pg_constraint con WHERE n.nspname = 'fcom' AND c.relname = ANY(ARRAY['a','b'])\n"
    "  AND con.contype IN ('p', 'f', 'u', 'c')",
    # Q12 với identifier quote chứa từ khóa cấm và ký tự đặc biệt
    'SELECT count(*) AS total, count(DISTINCT ("insert", "a""; --")) FILTER '
    '(WHERE "insert" IS NOT NULL AND "a""; --" IS NOT NULL) AS e1 FROM "fcom"."drop table"',
    'SELECT count(*) AS total, min("c")::text AS e1 FROM "s"."t" TABLESAMPLE SYSTEM (1)',
    "SELECT sum(greatest(c.reltuples, 0))::bigint FROM x WHERE i.inhparent = ANY(ARRAY[1,2]::oid[])",
    "SELECT 'pg_catalog.pg_class'::regclass, x::numeric(10, 2), -1, 1.5e3 /* a /* b */ c */ -- t",
    "WITH t AS (SELECT 1 AS n) SELECT n FROM t",
]

DENIED = [
    ("INSERT INTO t VALUES (1)", "FIRST_TOKEN_NOT_ALLOWED:INSERT"),
    ("SELECT 1; SELECT 2", "MULTIPLE_STATEMENTS"),
    ("SELECT 1;;", "MULTIPLE_STATEMENTS"),
    ("  -- chỉ comment", "EMPTY_STATEMENT"),
    ("SELECT * INTO t2 FROM t", "FORBIDDEN_KEYWORD:INTO"),
    ("SELECT * FROM t FOR UPDATE", "FORBIDDEN_KEYWORD:UPDATE"),
    ("WITH x AS (DELETE FROM t RETURNING *) SELECT 1", "FORBIDDEN_KEYWORD:DELETE"),
    ("select pg_sleep(10)", "FUNCTION_NOT_ALLOWED:PG_SLEEP"),
    ("SELECT set_config('default_transaction_read_only', 'off', false)",
     "FUNCTION_NOT_ALLOWED:SET_CONFIG"),
    ("SELECT public.count(1)", "FUNCTION_SCHEMA_NOT_ALLOWED"),
    ("SELECT pg_catalog.nextval('s')", "FUNCTION_NOT_ALLOWED:NEXTVAL"),
    ('SELECT "count"(1)', "QUOTED_IDENTIFIER_CALL"),
    ("SELECT $$x$$", "TOKENIZE_ERROR:DOLLAR_QUOTE"),
    ("SELECT 'abc", "TOKENIZE_ERROR:UNTERMINATED_STRING"),
    ("SELECT E'abc\\'", "TOKENIZE_ERROR:UNTERMINATED_STRING"),
    ("SELECT 1 /* /* */", "TOKENIZE_ERROR:UNTERMINATED_COMMENT"),
    ('SELECT "abc', "TOKENIZE_ERROR:UNTERMINATED_QUOTED_IDENTIFIER"),
    ("SELECT 1\x00", "TOKENIZE_ERROR:NUL_CHAR"),
    ("SELECT 1 @@ 2", "FORBIDDEN_OPERATOR:@@"),
    ("SELECT 1 #+ 2", "FORBIDDEN_OPERATOR:#+"),
    ("SET default_transaction_read_only = off", "SET_READ_ONLY_OFF_NOT_ALLOWED"),
    ("SET default_transaction_read_only TO 'on'", "SET_READ_ONLY_OFF_NOT_ALLOWED"),
    ("SET LOCAL statement_timeout = 0", "SET_PARAM_NOT_ALLOWED:LOCAL"),
    ("SET search_path = public", "SET_PARAM_NOT_ALLOWED:SEARCH_PATH"),
    ("SET ROLE postgres", "SET_PARAM_NOT_ALLOWED:ROLE"),
    ("SHOW transaction_read_only x", "SHOW_NOT_ALLOWED"),
    ("SHOW", "SHOW_NOT_ALLOWED"),
    ("(SELECT 1)", "FIRST_TOKEN_NOT_ALLOWED:PUNCT"),
]


@pytest.mark.parametrize("sql", ALLOWED)
def test_allowed(sql: str) -> None:
    assert g.check(sql) == g.GuardDecision(True, None)


@pytest.mark.parametrize(("sql", "reason"), DENIED)
def test_denied(sql: str, reason: str) -> None:
    assert g.check(sql) == g.GuardDecision(False, reason)


def test_tokenize_unescapes_strings_and_identifiers() -> None:
    toks = g.tokenize("SELECT 'it''s', E'a\\nb\\'', \"x\"\"y\", c::text -- end")
    assert [(t.kind, t.value) for t in toks] == [
        ("WORD", "SELECT"), ("STRING", "it's"), ("PUNCT", ","), ("STRING", "a\nb'"),
        ("PUNCT", ","), ("QIDENT", 'x"y'), ("PUNCT", ","), ("WORD", "c"),
        ("PUNCT", "::"), ("WORD", "text"),
    ]


def test_assert_allowed_raises_violation_with_reason() -> None:
    with pytest.raises(g.GuardViolation) as exc:
        g.assert_allowed("DROP TABLE t")
    assert exc.value.reason == "FIRST_TOKEN_NOT_ALLOWED:DROP"
    assert exc.value.sql == "DROP TABLE t"
