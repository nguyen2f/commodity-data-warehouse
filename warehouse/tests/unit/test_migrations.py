"""Unit test cho ``dwh_warehouse.migrations`` (Req 16.1, 16.5, 18.4, 18.7)."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from dwh_warehouse.migrations import (
    REQUIRED_PREFIX,
    discover,
    lint,
    load_migration_set,
)

REQ = list(REQUIRED_PREFIX)


def codes(sql: str) -> list[str]:
    return [f.code for f in lint("t.sql", sql)]


# --- discover ---------------------------------------------------------------


def test_discover_orders_by_number_and_ignores_non_sql() -> None:
    res = discover(["004_seed_x.sql", *reversed(REQ), "README.md", "notes.txt"])
    assert res.ok
    assert res.files == (*REQ, "004_seed_x.sql")


def test_discover_bad_name_duplicate_and_missing() -> None:
    res = discover([REQ[0], REQ[1], "002_other.sql", "4_x.sql", "005_Bad.SQL", "006-x.sql"])
    got = {(v.code, v.name) for v in res.violations}
    assert got == {
        ("BAD_NAME", "4_x.sql"), ("BAD_NAME", "005_Bad.SQL"), ("BAD_NAME", "006-x.sql"),
        ("DUPLICATE_NUMBER", REQ[1]), ("DUPLICATE_NUMBER", "002_other.sql"),
        ("MISSING_REQUIRED", REQ[2]),
    }
    assert res.files == ()


# --- lint -------------------------------------------------------------------

GOOD_SQL = """
CREATE SCHEMA IF NOT EXISTS dwh;
-- DROP TABLE dwh.x; trong comment không tính
/* DELETE /* lồng */ COMMIT */
CREATE TABLE IF NOT EXISTS dwh.t (
    id bigint, ref_id bigint,
    CONSTRAINT fk_t_ref_id FOREIGN KEY (ref_id) REFERENCES etl.etl_job_log (job_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_t_id ON dwh.t (id) WHERE id > 0;
CREATE INDEX IF NOT EXISTS ix_t_ref_id ON ONLY dwh.t (ref_id);
COMMENT ON TABLE dwh.t IS 'DROP TABLE x; BEGIN; $$';
COMMENT ON COLUMN dwh.t.id IS 'Khóa';
COMMENT ON SCHEMA dwh IS 'Kho dữ liệu';
INSERT INTO dwh.t (id) VALUES (-1) ON CONFLICT (id) DO NOTHING;
INSERT INTO dwh.t (id) SELECT g FROM pg_catalog.generate_series(1, 2) AS g ON CONFLICT (id) DO NOTHING;
SELECT "drop" FROM dwh.t
"""


def test_lint_accepts_allowed_statements() -> None:
    assert lint("ok.sql", GOOD_SQL) == []


@pytest.mark.parametrize(
    ("stmt", "keyword"),
    [
        ("DROP TABLE dwh.t", "DROP"), ("truncate dwh.t", "TRUNCATE"), ("DELETE FROM dwh.t", "DELETE"),
        ("BEGIN", "BEGIN"), ("Start Transaction", "START TRANSACTION"), ("COMMIT", "COMMIT"),
        ("ROLLBACK", "ROLLBACK"), ("SAVEPOINT s", "SAVEPOINT"), ("VACUUM dwh.t", "VACUUM"),
        ("COPY dwh.t FROM stdin", "COPY"),
        ("CREATE INDEX CONCURRENTLY IF NOT EXISTS ix ON dwh.t (a)", "CONCURRENTLY"),
    ],
)
def test_forbidden_keyword_one_finding_per_statement(stmt: str, keyword: str) -> None:
    findings = lint("t.sql", f"CREATE SCHEMA IF NOT EXISTS dwh;\n{stmt};")
    assert [(f.code, f.line, f.detail) for f in findings] == [("FORBIDDEN_KEYWORD", 2, keyword)]


def test_dollar_quote_and_psql_meta() -> None:
    sql = "DO $$ BEGIN END $$;\n\\i other.sql\nSELECT $1;"
    assert [(f.code, f.line) for f in lint("t.sql", sql)] == [
        ("DOLLAR_QUOTE", 1), ("PSQL_META", 2), ("DOLLAR_QUOTE", 3),
    ]


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("CREATE SCHEMA dwh", ["NON_IDEMPOTENT_CREATE"]),
        ("CREATE TABLE dwh.t (a int)", ["NON_IDEMPOTENT_CREATE"]),
        ("CREATE TABLE IF NOT EXISTS t (a int)", ["UNQUALIFIED_CREATE"]),
        ("CREATE TABLE t (a int)", ["NON_IDEMPOTENT_CREATE", "UNQUALIFIED_CREATE"]),
        ("CREATE TABLE IF NOT EXISTS public.t (a int)", ["UNQUALIFIED_CREATE"]),
        ("CREATE TABLE IF NOT EXISTS dwh.t (a int REFERENCES t2 (a))", ["UNQUALIFIED_CREATE"]),
        ("CREATE UNIQUE INDEX ux ON dwh.t (a)", ["NON_IDEMPOTENT_CREATE"]),
        ("CREATE INDEX IF NOT EXISTS ix ON t (a)", ["UNQUALIFIED_CREATE"]),
        ("COMMENT ON TABLE t IS 'x'", ["UNQUALIFIED_CREATE"]),
        ("COMMENT ON COLUMN t.a IS 'x'", ["UNQUALIFIED_CREATE"]),
        ("INSERT INTO t (a) VALUES (1) ON CONFLICT (a) DO NOTHING", ["UNQUALIFIED_CREATE"]),
        ("INSERT INTO dwh.t (a) VALUES (1)", ["NON_IDEMPOTENT_INSERT"]),
        ("INSERT INTO dwh.t (a) VALUES (1) ON CONFLICT DO NOTHING", ["NON_IDEMPOTENT_INSERT"]),
        ("INSERT INTO dwh.t (a) VALUES (1) ON CONFLICT (a) DO UPDATE SET a = 1", ["NON_IDEMPOTENT_INSERT"]),
        ("INSERT INTO dwh.t (a) SELECT x FROM (SELECT 1 ON CONFLICT (a) DO NOTHING) s", ["NON_IDEMPOTENT_INSERT"]),
    ],
)
def test_structural_rules(sql: str, expected: list[str]) -> None:
    assert sorted(codes(sql)) == sorted(expected)


def test_lex_error_single_finding() -> None:
    findings = lint("t.sql", "CREATE SCHEMA IF NOT EXISTS dwh;\nCOMMENT ON SCHEMA dwh IS 'open")
    assert [(f.code, f.line, f.detail) for f in findings] == [("LEX_ERROR", 2, "UNTERMINATED_STRING")]


# --- load_migration_set -----------------------------------------------------


def _write_required(d: Path) -> None:
    for n in REQ:
        (d / n).write_bytes(b"CREATE SCHEMA IF NOT EXISTS dwh;\r\n")


def test_load_reads_utf8_and_sha256(tmp_path: Path) -> None:
    _write_required(tmp_path)
    raw = "COMMENT ON SCHEMA dwh IS 'Không xác định';\n".encode("utf-8")
    (tmp_path / "004_seed_x.sql").write_bytes(raw)
    (tmp_path / "005_dir.sql").mkdir()  # thư mục không phải Migration_File
    mset = load_migration_set(tmp_path)
    assert mset.ok
    assert [f.number for f in mset.files] == [1, 2, 3, 4]
    last = mset.files[-1]
    assert last.sql == raw.decode("utf-8")
    assert last.sha256 == hashlib.sha256(raw).hexdigest()
    assert mset.files[0].sql.endswith("\r\n")


@pytest.mark.parametrize(("content", "detail"), [(b"\xef\xbb\xbfSELECT 1;", "BOM"), (b"SELECT '\xff';", "UTF8")])
def test_load_rejects_bad_encoding(tmp_path: Path, content: bytes, detail: str) -> None:
    _write_required(tmp_path)
    (tmp_path / "004_x.sql").write_bytes(content)
    mset = load_migration_set(tmp_path)
    assert mset.files == ()
    assert [(v.code, v.name, v.detail) for v in mset.violations] == [("BAD_ENCODING", "004_x.sql", detail)]


def test_load_stops_on_name_violation(tmp_path: Path) -> None:
    _write_required(tmp_path)
    (tmp_path / "4_bad.sql").write_bytes(b"SELECT 1;")
    mset = load_migration_set(tmp_path)
    assert mset.files == () and [v.code for v in mset.violations] == ["BAD_NAME"]
