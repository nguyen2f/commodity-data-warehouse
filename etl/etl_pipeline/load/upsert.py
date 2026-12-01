"""Upsert idempotent từ Staging_Table vào Dimension SCD_Type_1 và Fact (DP-5, D8; Req 10, 12).

Câu lệnh (một câu cho mỗi bảng)::

    WITH up AS (
        INSERT INTO dwh.<bảng> AS tgt (<cột>, dwh_job_id)
        SELECT <cột>, %(job_id)s FROM pg_temp.stg_<bảng> [WHERE <khóa> IS NOT NULL AND <khóa> <> '']
        ON CONFLICT (<khóa>) DO UPDATE
           SET <cột khác khóa> = EXCLUDED.<cột>, ..., dwh_updated_at = now(), dwh_job_id = EXCLUDED.dwh_job_id
         WHERE ROW(tgt.<cột khác khóa>...) IS DISTINCT FROM ROW(EXCLUDED.<cột khác khóa>...)
        RETURNING (tgt.xmax = 0) AS inserted
    )
    SELECT count(*) FILTER (WHERE inserted), count(*) FILTER (WHERE NOT inserted) FROM up

- ``<khóa>`` là cột của unique constraint ``uq_*`` (Natural_Key của Dimension, Business_Key của
  Fact); bảng và khóa phải khớp ``SCD1_KEYS``/``FACT_KEYS``, nên ``ON CONFLICT`` luôn có ràng buộc
  tương ứng.
- Dòng mới nhận ``dwh_job_id`` của Job_Run, ``dwh_inserted_at`` theo default của bảng. Dòng đã có chỉ
  được cập nhật khi giá trị khác (``IS DISTINCT FROM``), khi đó ghi ``dwh_updated_at = now()`` và
  ``dwh_job_id`` mới (Req 10.2, 12.3). Nạp lại cùng nguồn không đổi số dòng hay nội dung (Req 10.6,
  12.5).
- Dimension bỏ qua dòng có Natural_Key null/rỗng ở câu ``SELECT`` để không bao giờ ghi đè
  Unknown_Member (khóa ``''``, Surrogate_Key ``-1``); Transformer vốn đã loại các dòng này (L6).
- Không có cột Surrogate_Key hay cột kiểm toán trong ``columns``.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from psycopg2 import sql

from ..models import UpsertCounts
from .common import (
    AUDIT_COLUMNS,
    FACT_KEYS,
    SCD1_KEYS,
    SURROGATE_KEYS,
    Statement,
    check_identifiers,
    dwh_table as _dwh_table,
)
from .staging import staging_identifier, staging_name

__all__ = [
    "build_upsert",
    "build_upsert_fact",
    "build_upsert_scd1",
    "run_upsert",
    "upsert_fact",
    "upsert_scd1",
]


def _check_job_id(job_id: Any) -> int:
    if isinstance(job_id, bool) or not isinstance(job_id, int) or job_id < 1:
        raise ValueError("job_id phải là số nguyên dương")
    return job_id


def build_upsert(
    dwh_table: str,
    key_column: str,
    columns: Sequence[str],
    job_id: int,
    *,
    skip_empty_key: bool,
) -> Statement:
    """Builder thuần cho câu upsert (xem docstring module). ``params = {"job_id": job_id}``."""
    cols = check_identifiers(columns)
    if key_column not in cols:
        raise ValueError(f"{dwh_table}: thiếu cột khóa {key_column} trong danh sách cột")
    forbidden = [c for c in cols if c in AUDIT_COLUMNS or c == SURROGATE_KEYS.get(dwh_table)]
    if forbidden:
        raise ValueError(f"{dwh_table}: cột do DWH quản lý không được upsert: {', '.join(forbidden)}")
    job_id = _check_job_id(job_id)

    target = _dwh_table(dwh_table)
    stg = staging_identifier(staging_name(dwh_table))
    key = sql.Identifier(key_column)
    ident = [sql.Identifier(c) for c in cols]
    others = [c for c in cols if c != key_column]

    where = (
        sql.SQL(" WHERE {k} IS NOT NULL AND {k} <> ''").format(k=key) if skip_empty_key else sql.SQL("")
    )
    if others:
        sets = [sql.SQL("{c} = EXCLUDED.{c}").format(c=sql.Identifier(c)) for c in others]
        sets.append(sql.SQL("dwh_updated_at = now()"))
        sets.append(sql.SQL("dwh_job_id = EXCLUDED.dwh_job_id"))
        conflict = sql.SQL(
            "ON CONFLICT ({key}) DO UPDATE SET {sets} WHERE ROW({old}) IS DISTINCT FROM ROW({new})"
        ).format(
            key=key,
            sets=sql.SQL(", ").join(sets),
            old=sql.SQL(", ").join(sql.SQL("tgt.{}").format(sql.Identifier(c)) for c in others),
            new=sql.SQL(", ").join(sql.SQL("EXCLUDED.{}").format(sql.Identifier(c)) for c in others),
        )
    else:  # chỉ có cột khóa: không có gì để cập nhật
        conflict = sql.SQL("ON CONFLICT ({key}) DO NOTHING").format(key=key)

    query = sql.SQL(
        "WITH up AS ("
        "INSERT INTO {target} AS tgt ({cols}, dwh_job_id) "
        "SELECT {cols}, {job_id} FROM {stg}{where} "
        "{conflict} "
        "RETURNING (tgt.xmax = 0) AS inserted"
        ") SELECT count(*) FILTER (WHERE inserted), count(*) FILTER (WHERE NOT inserted) FROM up"
    ).format(
        target=target,
        cols=sql.SQL(", ").join(ident),
        job_id=sql.Placeholder("job_id"),
        stg=stg,
        where=where,
        conflict=conflict,
    )
    return Statement(query, {"job_id": job_id})


def _expect_key(kind: str, keys: dict[str, str] | Any, table: str, key_column: str) -> None:
    expected = keys.get(table)
    if expected is None:
        raise ValueError(f"{table} không phải bảng {kind}")
    if key_column != expected:
        raise ValueError(f"{table}: khóa upsert phải là {expected}, nhận {key_column}")


def build_upsert_scd1(dwh_table: str, natural_key: str, columns: Sequence[str], job_id: int) -> Statement:
    _expect_key("Dimension SCD_Type_1", SCD1_KEYS, dwh_table, natural_key)
    return build_upsert(dwh_table, natural_key, columns, job_id, skip_empty_key=True)


def build_upsert_fact(fact_table: str, business_key: str, columns: Sequence[str], job_id: int) -> Statement:
    _expect_key("Fact", FACT_KEYS, fact_table, business_key)
    return build_upsert(fact_table, business_key, columns, job_id, skip_empty_key=False)


def run_upsert(conn: Any, stmt: Statement) -> UpsertCounts:
    """Chạy câu upsert; đọc ``(inserted, updated)`` từ dòng kết quả."""
    with conn.cursor() as cur:
        cur.execute(stmt.query, stmt.params)
        row = cur.fetchone()
    if row is None:
        return UpsertCounts(inserted=0, updated=0)
    inserted, updated = (row[0], row[1]) if not isinstance(row, dict) else tuple(row.values())[:2]
    return UpsertCounts(inserted=int(inserted or 0), updated=int(updated or 0))


def upsert_scd1(
    conn: Any, dwh_table: str, natural_key: str, columns: Sequence[str], job_id: int
) -> UpsertCounts:
    """Upsert Staging_Table của ``dwh_table`` vào Dimension SCD_Type_1 (Req 10.1, 10.2)."""
    return run_upsert(conn, build_upsert_scd1(dwh_table, natural_key, columns, job_id))


def upsert_fact(
    conn: Any, fact_table: str, business_key: str, columns: Sequence[str], job_id: int
) -> UpsertCounts:
    """Upsert Staging_Table của ``fact_table`` vào Fact theo Business_Key (Req 12.1, 12.3)."""
    return run_upsert(conn, build_upsert_fact(fact_table, business_key, columns, job_id))
