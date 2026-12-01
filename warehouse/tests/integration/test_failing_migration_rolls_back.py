"""Migration_File lỗi được rollback trên Embedded_PG thật (task 6.8).

Thư mục migration tạm: ``001`` hợp lệ, ``002`` lỗi (cú pháp; thêm biến thể lỗi lúc chạy để chắc
rằng câu lệnh đã thực thi của ``002`` cũng bị rollback), ``003``/``004`` hợp lệ. Kỳ vọng: ``001``
committed, không còn đối tượng nào của ``002``, ``003+`` là ``NOT_RUN``.

**Validates: Requirements 18.5, 18.6**
"""

from __future__ import annotations

from pathlib import Path

import pytest

from dwh_warehouse.migrations import load_migration_set
from dwh_warehouse.runner import MigrationRunner
from tests.integration._embedded_run import clear_libpq_env, embedded_run

pytestmark = pytest.mark.embedded_pg

MIGRATION_001 = """\
CREATE SCHEMA IF NOT EXISTS etl;
CREATE TABLE IF NOT EXISTS etl.t68_first (id integer NOT NULL, CONSTRAINT pk_t68_first PRIMARY KEY (id));
INSERT INTO etl.t68_first (id) VALUES (1) ON CONFLICT (id) DO NOTHING;
"""

MIGRATION_002_PREFIX = """\
CREATE SCHEMA IF NOT EXISTS dwh;
CREATE TABLE IF NOT EXISTS dwh.t68_second (id integer NOT NULL);
INSERT INTO etl.t68_first (id) VALUES (2) ON CONFLICT (id) DO NOTHING;
"""

MIGRATION_003 = "CREATE TABLE IF NOT EXISTS etl.t68_third (id integer NOT NULL);\n"
MIGRATION_004 = "CREATE TABLE IF NOT EXISTS etl.t68_fourth (id integer NOT NULL);\n"

# (câu lệnh lỗi cuối file 002, SQLSTATE kỳ vọng)
FAILURES = {
    "syntax_error": ("CREATE TABLE IF NOT EXISTS dwh.t68_broken (id integer NOT NULL,;\n", "42601"),
    "runtime_error": ("INSERT INTO etl.t68_missing (id) VALUES (1) ON CONFLICT (id) DO NOTHING;\n", "42P01"),
}

NAMES = (
    "001_create_technical_tables.sql",
    "002_create_dimensions.sql",
    "003_create_facts.sql",
    "004_create_extra.sql",
)


def _write_migrations(directory: Path, bad_statement: str) -> None:
    directory.mkdir()
    contents = (MIGRATION_001, MIGRATION_002_PREFIX + bad_statement, MIGRATION_003, MIGRATION_004)
    for name, text in zip(NAMES, contents):
        (directory / name).write_bytes(text.encode("utf-8"))


def _fetch(conn, query: str) -> list[tuple]:
    cur = conn.cursor()
    try:
        cur.execute(query)
        rows = cur.fetchall()
    finally:
        cur.close()
    conn.rollback()
    return rows


@pytest.mark.parametrize("failure", sorted(FAILURES))
def test_failing_migration_rolls_back(
    failure: str, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    clear_libpq_env(monkeypatch)
    bad_statement, expected_pgcode = FAILURES[failure]
    base = tmp_path_factory.mktemp(f"t68_rollback_{failure}")
    migrations_dir = base / "migrations"
    _write_migrations(migrations_dir, bad_statement)
    mset = load_migration_set(migrations_dir)
    assert mset.ok, mset.violations
    assert [f.name for f in mset.files] == list(NAMES)

    with embedded_run(base / "pg") as run:
        runner = MigrationRunner(run.target, run.manager)
        try:
            result = runner.apply(mset)
        finally:
            runner.close()

        statuses = [(f.name, f.status) for f in result.files]
        assert statuses == [
            (NAMES[0], "APPLIED"),
            (NAMES[1], "FAILED"),
            (NAMES[2], "NOT_RUN"),
            (NAMES[3], "NOT_RUN"),
        ]
        assert [f.sha256 for f in result.files] == [f.sha256 for f in mset.files]
        failed = result.failed
        assert failed is not None and failed.name == NAMES[1]
        assert failed.pgcode == expected_pgcode, (failed.pgcode, failed.message)
        assert failed.message
        assert not result.ok

        # Kết nối mới: chỉ thấy dữ liệu đã commit.
        checker = MigrationRunner(run.target, run.manager)
        try:
            conn = checker.connect()
            schemas = _fetch(
                conn,
                "SELECT nspname FROM pg_catalog.pg_namespace WHERE nspname IN ('dwh', 'etl') ORDER BY 1",
            )
            relations = _fetch(
                conn,
                "SELECT n.nspname || '.' || c.relname FROM pg_catalog.pg_class c "
                "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname IN ('dwh', 'etl') AND c.relkind IN ('r', 'p') ORDER BY 1",
            )
            rows = _fetch(conn, "SELECT id FROM etl.t68_first ORDER BY id")
        finally:
            checker.close()

        assert schemas == [("etl",)]  # schema dwh của 002 đã rollback
        assert relations == [("etl.t68_first",)]  # không có bảng của 002, 003, 004
        assert rows == [(1,)]  # INSERT của 002 đã rollback
