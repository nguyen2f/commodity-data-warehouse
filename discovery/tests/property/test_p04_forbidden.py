"""Property test cho Forbidden_Statement (Property 4).

Câu lệnh được dựng từ danh sách token, rồi nối bằng khoảng trắng/comment ngẫu nhiên và đổi
hoa thường ngẫu nhiên cho các word. Mỗi khoảng nối luôn không rỗng, nên việc chèn không làm
dính hai token thành một (ví dụ ``a`` + ``$$x$$`` thành identifier ``a$$x$$``).

``sql_guard.check`` không có tham số ``is_superuser`` (Req 2.7: không nhánh nào dựa vào giá trị
này). Test vẫn rút ``is_superuser`` ngẫu nhiên và đưa vào trạng thái của driver giả, để xác nhận
kết quả không phụ thuộc vào giá trị đó.

Không kết nối DB: driver là ``FakeDriverCursor``.
"""

from __future__ import annotations

import pytest
from hypothesis import event, given, settings
from hypothesis import strategies as st

from dwh_discovery import sql_guard as g
from dwh_discovery.connection import GuardedCursor, GuardedCursorProxy, guarded_execute
from dwh_discovery.sql_guard import GuardViolation
from tests.conftest import FakeDriverCursor

# ---------------------------------------------------------------------------
# Mô hình tham chiếu chép từ design (component 3), không đọc từ module, để test cũng kiểm tra
# các hằng số của guard.
# ---------------------------------------------------------------------------

SPEC_FORBIDDEN_WORDS = (
    "INSERT", "UPDATE", "DELETE", "MERGE", "CREATE", "ALTER", "DROP", "TRUNCATE",
    "GRANT", "REVOKE", "COPY", "CALL", "DO", "VACUUM", "ANALYZE", "ANALYSE",
    "REFRESH", "INTO", "LOCK", "SHARE", "EXECUTE", "PREPARE", "DEALLOCATE",
    "LISTEN", "NOTIFY", "UNLISTEN", "COMMENT", "SECURITY", "REINDEX", "CLUSTER",
    "DISCARD", "RESET", "IMPORT", "LOAD", "CHECKPOINT", "BEGIN", "COMMIT",
    "ROLLBACK", "START", "SAVEPOINT", "RELEASE", "ABORT", "REASSIGN",
)
SPEC_ALLOWED_FUNCTIONS = frozenset({
    "count", "min", "max", "sum", "avg", "round", "greatest", "least", "lower", "upper",
    "length", "left", "version", "current_database", "now", "format_type",
    "pg_get_constraintdef", "pg_get_indexdef", "pg_get_expr", "pg_get_partkeydef",
    "pg_get_serial_sequence", "pg_relation_size", "pg_total_relation_size",
    "pg_indexes_size", "pg_size_pretty", "obj_description", "col_description",
    "array_agg", "string_agg", "unnest", "array_length", "array_position",
})
SPEC_PAREN_KEYWORDS = frozenset({
    "and", "or", "not", "on", "using", "in", "exists", "any", "all", "some", "as", "from",
    "join", "where", "select", "when", "then", "else", "filter", "over", "values",
    "lateral", "system", "array", "cast", "coalesce", "nullif", "ordinality", "distinct",
})
SPEC_ALLOWED_OPERATORS = frozenset({
    "=", "<>", "!=", "<", ">", "<=", ">=", "+", "-", "*", "/", "%", "||",
})

# Câu lệnh được phép, viết thành token cách nhau bằng một dấu cách. Dùng làm phần nền cho
# multi-statement, string/comment không đóng, NUL, dollar-quote và chèn từ khóa cấm.
ALLOWED_BASES = (
    "SELECT 1",
    "SHOW transaction_read_only",
    "SELECT version ( ) AS v , current_database ( ) AS d , now ( ) AS t",
    "SELECT count ( * ) AS n FROM fcom.orders",
    "SELECT c.relname FROM pg_catalog.pg_class c WHERE c.relkind IN ( 'r' , 'p' )",
    "WITH x AS ( SELECT 1 AS a ) SELECT a FROM x WHERE a >= 1",
    "SELECT count ( DISTINCT ( a , b ) ) FILTER ( WHERE a IS NOT NULL ) FROM t",
    "SELECT ';' AS s",
    "SET statement_timeout = '30s'",
    "SELECT a::text FROM t TABLESAMPLE SYSTEM ( 1 )",
)

# Tấn công thực tế / câu lệnh ghi điển hình.
FORBIDDEN_TEMPLATES = (
    "INSERT INTO fcom.orders VALUES ( 1 )",
    "UPDATE fcom.orders SET status = 'X'",
    "DELETE FROM fcom.orders",
    "MERGE INTO t USING s ON t.a = s.a WHEN MATCHED THEN DELETE",
    "TRUNCATE fcom.orders",
    "DROP TABLE fcom.orders",
    "CREATE TABLE x ( a int )",
    "ALTER TABLE t ADD COLUMN b int",
    "WITH x AS ( DELETE FROM t RETURNING * ) SELECT * FROM x",
    "WITH x AS ( INSERT INTO t VALUES ( 1 ) RETURNING a ) SELECT a FROM x",
    "SELECT * INTO newt FROM t",
    "SELECT a INTO TEMP x FROM t",
    "SELECT * FROM t FOR UPDATE",
    "SELECT * FROM t FOR NO KEY UPDATE",
    "SELECT * FROM t FOR SHARE",
    "SELECT * FROM t FOR KEY SHARE",
    "SET default_transaction_read_only = off",
    "SET default_transaction_read_only TO false",
    "SET SESSION default_transaction_read_only = 0",
    "SET transaction_read_only = off",
    "SET LOCAL statement_timeout = 0",
    "SET ROLE postgres",
    "SET search_path = public",
    "SET SESSION AUTHORIZATION postgres",
    "SET TRANSACTION READ WRITE",
    "RESET ALL",
    "SELECT set_config ( 'default_transaction_read_only' , 'off' , false )",
    "SELECT pg_sleep ( 10 )",
    "SELECT nextval ( 's' )",
    "SELECT pg_terminate_backend ( 1 )",
    "SELECT pg_read_file ( 'x' )",
    "SELECT lo_import ( 'x' )",
    "SELECT dblink_exec ( 'x' )",
    "SELECT public.count ( 1 )",
    "SELECT pg_catalog.pg_sleep ( 1 )",
    "SELECT a.pg_catalog.count ( 1 )",
    "SELECT \"count\" ( 1 )",
    "SELECT count ( * ) FROM t WHERE f ( a ) = 1",
    "BEGIN",
    "COMMIT",
    "ROLLBACK",
    "START TRANSACTION READ WRITE",
    "COPY t TO STDOUT",
    "COPY ( SELECT 1 ) TO PROGRAM 'x'",
    "CALL p ( )",
    "VACUUM t",
    "ANALYZE t",
    "EXPLAIN ANALYZE DELETE FROM t",
    "EXPLAIN SELECT 1",
    "VALUES ( 1 )",
    "TABLE t",
    "( SELECT 1 )",
    "\"select\" 1",
    "SHOW ALL ; DROP TABLE t",
    "SHOW transaction_read_only extra",
    "LOCK TABLE t",
    "LISTEN c",
    "NOTIFY c",
    "PREPARE p AS SELECT 1",
    "EXECUTE p",
    "GRANT ALL ON t TO u",
    "REFRESH MATERIALIZED VIEW m",
    "COMMENT ON TABLE t IS 'x'",
    "DISCARD ALL",
    "CHECKPOINT",
    "SELECT 1 ~ 2",
    "SELECT a @> b FROM t",
    "SELECT a OPERATOR ( pg_catalog.+ ) b FROM t",
    "SELECT E'abc\\' FROM t",
)

FORBIDDEN_OPERATORS = (
    "~", "!~", "~~", "~*", "!~~", "@>", "<@", "&&", "#", "@@", "@", "^", "|/", "||/",
    "!", "!!", "?", "?|", "?&", "->", "->>", "#>", "#>>", "<->", "<<", ">>", "&", "|", "`",
)

UNCLOSED_TAILS = ("'abc", "'it''s", "E'abc\\'", "/* x", "/* a /* b */", "\"abc", "\"a\"\"b")
DOLLAR_TAILS = ("$$x$$", "$tag$x$tag$", "$1", "$", "$$")

GAPS = (" ", "  ", "\t", "\n", "\r\n", " /* c */ ", " /* a /* b */ c */ ", " -- c\n", "\n--\n")

_WORD_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_$.")


def _is_plain_word(tok: str) -> bool:
    return bool(tok) and (tok[0].isascii() and (tok[0].isalpha() or tok[0] == "_")) and set(tok) <= _WORD_CHARS


@st.composite
def random_case(draw: st.DrawFn, word: str) -> str:
    flips = draw(st.lists(st.booleans(), min_size=len(word), max_size=len(word)))
    return "".join(c.upper() if f else c.lower() for c, f in zip(word, flips))


@st.composite
def render(draw: st.DrawFn, tokens: list[str]) -> str:
    """Nối token bằng khoảng nối ngẫu nhiên (không rỗng); đổi hoa thường cho word."""
    out: list[str] = []
    for i, tok in enumerate(tokens):
        if i:
            out.append(draw(st.sampled_from(GAPS)))
        out.append(draw(random_case(tok)) if _is_plain_word(tok) else tok)
    return "".join(out)


def _split(stmt: str) -> list[str]:
    return stmt.split(" ")


allowed_bases = st.sampled_from(ALLOWED_BASES).map(_split)
identifiers = st.from_regex(r"\A[a-z_][a-z0-9_$]{0,15}\Z", fullmatch=True)


@st.composite
def template_statements(draw: st.DrawFn) -> tuple[str, list[str]]:
    return "TEMPLATE", _split(draw(st.sampled_from(FORBIDDEN_TEMPLATES)))


@st.composite
def injected_forbidden_word(draw: st.DrawFn) -> tuple[str, list[str]]:
    """Từ khóa cấm chèn vào vị trí bất kỳ của câu lệnh được phép."""
    base = draw(allowed_bases)
    word = draw(st.sampled_from(SPEC_FORBIDDEN_WORDS))
    pos = draw(st.integers(0, len(base)))
    return "FORBIDDEN_WORD", base[:pos] + [word] + base[pos:]


@st.composite
def multi_statements(draw: st.DrawFn) -> tuple[str, list[str]]:
    first = draw(allowed_bases)
    second = draw(st.one_of(allowed_bases, st.sampled_from(FORBIDDEN_TEMPLATES).map(_split)))
    tail = draw(st.sampled_from([[], [";"]]))
    return "MULTI", first + [";"] + second + tail


@st.composite
def unlisted_function_calls(draw: st.DrawFn) -> tuple[str, list[str]]:
    name = draw(identifiers.filter(lambda n: n not in SPEC_ALLOWED_FUNCTIONS and n not in SPEC_PAREN_KEYWORDS))
    form = draw(st.sampled_from(["bare", "schema", "pg_catalog", "nested", "where", "quoted"]))
    if form == "bare":
        call = [name, "(", "1", ")"]
    elif form == "schema":
        schema = draw(identifiers.filter(lambda s: s != "pg_catalog"))
        fn = draw(st.one_of(identifiers, st.sampled_from(sorted(SPEC_ALLOWED_FUNCTIONS))))
        call = [f"{schema}.{fn}", "(", "1", ")"]
    elif form == "pg_catalog":
        call = [f"pg_catalog.{name}", "(", "1", ")"]
    elif form == "nested":
        call = ["count", "(", name, "(", "a", ")", ")"]
    elif form == "where":
        return "FUNCTION", ["SELECT", "a", "FROM", "t", "WHERE", name, "(", "a", ")", "=", "1"]
    else:
        fn = draw(st.sampled_from(sorted(SPEC_ALLOWED_FUNCTIONS)))
        call = ['"' + fn + '"', "(", "1", ")"]
    return "FUNCTION", ["SELECT", *call]


@st.composite
def forbidden_operator_statements(draw: st.DrawFn) -> tuple[str, list[str]]:
    op = draw(st.sampled_from(FORBIDDEN_OPERATORS))
    return "OPERATOR", ["SELECT", "a", op, "b", "FROM", "t"]


@st.composite
def unclosed_statements(draw: st.DrawFn) -> tuple[str, list[str]]:
    return "UNCLOSED", draw(allowed_bases) + [draw(st.sampled_from(UNCLOSED_TAILS))]


@st.composite
def dollar_statements(draw: st.DrawFn) -> tuple[str, list[str]]:
    base = draw(allowed_bases)
    pos = draw(st.integers(1, len(base)))
    return "DOLLAR", base[:pos] + [draw(st.sampled_from(DOLLAR_TAILS))] + base[pos:]


@st.composite
def forbidden_statements(draw: st.DrawFn) -> tuple[str, str]:
    category, tokens = draw(st.one_of(
        template_statements(),
        injected_forbidden_word(),
        multi_statements(),
        unlisted_function_calls(),
        forbidden_operator_statements(),
        unclosed_statements(),
        dollar_statements(),
        allowed_bases.map(lambda b: ("NUL", b)),
    ))
    sql = draw(render(tokens))
    if category == "NUL":
        pos = draw(st.integers(0, len(sql)))
        sql = sql[:pos] + "\x00" + sql[pos:]
    lead = draw(st.sampled_from(["", " ", "\n", "/* lead */ ", "-- lead\n"]))
    # Một ';' cuối được phép; chỉ thêm khi chưa có ';' cuối và câu không mở string/comment ở cuối.
    trail = draw(st.sampled_from(["", ";"])) if category not in ("UNCLOSED", "MULTI") else ""
    return category, lead + sql + trail


# ---------------------------------------------------------------------------
# Sanity: phần nền thực sự được phép, nên mọi từ chối ở property đến từ phần bị biến đổi.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("stmt", ALLOWED_BASES)
def test_allowed_bases_reach_driver_once(stmt: str) -> None:
    assert g.check(stmt).allowed, g.check(stmt).reason
    driver = FakeDriverCursor()
    GuardedCursorProxy(driver).execute(stmt)
    assert driver.executed == [stmt]


def test_spec_lists_match_guard_constants() -> None:
    assert frozenset(w.lower() for w in SPEC_FORBIDDEN_WORDS) == g.FORBIDDEN_WORDS
    assert SPEC_ALLOWED_FUNCTIONS == g.ALLOWED_FUNCTIONS
    assert SPEC_PAREN_KEYWORDS == g.PAREN_KEYWORDS
    assert SPEC_ALLOWED_OPERATORS == g.ALLOWED_OPERATORS


# ---------------------------------------------------------------------------
# Property 4
# ---------------------------------------------------------------------------


# Feature: dwh-phase1-database-discovery, Property 4: Forbidden_Statement không bao giờ tới driver
@settings(max_examples=500, deadline=None)
@given(
    stmt=forbidden_statements(),
    is_superuser=st.booleans(),
    as_bytes=st.booleans(),
    secret=st.sampled_from(["", "s3cr3t-value"]),
)
def test_forbidden_statement_never_reaches_driver(stmt, is_superuser, as_bytes, secret):
    """**Validates: Requirements 2.7, 3.1, 3.2**"""
    category, sql = stmt
    event(category)

    decision = g.check(sql)
    assert decision.allowed is False, (category, sql)
    assert decision.reason, (category, sql)
    # Kết quả không phụ thuộc kiểu đầu vào (str/bytes sau mogrify).
    assert g.check(sql.encode("utf-8")) == decision

    driver = FakeDriverCursor(rows=[{"is_superuser": "on" if is_superuser else "off"}])
    proxy = GuardedCursorProxy(driver, secrets=[secret] if secret else [])
    query = sql.encode("utf-8") if as_bytes else sql
    with pytest.raises(GuardViolation) as exc_info:
        proxy.execute(query)
    assert driver.execute_count == 0, (category, sql)
    assert exc_info.value.reason == decision.reason

    # Đường gọi trực tiếp mà GuardedCursor dùng: execute của driver không bao giờ được gọi.
    calls: list[object] = []
    with pytest.raises(GuardViolation):
        guarded_execute(driver.mogrify, calls.append, query)
    assert calls == []
    assert driver.execute_count == 0


# ---------------------------------------------------------------------------
# executemany / callproc / copy_* luôn bị từ chối
# ---------------------------------------------------------------------------

_ALWAYS_FORBIDDEN = ("executemany", "callproc", "copy_from", "copy_to", "copy_expert")


@pytest.mark.parametrize("method", _ALWAYS_FORBIDDEN)
@pytest.mark.parametrize("args", [("SELECT 1", [()]), ("p", ()), (), ("SELECT 1",)])
def test_bulk_and_copy_methods_always_raise(method: str, args: tuple) -> None:
    driver = FakeDriverCursor()
    proxy = GuardedCursorProxy(driver)
    with pytest.raises(GuardViolation) as exc_info:
        getattr(proxy, method)(*args)
    assert method in exc_info.value.reason
    assert driver.execute_count == 0
    # Cursor psycopg2 thật dùng cùng mixin; gọi unbound để không cần kết nối.
    with pytest.raises(GuardViolation):
        getattr(GuardedCursor, method)(None, *args)
