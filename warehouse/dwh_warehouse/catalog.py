"""Đọc catalog của Embedded_PG thành ``CatalogSnapshot`` (Req 19.2).

``read_catalog(conn, schemas)`` chỉ chạy ``SELECT`` trên ``pg_catalog`` và trả cấu trúc cùng
dạng với ``manifest.to_catalog_shape`` để ``manifest.diff`` so khớp:

- Cột: ``format_type(atttypid, atttypmod)`` (ví dụ ``character varying(20)``,
  ``timestamp with time zone``), ``attnotnull``, ``attidentity`` (``''`` hoặc ``'d'``/``'a'``),
  default qua ``pg_get_expr`` (ví dụ ``now()``), comment qua ``col_description``.
- Constraint ``p``/``u``/``f``/``c``: cột theo thứ tự trong ``conkey``; FK có bảng tham chiếu dạng
  ``schema.table`` (ghép từ ``pg_namespace``, không phụ thuộc ``search_path``) và cột tham chiếu
  theo thứ tự trong ``confkey``.
- Index: chỉ index không do constraint PK/unique/exclusion của chính bảng tạo; cột khóa theo thứ
  tự ``indkey`` (bỏ cột ``INCLUDE``; cột biểu thức lấy từ ``pg_get_indexdef``), ``indisunique``,
  predicate qua ``pg_get_expr(indpred, indrelid)``.

``row_counts(conn, tables)`` đếm dòng, tên bảng ghép bằng ``psycopg2.sql.Identifier``.

Module không đọc file cấu hình môi trường của repo, không đọc biến môi trường và không
commit/rollback: transaction
do người gọi quản lý.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from psycopg2 import sql as pgsql

from .models import CatalogSnapshot, ColumnSpec, ConstraintSpec, IndexSpec, TableSpec

__all__ = [
    "COLUMNS_SQL",
    "CONSTRAINTS_SQL",
    "CONSTRAINT_KINDS",
    "INDEXES_SQL",
    "SCHEMAS_SQL",
    "TABLES_SQL",
    "read_catalog",
    "row_counts",
    "split_table_name",
]

CONSTRAINT_KINDS = ("p", "u", "f", "c")

# Mỗi câu lệnh có comment nhận diện ở đầu để log và fake connection phân biệt được.
SCHEMAS_SQL = """/* dwh_catalog:schemas */
SELECT n.nspname
FROM pg_catalog.pg_namespace AS n
WHERE n.nspname = ANY(%s)
ORDER BY n.nspname"""

TABLES_SQL = """/* dwh_catalog:tables */
SELECT n.nspname, c.relname, pg_catalog.obj_description(c.oid, 'pg_class')
FROM pg_catalog.pg_class AS c
JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
WHERE c.relkind = 'r'
  AND n.nspname = ANY(%s)
ORDER BY n.nspname, c.relname"""

COLUMNS_SQL = """/* dwh_catalog:columns */
SELECT n.nspname,
       c.relname,
       a.attnum,
       a.attname,
       pg_catalog.format_type(a.atttypid, a.atttypmod),
       a.attnotnull,
       a.attidentity::text,
       pg_catalog.pg_get_expr(d.adbin, d.adrelid),
       pg_catalog.col_description(c.oid, a.attnum)
FROM pg_catalog.pg_attribute AS a
JOIN pg_catalog.pg_class AS c ON c.oid = a.attrelid
JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
LEFT JOIN pg_catalog.pg_attrdef AS d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
WHERE c.relkind = 'r'
  AND a.attnum > 0
  AND NOT a.attisdropped
  AND n.nspname = ANY(%s)
ORDER BY n.nspname, c.relname, a.attnum"""

CONSTRAINTS_SQL = """/* dwh_catalog:constraints */
SELECT n.nspname,
       c.relname,
       con.conname,
       con.contype::text,
       k.ord,
       a.attname,
       rn.nspname,
       rc.relname,
       fa.attname
FROM pg_catalog.pg_constraint AS con
JOIN pg_catalog.pg_class AS c ON c.oid = con.conrelid
JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
LEFT JOIN LATERAL pg_catalog.unnest(con.conkey) WITH ORDINALITY AS k(attnum, ord) ON true
LEFT JOIN pg_catalog.pg_attribute AS a ON a.attrelid = con.conrelid AND a.attnum = k.attnum
LEFT JOIN pg_catalog.pg_class AS rc ON rc.oid = con.confrelid
LEFT JOIN pg_catalog.pg_namespace AS rn ON rn.oid = rc.relnamespace
LEFT JOIN pg_catalog.pg_attribute AS fa
       ON fa.attrelid = con.confrelid AND fa.attnum = con.confkey[k.ord::integer]
WHERE c.relkind = 'r'
  AND con.contype::text IN ('p', 'u', 'f', 'c')
  AND n.nspname = ANY(%s)
ORDER BY n.nspname, c.relname, con.conname, k.ord"""

INDEXES_SQL = """/* dwh_catalog:indexes */
SELECT n.nspname,
       c.relname,
       ic.relname,
       i.indisunique,
       pg_catalog.pg_get_expr(i.indpred, i.indrelid),
       k.ord,
       CASE WHEN k.attnum = 0
            THEN pg_catalog.pg_get_indexdef(i.indexrelid, k.ord::integer, true)
            ELSE a.attname::text
       END
FROM pg_catalog.pg_index AS i
JOIN pg_catalog.pg_class AS ic ON ic.oid = i.indexrelid
JOIN pg_catalog.pg_class AS c ON c.oid = i.indrelid
JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
LEFT JOIN LATERAL pg_catalog.unnest(i.indkey::pg_catalog.int2[]) WITH ORDINALITY AS k(attnum, ord) ON true
LEFT JOIN pg_catalog.pg_attribute AS a ON a.attrelid = i.indrelid AND a.attnum = k.attnum
WHERE c.relkind = 'r'
  AND n.nspname = ANY(%s)
  AND (k.ord IS NULL OR k.ord <= i.indnkeyatts)
  AND NOT EXISTS (
        SELECT 1
        FROM pg_catalog.pg_constraint AS own
        WHERE own.conindid = i.indexrelid
          AND own.conrelid = i.indrelid
          AND own.contype::text IN ('p', 'u', 'x'))
ORDER BY n.nspname, c.relname, ic.relname, k.ord"""


def _fetchall(conn: Any, query: str, params: tuple[Any, ...]) -> list[Any]:
    cur = conn.cursor()
    try:
        cur.execute(query, params)
        return list(cur.fetchall())
    finally:
        cur.close()


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8")
    return str(value)


def _opt_text(value: Any) -> str | None:
    return None if value is None else _text(value)


def read_catalog(conn: Any, schemas: Iterable[str] = ("dwh", "etl")) -> CatalogSnapshot:
    """Đọc bảng, cột, constraint, index, comment của các schema cho trước."""
    wanted = sorted(set(schemas))
    params = (wanted,)

    present = frozenset(_text(r[0]) for r in _fetchall(conn, SCHEMAS_SQL, params))

    table_comments: dict[str, str | None] = {}
    table_parts: dict[str, tuple[str, str]] = {}
    for schema, name, comment in _fetchall(conn, TABLES_SQL, params):
        key = f"{_text(schema)}.{_text(name)}"
        table_comments[key] = _opt_text(comment)
        table_parts[key] = (_text(schema), _text(name))

    columns: dict[str, list[tuple[int, ColumnSpec]]] = {k: [] for k in table_parts}
    for schema, table, attnum, name, type_, not_null, identity, default, comment in _fetchall(
        conn, COLUMNS_SQL, params
    ):
        key = f"{_text(schema)}.{_text(table)}"
        if key not in columns:
            continue
        columns[key].append(
            (
                int(attnum),
                ColumnSpec(
                    name=_text(name),
                    type=_text(type_),
                    not_null=bool(not_null),
                    identity=_text(identity).strip(),
                    default=_opt_text(default),
                    comment=_opt_text(comment),
                ),
            )
        )

    # (bảng, tên constraint) -> {kind, cols[(ord, col, ref_col)], ref_table}
    cons: dict[str, dict[str, dict[str, Any]]] = {k: {} for k in table_parts}
    for schema, table, conname, contype, ord_, col, ref_schema, ref_table, ref_col in _fetchall(
        conn, CONSTRAINTS_SQL, params
    ):
        key = f"{_text(schema)}.{_text(table)}"
        kind = _text(contype).strip()
        if key not in cons or kind not in CONSTRAINT_KINDS:
            continue
        entry = cons[key].setdefault(
            _text(conname), {"kind": kind, "cols": [], "ref_table": None}
        )
        if ref_table is not None and kind == "f":
            entry["ref_table"] = f"{_text(ref_schema)}.{_text(ref_table)}"
        if ord_ is not None and col is not None:
            entry["cols"].append((int(ord_), _text(col), _opt_text(ref_col)))

    idx: dict[str, dict[str, dict[str, Any]]] = {k: {} for k in table_parts}
    for schema, table, idxname, unique, predicate, ord_, col in _fetchall(conn, INDEXES_SQL, params):
        key = f"{_text(schema)}.{_text(table)}"
        if key not in idx:
            continue
        entry = idx[key].setdefault(
            _text(idxname),
            {"unique": bool(unique), "predicate": _opt_text(predicate), "cols": []},
        )
        if ord_ is not None and col is not None:
            entry["cols"].append((int(ord_), _text(col)))

    tables: dict[str, TableSpec] = {}
    for key in sorted(table_parts):
        schema, name = table_parts[key]
        col_specs = tuple(spec for _, spec in sorted(columns[key], key=lambda t: t[0]))
        con_specs = []
        for conname in sorted(cons[key]):
            entry = cons[key][conname]
            ordered = sorted(entry["cols"], key=lambda t: t[0])
            is_fk = entry["kind"] == "f"
            con_specs.append(
                ConstraintSpec(
                    name=conname,
                    kind=entry["kind"],
                    columns=tuple(c for _, c, _ in ordered),
                    ref_table=entry["ref_table"] if is_fk else None,
                    ref_columns=tuple(r for _, _, r in ordered if r is not None) if is_fk else (),
                )
            )
        idx_specs = []
        for idxname in sorted(idx[key]):
            entry = idx[key][idxname]
            idx_specs.append(
                IndexSpec(
                    name=idxname,
                    columns=tuple(c for _, c in sorted(entry["cols"], key=lambda t: t[0])),
                    unique=entry["unique"],
                    predicate=entry["predicate"],
                )
            )
        tables[key] = TableSpec(
            schema=schema,
            name=name,
            comment=table_comments[key],
            columns=col_specs,
            constraints=tuple(con_specs),
            indexes=tuple(idx_specs),
        )

    return CatalogSnapshot(schemas=present, tables=tables)


def split_table_name(qualified: str) -> tuple[str, str]:
    """Tách ``"schema.table"``; raise ``ValueError`` nếu thiếu schema hoặc tên bảng."""
    schema, sep, table = qualified.partition(".")
    if not sep or not schema or not table:
        raise ValueError(f"tên bảng phải có dạng schema.table: {qualified!r}")
    return schema, table


def row_counts(conn: Any, tables: Iterable[str]) -> dict[str, int]:
    """Đếm dòng mỗi bảng ``"schema.table"``; tên bảng ghép bằng ``psycopg2.sql.Identifier``."""
    counts: dict[str, int] = {}
    for qualified in tables:
        schema, table = split_table_name(qualified)
        query = pgsql.SQL("SELECT pg_catalog.count(*) FROM {}").format(pgsql.Identifier(schema, table))
        cur = conn.cursor()
        try:
            cur.execute(query)
            row = cur.fetchone()
        finally:
            cur.close()
        if row is None:
            raise RuntimeError(f"count(*) không trả dòng nào cho {qualified!r}")
        counts[qualified] = int(row[0])
    return counts
