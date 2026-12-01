"""Unit test cho ``catalog.py`` với ``FakeConnection`` (không khởi chạy Embedded_PG).

Hành vi trên PostgreSQL thật được kiểm ở integration test (``test_apply_and_verify``).
"""

from __future__ import annotations

import pytest

from dwh_warehouse import catalog
from dwh_warehouse.models import ColumnSpec, ConstraintSpec, IndexSpec
from tests.conftest import FakeConnection

SCHEMA_ROWS = [("dwh",), ("etl",)]
TABLE_ROWS = [
    ("dwh", "dim_member", "Thành viên"),
    ("etl", "etl_job_log", "Nhật ký job"),
]
# Cố ý trả không theo thứ tự attnum để kiểm tra sắp xếp.
COLUMN_ROWS = [
    ("dwh", "dim_member", 2, "member_code", "character varying(10)", True, "", None, "Mã"),
    ("dwh", "dim_member", 1, "member_key", "bigint", True, "d", None, "Khóa"),
    ("dwh", "dim_member", 3, "is_current", "boolean", True, "", None, None),
    ("dwh", "dim_member", 4, "dwh_inserted_at", "timestamp with time zone", True, "", "now()", "Audit"),
    ("dwh", "dim_member", 5, "dwh_job_id", "bigint", False, "", None, "Job"),
    ("etl", "etl_job_log", 1, "job_id", "bigint", True, "d", None, "Job"),
    ("etl", "etl_job_log", 2, "status", "character varying(20)", True, "", None, "Trạng thái"),
    ("etl", "other_unknown", 1, "x", "integer", False, "", None, None),  # bảng không có trong TABLE_ROWS
]
CONSTRAINT_ROWS = [
    ("dwh", "dim_member", "ck_dim_member_current_open", "c", 1, "is_current", None, None, None),
    ("dwh", "dim_member", "fk_dim_member_dwh_job_id", "f", 1, "dwh_job_id", "etl", "etl_job_log", "job_id"),
    ("dwh", "dim_member", "pk_dim_member", "p", 1, "member_key", None, None, None),
    # Unique nhiều cột trả ngược thứ tự ord.
    ("dwh", "dim_member", "uq_dim_member_code_effective_from", "u", 2, "is_current", None, None, None),
    ("dwh", "dim_member", "uq_dim_member_code_effective_from", "u", 1, "member_code", None, None, None),
    ("etl", "etl_job_log", "ck_etl_job_log_status", "c", 1, "status", None, None, None),
    ("etl", "etl_job_log", "pk_etl_job_log", "p", 1, "job_id", None, None, None),
    ("etl", "etl_job_log", "ck_no_columns", "c", None, None, None, None, None),
]
INDEX_ROWS = [
    ("dwh", "dim_member", "ux_dim_member_current", True, "is_current", 1, "member_code"),
    ("dwh", "dim_member", "ix_dim_member_two", False, None, 2, "member_key"),
    ("dwh", "dim_member", "ix_dim_member_two", False, None, 1, "member_code"),
]


def _conn() -> FakeConnection:
    return FakeConnection(
        {
            "dwh_catalog:schemas": SCHEMA_ROWS,
            "dwh_catalog:tables": TABLE_ROWS,
            "dwh_catalog:columns": COLUMN_ROWS,
            "dwh_catalog:constraints": CONSTRAINT_ROWS,
            "dwh_catalog:indexes": INDEX_ROWS,
        }
    )


def test_read_catalog_builds_snapshot() -> None:
    conn = _conn()
    snap = catalog.read_catalog(conn)

    assert snap.schemas == frozenset({"dwh", "etl"})
    assert list(snap.tables) == ["dwh.dim_member", "etl.etl_job_log"]

    member = snap.tables["dwh.dim_member"]
    assert member.schema == "dwh" and member.name == "dim_member"
    assert member.comment == "Thành viên"
    assert [c.name for c in member.columns] == [
        "member_key", "member_code", "is_current", "dwh_inserted_at", "dwh_job_id",
    ]
    assert member.columns[0] == ColumnSpec("member_key", "bigint", True, "d", None, "Khóa")
    assert member.columns[3].default == "now()"
    assert member.columns[2].comment is None

    by_name = {c.name: c for c in member.constraints}
    assert [c.name for c in member.constraints] == sorted(by_name)
    assert by_name["pk_dim_member"] == ConstraintSpec("pk_dim_member", "p", ("member_key",), None, ())
    assert by_name["uq_dim_member_code_effective_from"].columns == ("member_code", "is_current")
    assert by_name["fk_dim_member_dwh_job_id"] == ConstraintSpec(
        "fk_dim_member_dwh_job_id", "f", ("dwh_job_id",), "etl.etl_job_log", ("job_id",)
    )
    assert by_name["ck_dim_member_current_open"].kind == "c"
    assert by_name["ck_dim_member_current_open"].ref_table is None

    assert member.indexes == (
        IndexSpec("ix_dim_member_two", ("member_code", "member_key"), False, None),
        IndexSpec("ux_dim_member_current", ("member_code",), True, "is_current"),
    )

    job = snap.tables["etl.etl_job_log"]
    assert {c.name for c in job.constraints} == {"ck_etl_job_log_status", "pk_etl_job_log", "ck_no_columns"}
    assert next(c for c in job.constraints if c.name == "ck_no_columns").columns == ()
    assert job.indexes == ()
    assert "etl.other_unknown" not in snap.tables


def test_read_catalog_only_selects_with_schema_parameter() -> None:
    conn = _conn()
    catalog.read_catalog(conn, schemas=("etl", "dwh", "dwh"))

    executes = [e for e in conn.events if e[0] == "execute"]
    assert len(executes) == 5
    for _, sql, params in executes:
        body = sql.split("*/", 1)[1].lstrip()
        assert body.startswith("SELECT")
        assert params == (["dwh", "etl"],)
    # Không commit/rollback: transaction do người gọi quản lý.
    assert conn.commit_count == 0 and conn.rollback_count == 0


def test_read_catalog_empty_database() -> None:
    snap = catalog.read_catalog(FakeConnection())
    assert snap.schemas == frozenset()
    assert snap.tables == {}


def test_row_counts_uses_identifier_quoting() -> None:
    conn = FakeConnection({'"dwh"."dim_date"': [(3653,)], '"etl"."etl_job_log"': [(0,)]})
    counts = catalog.row_counts(conn, ["dwh.dim_date", "etl.etl_job_log"])

    assert counts == {"dwh.dim_date": 3653, "etl.etl_job_log": 0}
    assert conn.executed == [
        'SELECT pg_catalog.count(*) FROM "dwh"."dim_date"',
        'SELECT pg_catalog.count(*) FROM "etl"."etl_job_log"',
    ]


def test_row_counts_quotes_hostile_name() -> None:
    conn = FakeConnection(lambda sql, params: [(0,)])
    catalog.row_counts(conn, ['dwh.x"; SELECT 1; --'])
    assert conn.executed == ['SELECT pg_catalog.count(*) FROM "dwh"."x""; SELECT 1; --"']


@pytest.mark.parametrize("name", ["dim_date", ".dim_date", "dwh.", ""])
def test_row_counts_rejects_unqualified(name: str) -> None:
    with pytest.raises(ValueError):
        catalog.row_counts(FakeConnection(), [name])
