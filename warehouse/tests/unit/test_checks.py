"""Unit test cho ``checks.py`` với ``FakeConnection`` (không khởi chạy Embedded_PG).

Hành vi trên PostgreSQL thật (FK/CHECK/NOT NULL từ chối, rollback) được kiểm ở integration test
``test_constraint_probes``.
"""

from __future__ import annotations

from datetime import date, datetime, time, timezone

import pytest

from dwh_warehouse import checks
from dwh_warehouse.calendar_model import DateRow, TimeRow
from dwh_warehouse.manifest import load_manifest
from dwh_warehouse.models import CheckResult
from tests.conftest import WAREHOUSE_DIR, FakeConnection, make_pg_error

MANIFEST = load_manifest(WAREHOUSE_DIR / "schema_manifest.json")


# ---------------------------------------------------------------------------
# check_row_counts
# ---------------------------------------------------------------------------


def _expected_counts() -> dict[str, int]:
    return {t.key: t.expected_rows for t in MANIFEST.tables}


def test_row_counts_pass_with_manifest_values() -> None:
    results = checks.check_row_counts(_expected_counts(), MANIFEST)
    assert len(results) == len(MANIFEST.tables)
    assert all(r.status == "PASSED" for r in results)
    assert checks.aggregate("V07_ROW_COUNTS", results).status == "PASSED"


def test_row_counts_expected_values_from_design() -> None:
    counts = _expected_counts()
    assert counts["dwh.dim_date"] == 3653
    assert counts["dwh.dim_time"] == 86401
    for key, n in counts.items():
        if key.startswith("dwh.fact_") or key.startswith("etl."):
            assert n == 0, key
        elif key not in ("dwh.dim_date", "dwh.dim_time"):
            assert n == 1, key


def test_row_counts_report_deviation_missing_and_extra() -> None:
    counts = _expected_counts()
    counts["dwh.fact_orders"] = 2
    del counts["etl.etl_watermark"]
    counts["dwh.extra_table"] = 5
    results = checks.check_row_counts(counts, MANIFEST)
    failed = {r.details[0]["table"]: r for r in results if r.status == "FAILED"}
    assert set(failed) == {"dwh.fact_orders", "etl.etl_watermark", "dwh.extra_table"}
    assert (failed["dwh.fact_orders"].expected, failed["dwh.fact_orders"].observed) == (0, 2)
    assert failed["etl.etl_watermark"].observed is None
    assert failed["dwh.extra_table"].expected is None
    agg = checks.aggregate("V07_ROW_COUNTS", results)
    assert agg.status == "FAILED" and len(agg.details) == 3


# ---------------------------------------------------------------------------
# check_unknown_members
# ---------------------------------------------------------------------------


def _unknown_row(table: str, overrides: dict | None = None) -> tuple:
    mt = MANIFEST.table(f"dwh.{table}")
    assert mt is not None
    values = dict(checks.UNKNOWN_MEMBER_VALUES[table])
    values["dwh_inserted_at"] = datetime(2026, 1, 1, tzinfo=timezone.utc)
    values.update(overrides or {})
    return tuple(values.get(c.name) for c in mt.columns)


def _unknown_conn(rows_by_table: dict[str, list[tuple]]) -> FakeConnection:
    def results(sql: str, params: object) -> list[tuple] | None:
        for table, rows in rows_by_table.items():
            if f'"dwh"."{table}"' in sql:
                return rows
        return None

    return FakeConnection(results)


def _all_unknown_rows() -> dict[str, list[tuple]]:
    return {t: [_unknown_row(t)] for t in checks.UNKNOWN_MEMBER_VALUES}


def test_unknown_members_pass() -> None:
    conn = _unknown_conn(_all_unknown_rows())
    results = checks.check_unknown_members(conn, MANIFEST)
    assert len(results) == 6
    assert all(r.status == "PASSED" for r in results), [r for r in results if r.status != "PASSED"]
    # Chỉ đọc, tham số khóa -1, không commit/rollback.
    assert conn.commit_count == 0 and conn.rollback_count == 0
    assert all(e[2] == (-1,) for e in conn.events if e[0] == "execute")
    assert all(sql.startswith("SELECT ") for sql in conn.executed)


def test_unknown_members_wrong_value_missing_row_and_null_audit() -> None:
    rows = _all_unknown_rows()
    rows["dim_member"] = [_unknown_row("dim_member", {"member_name": "X", "is_current": False})]
    rows["dim_account"] = []
    rows["dim_contract"] = [_unknown_row("dim_contract", {"dwh_inserted_at": None})]
    rows["dim_date"] = [_unknown_row("dim_date", {"full_date": date(2026, 1, 1)})]
    results = {r.details[0]["table"]: r for r in checks.check_unknown_members(_unknown_conn(rows), MANIFEST)}

    member = results["dwh.dim_member"]
    assert member.status == "FAILED"
    assert {d["column"] for d in member.details[1:]} == {"member_name", "is_current"}

    account = results["dwh.dim_account"]
    assert account.status == "FAILED" and (account.expected, account.observed) == (1, 0)

    contract = results["dwh.dim_contract"]
    assert contract.status == "FAILED"
    assert contract.details[1:] == ({"column": "dwh_inserted_at", "expected": "NOT NULL", "observed": None},)

    d = results["dwh.dim_date"]
    assert d.details[1:] == ({"column": "full_date", "expected": None, "observed": "2026-01-01"},)

    assert results["dwh.dim_time"].status == "PASSED"
    assert results["dwh.dim_commodity"].status == "PASSED"


def test_unknown_member_natural_key_must_be_empty_string() -> None:
    rows = _all_unknown_rows()
    rows["dim_commodity"] = [_unknown_row("dim_commodity", {"commodity_code": None})]
    results = {r.details[0]["table"]: r for r in checks.check_unknown_members(_unknown_conn(rows), MANIFEST)}
    assert results["dwh.dim_commodity"].status == "FAILED"


# ---------------------------------------------------------------------------
# fetch_dim_date / fetch_dim_time
# ---------------------------------------------------------------------------


def test_fetch_dim_date_and_time() -> None:
    date_rows = [(-1, None, None, None, None, None, None, None),
                 (20260101, date(2026, 1, 1), 1, 1, 1, 2026, 4, False)]
    time_rows = [(-1, None, None, None, None), (0, time(0, 0, 0), 0, 0, 0)]
    conn = FakeConnection({'"dwh"."dim_date"': date_rows, '"dwh"."dim_time"': time_rows})
    assert checks.fetch_dim_date(conn) == [DateRow(*r) for r in date_rows]
    assert checks.fetch_dim_time(conn) == [TimeRow(*r) for r in time_rows]
    assert 'ORDER BY "date_key"' in conn.executed[0]
    assert 'ORDER BY "time_key"' in conn.executed[1]


def test_calendar_result() -> None:
    assert checks.calendar_result("V09_DIM_DATE_CONTENT", [], 3653, 3653).status == "PASSED"


# ---------------------------------------------------------------------------
# run_constraint_probes
# ---------------------------------------------------------------------------


def _probe_errors() -> list[tuple[str, BaseException]]:
    return [
        ("dwh_probe:P_FACT_FK_REJECT",
         make_pg_error("23503", "fk", constraint_name="fk_fact_orders_contract_key")),
        ("dwh_probe:P_DIM_DATE_MIN_REJECT",
         make_pg_error("23514", "check", constraint_name="ck_dim_date_min_date")),
        ("dwh_probe:P_FACT_DATE_FK_REJECT",
         make_pg_error("23503", "fk", constraint_name="fk_fact_orders_trade_date_key")),
        ("dwh_probe:P_FACT_NOT_NULL_REJECT", make_pg_error("23502", "not null")),
    ]


def _probe_conn(errors: list[tuple[str, BaseException]], counts: list[int] | None = None) -> FakeConnection:
    seq = iter(counts) if counts is not None else None

    def results(sql: str, params: object) -> list[tuple] | None:
        if "count(*)" in sql:
            return [(next(seq) if seq is not None else 7,)]
        return None

    return FakeConnection(results, errors)


def test_probes_all_pass_and_rollback_everything() -> None:
    conn = _probe_conn(_probe_errors())
    results = checks.run_constraint_probes(conn)
    assert [r.probe_id for r in results] == [*checks.PROBE_IDS, "P_ROLLBACK_ROW_COUNTS"]
    assert all(r.passed for r in results), [r for r in results if not r.passed]
    assert checks.probes_result(results).status == "PASSED"
    assert conn.commit_count == 0
    assert conn.events[-1] == ("rollback",)

    # Mỗi probe: SAVEPOINT → INSERT → ROLLBACK TO SAVEPOINT, theo đúng thứ tự.
    probe_sql = [s for s in conn.executed if "count(*)" not in s]
    assert len(probe_sql) == 3 * len(checks.PROBE_IDS)
    for i, probe_id in enumerate(checks.PROBE_IDS):
        sp, ins, rb = probe_sql[3 * i:3 * i + 3]
        assert sp == f"SAVEPOINT dwh_probe_{i + 1}"
        assert f"dwh_probe:{probe_id}" in ins and "INSERT INTO dwh." in ins
        assert rb == f"ROLLBACK TO SAVEPOINT dwh_probe_{i + 1}"


def test_probe_parameters_are_synthetic_constants() -> None:
    conn = _probe_conn(_probe_errors())
    checks.run_constraint_probes(conn)
    params = {e[1].split("*/")[0]: e[2] for e in conn.events
              if e[0] == "execute" and "dwh_probe:" in e[1]}
    by_id = {k.split("dwh_probe:")[1].strip(): v for k, v in params.items()}
    assert by_id["P_FACT_UNKNOWN_OK"] == ("probe-0001", -1, -1, -1, -1, -1, -1)
    assert by_id["P_FACT_FK_REJECT"][4] == 987654321
    assert by_id["P_FACT_DATE_FK_REJECT"][1] == 20251231
    assert by_id["P_FACT_NOT_NULL_REJECT"][6] is None
    # 2025-12-31 là thứ Tư.
    assert by_id["P_DIM_DATE_MIN_REJECT"] == (20251231, date(2025, 12, 31), 31, 12, 4, 2025, 3, False)


def test_probe_fails_when_insert_not_rejected_or_wrong_constraint() -> None:
    errors = _probe_errors()
    errors = [e for e in errors if "P_FACT_FK_REJECT" not in e[0]]            # không bị chặn
    errors = [(m, make_pg_error("23514", "x", constraint_name="ck_other"))   # sai constraint
              if "P_DIM_DATE_MIN_REJECT" in m else (m, e) for m, e in errors]
    errors.append(("dwh_probe:P_FACT_UNKNOWN_OK", make_pg_error("23503", "fk")))  # -1 bị từ chối
    results = {r.probe_id: r for r in checks.run_constraint_probes(_probe_conn(errors))}
    assert not results["P_FACT_FK_REJECT"].passed
    assert results["P_FACT_FK_REJECT"].observed_sqlstate is None
    assert not results["P_DIM_DATE_MIN_REJECT"].passed
    assert results["P_DIM_DATE_MIN_REJECT"].observed_constraint == "ck_other"
    assert not results["P_FACT_UNKNOWN_OK"].passed
    assert results["P_FACT_DATE_FK_REJECT"].passed
    assert checks.probes_result(list(results.values())).status == "FAILED"


def test_probe_detects_row_count_change_after_rollback() -> None:
    # 2 bảng đếm trước (7, 7), 2 bảng đếm sau (7, 8).
    results = checks.run_constraint_probes(_probe_conn(_probe_errors(), counts=[7, 7, 7, 8]))
    last = results[-1]
    assert last.probe_id == "P_ROLLBACK_ROW_COUNTS" and not last.passed
    assert last.expected == {"dwh.dim_date": 7, "dwh.fact_orders": 7}
    assert last.observed == {"dwh.dim_date": 7, "dwh.fact_orders": 8}


def test_probes_rollback_on_unexpected_exception() -> None:
    conn = _probe_conn([("dwh_probe:P_DIM_DATE_MIN_REJECT", RuntimeError("boom"))])
    with pytest.raises(RuntimeError):
        checks.run_constraint_probes(conn)
    assert conn.commit_count == 0
    assert conn.events[-1] == ("rollback",)


def test_probes_require_autocommit_off() -> None:
    conn = _probe_conn([])
    conn.autocommit = True
    with pytest.raises(ValueError):
        checks.run_constraint_probes(conn)
    assert conn.executed == []


def test_details_capped() -> None:
    many = [CheckResult("X", "FAILED", 0, 1) for _ in range(500)]
    agg = checks.aggregate("V07_ROW_COUNTS", many)
    assert len(agg.details) == checks.MAX_DETAILS
    assert agg.details[-1] == {"omitted": 500 - (checks.MAX_DETAILS - 1)}
