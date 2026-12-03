"""Áp dụng Migration_Set thật ``001``–``006`` lên Embedded_PG rỗng và kiểm chứng kết quả.

Requirements: 3.1, 4.1–4.5, 5.2–5.4, 6.1, 6.6, 7.1, 7.4, 8.1, 8.2, 9.1–9.3, 10.1–10.4, 11.1,
11.2, 12.1–12.4, 13.1–13.4, 14.1–14.4, 15.1–15.3, 16.2, 16.3, 19.1–19.5, 19.8, 25.6, 25.7.

- Mọi file ``APPLIED``.
- ``diff`` giữa catalog và Schema_Manifest rỗng; ``check_conventions`` không có finding.
- Số dòng mỗi bảng đúng ``expected_rows`` của manifest.
- ``dim_date`` 3653 dòng (2026-01-01..2035-12-31 + ``-1``), ``dim_time`` 86401 dòng, nội dung
  khớp mô hình lịch độc lập của ``calendar_model``.
- Unknown_Member của 6 Dimension đúng giá trị.

Một Embedded_PG cho cả module (khởi chạy chậm); ``pg_root`` là thư mục tạm của pytest.
"""

from __future__ import annotations

from datetime import date

import pytest

from dwh_warehouse.calendar_model import (
    DATE_RANGE_END,
    DATE_RANGE_START,
    EXPECTED_DATE_TABLE_ROWS,
    EXPECTED_TIME_TABLE_ROWS,
    UNKNOWN_KEY,
    check_dim_date,
    check_dim_time,
)
from dwh_warehouse.catalog import read_catalog, row_counts
from dwh_warehouse.checks import (
    aggregate,
    calendar_result,
    check_row_counts,
    check_unknown_members,
    fetch_dim_date,
    fetch_dim_time,
)
from dwh_warehouse.manifest import check_conventions, diff, load_manifest, to_catalog_shape
from dwh_warehouse.migrations import lint_migration_set, load_migration_set
from dwh_warehouse.paths import MANIFEST_PATH, MIGRATIONS_DIR
from tests.integration._embedded_support import embedded_session

pytestmark = pytest.mark.embedded_pg

MANIFEST = load_manifest(MANIFEST_PATH)


@pytest.fixture(scope="module")
def applied(tmp_path_factory):
    mset = load_migration_set(MIGRATIONS_DIR)
    assert mset.ok, mset.violations
    assert [f.number for f in mset.files] == [1, 2, 3, 4, 5, 6, 7, 8, 9]
    assert lint_migration_set(mset) == []
    with embedded_session(tmp_path_factory.mktemp("pg_apply_verify")) as session:
        result = session.runner.apply(mset)
        yield session, result


@pytest.fixture()
def conn(applied):
    session, result = applied
    assert result.ok, [(f.name, f.status, f.pgcode, f.message) for f in result.files]
    c = session.conn
    assert c.autocommit is False
    c.rollback()
    yield c
    c.rollback()


def test_all_files_applied(applied):
    _, result = applied
    statuses = [(f.name, f.status, f.pgcode, f.message) for f in result.files]
    assert [s[1] for s in statuses] == ["APPLIED"] * 9, statuses


def test_catalog_matches_manifest(conn):
    observed = read_catalog(conn)
    assert observed.schemas == frozenset({"dwh", "etl"})
    differences = diff(to_catalog_shape(MANIFEST), observed)
    assert differences == [], "\n".join(map(repr, differences))


def test_catalog_has_no_convention_findings(conn):
    findings = check_conventions(read_catalog(conn), MANIFEST)
    assert findings == [], "\n".join(map(repr, findings))


def test_row_counts_match_manifest(conn):
    counts = row_counts(conn, MANIFEST.table_keys)
    results = check_row_counts(counts, MANIFEST)
    summary = aggregate("V07_ROW_COUNTS", results)
    assert summary.status == "PASSED", summary.details
    assert counts["dwh.dim_date"] == EXPECTED_DATE_TABLE_ROWS == 3653
    assert counts["dwh.dim_time"] == EXPECTED_TIME_TABLE_ROWS == 86401


def test_dim_date_content(conn):
    rows = fetch_dim_date(conn)
    findings = check_dim_date(rows)
    result = calendar_result("V09_DIM_DATE_CONTENT", findings, len(rows), EXPECTED_DATE_TABLE_ROWS)
    assert result.status == "PASSED", result.details[:20]
    assert len(rows) == 3653
    dated = [r.full_date for r in rows if r.date_key != UNKNOWN_KEY]
    assert min(dated) == DATE_RANGE_START == date(2026, 1, 1)
    assert max(dated) == DATE_RANGE_END == date(2035, 12, 31)
    assert sum(1 for r in rows if r.date_key == UNKNOWN_KEY) == 1


def test_dim_time_content(conn):
    rows = fetch_dim_time(conn)
    findings = check_dim_time(rows)
    result = calendar_result("V10_DIM_TIME_CONTENT", findings, len(rows), EXPECTED_TIME_TABLE_ROWS)
    assert result.status == "PASSED", result.details[:20]
    assert len(rows) == 86401


def test_unknown_members(conn):
    results = check_unknown_members(conn, MANIFEST)
    assert len(results) == 6
    summary = aggregate("V08_UNKNOWN_MEMBERS", results)
    assert summary.status == "PASSED", summary.details
