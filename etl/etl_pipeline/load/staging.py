"""Staging_Table: bảng tạm chứa dòng đã biến đổi trước khi upsert (D8, Req 10.1, 12.1).

- ``create_staging(conn, dwh_table, columns)`` tạo ``pg_temp.stg_<dwh_table>`` bằng
  ``CREATE TEMP TABLE ... ON COMMIT DROP AS SELECT <cols> FROM dwh.<bảng> WITH NO DATA``: cột cùng
  kiểu với bảng đích, không mang ràng buộc hay identity, tự xóa khi transaction kết thúc. Vì vậy
  phải gọi trong transaction đang mở (kết nối không ở autocommit) và mỗi bảng đích chỉ có một
  Staging_Table trong một transaction.
- ``copy_into_staging(conn, staging, rows, columns)`` chèn dòng theo trang bằng ``INSERT ... VALUES``
  nhiều dòng với bind param.
- ``stage_rows`` gộp hai bước và từ chối khóa trùng (``ON CONFLICT DO UPDATE`` không cập nhật một
  dòng hai lần trong cùng câu lệnh).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from psycopg2 import sql

from .common import (
    AUDIT_COLUMNS,
    STAGING_SCHEMA,
    Statement,
    check_identifier,
    check_identifiers,
    dwh_table as _dwh_table,
)

__all__ = [
    "PAGE_SIZE",
    "STAGING_PREFIX",
    "build_create_staging",
    "build_insert_staging",
    "copy_into_staging",
    "create_staging",
    "duplicate_keys",
    "row_values",
    "stage_rows",
    "staging_identifier",
    "staging_name",
]

STAGING_PREFIX = "stg_"
PAGE_SIZE = 1000


def staging_name(dwh_table: str) -> str:
    """Tên Staging_Table của một bảng đích: ``stg_<dwh_table>``."""
    return check_identifier(STAGING_PREFIX + check_identifier(dwh_table))


def staging_identifier(staging: str) -> sql.Identifier:
    return sql.Identifier(STAGING_SCHEMA, check_identifier(staging))


def _check_columns(columns: Sequence[str]) -> tuple[str, ...]:
    cols = check_identifiers(columns)
    bad = [c for c in cols if c in AUDIT_COLUMNS]
    if bad:
        raise ValueError(f"cột kiểm toán do Loader đặt, không đưa vào Staging_Table: {', '.join(bad)}")
    return cols


def build_create_staging(dwh_table: str, columns: Sequence[str]) -> Statement:
    cols = _check_columns(columns)
    query = sql.SQL(
        "CREATE TEMP TABLE {stg} ON COMMIT DROP AS SELECT {cols} FROM {target} WITH NO DATA"
    ).format(
        stg=staging_identifier(staging_name(dwh_table)),
        cols=sql.SQL(", ").join(sql.Identifier(c) for c in cols),
        target=_dwh_table(dwh_table),
    )
    return Statement(query, None)


def build_insert_staging(staging: str, columns: Sequence[str], n_rows: int) -> Statement:
    """``INSERT INTO pg_temp.<staging> (<cols>) VALUES (%s, ...), ...`` cho ``n_rows`` dòng.

    ``params`` để trống: executor truyền danh sách giá trị phẳng theo thứ tự dòng rồi cột.
    """
    cols = _check_columns(columns)
    if n_rows < 1:
        raise ValueError("n_rows phải >= 1")
    one = sql.SQL("({})").format(sql.SQL(", ").join(sql.Placeholder() for _ in cols))
    query = sql.SQL("INSERT INTO {stg} ({cols}) VALUES {rows}").format(
        stg=staging_identifier(staging),
        cols=sql.SQL(", ").join(sql.Identifier(c) for c in cols),
        rows=sql.SQL(", ").join(one for _ in range(n_rows)),
    )
    return Statement(query, None)


def row_values(row: Any) -> Mapping[str, Any]:
    """Giá trị cột của một dòng: ``DimRow``/``FactRow`` (thuộc tính ``values``) hoặc ``Mapping``."""
    values = getattr(row, "values", None)
    if isinstance(values, Mapping):
        return values
    if isinstance(row, Mapping):
        return row
    raise TypeError("dòng phải là DimRow, FactRow hoặc Mapping")


def duplicate_keys(rows: Iterable[Any], key_columns: Sequence[str]) -> list[tuple[Any, ...]]:
    """Các giá trị khóa xuất hiện nhiều hơn một lần (thứ tự lần lặp đầu tiên)."""
    seen: set[tuple[Any, ...]] = set()
    dups: dict[tuple[Any, ...], None] = {}
    for row in rows:
        v = row_values(row)
        key = tuple(v.get(c) for c in key_columns)
        if key in seen:
            dups[key] = None
        seen.add(key)
    return list(dups)


def create_staging(conn: Any, dwh_table: str, columns: Sequence[str]) -> str:
    """Tạo Staging_Table cho ``dwh_table`` với ``columns``; trả tên Staging_Table."""
    stmt = build_create_staging(dwh_table, columns)
    with conn.cursor() as cur:
        cur.execute(stmt.query, stmt.params)
    return staging_name(dwh_table)


def copy_into_staging(
    conn: Any,
    staging: str,
    rows: Iterable[Any],
    columns: Sequence[str] | None = None,
    *,
    page_size: int = PAGE_SIZE,
) -> int:
    """Chèn ``rows`` vào ``pg_temp.<staging>``; trả số dòng đã chèn.

    ``columns`` mặc định là các khóa của dòng đầu tiên. Dòng thiếu cột → ``ValueError`` (không âm
    thầm điền null).
    """
    if page_size < 1:
        raise ValueError("page_size phải >= 1")
    cols: tuple[str, ...] | None = _check_columns(columns) if columns is not None else None
    total = 0
    page: list[Mapping[str, Any]] = []

    def flush() -> None:
        nonlocal total
        if not page:
            return
        assert cols is not None
        stmt = build_insert_staging(staging, cols, len(page))
        params = [v[c] for v in page for c in cols]
        with conn.cursor() as cur:
            cur.execute(stmt.query, params)
        total += len(page)
        page.clear()

    for row in rows:
        v = row_values(row)
        if cols is None:
            cols = _check_columns(list(v.keys()))
        missing = [c for c in cols if c not in v]
        if missing:
            raise ValueError(f"dòng thiếu cột: {', '.join(missing)}")
        page.append(v)
        if len(page) >= page_size:
            flush()
    flush()
    return total


def stage_rows(
    conn: Any,
    dwh_table: str,
    rows: Sequence[Any],
    columns: Sequence[str],
    key_columns: Sequence[str] | None = None,
    *,
    page_size: int = PAGE_SIZE,
) -> tuple[str, int]:
    """Tạo Staging_Table và chép ``rows`` vào; trả ``(tên staging, số dòng)``.

    Khi có ``key_columns``, khóa trùng giữa các dòng → ``ValueError`` (chỉ báo số khóa trùng, không
    in giá trị) trước khi chạm database.
    """
    if key_columns:
        dups = duplicate_keys(rows, key_columns)
        if dups:
            raise ValueError(f"{dwh_table}: {len(dups)} khóa trùng trong dòng cần nạp")
    staging = create_staging(conn, dwh_table, columns)
    n = copy_into_staging(conn, staging, rows, columns, page_size=page_size)
    return staging, n
