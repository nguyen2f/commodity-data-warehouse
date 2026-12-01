"""Reconciler: so dòng của mỗi Analytics_View với KPI_Reference (Req 10.3–10.7, design mục 6).

- ``compare_rows`` thuần: so hai tập dòng theo khóa grain của View_Manifest. Số đếm và khối lượng so
  bằng ``Decimal`` tuyệt đối; cột tỷ số chấp nhận lệch tuyệt đối không quá ``tol`` (``0.000001``,
  PA4-07); NULL chỉ bằng NULL; cột khác so bằng ``==`` (bool chỉ bằng bool).
- ``load_dwh_data`` đọc cột KPI_Reference cần dùng (``kpi_reference.DWH_COLUMNS``) từ bảng ``dwh``.
- ``query_view`` đọc cột của View_Manifest từ ``mart.<view>``; định danh ghép bằng
  ``psycopg2.sql.Identifier``.
- ``reconcile`` (mặc định) xác nhận ``transaction_read_only = on``, kiểm Mart_Schema và đủ view
  (``MART_NOT_APPLIED``), so mọi view của View_Manifest, tính Anchor_Date, rồi ghi KPI_Results_File
  và Reconciliation_File qua ``write_outputs`` (đường dẫn, writer và đồng hồ thay được trong test).

Mọi câu lệnh module này gửi tới database đều là ``SELECT`` hoặc ``SHOW`` (Req 10.3). Module không
mở hay đóng kết nối, không commit/rollback: người gọi mở phiên read-only (``local_dwh``) và quản lý
transaction. Không có host, cổng hay giá trị dòng nào trong thông báo lỗi hoặc ``samples``; ``samples``
chỉ chứa khóa grain và tên cột lệch.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import date, datetime, time, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from psycopg2 import sql as pgsql

from .kpi_reference import DWH_COLUMNS, DWH_TABLES, REFERENCES, DwhData, anchor_date
from .local_dwh import Refused
from .models import ReconcileResult, ViewDiff
from .paths import KPI_RESULTS_PATH, RECONCILIATION_PATH
from .view_manifest import ViewManifest, ViewSpec

__all__ = [
    "DEFAULT_TOL",
    "DWH_SCHEMA",
    "MAX_SAMPLES",
    "OVERVIEW_VIEW",
    "ReconcileRefused",
    "compare_rows",
    "kpi_results_document",
    "load_dwh_data",
    "query_view",
    "read_only_status",
    "reconcile",
    "reconciliation_document",
    "to_json_value",
    "write_outputs",
    "write_text_file",
]

DWH_SCHEMA = "dwh"
DEFAULT_TOL = Decimal("0.000001")
MAX_SAMPLES = 5
OVERVIEW_VIEW = "v_powerbi_trading_overview"

#: ``writer(path, text)`` ghi toàn bộ ``text`` vào ``path``.
Writer = Callable[[Path, str], None]

_MISSING = object()


class ReconcileRefused(Refused):
    """Reconciler từ chối chạy; ``reason`` là mã lý do (``MART_NOT_APPLIED``, ``NOT_READ_ONLY``).

    Lớp con của ``local_dwh.Refused`` để CLI xử lý mọi lần từ chối bằng một nhánh (mã thoát 3).
    Thông báo không chứa host, cổng hay giá trị dữ liệu.
    """


# ---------------------------------------------------------------------------
# So sánh (thuần)
# ---------------------------------------------------------------------------


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, Decimal, float)) and not isinstance(value, bool)


def _to_decimal(value: Any) -> Decimal | None:
    """Số -> ``Decimal`` (float qua ``str``); ``None`` khi không hữu hạn."""
    try:
        d = Decimal(str(value)) if isinstance(value, float) else Decimal(value)
    except (InvalidOperation, TypeError, ValueError):
        return None
    return d if d.is_finite() else None


def _key_part(value: Any) -> tuple:
    """Phần khóa grain có thể băm, phân biệt kiểu: số bằng nhau theo giá trị (``1 == Decimal('1.0')``)."""
    if value is None:
        return ("z",)
    if isinstance(value, bool):
        return ("b", value)
    if _is_number(value):
        d = _to_decimal(value)
        return ("n", d.normalize()) if d is not None else ("o", repr(value))
    if isinstance(value, str):
        return ("s", value)
    return ("o", value)


def _sort_part(part: tuple) -> tuple:
    """Thứ tự xác định giữa các phần khóa khác kiểu (dùng cho ``samples``); NULL cuối."""
    tag = part[0]
    if tag == "z":
        return (9,)
    if tag == "s":
        return (1, part[1].encode("utf-8"))
    if tag == "n":
        return (0, part[1])
    if tag == "b":
        return (2, part[1])
    return (3, repr(part[1]))


def _values_equal(a: Any, b: Any, is_ratio: bool, tol: Decimal) -> bool:
    if a is _MISSING or b is _MISSING:
        return False
    if a is None or b is None:
        return a is None and b is None
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if _is_number(a) and _is_number(b):
        da, db = _to_decimal(a), _to_decimal(b)
        if da is None or db is None:
            return False
        if is_ratio:
            return abs(da - db) <= tol
        return da == db
    if _is_number(a) or _is_number(b):
        return False
    return a == b


def _group(rows: Iterable[Mapping[str, Any]], grain: Sequence[str]) -> dict[tuple, list[Mapping[str, Any]]]:
    out: dict[tuple, list[Mapping[str, Any]]] = {}
    for r in rows:
        key = tuple(_key_part(r.get(g)) for g in grain)
        out.setdefault(key, []).append(r)
    return out


def _key_text(grain: Sequence[str], row: Mapping[str, Any]) -> str:
    parts = []
    for g in grain:
        v = row.get(g)
        if v is None:
            text = "NULL"
        elif isinstance(v, str):
            text = repr(v)
        else:
            text = str(to_json_value(v))
        parts.append(f"{g}={text}")
    return ", ".join(parts)


def compare_rows(
    view_rows: Sequence[Mapping[str, Any]],
    ref_rows: Sequence[Mapping[str, Any]],
    grain: Sequence[str],
    columns: Sequence[str],
    ratio_columns: Iterable[str] = (),
    tol: Decimal = DEFAULT_TOL,
    *,
    view: str = "",
) -> ViewDiff:
    """So dòng view với dòng tham chiếu theo khóa grain (thuần).

    - ``missing``: số khóa (khác nhau) chỉ có ở tham chiếu; ``extra``: số khóa chỉ có ở view.
    - ``mismatched``: số khóa chung bị trùng ở ít nhất một phía hoặc có ít nhất một cột trong
      ``columns`` lệch giá trị (cột thiếu trong dòng tính là lệch).
    - ``samples``: tối đa ``MAX_SAMPLES`` mô tả ``<loại> <khóa grain>[: cột lệch]`` theo thứ tự khóa.
    """
    tol = Decimal(tol)
    ratios = frozenset(ratio_columns)
    vgroups = _group(view_rows, grain)
    rgroups = _group(ref_rows, grain)

    problems: list[tuple[tuple, str]] = []
    missing = extra = mismatched = 0
    for key in set(vgroups) | set(rgroups):
        vs, rs = vgroups.get(key), rgroups.get(key)
        if vs is None:
            missing += 1
            problems.append((key, f"missing {_key_text(grain, rs[0])}"))
            continue
        if rs is None:
            extra += 1
            problems.append((key, f"extra {_key_text(grain, vs[0])}"))
            continue
        if len(vs) > 1 or len(rs) > 1:
            mismatched += 1
            problems.append((key, f"duplicate {_key_text(grain, vs[0])}: view={len(vs)} ref={len(rs)}"))
            continue
        v, r = vs[0], rs[0]
        bad = [c for c in columns if not _values_equal(v.get(c, _MISSING), r.get(c, _MISSING), c in ratios, tol)]
        if bad:
            mismatched += 1
            problems.append((key, f"mismatched {_key_text(grain, v)}: {', '.join(bad)}"))

    problems.sort(key=lambda p: tuple(_sort_part(part) for part in p[0]))
    return ViewDiff(
        view=view,
        view_rows=len(view_rows),
        ref_rows=len(ref_rows),
        missing=missing,
        extra=extra,
        mismatched=mismatched,
        samples=tuple(text for _, text in problems[:MAX_SAMPLES]),
    )


# ---------------------------------------------------------------------------
# Đọc database (chỉ SELECT / SHOW)
# ---------------------------------------------------------------------------


def _fetch(conn: Any, query: Any, params: Sequence[Any] | None = None) -> list[Any]:
    cur = conn.cursor()
    try:
        cur.execute(query, params)
        return list(cur.fetchall())
    finally:
        cur.close()


def _select(schema: str, table: str, columns: Sequence[str], order_by: Sequence[str]) -> pgsql.Composed:
    query = pgsql.SQL("SELECT {cols} FROM {rel}").format(
        cols=pgsql.SQL(", ").join(pgsql.Identifier(c) for c in columns),
        rel=pgsql.Identifier(schema, table),
    )
    if order_by:
        query = query + pgsql.SQL(" ORDER BY {keys}").format(
            keys=pgsql.SQL(", ").join(pgsql.Identifier(c) for c in order_by)
        )
    return query


def load_dwh_data(conn: Any, schema: str = DWH_SCHEMA) -> DwhData:
    """Đọc dòng Dimension và Fact KPI_Reference cần (chỉ cột trong ``DWH_COLUMNS``)."""
    fields: dict[str, list[dict[str, Any]]] = {}
    for field_name, table in DWH_TABLES.items():
        cols = DWH_COLUMNS[field_name]
        rows = _fetch(conn, _select(schema, table, cols, cols[:1]))
        fields[field_name] = [dict(zip(cols, row)) for row in rows]
    return DwhData(**fields)


def query_view(conn: Any, spec: ViewSpec, schema: str = "mart") -> list[dict[str, Any]]:
    """``SELECT <cột View_Manifest> FROM <schema>.<view> ORDER BY <grain>``; mỗi dòng là ``dict``."""
    cols = spec.column_names
    rows = _fetch(conn, _select(schema, spec.name, cols, spec.grain))
    return [dict(zip(cols, row)) for row in rows]


def read_only_status(conn: Any) -> str:
    """Giá trị ``SHOW transaction_read_only`` của phiên (``on``/``off``)."""
    rows = _fetch(conn, "SHOW transaction_read_only")
    if not rows:
        return ""
    value = rows[0][0] if isinstance(rows[0], (tuple, list)) else rows[0]
    return str(value).strip().lower()


_SCHEMA_EXISTS_SQL = "SELECT n.nspname FROM pg_catalog.pg_namespace AS n WHERE n.nspname = %s"
_VIEWS_SQL = (
    "SELECT c.relname FROM pg_catalog.pg_class AS c"
    " JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace"
    " WHERE c.relkind = 'v' AND n.nspname = %s ORDER BY c.relname"
)


def _text(value: Any) -> str:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8")
    return str(value)


def _check_mart(conn: Any, vm: ViewManifest) -> None:
    """Raise ``ReconcileRefused("MART_NOT_APPLIED")`` khi thiếu Mart_Schema hoặc một view của manifest."""
    if not _fetch(conn, _SCHEMA_EXISTS_SQL, (vm.schema,)):
        raise ReconcileRefused("MART_NOT_APPLIED", f"schema {vm.schema} không tồn tại; chạy mart-apply trước")
    present = {_text(r[0]) for r in _fetch(conn, _VIEWS_SQL, (vm.schema,))}
    missing = [name for name in vm.names if name not in present]
    if missing:
        raise ReconcileRefused(
            "MART_NOT_APPLIED",
            f"thiếu view {', '.join(f'{vm.schema}.{n}' for n in missing)}; chạy mart-apply trước",
        )


# ---------------------------------------------------------------------------
# Tài liệu JSON và ghi file
# ---------------------------------------------------------------------------


def to_json_value(value: Any) -> Any:
    """Giá trị dòng -> JSON: ``Decimal`` thành chuỗi dạng cố định, ngày/giờ ISO; còn lại giữ nguyên."""
    if isinstance(value, Decimal):
        return format(value, "f") if value.is_finite() else str(value)
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8")
    if isinstance(value, float):
        return format(Decimal(str(value)), "f")
    return value


def _json_row(row: Mapping[str, Any]) -> dict[str, Any]:
    return {k: to_json_value(v) for k, v in row.items()}


def kpi_results_document(result: ReconcileResult, generated_at: str) -> dict[str, Any]:
    """Nội dung KPI_Results_File: ``generated_at``, ``anchor_date_key``, ``views`` -> dòng của view."""
    return {
        "generated_at": generated_at,
        "anchor_date_key": result.anchor_date_key,
        "views": {name: [_json_row(r) for r in rows] for name, rows in result.view_rows.items()},
    }


def reconciliation_document(result: ReconcileResult, generated_at: str) -> dict[str, Any]:
    """Nội dung Reconciliation_File: trạng thái chung và kết quả từng view (Req 10.6)."""
    return {
        "generated_at": generated_at,
        "anchor_date_key": result.anchor_date_key,
        "status": "MATCHED" if result.all_matched else "MISMATCHED",
        "views": [d.to_dict() for d in result.diffs],
    }


def write_text_file(path: Path, text: str) -> None:
    """Ghi UTF-8 (LF) qua file tạm cùng thư mục rồi ``os.replace``; tạo thư mục cha khi thiếu."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def write_outputs(
    result: ReconcileResult,
    *,
    kpi_path: Path = KPI_RESULTS_PATH,
    reconciliation_path: Path = RECONCILIATION_PATH,
    writer: Writer | None = None,
    now: Callable[[], datetime] = _utc_now,
) -> tuple[Path, Path]:
    """Ghi KPI_Results_File và Reconciliation_File; trả hai đường dẫn đã ghi."""
    write = writer or write_text_file
    generated_at = now().isoformat(timespec="seconds")
    for path, doc in (
        (Path(kpi_path), kpi_results_document(result, generated_at)),
        (Path(reconciliation_path), reconciliation_document(result, generated_at)),
    ):
        write(path, json.dumps(doc, ensure_ascii=False, indent=2) + "\n")
    return Path(kpi_path), Path(reconciliation_path)


# ---------------------------------------------------------------------------
# Đối soát
# ---------------------------------------------------------------------------


def reconcile(
    conn: Any,
    vm: ViewManifest,
    *,
    references: Mapping[str, Callable[[DwhData], list[dict[str, Any]]]] = REFERENCES,
    require_read_only: bool = True,
    write: bool = True,
    kpi_path: Path = KPI_RESULTS_PATH,
    reconciliation_path: Path = RECONCILIATION_PATH,
    writer: Writer | None = None,
    now: Callable[[], datetime] = _utc_now,
    tol: Decimal = DEFAULT_TOL,
) -> ReconcileResult:
    """So mọi Analytics_View của ``vm`` với KPI_Reference trên kết nối ``conn`` đã mở.

    1. ``require_read_only``: ``SHOW transaction_read_only`` phải là ``on`` (``NOT_READ_ONLY``).
    2. Mart_Schema và mọi view của manifest phải tồn tại (``MART_NOT_APPLIED``).
    3. Đọc Fact và Dimension (``load_dwh_data``), tính tham chiếu, đọc từng view (``query_view``) và
       ``compare_rows`` theo grain, cột và cột tỷ số của View_Manifest.
    4. Anchor_Date tính từ dòng ``v_powerbi_trading_overview`` của view.
    5. ``write``: ghi KPI_Results_File và Reconciliation_File qua ``write_outputs``.
    """
    if require_read_only:
        status = read_only_status(conn)
        if status != "on":
            raise ReconcileRefused("NOT_READ_ONLY", f"transaction_read_only = {status or 'không đọc được'}")
    _check_mart(conn, vm)

    unknown = [name for name in vm.names if name not in references]
    if unknown:
        raise ValueError(f"không có KPI_Reference cho view: {', '.join(unknown)}")

    data = load_dwh_data(conn)
    diffs: list[ViewDiff] = []
    view_rows: dict[str, list[dict[str, Any]]] = {}
    for spec in vm.views:
        rows = query_view(conn, spec, vm.schema)
        ref = references[spec.name](data)
        view_rows[spec.name] = rows
        diffs.append(
            compare_rows(rows, ref, spec.grain, spec.column_names, spec.ratio_columns, tol, view=spec.name)
        )

    overview = view_rows.get(OVERVIEW_VIEW)
    if overview is None and OVERVIEW_VIEW in references:
        overview = references[OVERVIEW_VIEW](data)
    result = ReconcileResult(
        anchor_date_key=anchor_date(overview or ()),
        diffs=tuple(diffs),
        view_rows=view_rows,
    )
    if write:
        write_outputs(result, kpi_path=kpi_path, reconciliation_path=reconciliation_path, writer=writer, now=now)
    return result
