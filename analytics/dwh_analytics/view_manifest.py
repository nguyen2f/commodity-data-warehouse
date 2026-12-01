"""View_Manifest (``analytics/view_manifest.json``): hợp đồng cột của Analytics_View (Req 9.1).

``parse_view_manifest`` chỉ kiểm cấu trúc và kiểu JSON (raise ``ValueError``); ``check_manifest``
kiểm nội dung (tên trùng, grain, mô tả, cơ sở tính, cột chữ có nguồn trong Schema_Manifest) và trả
danh sách lỗi dạng văn bản. Cả hai hàm thuần, không làm I/O; ``load_view_manifest`` là tiện ích đọc
file.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "BASES",
    "MANIFEST_FORMAT",
    "MANIFEST_VERSION",
    "RATIO_COLUMNS",
    "ViewColumn",
    "ViewManifest",
    "ViewSpec",
    "check_manifest",
    "load_view_manifest",
    "parse_view_manifest",
]

MANIFEST_FORMAT = "dwh-view-manifest"
MANIFEST_VERSION = 1

#: Cơ sở tính hợp lệ của một Analytics_View (design mục 2).
BASES: frozenset[str] = frozenset({"DIM", "ORDER", "TRADE", "ORDER+TRADE", "ORDER+SUMMARY"})

#: Cột tỷ số, được Reconciler so với dung sai tuyệt đối (PA4-07).
RATIO_COLUMNS: frozenset[str] = frozenset({"order_to_trade_ratio", "share_ratio"})

_IDENT = re.compile(r"^[a-z_][a-z0-9_]*$")
_MIGRATION_NAME = re.compile(r"^\d{3}_[a-z0-9_]+\.sql$")
# Văn bản ``format_type`` của PostgreSQL: chữ thường, số, khoảng trắng đơn, ngoặc và dấu phẩy.
_FORMAT_TYPE = re.compile(r"^[a-z][a-z0-9(), ]*[a-z0-9)]$|^[a-z]$")

_TOP_KEYS = frozenset({"format", "version", "schema", "migration", "views"})
_VIEW_KEYS = frozenset({"name", "grain", "basis", "description", "columns"})
_COLUMN_KEYS = frozenset({"name", "type", "description"})


@dataclass(frozen=True)
class ViewColumn:
    """Một cột đầu ra của Analytics_View: tên, kiểu ``format_type`` và mô tả tiếng Việt."""

    name: str
    type: str
    description: str


@dataclass(frozen=True)
class ViewSpec:
    """Khai báo một Analytics_View: tên (không kèm schema), grain, cơ sở tính, mô tả, cột theo thứ tự."""

    name: str
    grain: tuple[str, ...]
    basis: str
    description: str
    columns: tuple[ViewColumn, ...]

    @property
    def column_names(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.columns)

    @property
    def ratio_columns(self) -> tuple[str, ...]:
        """Cột tỷ số của view, theo thứ tự cột."""
        return tuple(c.name for c in self.columns if c.name in RATIO_COLUMNS)

    def column(self, name: str) -> ViewColumn:
        for c in self.columns:
            if c.name == name:
                return c
        raise KeyError(name)


@dataclass(frozen=True)
class ViewManifest:
    """View_Manifest đã phân tích: schema của Analytics_View, tên View_Migration và các view theo thứ tự."""

    schema: str
    migration: str
    views: tuple[ViewSpec, ...]

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(v.name for v in self.views)

    def view(self, name: str) -> ViewSpec:
        for v in self.views:
            if v.name == name:
                return v
        raise KeyError(name)

    def full_name(self, name: str) -> str:
        """Tên đầy đủ ``<schema>.<view>`` của một view có trong manifest."""
        return f"{self.schema}.{self.view(name).name}"


# ---------------------------------------------------------------------------
# Phân tích cấu trúc
# ---------------------------------------------------------------------------


def _require_keys(obj: Any, keys: frozenset[str], where: str) -> Mapping[str, Any]:
    if not isinstance(obj, Mapping):
        raise ValueError(f"{where}: phải là object JSON")
    missing = sorted(keys - set(obj))
    if missing:
        raise ValueError(f"{where}: thiếu khóa {', '.join(missing)}")
    extra = sorted(str(k) for k in set(obj) - keys)
    if extra:
        raise ValueError(f"{where}: khóa không hỗ trợ {', '.join(extra)}")
    return obj


def _str(value: Any, where: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{where}: phải là chuỗi")
    return value


def _ident(value: Any, where: str) -> str:
    text = _str(value, where)
    if not _IDENT.match(text):
        raise ValueError(f"{where}: không phải định danh chữ thường hợp lệ")
    return text


def _parse_column(obj: Any, where: str) -> ViewColumn:
    data = _require_keys(obj, _COLUMN_KEYS, where)
    return ViewColumn(
        name=_ident(data["name"], f"{where}.name"),
        type=_str(data["type"], f"{where}.type"),
        description=_str(data["description"], f"{where}.description"),
    )


def _parse_view(obj: Any, where: str) -> ViewSpec:
    data = _require_keys(obj, _VIEW_KEYS, where)
    name = _ident(data["name"], f"{where}.name")
    grain = data["grain"]
    if not isinstance(grain, list):
        raise ValueError(f"{where}.grain: phải là mảng")
    columns = data["columns"]
    if not isinstance(columns, list) or not columns:
        raise ValueError(f"{where}.columns: phải là mảng không rỗng")
    return ViewSpec(
        name=name,
        grain=tuple(_ident(g, f"{where}.grain[{i}]") for i, g in enumerate(grain)),
        basis=_str(data["basis"], f"{where}.basis"),
        description=_str(data["description"], f"{where}.description"),
        columns=tuple(_parse_column(c, f"{where}.columns[{i}]") for i, c in enumerate(columns)),
    )


def parse_view_manifest(text: str) -> ViewManifest:
    """Phân tích nội dung JSON của View_Manifest.

    Raise ``ValueError`` khi JSON sai cú pháp, sai ``format``/``version``, thiếu hoặc thừa khóa, sai
    kiểu, định danh không hợp lệ, ``views`` hay ``columns`` rỗng. Không kiểm nội dung (xem
    ``check_manifest``).
    """
    try:
        raw = json.loads(text)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError(f"View_Manifest không phải JSON hợp lệ: {exc.__class__.__name__}") from exc
    data = _require_keys(raw, _TOP_KEYS, "View_Manifest")
    if data["format"] != MANIFEST_FORMAT:
        raise ValueError(f"View_Manifest.format phải là {MANIFEST_FORMAT}")
    if type(data["version"]) is not int or data["version"] != MANIFEST_VERSION:
        raise ValueError(f"View_Manifest.version phải là {MANIFEST_VERSION}")
    schema = _ident(data["schema"], "View_Manifest.schema")
    migration = _str(data["migration"], "View_Manifest.migration")
    if not _MIGRATION_NAME.match(migration):
        raise ValueError("View_Manifest.migration phải có dạng NNN_<tên>.sql")
    views = data["views"]
    if not isinstance(views, list) or not views:
        raise ValueError("View_Manifest.views: phải là mảng không rỗng")
    return ViewManifest(
        schema=schema,
        migration=migration,
        views=tuple(_parse_view(v, f"View_Manifest.views[{i}]") for i, v in enumerate(views)),
    )


def load_view_manifest(path: Path | None = None) -> ViewManifest:
    """Đọc và phân tích View_Manifest (mặc định ``analytics/view_manifest.json``)."""
    if path is None:
        from .paths import VIEW_MANIFEST_PATH

        path = VIEW_MANIFEST_PATH
    return parse_view_manifest(Path(path).read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Kiểm nội dung
# ---------------------------------------------------------------------------


def _source_columns(schema_manifest: Mapping[str, Any]) -> tuple[frozenset[str], frozenset[str], set[tuple[str, str]]]:
    """(schema của Schema_Manifest, tên bảng, tập (tên cột, kiểu) của mọi bảng)."""
    schemas = frozenset(str(s) for s in schema_manifest.get("schemas", ()) or ())
    tables: set[str] = set()
    columns: set[tuple[str, str]] = set()
    for table in schema_manifest.get("tables", ()) or ():
        if not isinstance(table, Mapping):
            continue
        tables.add(str(table.get("name", "")))
        for col in table.get("columns", ()) or ():
            if isinstance(col, Mapping):
                columns.add((str(col.get("name", "")), str(col.get("type", ""))))
    return schemas, frozenset(tables), columns


def check_manifest(vm: ViewManifest, schema_manifest: Mapping[str, Any]) -> list[str]:
    """Trả danh sách lỗi nội dung của View_Manifest (rỗng khi hợp lệ).

    Báo: schema của view trùng schema của Schema_Manifest hoặc tên view trùng tên bảng; tên view
    trùng; cột trùng tên; grain rỗng, có phần tử trùng hoặc không là tập con cột; mô tả view/cột
    rỗng; ``basis`` ngoài ``BASES``; kiểu cột không theo dạng ``format_type``; cột kiểu chữ
    (``character...``) không có cột cùng tên và cùng kiểu trong Schema_Manifest (view không có
    string literal nên mọi giá trị chữ phải đến từ bảng DWH, Req 2.2).
    """
    errors: list[str] = []
    dwh_schemas, dwh_tables, dwh_columns = _source_columns(schema_manifest)

    if vm.schema in dwh_schemas:
        errors.append(f"schema {vm.schema}: trùng schema của Schema_Manifest")

    seen_views: set[str] = set()
    for spec in vm.views:
        where = f"{vm.schema}.{spec.name}"
        if spec.name in seen_views:
            errors.append(f"{where}: tên view trùng")
        seen_views.add(spec.name)
        if spec.name in dwh_tables:
            errors.append(f"{where}: tên view trùng tên bảng của Schema_Manifest")
        if not spec.description.strip():
            errors.append(f"{where}: mô tả view rỗng")
        if spec.basis not in BASES:
            errors.append(f"{where}: basis {spec.basis!r} không thuộc {', '.join(sorted(BASES))}")

        names: set[str] = set()
        for col in spec.columns:
            cwhere = f"{where}.{col.name}"
            if col.name in names:
                errors.append(f"{cwhere}: cột trùng tên")
            names.add(col.name)
            if not col.description.strip():
                errors.append(f"{cwhere}: mô tả cột rỗng")
            if not _FORMAT_TYPE.match(col.type) or "  " in col.type:
                errors.append(f"{cwhere}: kiểu {col.type!r} không theo dạng format_type")
            elif col.type.startswith("character") and (col.name, col.type) not in dwh_columns:
                errors.append(f"{cwhere}: cột chữ không có cột cùng tên và kiểu trong Schema_Manifest")

        if not spec.grain:
            errors.append(f"{where}: grain rỗng")
        if len(set(spec.grain)) != len(spec.grain):
            errors.append(f"{where}: grain có cột trùng")
        outside = [g for g in spec.grain if g not in names]
        if outside:
            errors.append(f"{where}: grain có cột không thuộc view: {', '.join(outside)}")
    return errors
