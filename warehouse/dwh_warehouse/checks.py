"""Kiểm tra dữ liệu DWH tự sinh và probe ràng buộc trên Embedded_PG.

Req 1.5, 5.2, 5.3, 19.6, 19.7, 25.8.

- ``check_row_counts(counts, manifest)``: thuần. Mỗi bảng của manifest có đúng ``expected_rows``
  dòng (``fact_*`` và bảng ``etl`` = 0, Dimension nghiệp vụ = 1, ``dim_date`` = 3653,
  ``dim_time`` = 86401). Một ``CheckResult`` cho mỗi bảng; ``aggregate`` gộp thành ``V07``.
- ``check_unknown_members(conn, manifest)``: mỗi Dimension có đúng một dòng khóa ``-1`` với
  Natural_Key và giá trị theo bảng Unknown_Member của design; các cột không nêu là ``NULL``
  (trừ ``dwh_inserted_at`` có default).
- ``fetch_dim_date(conn)``, ``fetch_dim_time(conn)``: đọc toàn bộ ``dim_date``/``dim_time`` thành
  ``DateRow``/``TimeRow`` cho ``calendar_model.check_dim_date``/``check_dim_time``.
- ``run_constraint_probes(conn)``: một transaction, mỗi probe trong một ``SAVEPOINT`` riêng
  (luôn ``ROLLBACK TO SAVEPOINT`` sau probe, kể cả khi probe thành công), cuối cùng ``ROLLBACK``
  toàn bộ rồi đếm lại số dòng để xác nhận không đổi. Dữ liệu probe là hằng tổng hợp.

``SAVEPOINT``/``ROLLBACK`` ở đây là lệnh của Verification_Tool trên Embedded_PG, không nằm trong
Migration_File. Module không commit, không đọc file cấu hình hay biến môi trường.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Any

import psycopg2
from psycopg2 import sql as pgsql

from .calendar_model import (
    DATE_COLUMNS,
    TIME_COLUMNS,
    UNKNOWN_KEY,
    CalendarFinding,
    DateRow,
    TimeRow,
    expected_date_row,
)
from .catalog import row_counts
from .manifest import DWH_SCHEMA, SchemaManifest
from .models import CheckResult

__all__ = [
    "MAX_DETAILS",
    "PROBE_COUNT_TABLES",
    "PROBE_IDS",
    "ProbeResult",
    "UNKNOWN_MEMBER_NON_NULL",
    "UNKNOWN_MEMBER_VALUES",
    "aggregate",
    "calendar_result",
    "check_row_counts",
    "check_unknown_members",
    "fetch_dim_date",
    "fetch_dim_time",
    "probes_result",
    "run_constraint_probes",
]

MAX_DETAILS = 200

CHECK_ROW_COUNTS = "V07_ROW_COUNTS"
CHECK_UNKNOWN_MEMBERS = "V08_UNKNOWN_MEMBERS"
CHECK_CONSTRAINT_PROBES = "V11_CONSTRAINT_PROBES"

# Bảng Unknown_Member của design (Req 5.2, 5.3; D11, D12). Cột không nêu phải NULL.
UNKNOWN_MEMBER_VALUES: dict[str, dict[str, object]] = {
    "dim_date": {"date_key": UNKNOWN_KEY},
    "dim_time": {"time_key": UNKNOWN_KEY},
    "dim_commodity": {
        "commodity_key": UNKNOWN_KEY,
        "commodity_code": "",
        "commodity_name_vn": "Không xác định",
        "commodity_name_en": "Unknown",
    },
    "dim_contract": {
        "contract_key": UNKNOWN_KEY,
        "contract_code": "",
        "contract_name": "Không xác định",
        "commodity_key": UNKNOWN_KEY,
    },
    "dim_member": {
        "member_key": UNKNOWN_KEY,
        "member_code": "",
        "member_name": "Không xác định",
        "effective_from": datetime(1900, 1, 1, 0, 0, 0),
        "is_current": True,
    },
    "dim_account": {"account_key": UNKNOWN_KEY, "account_no": ""},
}
# Audit_Column có DEFAULT now(): chỉ yêu cầu khác NULL.
UNKNOWN_MEMBER_NON_NULL = frozenset({"dwh_inserted_at"})


# ---------------------------------------------------------------------------
# Tiện ích CheckResult
# ---------------------------------------------------------------------------


def _jsonable(v: object) -> object:
    if isinstance(v, (datetime, date, time)):
        return v.isoformat()
    if isinstance(v, (tuple, list)):
        return [_jsonable(x) for x in v]
    if isinstance(v, Mapping):
        return {str(k): _jsonable(x) for k, x in v.items()}
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    return repr(v)


def _cap(details: Sequence[dict]) -> tuple[dict, ...]:
    """Tối đa ``MAX_DETAILS`` mục; vượt thì giữ ``MAX_DETAILS - 1`` mục và ghi số mục bị bỏ."""
    if len(details) <= MAX_DETAILS:
        return tuple(details)
    kept = list(details[: MAX_DETAILS - 1])
    kept.append({"omitted": len(details) - len(kept)})
    return tuple(kept)


def _same(expected: object, observed: object) -> bool:
    if expected is None:
        return observed is None
    return type(expected) is type(observed) and expected == observed


def aggregate(check_id: str, results: Iterable[CheckResult]) -> CheckResult:
    """Gộp các ``CheckResult`` con thành một: ``FAILED`` khi có con ``FAILED``.

    ``expected``/``observed`` là số kết quả con và số con đạt; ``details`` gồm chi tiết của các
    con không đạt.
    """
    items = list(results)
    failed = [r for r in items if r.status == "FAILED"]
    details: list[dict] = []
    for r in failed:
        sub = {"check_id": r.check_id, "expected": _jsonable(r.expected), "observed": _jsonable(r.observed)}
        if r.details:
            sub["details"] = [_jsonable(d) for d in r.details]
        details.append(sub)
    return CheckResult(
        check_id=check_id,
        status="FAILED" if failed else "PASSED",
        expected=len(items),
        observed=len(items) - len(failed),
        details=_cap(details),
    )


def calendar_result(
    check_id: str, findings: Sequence[CalendarFinding], observed_rows: int, expected_rows: int
) -> CheckResult:
    """``CheckResult`` cho ``V09``/``V10`` từ finding của ``calendar_model``."""
    return CheckResult(
        check_id=check_id,
        status="FAILED" if findings else "PASSED",
        expected=expected_rows,
        observed=observed_rows,
        details=_cap([f.as_detail() for f in findings]),
    )


# ---------------------------------------------------------------------------
# Số dòng (V07)
# ---------------------------------------------------------------------------


def check_row_counts(counts: Mapping[str, int], manifest: SchemaManifest) -> list[CheckResult]:
    """Thuần. Một kết quả cho mỗi bảng của manifest (theo thứ tự manifest), rồi bảng thừa.

    Bảng thiếu trong ``counts`` → ``FAILED`` với ``observed = None``. Bảng có trong ``counts`` mà
    không có trong manifest → ``FAILED`` với ``expected = None``.
    """
    results: list[CheckResult] = []
    known = set()
    for t in manifest.tables:
        known.add(t.key)
        observed = counts.get(t.key)
        ok = observed is not None and observed == t.expected_rows
        results.append(CheckResult(
            check_id=CHECK_ROW_COUNTS,
            status="PASSED" if ok else "FAILED",
            expected=t.expected_rows,
            observed=observed,
            details=({"table": t.key},),
        ))
    for key in sorted(k for k in counts if k not in known):
        results.append(CheckResult(
            check_id=CHECK_ROW_COUNTS,
            status="FAILED",
            expected=None,
            observed=counts[key],
            details=({"table": key, "reason": "NOT_IN_MANIFEST"},),
        ))
    return results


# ---------------------------------------------------------------------------
# Unknown_Member (V08)
# ---------------------------------------------------------------------------


def _fetchall(conn: Any, query: Any, params: Any = None) -> list[Any]:
    cur = conn.cursor()
    try:
        cur.execute(query, params)
        return list(cur.fetchall())
    finally:
        cur.close()


def _unknown_member_mismatches(
    columns: Sequence[str], row: Sequence[Any], expected: Mapping[str, object]
) -> list[dict]:
    out: list[dict] = []
    for col, obs in zip(columns, row):
        if col in UNKNOWN_MEMBER_NON_NULL:
            if obs is None:
                out.append({"column": col, "expected": "NOT NULL", "observed": None})
            continue
        exp = expected.get(col)
        if not _same(exp, obs):
            out.append({"column": col, "expected": _jsonable(exp), "observed": _jsonable(obs)})
    for col in expected:
        if col not in columns:
            out.append({"column": col, "expected": _jsonable(expected[col]), "observed": "COLUMN_MISSING"})
    return out


def check_unknown_members(conn: Any, manifest: SchemaManifest) -> list[CheckResult]:
    """Một kết quả cho mỗi Dimension (``dim_*`` của manifest và của ``UNKNOWN_MEMBER_VALUES``).

    ``expected`` = 1 dòng khóa ``-1``; ``observed`` = số dòng khóa ``-1`` quan sát được;
    ``details`` liệt kê cột sai (cột, mong đợi, quan sát).
    """
    dims = {t.name: t for t in manifest.tables if t.schema == DWH_SCHEMA and t.name.startswith("dim_")}
    results: list[CheckResult] = []
    for name in sorted(set(dims) | set(UNKNOWN_MEMBER_VALUES)):
        table_key = f"{DWH_SCHEMA}.{name}"
        mt = dims.get(name)
        expected = UNKNOWN_MEMBER_VALUES.get(name)
        if mt is None or expected is None:
            reason = "NOT_IN_MANIFEST" if mt is None else "NO_EXPECTED_VALUES"
            results.append(CheckResult(CHECK_UNKNOWN_MEMBERS, "FAILED", 1, None,
                                       ({"table": table_key, "reason": reason},)))
            continue
        columns = [c.name for c in mt.columns]
        key_col = mt.primary_key.columns[0]
        query = pgsql.SQL("SELECT {cols} FROM {table} WHERE {key} = %s").format(
            cols=pgsql.SQL(", ").join(pgsql.Identifier(c) for c in columns),
            table=pgsql.Identifier(DWH_SCHEMA, name),
            key=pgsql.Identifier(key_col),
        )
        rows = _fetchall(conn, query, (UNKNOWN_KEY,))
        details: list[dict] = []
        if len(rows) == 1:
            details = _unknown_member_mismatches(columns, rows[0], expected)
        ok = len(rows) == 1 and not details
        results.append(CheckResult(
            check_id=CHECK_UNKNOWN_MEMBERS,
            status="PASSED" if ok else "FAILED",
            expected=1,
            observed=len(rows),
            details=_cap([{"table": table_key}, *details]),
        ))
    return results


# ---------------------------------------------------------------------------
# dim_date / dim_time
# ---------------------------------------------------------------------------


def _fetch_calendar(conn: Any, table: str, columns: Sequence[str], key: str) -> list[tuple]:
    query = pgsql.SQL("SELECT {cols} FROM {table} ORDER BY {key}").format(
        cols=pgsql.SQL(", ").join(pgsql.Identifier(c) for c in columns),
        table=pgsql.Identifier(DWH_SCHEMA, table),
        key=pgsql.Identifier(key),
    )
    return [tuple(r) for r in _fetchall(conn, query)]


def fetch_dim_date(conn: Any) -> list[DateRow]:
    """Mọi dòng ``dwh.dim_date`` theo ``date_key`` tăng dần."""
    return [DateRow(*r) for r in _fetch_calendar(conn, "dim_date", DATE_COLUMNS, "date_key")]


def fetch_dim_time(conn: Any) -> list[TimeRow]:
    """Mọi dòng ``dwh.dim_time`` theo ``time_key`` tăng dần."""
    return [TimeRow(*r) for r in _fetch_calendar(conn, "dim_time", TIME_COLUMNS, "time_key")]


# ---------------------------------------------------------------------------
# Probe ràng buộc (V11)
# ---------------------------------------------------------------------------

SQLSTATE_FOREIGN_KEY = "23503"
SQLSTATE_CHECK = "23514"
SQLSTATE_NOT_NULL = "23502"

PROBE_COUNT_TABLES: tuple[str, ...] = ("dwh.dim_date", "dwh.fact_orders")

_FACT_ORDERS_PROBE_SQL = (
    "INSERT INTO dwh.fact_orders (order_id, trade_date_key, created_date_key, created_time_key, "
    "contract_key, account_key, member_key) VALUES (%s, %s, %s, %s, %s, %s, %s)"
)
_DIM_DATE_PROBE_SQL = (
    "INSERT INTO dwh.dim_date (date_key, full_date, day_of_month, month, quarter, year, "
    "day_of_week, is_weekend) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
)
_PRE_LOAD_DATE = date(2025, 12, 31)  # ngày liền trước Load_Start_Date
_PRE_LOAD_DATE_KEY = 20251231
_MISSING_CONTRACT_KEY = 987654321


def _fact_orders_params(order_id: str, **overrides: Any) -> tuple[Any, ...]:
    values = {
        "trade_date_key": UNKNOWN_KEY,
        "created_date_key": UNKNOWN_KEY,
        "created_time_key": UNKNOWN_KEY,
        "contract_key": UNKNOWN_KEY,
        "account_key": UNKNOWN_KEY,
        "member_key": UNKNOWN_KEY,
    }
    values.update(overrides)
    return (order_id, values["trade_date_key"], values["created_date_key"], values["created_time_key"],
            values["contract_key"], values["account_key"], values["member_key"])


def _dim_date_params() -> tuple[Any, ...]:
    r = expected_date_row(_PRE_LOAD_DATE)
    return (r.date_key, r.full_date, r.day_of_month, r.month, r.quarter, r.year, r.day_of_week, r.is_weekend)


@dataclass(frozen=True)
class _Probe:
    probe_id: str
    sql: str
    params: tuple[Any, ...]
    expected_sqlstate: str | None      # None = câu lệnh phải thành công
    expected_constraint: str | None    # None = không so tên constraint


_PROBES: tuple[_Probe, ...] = (
    _Probe("P_FACT_UNKNOWN_OK", _FACT_ORDERS_PROBE_SQL, _fact_orders_params("probe-0001"), None, None),
    _Probe("P_FACT_FK_REJECT", _FACT_ORDERS_PROBE_SQL,
           _fact_orders_params("probe-0002", contract_key=_MISSING_CONTRACT_KEY),
           SQLSTATE_FOREIGN_KEY, "fk_fact_orders_contract_key"),
    _Probe("P_DIM_DATE_MIN_REJECT", _DIM_DATE_PROBE_SQL, _dim_date_params(),
           SQLSTATE_CHECK, "ck_dim_date_min_date"),
    _Probe("P_FACT_DATE_FK_REJECT", _FACT_ORDERS_PROBE_SQL,
           _fact_orders_params("probe-0003", trade_date_key=_PRE_LOAD_DATE_KEY),
           SQLSTATE_FOREIGN_KEY, "fk_fact_orders_trade_date_key"),
    _Probe("P_FACT_NOT_NULL_REJECT", _FACT_ORDERS_PROBE_SQL,
           _fact_orders_params("probe-0004", member_key=None),
           SQLSTATE_NOT_NULL, None),
)
PROBE_IDS: tuple[str, ...] = tuple(p.probe_id for p in _PROBES)
ROLLBACK_PROBE_ID = "P_ROLLBACK_ROW_COUNTS"


@dataclass(frozen=True)
class ProbeResult:
    """Kết quả một probe. ``expected_sqlstate = None`` nghĩa là câu lệnh phải thành công.

    Với ``P_ROLLBACK_ROW_COUNTS``, ``expected``/``observed`` là số dòng trước/sau probe.
    Không lưu thông báo lỗi PostgreSQL, chỉ SQLSTATE và tên constraint.
    """

    probe_id: str
    passed: bool
    expected_sqlstate: str | None
    expected_constraint: str | None
    observed_sqlstate: str | None
    observed_constraint: str | None
    expected: object = None
    observed: object = None

    def as_detail(self) -> dict:
        return {
            "probe_id": self.probe_id,
            "passed": self.passed,
            "expected_sqlstate": self.expected_sqlstate,
            "expected_constraint": self.expected_constraint,
            "observed_sqlstate": self.observed_sqlstate,
            "observed_constraint": self.observed_constraint,
            "expected": _jsonable(self.expected),
            "observed": _jsonable(self.observed),
        }


def _execute(conn: Any, query: str, params: Any = None) -> None:
    cur = conn.cursor()
    try:
        cur.execute(query, params)
    finally:
        cur.close()


def _run_probe(conn: Any, probe: _Probe, savepoint: str) -> ProbeResult:
    _execute(conn, f"SAVEPOINT {savepoint}")
    observed_state: str | None = None
    observed_constraint: str | None = None
    try:
        _execute(conn, f"/* dwh_probe:{probe.probe_id} */ {probe.sql}", probe.params)
    except psycopg2.Error as exc:
        observed_state = getattr(exc, "pgcode", None) or "UNKNOWN"
        diag = getattr(exc, "diag", None)
        observed_constraint = getattr(diag, "constraint_name", None) if diag is not None else None
    finally:
        # Luôn bỏ tác dụng của probe, kể cả khi thành công, để probe sau không bị ảnh hưởng.
        _execute(conn, f"ROLLBACK TO SAVEPOINT {savepoint}")
    if probe.expected_sqlstate is None:
        passed = observed_state is None
    else:
        passed = observed_state == probe.expected_sqlstate and (
            probe.expected_constraint is None or observed_constraint == probe.expected_constraint
        )
    return ProbeResult(probe.probe_id, passed, probe.expected_sqlstate, probe.expected_constraint,
                       observed_state, observed_constraint)


def run_constraint_probes(conn: Any, count_tables: Sequence[str] = PROBE_COUNT_TABLES) -> list[ProbeResult]:
    """Chạy 5 probe trong một transaction rồi ``ROLLBACK``; kết quả cuối là kiểm tra số dòng.

    ``conn`` phải ở chế độ ``autocommit = False`` (như Migration_Runner để lại). Không commit.
    """
    if getattr(conn, "autocommit", False):
        raise ValueError("run_constraint_probes cần connection với autocommit = False")
    conn.rollback()  # bắt đầu từ trạng thái sạch (các bước trước chỉ SELECT)
    before = row_counts(conn, count_tables)
    conn.rollback()
    results: list[ProbeResult] = []
    try:
        for i, probe in enumerate(_PROBES, start=1):
            results.append(_run_probe(conn, probe, f"dwh_probe_{i}"))
    finally:
        conn.rollback()
    after = row_counts(conn, count_tables)
    conn.rollback()
    results.append(ProbeResult(ROLLBACK_PROBE_ID, before == after, None, None, None, None,
                               expected=before, observed=after))
    return results


def probes_result(results: Sequence[ProbeResult]) -> CheckResult:
    """``V11_CONSTRAINT_PROBES``: đạt khi mọi probe (gồm kiểm tra số dòng) đạt."""
    failed = [r for r in results if not r.passed]
    return CheckResult(
        check_id=CHECK_CONSTRAINT_PROBES,
        status="FAILED" if failed or not results else "PASSED",
        expected=len(PROBE_IDS) + 1,
        observed=sum(1 for r in results if r.passed),
        details=_cap([r.as_detail() for r in results]),
    )
