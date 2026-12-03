"""Sinh và kiểm tra Extract_Plan (Design Phase 3, mục 3; D5, D17; Req 1.6, 2.6, 4.1, 4.3, 4.4).

Extract_Plan là Local_Only_Artifact: nó chứa tên schema, bảng, cột nguồn thật để ghép vào khung SQL
trích xuất bằng ``psycopg2.sql.Identifier``. Mã nguồn ở đây không viết cứng tên nguồn nào; mọi tên
đọc lúc chạy từ ba đầu vào chỉ đọc:

- Source_Mapping_File (Phase 2): bảng nguồn nào nạp vào bảng ``dwh`` nào, cột nào là Source_Column,
  cột nào là đầu vào của cột dẫn xuất (khóa tra cứu ``DIMENSION_LOOKUP``, ``DATE_KEY``/``TIME_KEY``),
  cột nào là Fact_Grain_Date (``fact_grain_date: true``), cột nào là khóa nghiệp vụ (``role`` là
  ``NATURAL_KEY`` hoặc ``SOURCE_KEY``), và Load_Start_Date.
- Phase1_Snapshot: schema, tên bảng, ``type_sql`` của từng cột (không đoán kiểu), cờ ``is_pii``.
- Phase 1 ``analysis.json``: cột watermark đề xuất (``primary``) và cột dự phòng (``fallback``) theo
  bảng (DP-6, PA3-01).

Cột đọc của một bảng = mọi cột nguồn của bảng đó xuất hiện trong Source_Mapping_File (Source_Column
và đầu vào của cột dẫn xuất) ∪ cột watermark ∪ cột watermark dự phòng (nếu có trong snapshot; dùng
làm tiêu chí phụ khi khử trùng khóa nghiệp vụ, L7) ∪ Change_Column (``select_change_column``, PA-UC-02; dùng cho chế độ
``CAPTURE``) ∪ Fact_Grain_Date ∪ khóa nghiệp vụ, **trừ**
PII_Column (``is_pii``) (D17, Req 2.6, 4.3). Cột xếp theo ``attnum`` của snapshot; bảng xếp theo tên.

Hàm ``build_*``, ``validate_*``, ``render_*`` là hàm thuần. ``load_plan_inputs`` là hàm I/O duy nhất,
chỉ đọc file JSON đầu vào; module không ghi file nào và không in nội dung đầu vào.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Literal

from .paths import ANALYSIS_PATH, SNAPSHOT_PATH, SOURCE_MAPPING_PATH

__all__ = [
    "BUSINESS_KEY_ROLES",
    "PLAN_FORMAT",
    "PLAN_VERSION",
    "ExtractPlan",
    "ExtractPlanError",
    "SourceColumnPlan",
    "TablePlan",
    "WatermarkType",
    "build_extract_plan",
    "load_plan_inputs",
    "plan_to_dict",
    "render_extract_plan_json",
    "select_change_column",
    "snapshot_columns",
    "validate_plan_against_snapshot",
    "watermark_type_of",
]

PLAN_FORMAT = "dwh-extract-plan"
PLAN_VERSION = 1

WatermarkType = Literal["TIMESTAMP", "DATE", "NUMERIC"]

BUSINESS_KEY_ROLES: frozenset[str] = frozenset({"NATURAL_KEY", "SOURCE_KEY"})
_TARGET_PREFIXES: tuple[str, ...] = ("dim_", "fact_")
_NUMERIC_TYPES: tuple[str, ...] = (
    "numeric",
    "decimal",
    "integer",
    "bigint",
    "smallint",
    "int",
    "int2",
    "int4",
    "int8",
    "real",
    "double precision",
    "float4",
    "float8",
)


class ExtractPlanError(Exception):
    """Không dựng được Extract_Plan. ``problems`` liệt kê từng vấn đề (bảng, cột)."""

    def __init__(self, problems: Sequence[str]) -> None:
        self.problems: list[str] = list(problems)
        super().__init__("Extract_Plan không hợp lệ: " + "; ".join(self.problems))


# ---------------------------------------------------------------------------
# Kiểu dữ liệu
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SourceColumnPlan:
    """Một cột nguồn cần ``SELECT`` với kiểu ``type_sql`` lấy nguyên từ Phase1_Snapshot."""

    name: str
    type_sql: str


@dataclass(frozen=True)
class TablePlan:
    """Kế hoạch trích xuất một bảng nguồn.

    - ``logical``: tên dùng làm ``etl.etl_watermark.table_name`` và trong log (bằng tên bảng nguồn
      trong Source_Mapping_File).
    - ``watermark_fallback``: cột watermark dự phòng của Phase 1, dùng làm tiêu chí sắp xếp phụ khi
      khử trùng khóa nghiệp vụ; ``None`` khi không có.
    - ``targets``: các bảng ``dwh`` nhận dữ liệu từ bảng này (theo Source_Mapping_File).
    - ``change_column``: Change_Column (cột thời điểm cập nhật khác cột watermark, chọn bằng
      ``select_change_column``) dùng cho chế độ ``CAPTURE``; ``None`` khi không có.
    """

    logical: str
    schema: str
    table: str
    columns: tuple[SourceColumnPlan, ...]
    watermark_column: str
    watermark_type: WatermarkType
    fact_grain_date: str | None
    business_key: tuple[str, ...]
    watermark_fallback: str | None = None
    targets: tuple[str, ...] = ()
    change_column: str | None = None

    @property
    def column_names(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.columns)

    def referenced_columns(self) -> tuple[str, ...]:
        """Mọi cột plan tham chiếu (cột đọc, watermark, dự phòng, Change_Column, Fact_Grain_Date,
        khóa), không trùng."""
        names: list[str] = list(self.column_names)
        names.append(self.watermark_column)
        if self.watermark_fallback is not None:
            names.append(self.watermark_fallback)
        if self.change_column is not None:
            names.append(self.change_column)
        if self.fact_grain_date is not None:
            names.append(self.fact_grain_date)
        names.extend(self.business_key)
        return tuple(dict.fromkeys(names))


@dataclass(frozen=True)
class ExtractPlan:
    load_start_date: date
    tables: tuple[TablePlan, ...] = field(default_factory=tuple)

    def table(self, logical: str) -> TablePlan:
        for tp in self.tables:
            if tp.logical == logical:
                return tp
        raise KeyError(logical)


# ---------------------------------------------------------------------------
# Đọc snapshot
# ---------------------------------------------------------------------------


def _core_tables(snapshot: Mapping[str, Any]) -> Mapping[str, Any]:
    tables = snapshot.get("core_tables") if isinstance(snapshot, Mapping) else None
    return tables if isinstance(tables, Mapping) else {}


def _snapshot_table(snapshot: Mapping[str, Any], schema: str | None, table: str) -> Mapping[str, Any] | None:
    """Mục ``core_tables`` của ``table`` (khớp schema khi cả hai phía có schema); ``None`` khi vắng."""
    tables = _core_tables(snapshot)
    entry = tables.get(table)
    if not isinstance(entry, Mapping):
        entry = next(
            (v for v in tables.values() if isinstance(v, Mapping) and v.get("name") == table),
            None,
        )
    if entry is None:
        return None
    entry_schema = entry.get("schema")
    if schema and entry_schema and entry_schema != schema:
        return None
    return entry


@dataclass(frozen=True)
class _SnapCol:
    name: str
    attnum: int
    type_sql: str | None
    is_pii: bool


def snapshot_columns(entry: Mapping[str, Any]) -> dict[str, _SnapCol]:
    """Cột của một bảng snapshot: ``attributes`` (tên, ``attnum``, ``type_sql``) ∪ ``columns`` (``is_pii``)."""
    out: dict[str, _SnapCol] = {}
    order = 0
    for attr in entry.get("attributes") or ():
        if not isinstance(attr, Mapping) or not isinstance(attr.get("name"), str):
            continue
        order += 1
        attnum = attr.get("attnum")
        out[attr["name"]] = _SnapCol(
            name=attr["name"],
            attnum=attnum if isinstance(attnum, int) else order,
            type_sql=attr.get("type_sql") if isinstance(attr.get("type_sql"), str) else None,
            is_pii=False,
        )
    for col in entry.get("columns") or ():
        if not isinstance(col, Mapping) or not isinstance(col.get("name"), str):
            continue
        name = col["name"]
        prev = out.get(name)
        ordinal = col.get("ordinal")
        out[name] = _SnapCol(
            name=name,
            attnum=prev.attnum if prev else (ordinal if isinstance(ordinal, int) else len(out) + 1),
            type_sql=prev.type_sql if prev else None,
            is_pii=bool(col.get("is_pii")),
        )
    return out


def watermark_type_of(type_sql: str) -> WatermarkType | None:
    """``TIMESTAMP``/``DATE``/``NUMERIC`` theo ``type_sql`` của snapshot; ``None`` với kiểu khác."""
    t = type_sql.strip().lower()
    if t.startswith("timestamp"):
        return "TIMESTAMP"
    if t == "date":
        return "DATE"
    base = t.split("(", 1)[0].strip()
    if base in _NUMERIC_TYPES:
        return "NUMERIC"
    return None


def select_change_column(
    entry: Mapping[str, Any],
    watermark_column: str,
    tokens: Sequence[str],
) -> str | None:
    """Change_Column của một bảng snapshot (PA-UC-02); hàm thuần.

    Ứng viên: cột có ``type_sql`` kiểu TIMESTAMP, không phải PII_Column, khác ``watermark_column``
    và tên (lower-case) chứa một token của ``tokens``. Trả ứng viên có ``attnum`` nhỏ nhất (hòa thì
    theo tên), ``None`` khi không có ứng viên.
    """
    lowered = tuple(t.lower() for t in tokens if isinstance(t, str) and t)
    if not lowered:
        return None
    for sc in sorted(snapshot_columns(entry).values(), key=lambda c: (c.attnum, c.name)):
        if sc.type_sql is None or watermark_type_of(sc.type_sql) != "TIMESTAMP":
            continue
        if sc.is_pii or sc.name == watermark_column:
            continue
        name = sc.name.lower()
        if any(tok in name for tok in lowered):
            return sc.name
    return None


# ---------------------------------------------------------------------------
# Đọc Source_Mapping_File và đề xuất watermark
# ---------------------------------------------------------------------------


@dataclass
class _TableRefs:
    columns: list[str] = field(default_factory=list)
    business_key: list[str] = field(default_factory=list)
    fact_grain_date: list[str] = field(default_factory=list)
    targets: list[str] = field(default_factory=list)

    def add_column(self, name: str) -> None:
        if name not in self.columns:
            self.columns.append(name)


def _collect_mapping_refs(source_mapping: Mapping[str, Any]) -> tuple[dict[str, _TableRefs], list[str]]:
    refs: dict[str, _TableRefs] = {}
    problems: list[str] = []
    entries = source_mapping.get("columns")
    if not isinstance(entries, list):
        return refs, ["Source_Mapping_File thiếu danh sách columns"]

    def table_refs(name: str) -> _TableRefs:
        return refs.setdefault(name, _TableRefs())

    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        dwh_table = entry.get("dwh_table")
        if not isinstance(dwh_table, str) or not dwh_table.startswith(_TARGET_PREFIXES):
            continue
        cls = entry.get("classification")
        if cls == "SOURCE_COLUMN":
            src = entry.get("source")
            if not isinstance(src, Mapping) or not src.get("table") or not src.get("column"):
                problems.append(f"{dwh_table}.{entry.get('dwh_column')}: Source_Column thiếu bảng/cột nguồn")
                continue
            tr = table_refs(str(src["table"]))
            col = str(src["column"])
            tr.add_column(col)
            if dwh_table not in tr.targets:
                tr.targets.append(dwh_table)
            if entry.get("role") in BUSINESS_KEY_ROLES and col not in tr.business_key:
                tr.business_key.append(col)
        elif cls == "DERIVED_COLUMN":
            for inp in entry.get("inputs") or ():
                if not isinstance(inp, Mapping):
                    continue
                s_table, s_col = inp.get("source_table"), inp.get("source_column")
                if not s_table or not s_col:
                    continue
                tr = table_refs(str(s_table))
                tr.add_column(str(s_col))
                if entry.get("fact_grain_date") is True and str(s_col) not in tr.fact_grain_date:
                    tr.fact_grain_date.append(str(s_col))
    return refs, problems


def _watermark_proposals(analysis: Mapping[str, Any] | None) -> dict[str, tuple[str | None, str | None]]:
    out: dict[str, tuple[str | None, str | None]] = {}
    if not isinstance(analysis, Mapping):
        return out
    for w in analysis.get("watermarks") or ():
        if isinstance(w, Mapping) and isinstance(w.get("table"), str):
            primary = w.get("primary") if isinstance(w.get("primary"), str) else None
            fallback = w.get("fallback") if isinstance(w.get("fallback"), str) else None
            out[w["table"]] = (primary, fallback)
    return out


def _parse_load_start_date(source_mapping: Mapping[str, Any]) -> date | None:
    raw = source_mapping.get("load_start_date")
    if not isinstance(raw, str):
        return None
    try:
        return date.fromisoformat(raw.strip())
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# build_extract_plan
# ---------------------------------------------------------------------------


def _missing(table: str, column: str) -> str:
    return f"{table}.{column}: không có trong Phase1_Snapshot"


def _build_table(
    logical: str,
    refs: _TableRefs,
    snapshot: Mapping[str, Any],
    proposal: tuple[str | None, str | None] | None,
    problems: list[str],
    update_tokens: Sequence[str] = (),
) -> TablePlan | None:
    entry = _snapshot_table(snapshot, None, logical)
    if entry is None:
        problems.append(f"{logical}: bảng không có trong Phase1_Snapshot")
        return None
    schema = entry.get("schema")
    table = entry.get("name") if isinstance(entry.get("name"), str) else logical
    if not isinstance(schema, str) or not schema:
        problems.append(f"{logical}: Phase1_Snapshot thiếu schema")
        return None
    snap = snapshot_columns(entry)
    start = len(problems)

    primary, fallback = proposal if proposal else (None, None)
    if primary is None:
        problems.append(f"{logical}: không có cột watermark đề xuất")
    if not refs.business_key:
        problems.append(f"{logical}: Source_Mapping_File không có khóa nghiệp vụ")
    if len(refs.fact_grain_date) > 1:
        problems.append(f"{logical}: có nhiều hơn một Fact_Grain_Date")
    grain = refs.fact_grain_date[0] if refs.fact_grain_date else None
    if fallback is not None and fallback not in snap:
        fallback = None  # cột dự phòng là tùy chọn
    change = select_change_column(entry, primary, update_tokens) if primary is not None else None

    wanted = list(refs.columns)
    for extra in (primary, fallback, change, grain, *refs.business_key):
        if extra is not None and extra not in wanted:
            wanted.append(extra)

    columns: list[SourceColumnPlan] = []
    for name in wanted:
        sc = snap.get(name)
        if sc is None:
            problems.append(_missing(logical, name))
            continue
        if sc.is_pii:
            if name in refs.business_key or name in (primary, grain):
                problems.append(f"{logical}.{name}: cột khóa/watermark là PII_Column")
            continue  # D17: không đọc PII_Column
        if not sc.type_sql:
            problems.append(f"{logical}.{name}: Phase1_Snapshot thiếu type_sql")
            continue
        columns.append(SourceColumnPlan(name=name, type_sql=sc.type_sql))

    wm_type: WatermarkType | None = None
    if primary is not None and primary in snap and snap[primary].type_sql:
        wm_type = watermark_type_of(snap[primary].type_sql)  # type: ignore[arg-type]
        if wm_type is None:
            problems.append(f"{logical}.{primary}: kiểu cột watermark không hỗ trợ")

    if len(problems) > start or wm_type is None or primary is None:
        return None
    columns.sort(key=lambda c: (snap[c.name].attnum, c.name))
    return TablePlan(
        logical=logical,
        schema=schema,
        table=table,
        columns=tuple(columns),
        watermark_column=primary,
        watermark_type=wm_type,
        fact_grain_date=grain,
        business_key=tuple(refs.business_key),
        watermark_fallback=fallback if fallback is not None and not snap[fallback].is_pii else None,
        targets=tuple(refs.targets),
        change_column=change,
    )


def _default_update_tokens() -> tuple[str, ...]:
    from .reuse import load_reused_modules  # import lười (dont_write_bytecode) như các tên Phase 1

    return tuple(load_reused_modules().update_name_tokens)


def build_extract_plan(
    snapshot: Mapping[str, Any],
    source_mapping: Mapping[str, Any],
    analysis: Mapping[str, Any] | None = None,
    *,
    update_tokens: Sequence[str] | None = None,
) -> ExtractPlan:
    """Dựng Extract_Plan cho mọi bảng nguồn mà Source_Mapping_File nạp vào Dimension/Fact.

    ``analysis`` là nội dung ``analysis.json`` của Phase 1 (nguồn cột watermark đề xuất). Raise
    ``ExtractPlanError`` (liệt kê mọi vấn đề) khi: thiếu Load_Start_Date, bảng/cột không có trong
    snapshot, thiếu ``type_sql``, thiếu cột watermark hoặc khóa nghiệp vụ, kiểu watermark không hỗ
    trợ, hoặc cột khóa/watermark/Fact_Grain_Date là PII_Column.

    ``update_tokens``: token tên cột cập nhật để chọn Change_Column (``select_change_column``);
    ``None`` → ``UPDATE_NAME_TOKENS`` của Phase 1 qua ``reuse.load_reused_modules()``.
    """
    tokens = tuple(update_tokens) if update_tokens is not None else _default_update_tokens()
    problems: list[str] = []
    load_start = _parse_load_start_date(source_mapping)
    if load_start is None:
        problems.append("Source_Mapping_File thiếu hoặc sai load_start_date")
    refs, mapping_problems = _collect_mapping_refs(source_mapping)
    problems.extend(mapping_problems)
    proposals = _watermark_proposals(analysis)

    tables: list[TablePlan] = []
    for logical in sorted(refs):
        tp = _build_table(logical, refs[logical], snapshot, proposals.get(logical), problems, tokens)
        if tp is not None:
            tables.append(tp)
    if not refs and not mapping_problems:
        problems.append("Source_Mapping_File không có bảng nguồn nào cho Dimension/Fact")
    if problems:
        raise ExtractPlanError(problems)
    return ExtractPlan(load_start_date=load_start, tables=tuple(tables))  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# validate_plan_against_snapshot
# ---------------------------------------------------------------------------


def validate_plan_against_snapshot(plan: ExtractPlan, snapshot: Mapping[str, Any]) -> list[str]:
    """Một lỗi ``"<bảng>.<cột>: không có trong Phase1_Snapshot"`` cho mỗi cột plan tham chiếu mà
    snapshot không có (Req 4.4).

    Cột được xét: cột đọc, cột watermark, cột watermark dự phòng, Change_Column, Fact_Grain_Date, khóa nghiệp vụ
    (mỗi tên một lần cho mỗi bảng). Bảng vắng trong snapshot (hoặc khác schema) thì mọi cột của nó
    đều vắng. Danh sách rỗng nghĩa là plan khớp snapshot.
    """
    errors: list[str] = []
    for tp in plan.tables:
        entry = _snapshot_table(snapshot, tp.schema, tp.table)
        present = set(snapshot_columns(entry)) if entry is not None else set()
        for name in tp.referenced_columns():
            if name not in present:
                errors.append(_missing(tp.table, name))
    return errors


# ---------------------------------------------------------------------------
# render_extract_plan_json
# ---------------------------------------------------------------------------


def plan_to_dict(plan: ExtractPlan) -> dict[str, Any]:
    return {
        "format": PLAN_FORMAT,
        "version": PLAN_VERSION,
        "load_start_date": plan.load_start_date.isoformat(),
        "tables": [
            {
                "logical": tp.logical,
                "schema": tp.schema,
                "table": tp.table,
                "columns": [{"name": c.name, "type_sql": c.type_sql} for c in tp.columns],
                "watermark_column": tp.watermark_column,
                "watermark_type": tp.watermark_type,
                "watermark_fallback": tp.watermark_fallback,
                "change_column": tp.change_column,
                "fact_grain_date": tp.fact_grain_date,
                "business_key": list(tp.business_key),
                "targets": list(tp.targets),
            }
            for tp in plan.tables
        ],
    }


def render_extract_plan_json(plan: ExtractPlan) -> str:
    """JSON xác định (``sort_keys``, thụt 2, UTF-8 nguyên văn, kết thúc bằng xuống dòng)."""
    return json.dumps(plan_to_dict(plan), sort_keys=True, indent=2, ensure_ascii=False) + "\n"


# ---------------------------------------------------------------------------
# I/O: đọc đầu vào (chỉ đọc)
# ---------------------------------------------------------------------------


def _read_json(path: Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def load_plan_inputs(
    snapshot_path: Path = SNAPSHOT_PATH,
    source_mapping_path: Path = SOURCE_MAPPING_PATH,
    analysis_path: Path = ANALYSIS_PATH,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Đọc ``(snapshot, source_mapping, analysis)``. Không in, không ghi gì."""
    return _read_json(snapshot_path), _read_json(source_mapping_path), _read_json(analysis_path)
