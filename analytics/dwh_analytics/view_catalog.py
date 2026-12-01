"""Đọc catalog view của Mart_Schema và so với View_Manifest (Req 9.2, design mục 4).

``read_view_catalog(conn, schema)`` chỉ chạy ``SELECT`` trên ``pg_catalog`` (``relkind = 'v'``) và
trả ``{tên view (không kèm schema): ((tên cột, kiểu), ...)}`` với cột theo ``attnum`` và kiểu là văn
bản ``format_type(atttypid, atttypmod)`` (ví dụ ``character varying(20)``, ``numeric(20,6)``,
``timestamp(6) without time zone``), cùng quy ước với ``dwh_warehouse.catalog`` của Phase 2: kiểu
so khớp nguyên văn, không chuẩn hóa thêm.

``diff_views(vm, catalog)`` thuần, trả danh sách khác biệt dạng văn bản (rỗng khi khớp) theo thứ tự
xác định: view thiếu, view thừa trong schema, rồi với mỗi view của manifest theo thứ tự manifest:
khác số cột, khác tên hoặc kiểu cột ở từng vị trí. Mỗi dòng bắt đầu bằng ``<schema>.<view>:``.

Module không commit/rollback (transaction do người gọi quản lý), không đọc biến môi trường hay file
cấu hình của repo.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .view_manifest import ViewManifest

__all__ = [
    "COLUMNS_SQL",
    "VIEWS_SQL",
    "ViewCatalog",
    "diff_views",
    "read_view_catalog",
]

#: ``{tên view: ((tên cột, kiểu format_type), ...)}``.
ViewCatalog = dict[str, tuple[tuple[str, str], ...]]

# Comment nhận diện ở đầu mỗi câu lệnh để log và fake connection phân biệt được.
VIEWS_SQL = """/* dwh_view_catalog:views */
SELECT c.relname, pg_catalog.obj_description(c.oid, 'pg_class')
FROM pg_catalog.pg_class AS c
JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
WHERE c.relkind = 'v'
  AND n.nspname = %s
ORDER BY c.relname"""

COLUMNS_SQL = """/* dwh_view_catalog:columns */
SELECT c.relname,
       a.attnum,
       a.attname,
       pg_catalog.format_type(a.atttypid, a.atttypmod)
FROM pg_catalog.pg_attribute AS a
JOIN pg_catalog.pg_class AS c ON c.oid = a.attrelid
JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
WHERE c.relkind = 'v'
  AND a.attnum > 0
  AND NOT a.attisdropped
  AND n.nspname = %s
ORDER BY c.relname, a.attnum"""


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


def read_view_catalog(conn: Any, schema: str = "mart") -> ViewCatalog:
    """Đọc mọi view (``relkind = 'v'``) của ``schema`` và cột của chúng theo ``attnum``.

    View không có cột nào (không xảy ra với PostgreSQL nhưng an toàn với dữ liệu giả) vẫn có mặt
    với tuple rỗng. Schema không tồn tại cho kết quả rỗng.
    """
    params = (schema,)
    names = [_text(r[0]) for r in _fetchall(conn, VIEWS_SQL, params)]
    columns: dict[str, list[tuple[int, str, str]]] = {name: [] for name in names}
    for relname, attnum, attname, type_ in _fetchall(conn, COLUMNS_SQL, params):
        key = _text(relname)
        if key not in columns:
            continue
        columns[key].append((int(attnum), _text(attname), _text(type_)))
    return {
        name: tuple((col, typ) for _, col, typ in sorted(columns[name], key=lambda t: t[0]))
        for name in sorted(columns)
    }


def diff_views(vm: ViewManifest, catalog: Mapping[str, Sequence[tuple[str, str]]]) -> list[str]:
    """Thuần: khác biệt giữa View_Manifest và catalog view của ``vm.schema``; rỗng khi khớp.

    Báo view có trong manifest nhưng thiếu trong catalog, view có trong catalog nhưng không có trong
    manifest, khác số cột, và khác tên hoặc kiểu cột ở vị trí ``i`` (đánh số từ 1, theo ``attnum``).
    """
    out: list[str] = []
    expected = {spec.name: spec for spec in vm.views}

    for spec in vm.views:
        if spec.name not in catalog:
            out.append(f"{vm.schema}.{spec.name}: view thiếu trong catalog")
    for name in sorted(set(catalog) - set(expected)):
        out.append(f"{vm.schema}.{name}: view thừa, không có trong View_Manifest")

    for spec in vm.views:
        if spec.name not in catalog:
            continue
        where = f"{vm.schema}.{spec.name}"
        observed = [(str(c), str(t)) for c, t in catalog[spec.name]]
        wanted = [(c.name, c.type) for c in spec.columns]
        if len(observed) != len(wanted):
            out.append(f"{where}: số cột {len(observed)} khác View_Manifest {len(wanted)}")
        for i, (exp, obs) in enumerate(zip(wanted, observed), start=1):
            if exp[0] != obs[0]:
                out.append(f"{where}: cột {i} tên {obs[0]} khác View_Manifest {exp[0]}")
            if exp[1] != obs[1]:
                out.append(f"{where}: cột {i} ({exp[0]}) kiểu {obs[1]} khác View_Manifest {exp[1]}")
        for i, (col, typ) in enumerate(wanted[len(observed):], start=len(observed) + 1):
            out.append(f"{where}: cột {i} thiếu ({col} {typ})")
        for i, (col, typ) in enumerate(observed[len(wanted):], start=len(wanted) + 1):
            out.append(f"{where}: cột {i} thừa ({col} {typ})")
    return out
