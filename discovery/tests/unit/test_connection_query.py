"""Unit test cho ``ReadOnlySession.query`` nối với ``sql_catalog`` (task 7.2).

Không có kết nối DB thật: ``connect`` được inject; cursor giả dựng chuỗi SQL bằng
``sql_catalog.render_composable`` + ghép bind param kiểu pyformat như psycopg2.

**Validates: Requirements 3.3, 3.4**
"""

from __future__ import annotations

from typing import Any

import pytest
from psycopg2 import sql

from dwh_discovery import sql_catalog as cat
from dwh_discovery.connection import default_sql_source, open_readonly
from dwh_discovery.models import DbTarget
from dwh_discovery.sql_catalog import CatalogError
from dwh_discovery.sql_guard import GuardViolation, tokenize

SETTINGS = {
    "transaction_read_only": "on",
    "default_transaction_read_only": "on",
    "statement_timeout": "30s",
    "lock_timeout": "5s",
    "application_name": "dwh_phase1_discovery",
    "is_superuser": "off",
    "server_version": "16.6",
    "standard_conforming_strings": "on",
}


class RenderingCursor:
    def __init__(self, conn: "RenderingConnection") -> None:
        self._conn = conn
        self.description: Any = None
        self._rows: list[tuple] = []

    def mogrify(self, query: Any, vars: Any = None) -> bytes:
        text = cat.render_composable(query) if isinstance(query, sql.Composable) else str(query)
        if vars:
            text = text % {k: cat.quote_literal(v) for k, v in vars.items()}
        return text.encode("utf-8")

    def execute(self, query: Any, vars: Any = None) -> None:
        assert vars is None
        text = query.decode("utf-8") if isinstance(query, bytes) else str(query)
        self._conn.executed.append(text)
        low = text.strip().lower()
        if low.startswith("show "):
            param = low.split()[1].rstrip(";")
            self.description = [(param,)]
            self._rows = [(SETTINGS[param],)]
        elif low.startswith("select version()"):
            self.description = [("version",), ("db_name",), ("discovered_at",)]
            self._rows = [("PostgreSQL 16.6", "ccp", None)]
        else:
            self.description = [("n",)]
            self._rows = [(7,)]

    def fetchall(self) -> list[tuple]:
        return list(self._rows)

    def close(self) -> None:
        pass


class RenderingConnection:
    def __init__(self) -> None:
        self.executed: list[str] = []
        self.closed = 0

    def set_session(self, **kwargs: Any) -> None:
        pass

    def cursor(self) -> RenderingCursor:
        return RenderingCursor(self)

    def close(self) -> None:
        self.closed = 1


@pytest.fixture
def session_and_conn() -> tuple[Any, RenderingConnection]:
    conn = RenderingConnection()
    target = DbTarget(host="db.example.test", port=5432, dbname="ccp", user="reader", password="pw-x")
    session = open_readonly(target, connect=lambda **kw: conn)  # nguồn SQL mặc định: catalog thật
    conn.executed.clear()
    return session, conn


def test_default_sql_source_reads_catalog_files() -> None:
    shows = default_sql_source("Q00_session_checks")
    assert len(shows) == 8
    assert all(s.startswith("SHOW ") and not s.endswith(";") for s in shows)
    assert "SHOW standard_conforming_strings" in shows
    assert default_sql_source("Q10_exact_count") == ["SELECT count(*) AS n FROM {schema}.{table}"]


def test_query_composes_identifiers_and_records_timing(session_and_conn: Any) -> None:
    session, conn = session_and_conn
    rows = session.query("Q10_exact_count", idents={"schema": "fcom", "table": "orders"})
    assert rows == [{"n": 7}]
    assert conn.executed == ['SELECT count(*) AS n FROM "fcom"."orders"']
    assert session.timings[-1][0] == "Q10_exact_count"
    assert session.timings[-1][1] >= 0


def test_query_percent_in_identifier_with_bind_params(session_and_conn: Any) -> None:
    session, conn = session_and_conn
    weird = 'x%(limit)s"; drop'
    session.query(
        "Q14_distinct_values",
        params={"limit": 50},
        idents={"schema": "fcom", "table": "orders", "col": weird},
        fragments={"sample": cat.SAMPLE_NONE},
    )
    final = conn.executed[-1]
    qidents = [t.value for t in tokenize(final) if t.kind == "QIDENT"]
    assert qidents == [weird, "fcom", "orders", weird]
    assert final.rstrip().endswith("LIMIT 50")


def test_query_rejects_non_catalog_sample(session_and_conn: Any) -> None:
    session, conn = session_and_conn
    with pytest.raises(CatalogError):
        session.query(
            "Q11_column_profile",
            idents={"schema": "fcom", "table": "orders"},
            fragments={
                "exprs": cat.build_exprs([cat.non_null_count("a")]).fragment,
                "sample": sql.SQL("TABLESAMPLE BERNOULLI (50)"),
            },
        )
    assert conn.executed == []


def test_query_rejects_free_form_exprs_and_missing_placeholder(session_and_conn: Any) -> None:
    session, conn = session_and_conn
    with pytest.raises(CatalogError):
        session.query(
            "Q12_key_uniqueness",
            idents={"schema": "fcom", "table": "orders"},
            fragments={"exprs": sql.SQL("count(a) AS e1")},
        )
    with pytest.raises(CatalogError):
        session.query("Q10_exact_count", idents={"schema": "fcom"})
    with pytest.raises(CatalogError):
        session.query("Q01_relations")  # thiếu bind param schema
    assert conn.executed == []


def test_query_q11_exprs_pass_guard(session_and_conn: Any) -> None:
    session, conn = session_and_conn
    batch = cat.build_exprs([
        cat.non_null_count("price"), cat.distinct_count("price"),
        cat.min_text("price"), cat.max_text("price"),
    ])
    session.query(
        "Q11_column_profile",
        idents={"schema": "fcom", "table": "orders"},
        fragments={"exprs": batch.fragment, "sample": cat.SAMPLE_SYSTEM},
    )
    final = conn.executed[-1]
    assert 'AS "e1"' in final and 'AS "e4"' in final
    assert final.rstrip().endswith("TABLESAMPLE SYSTEM (1)")
    assert batch.aliases == ("e1", "e2", "e3", "e4")


def test_build_exprs_limits_and_templates() -> None:
    with pytest.raises(ValueError):
        cat.build_exprs([cat.non_null_count(f"c{i}") for i in range(cat.MAX_EXPRS_PER_STATEMENT + 1)])
    with pytest.raises(ValueError):
        cat.build_exprs([])
    with pytest.raises(ValueError):
        cat.distinct_tuple_count("a")
    batch = cat.build_exprs([cat.null_rows("a", "b"), cat.distinct_tuple_count("a", "b", "c")])
    text = cat.render_composable(batch.fragment)
    assert text == (
        'count(*) FILTER (WHERE "a" IS NULL OR "b" IS NULL) AS "e1", '
        'count(DISTINCT ("a", "b", "c")) FILTER (WHERE "a" IS NOT NULL AND "b" IS NOT NULL '
        'AND "c" IS NOT NULL) AS "e2"'
    )
    chunks = cat.chunk_exprs([cat.non_null_count(f"c{i}") for i in range(60)])
    assert [len(c) for c in chunks] == [25, 25, 10]


def test_render_preview_quotes_literals_like_psycopg2() -> None:
    text = "SELECT 1 FROM t WHERE a = %(s)s AND b = ANY(%(xs)s) AND c = %(n)s AND d = %(z)s"
    out = cat.render_preview(text, {"s": "o'k\\", "xs": ["a", "b"], "n": -3, "z": None})
    assert out == "SELECT 1 FROM t WHERE a = 'o''k\\' AND b = ANY(ARRAY['a','b']) AND c =  -3 AND d = NULL"
    assert cat.quote_literal([]) == "'{}'"
    assert cat.quote_ident('a"b') == '"a""b"'


def test_forbidden_statement_still_blocked_through_query(session_and_conn: Any) -> None:
    session, _conn = session_and_conn
    session._sql_source = lambda qid: ["DELETE FROM {table}"]  # nguồn SQL giả cố ý sai
    with pytest.raises(GuardViolation):
        session.query("QX", idents={"table": "orders"})
