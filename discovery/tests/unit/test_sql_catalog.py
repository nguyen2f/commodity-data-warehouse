"""Lint cho file SQL thật trong ``discovery/sql/`` (Req 3.4, 3.5; design component 5).

- Mọi qid của catalog có đúng một file, header ``-- qid:`` khớp tên file và có ``-- purpose:``.
- Mọi câu lệnh, sau khi ghép identifier/fragment/bind param mẫu, được ``sql_guard`` chấp nhận.
- String literal trong phần SQL chỉ thuộc ``ALLOWED_SQL_LITERALS``.
- Không có địa chỉ IP, connection URI, mẫu password/tham số kết nối libpq, tên schema khảo sát
  hay tên bảng nghiệp vụ (Core_Tables, Related_Tables, ``allcode``) trong phần SQL.

Regex IP/URI/password được ghép lúc chạy để chính file test này không chứa mẫu đó.
Tên bảng nghiệp vụ chỉ được kiểm trên token SQL (word/quoted identifier ngoài comment và
placeholder); tên file, header và tên placeholder (ví dụ ``{allcode_table}``) không bị tính.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from dwh_discovery import sql_catalog as cat
from dwh_discovery.sql_guard import check, tokenize

SQL_DIR = cat.SQL_DIR

# qid (tên file không đuôi) theo design component 5 và task 7.1.
EXPECTED_QIDS = frozenset({
    "Q00_session_checks", "Q00_version", "Q01_relations", "Q02_columns", "Q02D_attributes",
    "Q03_comments", "Q04_table_stats", "Q04P_partition_rollup", "Q05_constraints",
    "Q06_indexes", "Q07_sequences", "Q08_find_other_schemas", "Q09_pg_stats",
    "Q10_exact_count", "Q11_column_profile", "Q12_key_uniqueness", "Q13_orphan",
    "Q14_distinct_values", "Q15_find_allcode", "Q16_allcode_columns", "Q17_allcode_names",
    "Q18_allcode_values",
})
MULTI_STATEMENT_QIDS = frozenset({"Q00_session_checks"})

# Tên bảng nghiệp vụ theo design (component 6) + bảng mã; hợp với collectors nếu đã có.
_CORE = ("orders", "ordershist", "matchorders", "commodity", "instruments", "members",
         "fcm_members", "accounts")
_RELATED = ("pnl_position", "cash_trans")


def _business_table_names() -> frozenset[str]:
    names = set(_CORE) | set(_RELATED) | {"allcode"}
    try:  # collectors có thể chưa tồn tại khi chạy test này
        from dwh_discovery import collectors
    except Exception:  # noqa: BLE001 - danh sách cục bộ ở trên là đủ
        return frozenset(names)
    for attr in ("CORE_TABLES", "RELATED_TABLES"):
        names |= {str(n).lower() for n in getattr(collectors, attr, ())}
    return frozenset(names)


BUSINESS_TABLES = _business_table_names()
# Schema khảo sát luôn đi qua bind param/placeholder, không viết cứng.
FORBIDDEN_SCHEMA_WORDS = frozenset({"fc" + "om"})

# Giá trị mẫu cho bind param theo tên; tên mới trong catalog phải được bổ sung ở đây.
SAMPLE_PARAMS = {
    "schema": "sample_schema",
    "tables": ["t_a", "t_b"],
    "relids": [101, 202],
    "name": "t_a",
    "limit": 50,
    "names": ["CODE_A", "CODE_B"],
}
SAMPLE_IDENTS = {
    "schema": "sample_schema", "table": "t_a", "col": "c_1",
    "cschema": "s_child", "ctable": "t_child", "ccol": "c_child",
    "pschema": "s_parent", "ptable": "t_parent", "pcol": "c_parent",
    "allcode_table": "code_table", "cdtype": "c_type", "cdname": "c_name", "cdval": "c_val",
}

# Mẫu ghép lúc chạy (không có literal IP/URI/password trong mã nguồn test).
_DOT = re.escape(".")
_OCTET = r"\d{1,3}"
IPV4_RE = re.compile(r"(?<![\d.])" + _DOT.join([_OCTET] * 4) + r"(?![\d])")
URI_RE = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*" + ":" + "//")
PASSWORD_RE = re.compile(r"(?i)\b(" + "|".join(["pass" + "word", "pass" + "wd", "p" + "wd"]) + r")\b")
LIBPQ_KV_RE = re.compile(
    r"(?i)\b(" + "|".join(["host", "hostaddr", "port", "user", "dbname", "sslmode"]) + r")\s*="
)
_PLACEHOLDER_RE = re.compile(r"\{(\w+)\}")
_BIND_RE = re.compile(r"%\((\w+)\)s")


def _sql_files() -> list[Path]:
    return sorted(SQL_DIR.glob("*.sql"))


def _catalog() -> dict[str, cat.CatalogEntry]:
    return cat.load_catalog(SQL_DIR)


def _sql_tokens(path: Path):
    """Token SQL của file (comment bị bỏ); placeholder/bind param được thay bằng token trung tính."""
    text = path.read_text(encoding="utf-8")
    text = _PLACEHOLDER_RE.sub("ph_x", text)
    text = _BIND_RE.sub("0", text)
    return tokenize(text)


def _call_variants(e: cat.CatalogEntry) -> list[tuple[dict, dict, dict]]:
    missing = e.bind_params - set(SAMPLE_PARAMS)
    assert not missing, f"{e.qid}: thiếu giá trị mẫu cho bind param {sorted(missing)}"
    params = {k: SAMPLE_PARAMS[k] for k in e.bind_params}
    idents = {k: SAMPLE_IDENTS[k] for k in e.placeholders & cat.IDENT_PLACEHOLDERS}
    base: dict = {}
    if "exprs" in e.placeholders:
        base["exprs"] = cat.build_exprs([
            cat.non_null_count("c_1"), cat.distinct_count("c_1"),
            cat.min_text("c_1"), cat.max_text("c_1"),
            cat.null_rows("c_1", "c_2"), cat.null_rows("c_1", "c_2", "c_3"),
            cat.distinct_tuple_count("c_1", "c_2"), cat.distinct_tuple_count("c_1", "c_2", "c_3"),
        ]).fragment
    if "cols" in e.placeholders:
        base["cols"] = cat.column_list(["c_type", "c_name", "c_val"])
    if "sample" in e.placeholders:
        return [(params, idents, {**base, "sample": s}) for s in cat.SAMPLE_FRAGMENTS]
    return [(params, idents, base)]


# ---------------------------------------------------------------------------
# Req 3.4: mọi qid có file
# ---------------------------------------------------------------------------


def test_every_expected_qid_has_exactly_one_file():
    stems = [p.stem for p in _sql_files()]
    assert len(stems) == len(set(stems))
    assert set(stems) == EXPECTED_QIDS
    assert set(cat.qids(SQL_DIR)) == EXPECTED_QIDS


def test_headers_and_statement_counts():
    for qid, e in _catalog().items():
        assert e.qid == e.path.stem == qid
        assert e.purpose.strip(), qid
        if qid in MULTI_STATEMENT_QIDS:
            assert len(e.statements) > 1, qid
            assert all(s.upper().startswith("SHOW ") for s in e.statements), qid
        else:
            assert len(e.statements) == 1, qid


def test_session_checks_start_with_transaction_read_only():
    first = _catalog()["Q00_session_checks"].statements[0]
    assert first.split() == ["SHOW", "transaction_read_only"]


# ---------------------------------------------------------------------------
# Req 3.4: mọi câu qua guard với identifier mẫu
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("qid", sorted(EXPECTED_QIDS))
def test_every_statement_passes_guard_with_sample_identifiers(qid):
    e = _catalog()[qid]
    for stmt in e.statements:
        for params, idents, fragments in _call_variants(e):
            rendered = cat.render_preview(stmt, params, idents, fragments)
            decision = check(rendered)
            assert decision.allowed, f"{qid}: guard từ chối ({decision.reason})"


def test_exprs_queries_pass_guard_at_max_batch_size():
    exprs = [cat.distinct_count(f"c_{i}") for i in range(cat.MAX_EXPRS_PER_STATEMENT)]
    fragment = cat.build_exprs(exprs).fragment
    for qid in ("Q11_column_profile", "Q12_key_uniqueness"):
        e = _catalog()[qid]
        fragments = {"exprs": fragment}
        if "sample" in e.placeholders:
            fragments["sample"] = cat.SAMPLE_SYSTEM
        idents = {k: SAMPLE_IDENTS[k] for k in e.placeholders & cat.IDENT_PLACEHOLDERS}
        rendered = cat.render_preview(e.statements[0], None, idents, fragments)
        assert check(rendered).allowed, qid


def test_q12_never_uses_tablesample():
    e = _catalog()["Q12_key_uniqueness"]
    assert "sample" not in e.placeholders
    assert "TABLESAMPLE" not in e.statements[0].upper()


# ---------------------------------------------------------------------------
# Req 3.5: nội dung file
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", _sql_files(), ids=lambda p: p.stem)
def test_only_allowed_string_literals(path):
    literals = {t.value for t in _sql_tokens(path) if t.kind == "STRING"}
    extra = literals - cat.ALLOWED_SQL_LITERALS
    assert not extra, f"{path.name}: literal ngoài ALLOWED_SQL_LITERALS ({len(extra)} giá trị)"


@pytest.mark.parametrize("path", _sql_files(), ids=lambda p: p.stem)
def test_no_ip_uri_or_connection_secrets(path):
    text = path.read_text(encoding="utf-8")
    for name, rx in (("IP", IPV4_RE), ("URI", URI_RE), ("PASSWORD", PASSWORD_RE),
                     ("LIBPQ_PARAM", LIBPQ_KV_RE)):
        lines = [i for i, line in enumerate(text.splitlines(), 1) if rx.search(line)]
        assert not lines, f"{path.name}: mẫu {name} tại dòng {lines}"


@pytest.mark.parametrize("path", _sql_files(), ids=lambda p: p.stem)
def test_no_business_table_or_schema_names_in_sql_body(path):
    hits = sorted({
        t.value for t in _sql_tokens(path)
        if t.kind in ("WORD", "QIDENT")
        and (t.folded if t.kind == "WORD" else t.value.lower()) in BUSINESS_TABLES | FORBIDDEN_SCHEMA_WORDS
    })
    assert not hits, f"{path.name}: tên bảng/schema viết cứng {hits}"


def test_no_env_values_in_sql_files():
    """Giá trị host/user/password trong ``.env`` cục bộ (nếu có) không xuất hiện trong file SQL."""
    env_path = SQL_DIR.parent.parent / ".env"
    if not env_path.is_file():
        pytest.skip("không có .env cục bộ")
    from dwh_discovery.config import parse_env_file

    env = parse_env_file(env_path.read_text(encoding="utf-8"))
    checked = {
        k: v for k, v in env.items()
        if k.endswith(("_HOST", "_USER", "_PASSWORD")) and v and len(v) >= 4 and not v.startswith("<")
    }
    for path in _sql_files():
        text = path.read_text(encoding="utf-8")
        leaked = sorted(k for k, v in checked.items() if v in text)
        assert not leaked, f"{path.name}: chứa giá trị của biến {leaked}"


# ---------------------------------------------------------------------------
# Tự kiểm tra các mẫu lint (dữ liệu ghép lúc chạy)
# ---------------------------------------------------------------------------


def test_lint_patterns_detect_samples():
    ip = ".".join(str(n) for n in (10, 1, 2, 3))
    assert IPV4_RE.search(f"host {ip} x")
    assert not IPV4_RE.search("version 16.6 and 1.2.3")
    assert URI_RE.search("postgres" + "ql" + "://u@h/db")
    assert PASSWORD_RE.search("pass" + "word = x")
    assert LIBPQ_KV_RE.search("host" + "=abc")
    assert not LIBPQ_KV_RE.search("n.nspname = %(schema)s")
    toks = tokenize(_PLACEHOLDER_RE.sub("ph_x", "SELECT 1 FROM {schema}.{allcode_table} WHERE x = 'r'"))
    assert not any(t.kind == "WORD" and t.folded in BUSINESS_TABLES for t in toks)
