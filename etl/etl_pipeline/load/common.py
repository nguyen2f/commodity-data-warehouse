"""Hỗ trợ chung của Loader: tên đối tượng DWH, kiểm tra định danh, hiển thị SQL, transaction.

Quy ước của mọi module ``load/*`` (D8, D13):

- Câu lệnh được dựng bằng ``psycopg2.sql`` (định danh qua ``sql.Identifier``, luôn kèm schema);
  giá trị chỉ đi qua bind param. Mỗi thao tác có một builder thuần ``build_*`` trả ``Statement``
  (``Composed`` + params) để unit test kiểm tra mà không cần database.
- Executor nhận một kết nối DB-API tới DWH_Target, chỉ chạy câu lệnh, **không** commit/rollback.
  Ranh giới transaction thuộc về Pipeline (mỗi bảng một transaction, Req 15.1); ``transaction``
  bên dưới là context manager tiện dụng cho việc đó.
- Không có ``TRUNCATE``/``DROP`` bảng đích; Staging_Table là ``TEMP TABLE ... ON COMMIT DROP`` nên
  tự biến mất khi transaction kết thúc (Req 15.4).

Tên bảng/cột ``dwh``/``etl`` dưới đây lấy từ Migration_Set Phase 2 (001–003) và Schema_Manifest;
đây là tên đích, không phải tên nguồn.
"""

from __future__ import annotations

import contextlib
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from psycopg2 import sql

__all__ = [
    "AUDIT_COLUMNS",
    "DIM_MEMBER",
    "DWH_SCHEMA",
    "ETL_SCHEMA",
    "FACT_KEYS",
    "SCD1_KEYS",
    "STAGING_SCHEMA",
    "SUMMARY_KEY",
    "SUMMARY_TABLE",
    "UNKNOWN_KEY",
    "Statement",
    "check_identifier",
    "check_identifiers",
    "dwh_table",
    "etl_table",
    "execute",
    "sql_text",
    "transaction",
]

DWH_SCHEMA = "dwh"
ETL_SCHEMA = "etl"
STAGING_SCHEMA = "pg_temp"  # bảng tạm của phiên; ghi rõ schema để không phụ thuộc search_path

UNKNOWN_KEY = -1

# Cột kiểm toán chung của mọi bảng dwh (Phase 2).
AUDIT_COLUMNS: tuple[str, str, str] = ("dwh_inserted_at", "dwh_updated_at", "dwh_job_id")

# Khóa upsert = cột của unique constraint uq_* (Schema_Manifest Phase 2).
SCD1_KEYS: Mapping[str, str] = {
    "dim_commodity": "commodity_code",  # uq_dim_commodity_commodity_code
    "dim_contract": "contract_code",  # uq_dim_contract_contract_code
    "dim_account": "account_no",  # uq_dim_account_account_no
}
FACT_KEYS: Mapping[str, str] = {
    "fact_orders": "order_id",  # uq_fact_orders_order_id
    "fact_order_events": "source_event_id",  # uq_fact_order_events_source_event_id
    "fact_trades": "trade_id",  # uq_fact_trades_trade_id
}
SURROGATE_KEYS: Mapping[str, str] = {
    "dim_commodity": "commodity_key",
    "dim_contract": "contract_key",
    "dim_account": "account_key",
    "dim_member": "member_key",
    "fact_orders": "order_key",
    "fact_order_events": "order_event_key",
    "fact_trades": "trade_key",
    "fact_daily_trading_summary": "summary_key",
}
DIM_MEMBER = "dim_member"
SUMMARY_TABLE = "fact_daily_trading_summary"
# uq_fact_daily_trading_summary_date_contract_member
SUMMARY_KEY: tuple[str, str, str] = ("summary_date_key", "contract_key", "member_key")

_IDENT = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


@dataclass(frozen=True)
class Statement:
    """Một câu lệnh đã dựng: ``query`` (``psycopg2.sql.Composed``) và bind ``params``."""

    query: sql.Composable
    params: Mapping[str, Any] | Sequence[Any] | None = None

    @property
    def text(self) -> str:
        """Văn bản SQL để đọc/kiểm tra (không cần kết nối)."""
        return sql_text(self.query)


def check_identifier(name: str) -> str:
    """Định danh hợp lệ: chữ thường, số, ``_``, không bắt đầu bằng số, tối đa 63 ký tự."""
    if not isinstance(name, str) or not _IDENT.match(name):
        raise ValueError(f"định danh không hợp lệ: {name!r}")
    return name


def check_identifiers(names: Sequence[str]) -> tuple[str, ...]:
    out = tuple(check_identifier(n) for n in names)
    if not out:
        raise ValueError("danh sách cột rỗng")
    if len(set(out)) != len(out):
        raise ValueError("danh sách cột có tên trùng")
    return out


def dwh_table(name: str) -> sql.Identifier:
    return sql.Identifier(DWH_SCHEMA, check_identifier(name))


def etl_table(name: str) -> sql.Identifier:
    return sql.Identifier(ETL_SCHEMA, check_identifier(name))


def _quote_ident(part: str) -> str:
    return '"' + part.replace('"', '""') + '"'


def sql_text(obj: sql.Composable) -> str:
    """Hiển thị một ``psycopg2.sql.Composable`` thành văn bản mà không cần kết nối.

    Dùng cho log và unit test (``Composable.as_string`` cần kết nối thật để quote). Định danh được
    bọc ``"..."``; ``Placeholder`` hiện là ``%(name)s``/``%s``; ``Literal`` hiện bằng ``repr``.
    """
    if isinstance(obj, sql.Composed):
        return "".join(sql_text(p) for p in obj.seq)
    if isinstance(obj, sql.SQL):
        return obj.string
    if isinstance(obj, sql.Identifier):
        return ".".join(_quote_ident(s) for s in obj.strings)
    if isinstance(obj, sql.Placeholder):
        return f"%({obj.name})s" if obj.name else "%s"
    if isinstance(obj, sql.Literal):
        return repr(obj.wrapped)
    raise TypeError(f"không hiển thị được {type(obj).__name__}")


def execute(conn: Any, stmt: Statement) -> Any:
    """Chạy ``stmt`` trên một cursor mới; trả ``(rowcount, fetchall | None)``."""
    with conn.cursor() as cur:
        cur.execute(stmt.query, stmt.params)
        rows = cur.fetchall() if getattr(cur, "description", None) is not None else None
        return getattr(cur, "rowcount", -1), rows


@contextlib.contextmanager
def transaction(conn: Any) -> Iterator[Any]:
    """Một transaction trên DWH_Target: commit khi khối chạy xong, rollback khi có ngoại lệ."""
    try:
        yield conn
    except BaseException:
        conn.rollback()
        raise
    else:
        conn.commit()
