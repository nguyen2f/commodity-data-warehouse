"""Đọc DWH cho Source_Reconciler và Health_Checker (Req 9.4, 9.7, 10.1–10.3, design mục 12).

- ``dwh_aggregate``: số dòng, số khóa phân biệt và tổng mỗi cột số đo của một bảng ``dwh`` theo
  Recon_Manifest; bỏ dòng Unknown_Member (Surrogate_Key ``-1``); ``DIM_SCD2`` đếm khóa nghiệp vụ
  phân biệt (mỗi ``member_code`` một dòng dù có nhiều phiên bản).
- ``read_watermarks``, ``last_succeeded_job``, ``last_job``, ``dq_counts``: đọc schema ``etl``.
- ``internal_checks``: ``IC_SUMMARY_ORDERS``, ``IC_SUMMARY_TRADES``, ``IC_MEMBER_CURRENT``.
- ``dwh_key_rows``: khóa và số đo từng dòng (bỏ khóa ``-1``) cho kiểm mức khóa PA5-20; chỉ chạy cho
  bảng ``FAIL``/``DWH_GREATER``, kết quả chỉ dùng trong bộ nhớ.

Mọi câu lệnh là ``SELECT``; định danh lấy từ Recon_Manifest được ghép bằng
``psycopg2.sql.Identifier``, giá trị truyền bằng bind param. Module không mở, đóng, commit hay
rollback kết nối: người gọi mở phiên read-only (``dwh_session.dwh_read_only``) và quản lý nó.
Cột dùng ở đây khớp ``001_create_technical_tables.sql``, ``002_create_dimensions.sql`` và
``003_create_facts.sql``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from psycopg2 import sql as pgsql

from .models import IC_MEMBER_CURRENT, InternalCheck, Watermark
from .recon_manifest import DWH_SCHEMA, ReconTable

__all__ = [
    "IC_MEMBER_CURRENT",
    "IC_SUMMARY_ORDERS",
    "IC_SUMMARY_TRADES",
    "INTERNAL_CHECK_CODES",
    "UNKNOWN_KEY",
    "DwhAggregate",
    "build_aggregate_query",
    "build_key_rows_query",
    "dq_counts",
    "dwh_aggregate",
    "dwh_key_rows",
    "internal_checks",
    "last_job",
    "last_succeeded_job",
    "read_watermarks",
]

UNKNOWN_KEY = -1
JOB_SUCCEEDED = "SUCCEEDED"

IC_SUMMARY_ORDERS = "IC_SUMMARY_ORDERS"
IC_SUMMARY_TRADES = "IC_SUMMARY_TRADES"
INTERNAL_CHECK_CODES: tuple[str, ...] = (IC_SUMMARY_ORDERS, IC_SUMMARY_TRADES, IC_MEMBER_CURRENT)


@dataclass(frozen=True)
class DwhAggregate:
    """DWH_Aggregate của một bảng: số dòng (bỏ khóa ``-1``), số khóa phân biệt, tổng số đo theo cột DWH."""

    rows: int
    distinct_keys: int
    measures: Mapping[str, Decimal]


# ---------------------------------------------------------------------------
# Tiện ích
# ---------------------------------------------------------------------------


def _fetch(conn: Any, query: Any, params: Any = None) -> list[Any]:
    cur = conn.cursor()
    try:
        cur.execute(query, params)
        return list(cur.fetchall())
    finally:
        cur.close()


def _int(value: Any) -> int:
    return 0 if value is None else int(value)


def _dec(value: Any) -> Decimal:
    if value is None:
        return Decimal(0)
    if isinstance(value, Decimal):
        return value
    if isinstance(value, float):
        return Decimal(str(value))
    return Decimal(value)


def _text(value: Any) -> str:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8")
    return str(value)


# ---------------------------------------------------------------------------
# DWH_Aggregate (Req 9.7)
# ---------------------------------------------------------------------------


def build_aggregate_query(table: ReconTable, schema: str = DWH_SCHEMA) -> pgsql.Composed:
    """Câu ``SELECT`` tổng hợp của một bảng Recon_Manifest (thuần, không kết nối).

    Cột kết quả theo thứ tự: số dòng, số khóa phân biệt, rồi tổng từng cột số đo (``coalesce`` về 0).
    ``DIM_SCD2`` không có số đo và đếm khóa nghiệp vụ phân biệt ở cả hai cột đầu.
    """
    key = pgsql.Identifier(table.key)
    if table.kind == "DIM_SCD2":
        rows_expr = pgsql.SQL("count(DISTINCT {k})").format(k=key)
    else:
        rows_expr = pgsql.SQL("count(*)")
    parts: list[pgsql.Composable] = [rows_expr, pgsql.SQL("count(DISTINCT {k})").format(k=key)]
    for m in table.measures:
        parts.append(pgsql.SQL("coalesce(sum({m}), 0)").format(m=pgsql.Identifier(m)))
    return pgsql.SQL("SELECT {cols} FROM {rel} WHERE {sk} <> %(unknown)s").format(
        cols=pgsql.SQL(", ").join(parts),
        rel=pgsql.Identifier(schema, table.dwh_table),
        sk=pgsql.Identifier(table.surrogate_key),
    )


def dwh_aggregate(conn: Any, table: ReconTable, schema: str = DWH_SCHEMA) -> DwhAggregate:
    """DWH_Aggregate của ``table`` trên kết nối read-only ``conn``."""
    if table.kind == "DIM_SCD2" and table.measures:
        raise ValueError(f"{table.dwh_table}: DIM_SCD2 không có cột số đo")
    rows = _fetch(conn, build_aggregate_query(table, schema), {"unknown": UNKNOWN_KEY})
    row = tuple(rows[0]) if rows else (0, 0) + (None,) * len(table.measures)
    return DwhAggregate(
        rows=_int(row[0]),
        distinct_keys=_int(row[1]),
        measures={m: _dec(row[2 + i]) for i, m in enumerate(table.measures)},
    )


def build_key_rows_query(table: ReconTable, schema: str = DWH_SCHEMA) -> pgsql.Composed:
    """``SELECT`` khóa và cột số đo của mọi dòng (bỏ khóa ``-1``) cho kiểm mức khóa PA5-20 (thuần)."""
    cols: list[pgsql.Composable] = [pgsql.Identifier(table.key)]
    cols += [pgsql.Identifier(m) for m in table.measures]
    return pgsql.SQL("SELECT {cols} FROM {rel} WHERE {sk} <> %(unknown)s").format(
        cols=pgsql.SQL(", ").join(cols),
        rel=pgsql.Identifier(schema, table.dwh_table),
        sk=pgsql.Identifier(table.surrogate_key),
    )


def dwh_key_rows(conn: Any, table: ReconTable, schema: str = DWH_SCHEMA) -> list[tuple[Any, dict[str, Decimal | None]]]:
    """``[(khóa, {cột số đo: giá trị})]`` của ``table`` trên kết nối read-only (PA5-20).

    Chỉ ``SELECT``; giá trị khóa chỉ nằm trong bộ nhớ của người gọi (không in, không ghi). Số đo
    ``NULL`` giữ ``None`` (``compute_key_check`` bỏ qua như ``sum`` của SQL).
    """
    out: list[tuple[Any, dict[str, Decimal | None]]] = []
    for r in _fetch(conn, build_key_rows_query(table, schema), {"unknown": UNKNOWN_KEY}):
        values = {m: (None if r[1 + i] is None else _dec(r[1 + i])) for i, m in enumerate(table.measures)}
        out.append((r[0], values))
    return out


# ---------------------------------------------------------------------------
# Schema etl (Req 9.4)
# ---------------------------------------------------------------------------

_WATERMARK_SQL = (
    "SELECT table_name, watermark_column, last_watermark_value, last_watermark_type, updated_at"
    " FROM etl.etl_watermark ORDER BY table_name"
)
_LAST_SUCCEEDED_SQL = (
    "SELECT job_id, end_time FROM etl.etl_job_log WHERE status = %(s)s"
    " ORDER BY end_time DESC NULLS LAST, job_id DESC LIMIT 1"
)
_LAST_JOB_SQL = "SELECT job_id, status, start_time FROM etl.etl_job_log ORDER BY start_time DESC, job_id DESC LIMIT 1"
_DQ_SQL = (
    "SELECT table_name, rule_code, count(*) AS n FROM etl.data_quality_log WHERE job_id = %(j)s"
    " GROUP BY table_name, rule_code ORDER BY table_name, rule_code"
)


def read_watermarks(conn: Any) -> dict[str, Watermark]:
    """Mọi dòng ``etl.etl_watermark`` theo ``table_name`` (tên bảng nguồn logic, Local_Only)."""
    out: dict[str, Watermark] = {}
    for r in _fetch(conn, _WATERMARK_SQL):
        name = _text(r[0])
        out[name] = Watermark(
            table_name=name,
            column=_text(r[1]),
            value=None if r[2] is None else _text(r[2]),
            wm_type=_text(r[3]),
            updated_at=r[4],
        )
    return out


def last_succeeded_job(conn: Any) -> tuple[int, datetime | None] | None:
    """``(job_id, end_time)`` của Job_Run ``SUCCEEDED`` gần nhất; ``None`` khi chưa có."""
    rows = _fetch(conn, _LAST_SUCCEEDED_SQL, {"s": JOB_SUCCEEDED})
    if not rows:
        return None
    return int(rows[0][0]), rows[0][1]


def last_job(conn: Any) -> tuple[int, str, datetime] | None:
    """``(job_id, status, start_time)`` của Job_Run gần nhất theo ``start_time``; ``None`` khi chưa có."""
    rows = _fetch(conn, _LAST_JOB_SQL)
    if not rows:
        return None
    return int(rows[0][0]), _text(rows[0][1]), rows[0][2]


def dq_counts(conn: Any, job_id: int) -> dict[str, dict[str, int]]:
    """``{bảng dwh: {rule_code: số dòng}}`` của ``etl.data_quality_log`` cho ``job_id``."""
    out: dict[str, dict[str, int]] = {}
    for r in _fetch(conn, _DQ_SQL, {"j": int(job_id)}):
        out.setdefault(_text(r[0]), {})[_text(r[1])] = _int(r[2])
    return out


# ---------------------------------------------------------------------------
# DWH_Internal_Check (Req 10.1–10.3)
# ---------------------------------------------------------------------------

_INTERNAL_SQL: tuple[tuple[str, str], ...] = (
    (
        IC_SUMMARY_ORDERS,
        "SELECT (SELECT coalesce(sum(order_count), 0) FROM dwh.fact_daily_trading_summary),"
        " (SELECT count(*) FROM dwh.fact_orders)",
    ),
    (
        IC_SUMMARY_TRADES,
        "SELECT (SELECT coalesce(sum(trade_row_count), 0) FROM dwh.fact_daily_trading_summary),"
        " (SELECT count(*) FROM dwh.fact_trades)",
    ),
    (
        IC_MEMBER_CURRENT,
        "SELECT count(*), 0 FROM (SELECT member_code FROM dwh.dim_member WHERE member_key <> %(unknown)s"
        " GROUP BY member_code HAVING count(*) FILTER (WHERE is_current) <> 1) AS x",
    ),
)


def internal_checks(conn: Any) -> list[InternalCheck]:
    """Ba DWH_Internal_Check theo thứ tự ``INTERNAL_CHECK_CODES``.

    ``IC_MEMBER_CURRENT``: ``left`` là số ``member_code`` (khác Unknown_Member) không có đúng một dòng
    ``is_current = true``; ``right = 0``.
    """
    out: list[InternalCheck] = []
    for code, query in _INTERNAL_SQL:
        params: Mapping[str, Any] | None = {"unknown": UNKNOWN_KEY} if "%(unknown)s" in query else None
        rows = _fetch(conn, query, params)
        row: Sequence[Any] = rows[0] if rows else (0, 0)
        out.append(InternalCheck(code=code, left=_int(row[0]), right=_int(row[1])))
    return out
