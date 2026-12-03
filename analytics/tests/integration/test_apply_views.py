"""Áp dụng Migration_Set (gồm View_Migration ``007``) lên Throwaway_PG và kiểm chứng Mart_Schema.

Chạy trên fixture ``throwaway_pg`` (Embedded_PG tạm trong ``tmp_path``, scope module); không bao giờ
kết nối Persistent_DWH hay CCP_DB. Các test trong module dùng chung một server và chạy theo thứ tự
khai báo; fixture ``first_apply`` (scope module) giữ kết quả và catalog view của lần áp dụng đầu.

- Lần áp dụng đầu: 9 Migration_File ``001``–``009`` ``APPLIED`` theo thứ tự ``NNN``; View_Migration là
  file có tên ``vm.migration``; ``verify_schema`` của Phase 3
  rỗng (Req 9.3); catalog view (``relkind = 'v'``) khớp View_Manifest (Req 9.2).
- Lần áp dụng hai: vẫn ``APPLIED``, catalog view không đổi (Req 3.6).
- ``mart.v_calendar`` có ``calendar_model.EXPECTED_DATE_TABLE_ROWS`` dòng (3652 ngày + dòng ``-1``),
  bằng số dòng ``dwh.dim_date`` (Req 4.4).
- Khi Fact rỗng, mọi Analytics_View dựa trên Fact trả 0 dòng mà không lỗi (Req 2.2: chỉ cột của
  Schema_Manifest được tham chiếu, câu ``SELECT`` theo cột View_Manifest chạy được).
"""

from __future__ import annotations

from typing import Any

import pytest
from psycopg2 import sql as pgsql

from dwh_analytics.paths import MANIFEST_PATH, MIGRATIONS_DIR, VIEW_MIGRATION_NAME
from dwh_analytics.view_catalog import VIEWS_SQL, diff_views, read_view_catalog
from dwh_analytics.view_manifest import ViewManifest, load_view_manifest

pytestmark = pytest.mark.embedded_pg

FACT_TABLES = ("fact_orders", "fact_trades", "fact_daily_trading_summary")
CALENDAR_VIEW = "v_calendar"


@pytest.fixture(scope="module")
def vm() -> ViewManifest:
    return load_view_manifest()


def _end_read(conn: Any) -> None:
    """Kết thúc transaction đọc để ``apply_migrations`` nhận kết nối rỗi."""
    conn.rollback()


def _catalog(conn: Any, schema: str) -> dict[str, tuple[tuple[str, str], ...]]:
    try:
        return read_view_catalog(conn, schema)
    finally:
        _end_read(conn)


def _scalar(conn: Any, query: Any) -> Any:
    cur = conn.cursor()
    try:
        cur.execute(query)
        return cur.fetchone()[0]
    finally:
        cur.close()


def _select_view(conn: Any, schema: str, spec: Any) -> list[tuple[Any, ...]]:
    query = pgsql.SQL("SELECT {cols} FROM {rel} ORDER BY {grain}").format(
        cols=pgsql.SQL(", ").join(pgsql.Identifier(c) for c in spec.column_names),
        rel=pgsql.Identifier(schema, spec.name),
        grain=pgsql.SQL(", ").join(pgsql.Identifier(g) for g in spec.grain),
    )
    cur = conn.cursor()
    try:
        cur.execute(query)
        return list(cur.fetchall())
    finally:
        cur.close()


def _expected_files() -> list[str]:
    return sorted(p.name for p in MIGRATIONS_DIR.glob("*.sql"))


@pytest.fixture(scope="module")
def first_apply(throwaway_pg: Any, reused: Any, vm: ViewManifest) -> dict[str, Any]:
    """Áp dụng Migration_Set lần đầu trên Throwaway_PG mới; trả kết quả và catalog view sau áp dụng."""
    conn = throwaway_pg.connect()
    try:
        assert _catalog(conn, vm.schema) == {}, "Throwaway_PG mới không được có view trong Mart_Schema"
        result = reused.apply_migrations(conn, MIGRATIONS_DIR)
        schema_diff = reused.verify_schema(conn, MANIFEST_PATH)
        catalog = _catalog(conn, vm.schema)
    finally:
        conn.close()
    return {"result": result, "schema_diff": schema_diff, "catalog": catalog}


def test_first_apply_applies_nine_files_and_matches_manifests(
    first_apply: dict[str, Any], vm: ViewManifest
) -> None:
    result = first_apply["result"]
    names = [f.name for f in result.files]
    assert len(names) == 9, names
    assert names == _expected_files()
    assert VIEW_MIGRATION_NAME == vm.migration
    assert names.count(vm.migration) == 1
    assert [int(n[:3]) for n in names] == [1, 2, 3, 4, 5, 6, 7, 8, 9]
    assert [f.status for f in result.files] == ["APPLIED"] * 9
    assert result.ok

    # Req 9.3: Schema_Manifest (dwh, etl) không đổi khi thêm View_Migration.
    assert first_apply["schema_diff"] == []
    # Req 9.2: catalog view của Mart_Schema khớp View_Manifest (tên, thứ tự, tên cột, kiểu cột).
    catalog = first_apply["catalog"]
    assert sorted(catalog) == sorted(vm.names)
    assert diff_views(vm, catalog) == []


def test_every_view_has_comment(throwaway_pg: Any, first_apply: dict[str, Any], vm: ViewManifest) -> None:
    conn = throwaway_pg.connect()
    try:
        cur = conn.cursor()
        try:
            cur.execute(VIEWS_SQL, (vm.schema,))
            comments = {str(name): desc for name, desc in cur.fetchall()}
        finally:
            cur.close()
        _end_read(conn)
    finally:
        conn.close()
    assert sorted(comments) == sorted(vm.names)
    assert all(isinstance(d, str) and d.strip() for d in comments.values()), sorted(
        n for n, d in comments.items() if not (isinstance(d, str) and d.strip())
    )


def test_second_apply_is_idempotent(
    throwaway_pg: Any, first_apply: dict[str, Any], reused: Any, vm: ViewManifest
) -> None:
    conn = throwaway_pg.connect()
    try:
        second = reused.apply_migrations(conn, MIGRATIONS_DIR)
        schema_diff = reused.verify_schema(conn, MANIFEST_PATH)
        catalog = _catalog(conn, vm.schema)
    finally:
        conn.close()
    assert [f.name for f in second.files] == _expected_files()
    assert [f.status for f in second.files] == ["APPLIED"] * 9
    assert second.ok
    assert schema_diff == []
    # Req 3.6: cùng tập view, cùng cột và kiểu như sau lần áp dụng đầu.
    assert catalog == first_apply["catalog"]
    assert diff_views(vm, catalog) == []


def test_v_calendar_has_one_row_per_dim_date_row(
    throwaway_pg: Any, first_apply: dict[str, Any], reused: Any, vm: ViewManifest
) -> None:
    expected = reused.calendar_model.EXPECTED_DATE_TABLE_ROWS
    assert expected == 3653  # 2026-01-01..2035-12-31 = 3652 ngày + dòng Unknown_Member -1
    spec = vm.view(CALENDAR_VIEW)
    conn = throwaway_pg.connect()
    try:
        dim_rows = _scalar(conn, pgsql.SQL("SELECT count(*) FROM {}").format(pgsql.Identifier("dwh", "dim_date")))
        rows = _select_view(conn, vm.schema, spec)
        _end_read(conn)
    finally:
        conn.close()
    assert dim_rows == expected
    assert len(rows) == expected
    keys = [r[spec.column_names.index("date_key")] for r in rows]
    assert len(set(keys)) == len(keys)
    assert -1 in keys


def test_fact_views_return_no_rows_when_facts_empty(
    throwaway_pg: Any, first_apply: dict[str, Any], vm: ViewManifest
) -> None:
    conn = throwaway_pg.connect()
    try:
        fact_counts = {
            t: _scalar(conn, pgsql.SQL("SELECT count(*) FROM {}").format(pgsql.Identifier("dwh", t)))
            for t in FACT_TABLES
        }
        view_rows = {
            spec.name: _select_view(conn, vm.schema, spec) for spec in vm.views if spec.name != CALENDAR_VIEW
        }
        _end_read(conn)
    finally:
        conn.close()
    assert fact_counts == {t: 0 for t in FACT_TABLES}
    assert sorted(view_rows) == sorted(n for n in vm.names if n != CALENDAR_VIEW)
    assert len(view_rows) == 5
    assert {name: len(rows) for name, rows in view_rows.items()} == {name: 0 for name in view_rows}
