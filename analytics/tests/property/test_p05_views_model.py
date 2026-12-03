"""Property 5: Analytics_View bằng KPI_Reference trên dữ liệu tổng hợp (kiểm theo mô hình).

Chạy trên fixture ``throwaway_pg`` (Embedded_PG tạm trong ``tmp_path``, scope module); không bao giờ
kết nối Persistent_DWH hay CCP_DB. Fixture ``model_conn`` áp dụng Migration_Set ``001``–``009`` một
lần rồi giữ một kết nối (không autocommit) cho mọi ví dụ.

Mỗi ví dụ:
1. Chèn ``dwh_data()`` (Dimension trừ dòng ``-1`` đã seed bởi ``004``; ``dim_date`` không chèn vì
   ``004``/``005`` đã seed đủ lịch) và Fact trong một transaction.
2. Đọc 6 view bằng ``reconcile.query_view``.
3. Tính ``REFERENCES`` từ chính dữ liệu đã sinh (không đọc lại từ database); ``dim_date`` của tham
   chiếu là toàn bộ lịch theo ``calendar_model`` của Phase 2 (``strategies_p4.full_calendar``).
4. ``compare_rows`` theo grain, cột và cột tỷ số của View_Manifest phải ``MATCHED`` cho cả 6 view.
5. ``ROLLBACK`` để database trở lại trạng thái sau khi áp dụng Migration_Set.
"""

# Feature: dwh-phase4-analytics, Property 5: Analytics_View bằng KPI_Reference trên dữ liệu tổng hợp

from __future__ import annotations

import dataclasses
from collections.abc import Iterator, Mapping, Sequence
from functools import lru_cache
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from psycopg2 import sql as pgsql

from dwh_analytics.kpi_reference import DWH_TABLES, REFERENCES, UNKNOWN_KEY, DwhData
from dwh_analytics.paths import MANIFEST_PATH, MIGRATIONS_DIR
from dwh_analytics.reconcile import DWH_SCHEMA, compare_rows, query_view
from dwh_analytics.view_catalog import diff_views, read_view_catalog
from dwh_analytics.view_manifest import ViewManifest, load_view_manifest

from tests.property.strategies_p4 import dwh_data, full_calendar

pytestmark = pytest.mark.embedded_pg

#: Trường ``DwhData`` -> cột khóa thay thế của Dimension (dòng ``-1`` đã được ``004`` seed).
DIM_KEYS: Mapping[str, str] = {
    "dim_member": "member_key",
    "dim_contract": "contract_key",
    "dim_commodity": "commodity_key",
}

#: Thứ tự chèn theo khóa ngoại; ``dim_date`` không chèn (đã seed đủ lịch).
INSERT_ORDER: tuple[str, ...] = (
    "dim_commodity",
    "dim_contract",
    "dim_member",
    "fact_orders",
    "fact_trades",
    "summary",
)

FACT_TABLES = ("fact_orders", "fact_trades", "fact_daily_trading_summary")


@lru_cache(maxsize=1)
def _calendar_rows() -> tuple[dict[str, Any], ...]:
    return tuple(full_calendar())


@pytest.fixture(scope="module")
def vm() -> ViewManifest:
    return load_view_manifest()


def _count(conn: Any, table: str) -> int:
    cur = conn.cursor()
    try:
        cur.execute(pgsql.SQL("SELECT count(*) FROM {}").format(pgsql.Identifier(DWH_SCHEMA, table)))
        return int(cur.fetchone()[0])
    finally:
        cur.close()


@pytest.fixture(scope="module")
def model_conn(throwaway_pg: Any, reused: Any, vm: ViewManifest) -> Iterator[Any]:
    """Kết nối tới Throwaway_PG đã áp dụng ``001``–``009``; Fact rỗng; không autocommit."""
    setup = throwaway_pg.connect()
    try:
        result = reused.apply_migrations(setup, MIGRATIONS_DIR)
        assert result.ok, [(f.name, f.status) for f in result.files]
        assert [int(f.name[:3]) for f in result.files] == [1, 2, 3, 4, 5, 6, 7, 8, 9]
        assert reused.verify_schema(setup, MANIFEST_PATH) == []
    finally:
        setup.close()

    conn = throwaway_pg.connect()
    try:
        conn.autocommit = False
        assert diff_views(vm, read_view_catalog(conn, vm.schema)) == []
        assert {t: _count(conn, t) for t in FACT_TABLES} == {t: 0 for t in FACT_TABLES}
        conn.rollback()
        yield conn
    finally:
        conn.close()


def _insert_rows(cur: Any, table: str, rows: Sequence[Mapping[str, Any]]) -> None:
    if not rows:
        return
    cols = list(rows[0])
    query = pgsql.SQL("INSERT INTO {rel} ({cols}) VALUES ({vals})").format(
        rel=pgsql.Identifier(DWH_SCHEMA, table),
        cols=pgsql.SQL(", ").join(pgsql.Identifier(c) for c in cols),
        vals=pgsql.SQL(", ").join(pgsql.Placeholder() for _ in cols),
    )
    cur.executemany(query, [tuple(r[c] for c in cols) for r in rows])


def _insert_data(conn: Any, data: DwhData) -> None:
    cur = conn.cursor()
    try:
        for field_name in INSERT_ORDER:
            rows = list(getattr(data, field_name))
            key = DIM_KEYS.get(field_name)
            if key is not None:
                rows = [r for r in rows if r[key] != UNKNOWN_KEY]
            _insert_rows(cur, DWH_TABLES[field_name], rows)
    finally:
        cur.close()


@settings(
    max_examples=100,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
@given(data=dwh_data())
def test_views_equal_kpi_reference(model_conn: Any, vm: ViewManifest, data: DwhData) -> None:
    """**Validates: Requirements 14.3, 4.1, 4.2, 4.3, 4.4, 5.3, 6.1, 6.2, 6.7, 7.1, 7.2, 8.1**"""
    conn = model_conn
    ref_data = dataclasses.replace(data, dim_date=list(_calendar_rows()))
    try:
        _insert_data(conn, data)
        diffs = []
        for spec in vm.views:
            view_rows = query_view(conn, spec, vm.schema)
            ref_rows = REFERENCES[spec.name](ref_data)
            diffs.append(
                compare_rows(
                    view_rows, ref_rows, spec.grain, spec.column_names, spec.ratio_columns, view=spec.name
                )
            )
    finally:
        conn.rollback()

    assert [d.view for d in diffs] == list(vm.names)
    bad = {d.view: (d.missing, d.extra, d.mismatched, d.samples) for d in diffs if d.status != "MATCHED"}
    assert not bad, bad
