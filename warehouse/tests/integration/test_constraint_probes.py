"""Probe ràng buộc trên Embedded_PG sau khi áp dụng Migration_Set thật.

Requirements: 4.2, 5.2, 5.3, 5.4, 9.3, 19.6, 19.7, 25.8.

- 5 probe của ``checks.run_constraint_probes`` đạt và số dòng sau ``ROLLBACK`` không đổi.
- Hai dòng ``dim_member`` ``is_current = true`` cùng ``member_code`` bị ``ux_dim_member_current``
  chặn (``23505``).
- ``etl_job_log.status = 'X'`` bị ``ck_etl_job_log_status`` chặn (``23514``).
- Mọi probe chạy trong transaction rồi ``ROLLBACK``: số dòng mọi bảng của manifest không đổi.

Dữ liệu probe là hằng tổng hợp, truyền qua tham số.
"""

from __future__ import annotations

from datetime import datetime

import psycopg2
import pytest

from dwh_warehouse.catalog import row_counts
from dwh_warehouse.checks import PROBE_IDS, probes_result, run_constraint_probes
from dwh_warehouse.manifest import load_manifest
from dwh_warehouse.migrations import load_migration_set
from dwh_warehouse.paths import MANIFEST_PATH, MIGRATIONS_DIR
from tests.integration._embedded_support import embedded_session

pytestmark = pytest.mark.embedded_pg

MANIFEST = load_manifest(MANIFEST_PATH)

SQLSTATE_UNIQUE = "23505"
SQLSTATE_CHECK = "23514"

_MEMBER_INSERT_SQL = (
    "INSERT INTO dwh.dim_member (member_code, member_name, effective_from, effective_to, is_current) "
    "VALUES (%s, %s, %s, NULL, true)"
)
_JOB_LOG_INSERT_SQL = "INSERT INTO etl.etl_job_log (job_name, status) VALUES (%s, %s)"


@pytest.fixture(scope="module")
def session(tmp_path_factory):
    mset = load_migration_set(MIGRATIONS_DIR)
    assert mset.ok, mset.violations
    with embedded_session(tmp_path_factory.mktemp("pg_constraint_probes")) as s:
        result = s.runner.apply(mset)
        assert result.ok, [(f.name, f.status, f.pgcode, f.message) for f in result.files]
        yield s


@pytest.fixture()
def conn(session):
    c = session.conn
    assert c.autocommit is False
    c.rollback()
    yield c
    c.rollback()


def _counts(conn) -> dict[str, int]:
    counts = row_counts(conn, MANIFEST.table_keys)
    conn.rollback()
    return counts


def _execute(conn, query: str, params: tuple) -> None:
    cur = conn.cursor()
    try:
        cur.execute(query, params)
    finally:
        cur.close()


def _expect_violation(conn, query: str, params: tuple) -> tuple[str | None, str | None]:
    """Chạy câu lệnh phải bị từ chối; trả ``(SQLSTATE, tên constraint)``."""
    try:
        _execute(conn, query, params)
    except psycopg2.Error as exc:
        return exc.pgcode, exc.diag.constraint_name
    pytest.fail("câu lệnh probe không bị từ chối")


def test_five_probes_pass_and_rollback_keeps_counts(conn):
    before = _counts(conn)
    results = run_constraint_probes(conn)
    assert [r.probe_id for r in results] == [*PROBE_IDS, "P_ROLLBACK_ROW_COUNTS"]
    assert len(PROBE_IDS) == 5
    failed = [r.as_detail() for r in results if not r.passed]
    assert failed == []
    assert probes_result(results).status == "PASSED"
    assert _counts(conn) == before


def test_second_current_member_version_is_rejected(conn):
    before = _counts(conn)
    try:
        _execute(conn, _MEMBER_INSERT_SQL, ("PRB01", "probe", datetime(2026, 1, 1)))
        state, constraint = _expect_violation(
            conn, _MEMBER_INSERT_SQL, ("PRB01", "probe", datetime(2026, 2, 1))
        )
    finally:
        conn.rollback()
    assert (state, constraint) == (SQLSTATE_UNIQUE, "ux_dim_member_current")
    assert _counts(conn) == before


def test_job_log_status_check_rejects_unknown_status(conn):
    before = _counts(conn)
    try:
        state, constraint = _expect_violation(conn, _JOB_LOG_INSERT_SQL, ("probe_job", "X"))
    finally:
        conn.rollback()
    assert (state, constraint) == (SQLSTATE_CHECK, "ck_etl_job_log_status")
    assert _counts(conn) == before
