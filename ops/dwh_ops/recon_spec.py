"""Nối Recon_Manifest với Extract_Plan và RowMappings của Phase 3 (Req 9.2, 9.3, 9.12; design mục 10).

Tên schema, bảng, cột khóa, cột watermark, Fact_Grain_Date và cột số đo nguồn được lấy lúc chạy từ
``TablePlan`` (``build_extract_plan``) và ``TargetMapping`` (``build_row_mappings``) – cùng cách ETL
dựng (PA5-09). Kết quả ``ReconTableSpec`` chứa tên nguồn nên chỉ tồn tại trong bộ nhớ, không bao giờ
được ghi vào Phase5_Committable_File.

``resolve_recon_specs`` là hàm thuần: trả ``(specs, lỗi)``; danh sách lỗi khác rỗng nghĩa là
``reconcile-source`` phải dừng với mã thoát đầu vào **trước** khi kết nối CCP_DB (Req 9.3). Lỗi:
bảng DWH không nối được với đúng một bảng nguồn, khóa không khớp, cột khóa/watermark/Fact_Grain_Date/
số đo là PII_Column hoặc không có trong cột đọc của plan, kiểu khóa nguồn ngoài D12, kiểu watermark
không có ``cast_type_sql``, số đo không phải cột nguồn trực tiếp. Thông báo lỗi chỉ nêu tên DWH và vai
trò cột, không nêu tên cột nguồn.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .recon_manifest import ReconTable, dwh_column_types, numeric_scale

__all__ = [
    "ALLOWED_KEY_TYPES",
    "MAX_SCALE",
    "ReconTableSpec",
    "SourceMeasure",
    "key_type_allowed",
    "resolve_recon_specs",
]

# D12: kiểu khóa nguồn mà ``length(CAST(k AS text)) = 0`` khớp ``is_missing_key`` của Phase 3.
# ``character(n)`` có khoảng trắng đệm nên bị từ chối thay vì so sai.
ALLOWED_KEY_TYPES: frozenset[str] = frozenset(
    {
        "character varying",
        "varchar",
        "text",
        "numeric",
        "integer",
        "int",
        "int4",
        "bigint",
        "int8",
        "smallint",
        "int2",
    }
)
MAX_SCALE = 30


@dataclass(frozen=True)
class SourceMeasure:
    """Cột số đo: alias cố định ``m1..mn`` trong câu tổng hợp, cột nguồn, cột DWH, scale DWH."""

    alias: str
    source_column: str
    dwh_column: str
    scale: int | None


@dataclass(frozen=True)
class ReconTableSpec:
    """Đặc tả đối soát một bảng (Local_Only, chỉ trong bộ nhớ)."""

    table: ReconTable
    logical: str
    schema: str
    source_table: str
    key_column: str
    watermark_column: str
    watermark_cast: str
    grain_column: str | None
    measures: tuple[SourceMeasure, ...] = ()
    # Cột khóa DWH có kiểu numeric (PA5-20): kiểm mức khóa so khóa hai phía dưới dạng Decimal thay vì text.
    key_numeric: bool = False


def _base_type(type_sql: str) -> str:
    return " ".join(type_sql.strip().lower().split("(", 1)[0].split())


def key_type_allowed(type_sql: str | None) -> bool:
    """``True`` khi kiểu khóa nguồn thuộc D12 (thuần)."""
    return isinstance(type_sql, str) and bool(type_sql.strip()) and _base_type(type_sql) in ALLOWED_KEY_TYPES


def _default_cast_type_sql() -> Callable[[str], str]:
    from .reuse import reused  # import trễ: hàm thuần khi caller truyền cast_type_sql

    return reused().cast_type_sql


def resolve_recon_specs(
    tables: Sequence[ReconTable],
    plan: Any,
    mappings: Any,
    schema_manifest: Mapping[str, Any],
    pii: Mapping[str, frozenset[str]],
    *,
    cast_type_sql: Callable[[str], str] | None = None,
) -> tuple[list[ReconTableSpec], list[str]]:
    """Dựng ``ReconTableSpec`` cho mỗi bảng Recon_Manifest (thuần).

    ``plan``: ``ExtractPlan`` (có ``tables``); ``mappings``: ``RowMappings`` (có ``targets``);
    ``pii``: ``{tên bảng nguồn: PII_Column}`` (``pii_columns_from_snapshot``). ``cast_type_sql`` mặc
    định là hàm của Phase 3.
    """
    cast = cast_type_sql or _default_cast_type_sql()
    dwh_types = dwh_column_types(schema_manifest)
    targets: Mapping[str, Any] = getattr(mappings, "targets", {}) or {}
    plan_tables = tuple(getattr(plan, "tables", ()) or ())
    specs: list[ReconTableSpec] = []
    errors: list[str] = []

    for t in tables:
        where = t.dwh_table
        start = len(errors)
        tps = [tp for tp in plan_tables if t.dwh_table in tuple(getattr(tp, "targets", ()) or ())]
        tm = targets.get(t.dwh_table)
        if len(tps) != 1:
            errors.append(f"{where}: cần đúng một bảng nguồn trong Extract_Plan, có {len(tps)}")
            continue
        tp = tps[0]
        if tm is None:
            errors.append(f"{where}: không có quy tắc ánh xạ trong RowMappings")
            continue
        if tm.source_table != tp.logical:
            errors.append(f"{where}: bảng nguồn của RowMappings khác Extract_Plan")
            continue
        if tm.key_dwh_column != t.key:
            errors.append(f"{where}: cột khóa DWH của RowMappings khác Recon_Manifest")
            continue

        col_types = {c.name: c.type_sql for c in tp.columns}
        table_pii = frozenset(pii.get(tp.table, frozenset())) | frozenset(pii.get(tp.logical, frozenset()))

        def need(column: str | None, role: str) -> str | None:
            if column is None:
                return None
            if column in table_pii:
                errors.append(f"{where}: cột {role} nguồn là PII_Column")
                return None
            if column not in col_types:
                errors.append(f"{where}: cột {role} nguồn không có trong cột đọc của Extract_Plan")
                return None
            return col_types[column]

        key_type = need(tm.key_source_column, "khóa")
        if key_type is not None and not key_type_allowed(key_type):
            errors.append(f"{where}: kiểu cột khóa nguồn ngoài tập cho phép (D12)")

        wm_type = need(tp.watermark_column, "watermark")
        wm_cast = ""
        if wm_type is not None:
            try:
                wm_cast = cast(wm_type)
            except ValueError:
                errors.append(f"{where}: kiểu cột watermark nguồn không hỗ trợ")

        grain = tp.fact_grain_date
        need(grain, "Fact_Grain_Date")

        measures: list[SourceMeasure] = []
        dwh_cols = dwh_types.get(t.dwh_table, {})
        for i, m in enumerate(t.measures, start=1):
            src = tm.source_of(m)
            if src is None:
                errors.append(f"{where}.{m}: số đo không nối được với cột nguồn trực tiếp")
                continue
            if need(src, f"số đo {m}") is None:
                continue
            is_numeric, scale = numeric_scale(dwh_cols.get(m, ""))
            if not is_numeric:
                errors.append(f"{where}.{m}: cột số đo DWH không phải kiểu numeric")
                continue
            if scale is not None and not 0 <= scale <= MAX_SCALE:
                errors.append(f"{where}.{m}: scale ngoài 0..{MAX_SCALE}")
                continue
            measures.append(SourceMeasure(alias=f"m{i}", source_column=src, dwh_column=m, scale=scale))

        if len(errors) > start:
            continue
        specs.append(
            ReconTableSpec(
                table=t,
                logical=tp.logical,
                schema=tp.schema,
                source_table=tp.table,
                key_column=tm.key_source_column,
                watermark_column=tp.watermark_column,
                watermark_cast=wm_cast,
                grain_column=grain,
                measures=tuple(measures),
                key_numeric=numeric_scale(dwh_cols.get(t.key, ""))[0],
            )
        )
    return specs, errors
