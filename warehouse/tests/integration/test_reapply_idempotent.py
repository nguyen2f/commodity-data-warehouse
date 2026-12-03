"""Áp dụng Migration_Set thật hai lần trên cùng Embedded_PG: kết quả không đổi.

Requirements: 16.2, 16.3, 19.1, 19.2.

Sau lần áp dụng thứ hai mọi file vẫn ``APPLIED``; catalog (bảng, cột, constraint, index, comment)
và số dòng mỗi bảng bằng đúng sau lần thứ nhất.
"""

from __future__ import annotations

import pytest

from dwh_warehouse.catalog import read_catalog, row_counts
from dwh_warehouse.manifest import diff, load_manifest
from dwh_warehouse.migrations import load_migration_set
from dwh_warehouse.paths import MANIFEST_PATH, MIGRATIONS_DIR
from tests.integration._embedded_support import embedded_session

pytestmark = pytest.mark.embedded_pg

MANIFEST = load_manifest(MANIFEST_PATH)


def _snapshot(conn):
    catalog = read_catalog(conn)
    counts = row_counts(conn, MANIFEST.table_keys)
    conn.rollback()
    return catalog, counts


@pytest.fixture(scope="module")
def two_runs(tmp_path_factory):
    mset = load_migration_set(MIGRATIONS_DIR)
    assert mset.ok, mset.violations
    with embedded_session(tmp_path_factory.mktemp("pg_reapply")) as s:
        first = s.runner.apply(mset)
        assert first.ok, [(f.name, f.status, f.pgcode, f.message) for f in first.files]
        snap1 = _snapshot(s.conn)
        second = s.runner.apply(mset)
        snap2 = _snapshot(s.conn) if second.ok else None
        yield second, snap1, snap2


def test_second_apply_succeeds(two_runs):
    second, _, _ = two_runs
    statuses = [(f.name, f.status, f.pgcode, f.message) for f in second.files]
    assert [s[1] for s in statuses] == ["APPLIED"] * 9, statuses


def test_catalog_unchanged_after_reapply(two_runs):
    _, (cat1, _), snap2 = two_runs
    assert snap2 is not None
    cat2 = snap2[0]
    assert diff(cat1, cat2) == []
    assert cat1 == cat2  # gồm cả comment và thứ tự cột


def test_row_counts_unchanged_after_reapply(two_runs):
    _, (_, counts1), snap2 = two_runs
    assert snap2 is not None
    assert snap2[1] == counts1
    assert set(counts1) == set(MANIFEST.table_keys)
