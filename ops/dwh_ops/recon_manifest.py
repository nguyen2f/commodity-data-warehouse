"""Đọc và kiểm Recon_Manifest ``ops/recon_manifest.json`` (Req 9.1, design mục 10).

Recon_Manifest là Phase5_Committable_File: chỉ chứa tên bảng và cột của schema ``dwh`` (không có tên
nguồn nào, PA5-09). Tên nguồn được nối lúc chạy trong ``recon_spec.resolve_recon_specs``.

``parse_recon_manifest`` và ``check_recon_manifest`` là hàm thuần.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

__all__ = [
    "DWH_SCHEMA",
    "RECON_KINDS",
    "RECON_MANIFEST_FORMAT",
    "RECON_MANIFEST_VERSION",
    "REQUIRED_RECON_TABLES",
    "ReconTable",
    "check_recon_manifest",
    "dwh_column_types",
    "load_recon_manifest",
    "numeric_scale",
    "parse_recon_manifest",
]

RECON_MANIFEST_FORMAT = "dwh-ops-recon-manifest"
RECON_MANIFEST_VERSION = 1
DWH_SCHEMA = "dwh"
RECON_KINDS: frozenset[str] = frozenset({"DIM", "DIM_SCD2", "FACT"})
REQUIRED_RECON_TABLES: tuple[str, ...] = (
    "dim_commodity",
    "dim_contract",
    "dim_member",
    "dim_account",
    "fact_orders",
    "fact_order_events",
    "fact_trades",
)

ReconKind = Literal["DIM", "DIM_SCD2", "FACT"]

_NAME_RE = re.compile(r"[a-z_][a-z0-9_]{0,62}")
_NUMERIC_RE = re.compile(r"^\s*(?:numeric|decimal)\s*(?:\(\s*(\d+)\s*(?:,\s*(\d+)\s*)?\))?\s*$", re.IGNORECASE)


@dataclass(frozen=True)
class ReconTable:
    """Một bảng DWH cần đối soát: loại, cột khóa DWH, Surrogate_Key và cột số đo DWH."""

    dwh_table: str
    kind: ReconKind
    key: str
    surrogate_key: str
    measures: tuple[str, ...] = ()


def _name(value: Any, where: str) -> str:
    if not isinstance(value, str) or _NAME_RE.fullmatch(value) is None:
        raise ValueError(f"RECON_MANIFEST_INVALID: {where}")
    return value


def parse_recon_manifest(text: str) -> tuple[ReconTable, ...]:
    """Phân tích Recon_Manifest (thuần). ``ValueError`` khi JSON hoặc khung sai.

    Không kiểm tên có trong Schema_Manifest; việc đó do ``check_recon_manifest`` làm.
    """
    try:
        data = json.loads(text.lstrip("\ufeff"))
    except (TypeError, ValueError) as exc:
        raise ValueError("RECON_MANIFEST_INVALID: JSON") from exc
    if not isinstance(data, Mapping):
        raise ValueError("RECON_MANIFEST_INVALID: root")
    if data.get("format") != RECON_MANIFEST_FORMAT or data.get("version") != RECON_MANIFEST_VERSION:
        raise ValueError("RECON_MANIFEST_INVALID: format/version")
    raw_tables = data.get("tables")
    if not isinstance(raw_tables, list):
        raise ValueError("RECON_MANIFEST_INVALID: tables")
    out: list[ReconTable] = []
    for i, entry in enumerate(raw_tables):
        where = f"tables[{i}]"
        if not isinstance(entry, Mapping):
            raise ValueError(f"RECON_MANIFEST_INVALID: {where}")
        kind = entry.get("kind")
        if not isinstance(kind, str):
            raise ValueError(f"RECON_MANIFEST_INVALID: {where}.kind")
        measures = entry.get("measures", [])
        if not isinstance(measures, list):
            raise ValueError(f"RECON_MANIFEST_INVALID: {where}.measures")
        out.append(
            ReconTable(
                dwh_table=_name(entry.get("dwh_table"), f"{where}.dwh_table"),
                kind=kind,  # type: ignore[arg-type] - kiểm trong check_recon_manifest
                key=_name(entry.get("key"), f"{where}.key"),
                surrogate_key=_name(entry.get("surrogate_key"), f"{where}.surrogate_key"),
                measures=tuple(_name(m, f"{where}.measures") for m in measures),
            )
        )
    return tuple(out)


def dwh_column_types(schema_manifest: Mapping[str, Any]) -> dict[str, dict[str, str]]:
    """``{bảng dwh: {cột: kiểu}}`` từ Schema_Manifest (thuần)."""
    out: dict[str, dict[str, str]] = {}
    tables = schema_manifest.get("tables") if isinstance(schema_manifest, Mapping) else None
    for t in tables or ():
        if not isinstance(t, Mapping) or t.get("schema") != DWH_SCHEMA or not isinstance(t.get("name"), str):
            continue
        out[t["name"]] = {
            str(c["name"]): str(c["type"])
            for c in t.get("columns") or ()
            if isinstance(c, Mapping) and c.get("name") and c.get("type")
        }
    return out


def numeric_scale(type_sql: str) -> tuple[bool, int | None]:
    """``(là numeric, scale)``: ``numeric(p,s)`` → ``s``; ``numeric(p)`` → 0; ``numeric`` → ``None``."""
    m = _NUMERIC_RE.match(type_sql or "")
    if m is None:
        return False, None
    precision, scale = m.group(1), m.group(2)
    if precision is None:
        return True, None
    return True, int(scale) if scale is not None else 0


def check_recon_manifest(tables: Sequence[ReconTable], schema_manifest: Mapping[str, Any]) -> list[str]:
    """Vi phạm của Recon_Manifest so với Schema_Manifest (thuần); danh sách rỗng là hợp lệ.

    Kiểm: đủ đúng 7 bảng của Req 9.1, không trùng; ``kind`` hợp lệ; bảng, cột khóa, Surrogate_Key và
    cột số đo có trong schema ``dwh``; cột số đo có kiểu ``numeric``, không trùng; ``DIM_SCD2`` chỉ
    dùng cho bảng có cột ``is_current``.
    """
    problems: list[str] = []
    types = dwh_column_types(schema_manifest)
    names = [t.dwh_table for t in tables]
    for dup in sorted({n for n in names if names.count(n) > 1}):
        problems.append(f"{dup}: bảng khai báo nhiều lần")
    for missing in REQUIRED_RECON_TABLES:
        if missing not in names:
            problems.append(f"{missing}: thiếu trong Recon_Manifest")
    for extra in sorted(set(names) - set(REQUIRED_RECON_TABLES)):
        problems.append(f"{extra}: bảng ngoài phạm vi đối soát")
    for t in tables:
        if t.kind not in RECON_KINDS:
            problems.append(f"{t.dwh_table}: kind không hợp lệ")
        if t.kind == "FACT" and not t.dwh_table.startswith("fact_"):
            problems.append(f"{t.dwh_table}: kind FACT cho bảng không phải fact_")
        if t.kind in ("DIM", "DIM_SCD2") and not t.dwh_table.startswith("dim_"):
            problems.append(f"{t.dwh_table}: kind {t.kind} cho bảng không phải dim_")
        cols = types.get(t.dwh_table)
        if cols is None:
            problems.append(f"{t.dwh_table}: bảng không có trong schema dwh của Schema_Manifest")
            continue
        for role, col in (("key", t.key), ("surrogate_key", t.surrogate_key)):
            if col not in cols:
                problems.append(f"{t.dwh_table}.{col}: cột {role} không có trong Schema_Manifest")
        if t.key == t.surrogate_key:
            problems.append(f"{t.dwh_table}: key trùng surrogate_key")
        if t.kind == "DIM_SCD2" and "is_current" not in cols:
            problems.append(f"{t.dwh_table}: DIM_SCD2 cần cột is_current")
        if t.kind != "FACT" and t.measures:
            problems.append(f"{t.dwh_table}: chỉ bảng FACT có cột số đo")
        seen: set[str] = set()
        for m in t.measures:
            if m in seen:
                problems.append(f"{t.dwh_table}.{m}: cột số đo khai báo nhiều lần")
                continue
            seen.add(m)
            if m not in cols:
                problems.append(f"{t.dwh_table}.{m}: cột số đo không có trong Schema_Manifest")
            elif not numeric_scale(cols[m])[0]:
                problems.append(f"{t.dwh_table}.{m}: cột số đo không phải kiểu numeric")
    return problems


def load_recon_manifest(path: Path) -> tuple[ReconTable, ...]:
    """Đọc Recon_Manifest từ ``path`` (chỉ đọc)."""
    return parse_recon_manifest(Path(path).read_text(encoding="utf-8-sig"))
