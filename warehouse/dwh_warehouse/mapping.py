"""Source_Mapping_File và Mapping_Checker (Req 2.1–2.9, 3.6, 25.3).

Source_Mapping_File (``warehouse/local/source_mapping.json``) là Local_Only_Artifact viết tay. Module
này chỉ đọc, kiểm và render lại file đó; không ghi file nào.

Hàm công khai
-------------
- ``parse_mapping(text)``: parse và kiểm định dạng JSON. Lỗi raise ``MappingFormatError`` kèm đường
  dẫn JSON (``$.columns[3].inputs[0]``) và lý do, không kèm nội dung file.
- ``render_mapping(m)``: JSON có thứ tự xác định. ``parse_mapping(render_mapping(m)) == m``.
- ``load_mapping(path)``, ``load_snapshot(path)``, ``snapshot_from_raw(raw)``: đọc file đầu vào.
- ``validate_offline(m, snapshot, meanings)``: thuần, không cần Embedded_PG.
- ``check_against_catalog(m, catalog, snapshot)``: thuần, so với catalog Embedded_PG.
- ``run_mapping_checker(...)``: gộp hai hàm trên; Mapping_Checker đạt khi và chỉ khi không có finding.
- ``split_questions(m)``: tách câu hỏi đã trả lời và câu còn mở cho báo cáo.

Tên schema nguồn và danh sách Core_Tables không viết cứng trong mã: chúng được đọc từ Phase1_Snapshot
lúc chạy (``SourceSnapshot.source_schema``, ``SourceSnapshot.core_tables``). Module không chứa tên bảng
nguồn hay tham chiếu cột nguồn (PA-09); ``EXPECTED_DROPPED`` chỉ gồm tên bảng plan và tên thuộc tính
DWH.

Quy tắc finding
---------------
``validate_offline``:

- ``DUPLICATE_ENTRY``: mỗi khóa ``(dwh_table, dwh_column)`` xuất hiện từ hai lần trở lên sinh một
  finding.
- ``BAD_CLASSIFICATION``: ``classification`` ngoài ``CLASSIFICATIONS``; ``SOURCE_COLUMN`` thiếu
  ``source`` hoặc thiếu ``source.table``/``source.column``; ``DERIVED_COLUMN`` có ``derivation``
  ngoài ``DERIVATIONS`` (gồm thiếu) hoặc ``inputs`` thiếu/rỗng; ``TECHNICAL_COLUMN`` có
  ``technical_kind`` ngoài ``TECHNICAL_KINDS`` (gồm thiếu). Mỗi lý do một finding.
- ``SOURCE_NOT_IN_SNAPSHOT``: mỗi tham chiếu nguồn đầy đủ (``source`` có cả bảng và cột, hoặc input
  dạng ``{source_table, source_column}``) mà bảng không thuộc Core_Tables hoặc cột không có trong danh
  sách cột của bảng trong Phase1_Snapshot.
- ``PII_REFERENCED``: mỗi tham chiếu nguồn đầy đủ tới cột có ``is_pii = true`` trong Phase1_Snapshot
  hoặc trong Confirmed_Meanings_File.
- ``DROPPED_MISMATCH``: mỗi cặp ``(plan_table, attribute)`` thiếu so với ``EXPECTED_DROPPED``, thừa,
  bị lặp, hoặc mục có ``evidence`` thiếu/rỗng.
- ``FACT_GRAIN_DATE``: với mỗi bảng trong ``FACT_GRAIN_TABLES`` có mục trong mapping, phải có đúng một
  mục ``fact_grain_date = true`` và mục đó là ``DERIVED_COLUMN`` với ``derivation = DATE_KEY``; mọi bảng
  khác (gồm ``fact_daily_trading_summary``) không được có mục ``fact_grain_date = true``. Mỗi bảng vi
  phạm một finding (``dwh_column = None``).

``check_against_catalog`` (chỉ xét bảng thuộc schema ``dwh`` của catalog):

- ``TYPE_MISMATCH``: mục ``SOURCE_COLUMN`` có cột trong catalog và cột nguồn trong Phase1_Snapshot mà
  ``format_type`` trên catalog khác nguyên văn ``type_sql`` của cột nguồn (khác độ dài, precision,
  scale đều bị bắt). Cột nguồn có trong danh sách cột nhưng không có ``type_sql`` cũng là mismatch.
  Ngoại lệ duy nhất (PA-UC-14 của dwh-etl-update-capture): cả hai kiểu là ``character varying(n)`` và
  độ dài DWH lớn hơn hoặc bằng độ dài nguồn (cột DWH được nới bằng Migration_File sau khi nguồn nới
  cột mà Phase1_Snapshot chưa cập nhật). Mọi khác biệt khác vẫn là mismatch.
- ``COLUMN_NOT_IN_MAPPING``: cột ``dwh`` trên catalog không có mục trong mapping.
- ``MAPPING_NOT_IN_CATALOG``: mục mapping không có cột tương ứng trên catalog.
- ``DWH_INPUT_UNKNOWN``: input ``{dwh_table, dwh_column}`` hoặc ``lookup`` ``{dimension, natural_key}``
  trỏ tới cột không có trên catalog.

Finding được khử trùng lặp và sắp xếp; ``detail`` có thể nêu tên cột nguồn (Verification_Report là
Local_Only_Artifact) nhưng không bao giờ chứa Secret.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Union

from .models import CatalogSnapshot

__all__ = [
    "CLASSIFICATIONS",
    "DERIVATIONS",
    "DWH_SCHEMA",
    "DroppedAttribute",
    "DwhInput",
    "EXPECTED_DROPPED",
    "FACT_GRAIN_TABLES",
    "FINDING_CODES",
    "GENERATED_INPUTS",
    "GeneratedInput",
    "Lookup",
    "MAPPING_FORMAT",
    "MAPPING_VERSION",
    "MappingEntry",
    "MappingFinding",
    "MappingFormatError",
    "MappingInput",
    "OpenQuestion",
    "PaStatus",
    "SnapshotFormatError",
    "SourceColumnInfo",
    "SourceInput",
    "SourceMapping",
    "SourceRef",
    "SourceSnapshot",
    "TECHNICAL_KINDS",
    "check_against_catalog",
    "load_mapping",
    "load_snapshot",
    "meanings_pii_keys",
    "parse_mapping",
    "render_mapping",
    "run_mapping_checker",
    "snapshot_from_raw",
    "split_questions",
    "validate_offline",
]

MAPPING_FORMAT = "dwh-source-mapping"
MAPPING_VERSION = 1
DWH_SCHEMA = "dwh"

CLASSIFICATIONS = frozenset({"SOURCE_COLUMN", "TECHNICAL_COLUMN", "DERIVED_COLUMN"})
DERIVATIONS = frozenset({"DIMENSION_LOOKUP", "DATE_KEY", "TIME_KEY", "CALENDAR_ATTRIBUTE", "AGGREGATE"})
TECHNICAL_KINDS = frozenset({"SURROGATE_KEY", "SCD2", "AUDIT"})
GENERATED_INPUTS = frozenset({"DATE_RANGE", "SECONDS_OF_DAY"})

# Fact phải có đúng một Fact_Grain_Date (Req 25.3). fact_daily_trading_summary không có.
FACT_GRAIN_TABLES = frozenset({"fact_orders", "fact_order_events", "fact_trades"})

# Dropped_Attribute của bảng "Ánh xạ thuộc tính plan ban đầu" (Req 2.9): (bảng plan, thuộc tính).
EXPECTED_DROPPED: frozenset[tuple[str, str]] = frozenset({
    ("dim_date", "is_trading_day"),
    ("dim_contract", "tick_size"),
    ("dim_member", "member_type"),
    ("dim_account", "member_key"),
    ("fact_orders", "is_cancelled"),
    ("fact_trades", "buy_member_key"),
    ("fact_trades", "buy_account_key"),
    ("fact_trades", "sell_member_key"),
    ("fact_trades", "sell_account_key"),
    ("fact_trades", "trading_value_vnd"),
    ("fact_trades", "trading_value_usd"),
    ("fact_daily_trading_summary", "total_match_value"),
})

FINDING_CODES: tuple[str, ...] = (
    "DUPLICATE_ENTRY", "BAD_CLASSIFICATION", "SOURCE_NOT_IN_SNAPSHOT", "PII_REFERENCED",
    "TYPE_MISMATCH", "COLUMN_NOT_IN_MAPPING", "MAPPING_NOT_IN_CATALOG", "DWH_INPUT_UNKNOWN",
    "DROPPED_MISMATCH", "FACT_GRAIN_DATE",
)


# ---------------------------------------------------------------------------
# Lỗi định dạng
# ---------------------------------------------------------------------------


class MappingFormatError(ValueError):
    """Source_Mapping_File sai định dạng. ``json_path`` dạng ``$.columns[3].source.table``."""

    def __init__(self, json_path: str, reason: str) -> None:
        super().__init__(f"{json_path}: {reason}")
        self.json_path = json_path
        self.reason = reason


class SnapshotFormatError(ValueError):
    """Phase1_Snapshot thiếu phần Mapping_Checker cần. Không kèm giá trị nào của file."""

    def __init__(self, json_path: str, reason: str) -> None:
        super().__init__(f"{json_path}: {reason}")
        self.json_path = json_path
        self.reason = reason


# ---------------------------------------------------------------------------
# Kiểu dữ liệu Source_Mapping_File
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SourceRef:
    table: str | None
    column: str | None


@dataclass(frozen=True)
class SourceInput:
    source_table: str
    source_column: str


@dataclass(frozen=True)
class DwhInput:
    dwh_table: str
    dwh_column: str


@dataclass(frozen=True)
class GeneratedInput:
    generated: str          # DATE_RANGE | SECONDS_OF_DAY


MappingInput = Union[SourceInput, DwhInput, GeneratedInput]


@dataclass(frozen=True)
class Lookup:
    dimension: str
    natural_key: str


@dataclass(frozen=True)
class MappingEntry:
    dwh_table: str
    dwh_column: str
    classification: str
    source: SourceRef | None = None
    role: str | None = None
    note: str | None = None
    derivation: str | None = None
    inputs: tuple[MappingInput, ...] | None = None
    fact_grain_date: bool | None = None
    lookup: Lookup | None = None
    technical_kind: str | None = None

    @property
    def key(self) -> tuple[str, str]:
        return (self.dwh_table, self.dwh_column)


@dataclass(frozen=True)
class DroppedAttribute:
    plan_table: str
    attribute: str
    status: str | None
    evidence: str | None


@dataclass(frozen=True)
class PaStatus:
    code: str
    status: str
    answer: str | None
    text: str | None = None


@dataclass(frozen=True)
class OpenQuestion:
    code: str
    text: str
    status: str
    answer: str | None


@dataclass(frozen=True)
class SourceMapping:
    format: str
    version: int
    load_start_date: str
    columns: tuple[MappingEntry, ...]
    dropped_attributes: tuple[DroppedAttribute, ...]
    pa_status: tuple[PaStatus, ...] = ()
    open_questions: tuple[OpenQuestion, ...] = ()


@dataclass(frozen=True, order=True)
class MappingFinding:
    """Vi phạm của Mapping_Checker. Với ``DROPPED_MISMATCH``, ``dwh_table``/``dwh_column`` là bảng plan
    và thuộc tính; với ``FACT_GRAIN_DATE``, ``dwh_column`` là ``None``."""

    code: str
    dwh_table: str
    dwh_column: str | None
    detail: str


# ---------------------------------------------------------------------------
# Phase1_Snapshot thu gọn
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SourceColumnInfo:
    type_sql: str | None
    is_pii: bool


@dataclass(frozen=True)
class SourceSnapshot:
    """Phần của Phase1_Snapshot mà Mapping_Checker cần: tên schema nguồn và cột của Core_Tables."""

    source_schema: str
    tables: dict[str, dict[str, SourceColumnInfo]]

    @property
    def core_tables(self) -> tuple[str, ...]:
        return tuple(sorted(self.tables))

    def column(self, table: str, column: str) -> SourceColumnInfo | None:
        cols = self.tables.get(table)
        return None if cols is None else cols.get(column)


def snapshot_from_raw(raw: Any) -> SourceSnapshot:
    """Dựng ``SourceSnapshot`` từ JSON Phase1_Snapshot đã parse.

    Đọc ``source_schema`` và ``core_tables`` (dict theo tên bảng hoặc list); mỗi bảng có ``columns``
    (``name``, ``is_pii``) và ``attributes`` (``name``, ``type_sql``). Không đọc phần kết nối.
    """
    if not isinstance(raw, Mapping):
        raise SnapshotFormatError("$", "phải là object")
    schema = raw.get("source_schema")
    if not isinstance(schema, str) or not schema:
        raise SnapshotFormatError("$.source_schema", "phải là chuỗi không rỗng")
    core = raw.get("core_tables")
    if isinstance(core, Mapping):
        items = [(f"$.core_tables[{k!r}]", k, v) for k, v in core.items()]
    elif isinstance(core, list):
        items = [(f"$.core_tables[{i}]", None, v) for i, v in enumerate(core)]
    else:
        raise SnapshotFormatError("$.core_tables", "phải là object hoặc list")

    tables: dict[str, dict[str, SourceColumnInfo]] = {}
    for path, key, t in items:
        if not isinstance(t, Mapping):
            raise SnapshotFormatError(path, "phải là object")
        name = t.get("name", key)
        if not isinstance(name, str) or not name:
            raise SnapshotFormatError(f"{path}.name", "phải là chuỗi không rỗng")
        cols = t.get("columns")
        if not isinstance(cols, list):
            raise SnapshotFormatError(f"{path}.columns", "phải là list")
        attrs = t.get("attributes", [])
        if not isinstance(attrs, list):
            raise SnapshotFormatError(f"{path}.attributes", "phải là list")
        types: dict[str, str] = {}
        for ai, a in enumerate(attrs):
            if not isinstance(a, Mapping) or not isinstance(a.get("name"), str):
                raise SnapshotFormatError(f"{path}.attributes[{ai}]", "thiếu name")
            ts = a.get("type_sql")
            if isinstance(ts, str):
                types[a["name"]] = ts
        out: dict[str, SourceColumnInfo] = {}
        for ci, c in enumerate(cols):
            if not isinstance(c, Mapping) or not isinstance(c.get("name"), str):
                raise SnapshotFormatError(f"{path}.columns[{ci}]", "thiếu name")
            out[c["name"]] = SourceColumnInfo(types.get(c["name"]), c.get("is_pii") is True)
        tables[name] = out
    return SourceSnapshot(schema, tables)


def load_snapshot(path: Path) -> SourceSnapshot:
    """Đọc Phase1_Snapshot (UTF-8) và trả phần thu gọn."""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        raise SnapshotFormatError("$", f"không đọc được file ({type(exc).__name__})") from None
    except json.JSONDecodeError as exc:
        raise SnapshotFormatError("$", f"JSON không hợp lệ (dòng {exc.lineno}, cột {exc.colno})") from None
    return snapshot_from_raw(raw)


def meanings_pii_keys(meanings: Any) -> frozenset[str]:
    """Khóa ``<bảng>.<cột>`` có ``is_pii = true`` trong Confirmed_Meanings_File (``None`` → rỗng)."""
    if meanings is None:
        return frozenset()
    if isinstance(meanings, (set, frozenset)):
        return frozenset(meanings)
    cols = meanings.get("columns") if isinstance(meanings, Mapping) else None
    if not isinstance(cols, Mapping):
        return frozenset()
    return frozenset(k for k, v in cols.items() if isinstance(v, Mapping) and v.get("is_pii") is True)


def _as_snapshot(snapshot: SourceSnapshot | Mapping[str, Any]) -> SourceSnapshot:
    return snapshot if isinstance(snapshot, SourceSnapshot) else snapshot_from_raw(snapshot)


# ---------------------------------------------------------------------------
# parse_mapping / render_mapping
# ---------------------------------------------------------------------------

_TOP_REQUIRED = {"format", "version", "load_start_date", "columns", "dropped_attributes"}
_TOP_OPTIONAL = {"pa_status", "open_questions"}
_ENTRY_REQUIRED = {"dwh_table", "dwh_column", "classification"}
_ENTRY_OPTIONAL = {"source", "role", "note", "derivation", "inputs", "fact_grain_date", "lookup",
                   "technical_kind"}


def load_mapping(path: Path) -> SourceMapping:
    """Đọc Source_Mapping_File (UTF-8). Lỗi đọc file → ``MappingFormatError``."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise MappingFormatError("$", f"không đọc được file ({type(exc).__name__})") from None
    return parse_mapping(text)


def parse_mapping(text: str) -> SourceMapping:
    """Thuần: parse và kiểm định dạng Source_Mapping_File.

    Chỉ kiểm cấu trúc JSON (khóa, kiểu, dạng input). Ngữ nghĩa (phân loại, nguồn, PII, kiểu) là
    finding của ``validate_offline``/``check_against_catalog``, không phải lỗi định dạng.
    """
    if text.startswith("\ufeff"):
        raise MappingFormatError("$", "file có BOM")
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise MappingFormatError("$", f"JSON không hợp lệ (dòng {exc.lineno}, cột {exc.colno})") from None

    _require_obj(raw, "$", _TOP_REQUIRED, _TOP_OPTIONAL)
    if raw["format"] != MAPPING_FORMAT:
        raise MappingFormatError("$.format", f"phải là {MAPPING_FORMAT!r}")
    if type(raw["version"]) is not int or raw["version"] != MAPPING_VERSION:
        raise MappingFormatError("$.version", f"phải là {MAPPING_VERSION}")
    lsd = _str(raw["load_start_date"], "$.load_start_date")
    try:
        if date.fromisoformat(lsd).isoformat() != lsd:
            raise ValueError
    except ValueError:
        raise MappingFormatError("$.load_start_date", "phải là ngày dạng YYYY-MM-DD") from None

    columns = tuple(_parse_entry(e, f"$.columns[{i}]")
                    for i, e in enumerate(_list(raw["columns"], "$.columns")))
    dropped = tuple(_parse_dropped(d, f"$.dropped_attributes[{i}]")
                    for i, d in enumerate(_list(raw["dropped_attributes"], "$.dropped_attributes")))
    pa = tuple(_parse_pa(p, f"$.pa_status[{i}]")
               for i, p in enumerate(_list(raw.get("pa_status", []), "$.pa_status")))
    questions = tuple(_parse_question(q, f"$.open_questions[{i}]")
                      for i, q in enumerate(_list(raw.get("open_questions", []), "$.open_questions")))
    return SourceMapping(MAPPING_FORMAT, MAPPING_VERSION, lsd, columns, dropped, pa, questions)


def _parse_entry(raw: Any, path: str) -> MappingEntry:
    _require_obj(raw, path, _ENTRY_REQUIRED, _ENTRY_OPTIONAL)
    source = None
    if raw.get("source") is not None:
        s = raw["source"]
        _require_obj(s, f"{path}.source", set(), {"table", "column"})
        source = SourceRef(_opt_str(s.get("table"), f"{path}.source.table"),
                           _opt_str(s.get("column"), f"{path}.source.column"))
    inputs = None
    if raw.get("inputs") is not None:
        inputs = tuple(_parse_input(x, f"{path}.inputs[{i}]")
                       for i, x in enumerate(_list(raw["inputs"], f"{path}.inputs")))
    fgd = raw.get("fact_grain_date")
    if fgd is not None and type(fgd) is not bool:
        raise MappingFormatError(f"{path}.fact_grain_date", "phải là boolean hoặc null")
    lookup = None
    if raw.get("lookup") is not None:
        lk = raw["lookup"]
        _require_obj(lk, f"{path}.lookup", {"dimension", "natural_key"})
        lookup = Lookup(_str(lk["dimension"], f"{path}.lookup.dimension"),
                        _str(lk["natural_key"], f"{path}.lookup.natural_key"))
    return MappingEntry(
        dwh_table=_str(raw["dwh_table"], f"{path}.dwh_table"),
        dwh_column=_str(raw["dwh_column"], f"{path}.dwh_column"),
        classification=_str(raw["classification"], f"{path}.classification"),
        source=source,
        role=_opt_str(raw.get("role"), f"{path}.role"),
        note=_opt_str(raw.get("note"), f"{path}.note"),
        derivation=_opt_str(raw.get("derivation"), f"{path}.derivation"),
        inputs=inputs,
        fact_grain_date=fgd,
        lookup=lookup,
        technical_kind=_opt_str(raw.get("technical_kind"), f"{path}.technical_kind"),
    )


def _parse_input(raw: Any, path: str) -> MappingInput:
    if not isinstance(raw, dict):
        raise MappingFormatError(path, "phải là object")
    keys = set(raw)
    if keys == {"source_table", "source_column"}:
        return SourceInput(_str(raw["source_table"], f"{path}.source_table"),
                           _str(raw["source_column"], f"{path}.source_column"))
    if keys == {"dwh_table", "dwh_column"}:
        return DwhInput(_str(raw["dwh_table"], f"{path}.dwh_table"),
                        _str(raw["dwh_column"], f"{path}.dwh_column"))
    if keys == {"generated"}:
        g = _str(raw["generated"], f"{path}.generated")
        if g not in GENERATED_INPUTS:
            raise MappingFormatError(f"{path}.generated", f"phải thuộc {sorted(GENERATED_INPUTS)}")
        return GeneratedInput(g)
    raise MappingFormatError(
        path, "phải có đúng một dạng {source_table, source_column}, {dwh_table, dwh_column} hoặc {generated}")


def _parse_dropped(raw: Any, path: str) -> DroppedAttribute:
    _require_obj(raw, path, {"plan_table", "attribute"}, {"status", "evidence"})
    return DroppedAttribute(
        plan_table=_str(raw["plan_table"], f"{path}.plan_table"),
        attribute=_str(raw["attribute"], f"{path}.attribute"),
        status=_opt_str(raw.get("status"), f"{path}.status", allow_empty=True),
        evidence=_opt_str(raw.get("evidence"), f"{path}.evidence", allow_empty=True),
    )


def _parse_pa(raw: Any, path: str) -> PaStatus:
    _require_obj(raw, path, {"code", "status", "answer"}, {"text"})
    return PaStatus(
        code=_str(raw["code"], f"{path}.code"),
        status=_str(raw["status"], f"{path}.status"),
        answer=_opt_str(raw["answer"], f"{path}.answer", allow_empty=True),
        text=_opt_str(raw.get("text"), f"{path}.text", allow_empty=True),
    )


def _parse_question(raw: Any, path: str) -> OpenQuestion:
    _require_obj(raw, path, {"code", "text", "status", "answer"})
    return OpenQuestion(
        code=_str(raw["code"], f"{path}.code"),
        text=_str(raw["text"], f"{path}.text"),
        status=_str(raw["status"], f"{path}.status"),
        answer=_opt_str(raw["answer"], f"{path}.answer", allow_empty=True),
    )


def _require_obj(raw: Any, path: str, required: set[str], optional: set[str] = frozenset()) -> None:
    if not isinstance(raw, dict):
        raise MappingFormatError(path, "phải là object")
    missing = sorted(required - raw.keys())
    if missing:
        raise MappingFormatError(path, f"thiếu khóa {missing}")
    extra = sorted(raw.keys() - required - set(optional))
    if extra:
        raise MappingFormatError(path, f"khóa không hỗ trợ {extra}")


def _list(raw: Any, path: str) -> list[Any]:
    if not isinstance(raw, list):
        raise MappingFormatError(path, "phải là list")
    return raw


def _str(raw: Any, path: str) -> str:
    if not isinstance(raw, str) or not raw:
        raise MappingFormatError(path, "phải là chuỗi không rỗng")
    return raw


def _opt_str(raw: Any, path: str, allow_empty: bool = False) -> str | None:
    if raw is None:
        return None
    if allow_empty and isinstance(raw, str):
        return raw
    return _str(raw, path)


def render_mapping(m: SourceMapping) -> str:
    """Thuần: JSON UTF-8, thụt 2, khóa theo thứ tự cố định, bỏ khóa tùy chọn có giá trị ``None``."""
    doc: dict[str, Any] = {
        "format": m.format,
        "version": m.version,
        "load_start_date": m.load_start_date,
        "columns": [_render_entry(e) for e in m.columns],
        "dropped_attributes": [_render_dropped(d) for d in m.dropped_attributes],
        "pa_status": [_render_pa(p) for p in m.pa_status],
        "open_questions": [
            {"code": q.code, "text": q.text, "status": q.status, "answer": q.answer} for q in m.open_questions
        ],
    }
    return json.dumps(doc, ensure_ascii=False, indent=2) + "\n"


def _render_entry(e: MappingEntry) -> dict[str, Any]:
    out: dict[str, Any] = {"dwh_table": e.dwh_table, "dwh_column": e.dwh_column,
                           "classification": e.classification}
    if e.source is not None:
        src: dict[str, Any] = {}
        if e.source.table is not None:
            src["table"] = e.source.table
        if e.source.column is not None:
            src["column"] = e.source.column
        out["source"] = src
    for name in ("role", "note", "derivation"):
        v = getattr(e, name)
        if v is not None:
            out[name] = v
    if e.inputs is not None:
        out["inputs"] = [_render_input(x) for x in e.inputs]
    if e.fact_grain_date is not None:
        out["fact_grain_date"] = e.fact_grain_date
    if e.lookup is not None:
        out["lookup"] = {"dimension": e.lookup.dimension, "natural_key": e.lookup.natural_key}
    if e.technical_kind is not None:
        out["technical_kind"] = e.technical_kind
    return out


def _render_input(x: MappingInput) -> dict[str, str]:
    if isinstance(x, SourceInput):
        return {"source_table": x.source_table, "source_column": x.source_column}
    if isinstance(x, DwhInput):
        return {"dwh_table": x.dwh_table, "dwh_column": x.dwh_column}
    return {"generated": x.generated}


def _render_dropped(d: DroppedAttribute) -> dict[str, Any]:
    out: dict[str, Any] = {"plan_table": d.plan_table, "attribute": d.attribute}
    if d.status is not None:
        out["status"] = d.status
    if d.evidence is not None:
        out["evidence"] = d.evidence
    return out


def _render_pa(p: PaStatus) -> dict[str, Any]:
    out: dict[str, Any] = {"code": p.code, "status": p.status, "answer": p.answer}
    if p.text is not None:
        out["text"] = p.text
    return out


# ---------------------------------------------------------------------------
# Câu hỏi cho báo cáo
# ---------------------------------------------------------------------------


def split_questions(m: SourceMapping) -> tuple[tuple[OpenQuestion, ...], tuple[OpenQuestion, ...]]:
    """``(đã trả lời, còn mở)``: câu đã trả lời là câu có ``answer`` khác rỗng (sau khi bỏ khoảng trắng)."""
    answered = tuple(q for q in m.open_questions if q.answer is not None and q.answer.strip())
    pending = tuple(q for q in m.open_questions if q.answer is None or not q.answer.strip())
    return answered, pending


# ---------------------------------------------------------------------------
# validate_offline
# ---------------------------------------------------------------------------


def _source_refs(e: MappingEntry) -> list[tuple[str, str]]:
    """Tham chiếu nguồn đầy đủ của một mục: ``source`` (đủ bảng và cột) và input dạng nguồn."""
    refs: list[tuple[str, str]] = []
    if e.source is not None and e.source.table is not None and e.source.column is not None:
        refs.append((e.source.table, e.source.column))
    for x in e.inputs or ():
        if isinstance(x, SourceInput):
            refs.append((x.source_table, x.source_column))
    return refs


def validate_offline(
    m: SourceMapping,
    snapshot: SourceSnapshot | Mapping[str, Any],
    meanings: Any = None,
    expected_dropped: Iterable[tuple[str, str]] = EXPECTED_DROPPED,
) -> list[MappingFinding]:
    """Thuần: kiểm Source_Mapping_File với Phase1_Snapshot và Confirmed_Meanings_File."""
    snap = _as_snapshot(snapshot)
    pii_meanings = meanings_pii_keys(meanings)
    found: set[MappingFinding] = set()
    add = found.add

    counts = Counter(e.key for e in m.columns)
    for (t, c), n in counts.items():
        if n > 1:
            add(MappingFinding("DUPLICATE_ENTRY", t, c, f"{n} mục cho cùng một cột DWH"))

    for e in m.columns:
        for reason in _classification_problems(e):
            add(MappingFinding("BAD_CLASSIFICATION", e.dwh_table, e.dwh_column, reason))
        for st, sc in _source_refs(e):
            ref = f"{st}.{sc}"
            info = snap.column(st, sc)
            if st not in snap.tables:
                add(MappingFinding("SOURCE_NOT_IN_SNAPSHOT", e.dwh_table, e.dwh_column,
                                   f"bảng nguồn {st} không thuộc Core_Tables"))
            elif info is None:
                add(MappingFinding("SOURCE_NOT_IN_SNAPSHOT", e.dwh_table, e.dwh_column,
                                   f"cột nguồn {ref} không có trong Phase1_Snapshot"))
            if (info is not None and info.is_pii) or ref in pii_meanings:
                add(MappingFinding("PII_REFERENCED", e.dwh_table, e.dwh_column,
                                   f"cột nguồn {ref} là PII_Column"))

    for f in _dropped_findings(m.dropped_attributes, frozenset(expected_dropped)):
        add(f)
    for f in _fact_grain_findings(m.columns):
        add(f)
    return sorted(found)


def _classification_problems(e: MappingEntry) -> list[str]:
    if e.classification not in CLASSIFICATIONS:
        return [f"phân loại {e.classification!r} không thuộc {sorted(CLASSIFICATIONS)}"]
    out: list[str] = []
    if e.classification == "SOURCE_COLUMN":
        if e.source is None or e.source.table is None or e.source.column is None:
            out.append("Source_Column thiếu bảng hoặc cột nguồn")
    elif e.classification == "DERIVED_COLUMN":
        if e.derivation not in DERIVATIONS:
            out.append(f"Derived_Column có loại suy dẫn {e.derivation!r} không thuộc {sorted(DERIVATIONS)}")
        if not e.inputs:
            out.append("Derived_Column thiếu cột đầu vào")
    elif e.technical_kind not in TECHNICAL_KINDS:
        out.append(f"Technical_Column có technical_kind {e.technical_kind!r} không thuộc {sorted(TECHNICAL_KINDS)}")
    return out


def _dropped_findings(dropped: Iterable[DroppedAttribute],
                      expected: frozenset[tuple[str, str]]) -> Iterable[MappingFinding]:
    items = list(dropped)
    counts = Counter((d.plan_table, d.attribute) for d in items)
    for (t, a), n in counts.items():
        if (t, a) not in expected:
            yield MappingFinding("DROPPED_MISMATCH", t, a, "không có trong danh sách Dropped_Attribute mong đợi")
        if n > 1:
            yield MappingFinding("DROPPED_MISMATCH", t, a, f"lặp {n} lần")
    for t, a in expected - counts.keys():
        yield MappingFinding("DROPPED_MISMATCH", t, a, "thiếu Dropped_Attribute")
    for d in items:
        if d.evidence is None or not d.evidence.strip():
            yield MappingFinding("DROPPED_MISMATCH", d.plan_table, d.attribute, "thiếu bằng chứng")


def _fact_grain_findings(entries: Iterable[MappingEntry]) -> Iterable[MappingFinding]:
    by_table: dict[str, list[MappingEntry]] = {}
    for e in entries:
        by_table.setdefault(e.dwh_table, []).append(e)
    for table, items in sorted(by_table.items()):
        flagged = [e for e in items if e.fact_grain_date is True]
        if table in FACT_GRAIN_TABLES:
            if len(flagged) != 1:
                yield MappingFinding("FACT_GRAIN_DATE", table, None,
                                     f"cần đúng một cột Fact_Grain_Date, có {len(flagged)}")
            elif flagged[0].classification != "DERIVED_COLUMN" or flagged[0].derivation != "DATE_KEY":
                yield MappingFinding("FACT_GRAIN_DATE", table, None,
                                     f"cột Fact_Grain_Date {flagged[0].dwh_column} phải là Derived_Column DATE_KEY")
        elif flagged:
            yield MappingFinding("FACT_GRAIN_DATE", table, None,
                                 f"bảng không được có cột Fact_Grain_Date, có {len(flagged)}")


# ---------------------------------------------------------------------------
# check_against_catalog
# ---------------------------------------------------------------------------


_VARCHAR_RE = re.compile(r"^character varying\(([0-9]+)\)$")


def _type_compatible(source_type_sql: str | None, dwh_type: str) -> bool:
    """Kiểu DWH khớp kiểu nguồn: bằng nguyên văn, hoặc cùng ``character varying`` và DWH không hẹp hơn."""
    if source_type_sql is None:
        return False
    if source_type_sql == dwh_type:
        return True
    src = _VARCHAR_RE.match(source_type_sql)
    dwh = _VARCHAR_RE.match(dwh_type)
    return src is not None and dwh is not None and int(dwh.group(1)) >= int(src.group(1))


def check_against_catalog(
    m: SourceMapping,
    catalog: CatalogSnapshot,
    snapshot: SourceSnapshot | Mapping[str, Any],
) -> list[MappingFinding]:
    """Thuần: so Source_Mapping_File với catalog schema ``dwh`` của Embedded_PG."""
    snap = _as_snapshot(snapshot)
    cat_types: dict[tuple[str, str], str] = {}
    for t in catalog.tables.values():
        if t.schema != DWH_SCHEMA:
            continue
        for c in t.columns:
            cat_types[(t.name, c.name)] = c.type

    found: set[MappingFinding] = set()
    add = found.add
    mapped = {e.key for e in m.columns}

    for t, c in cat_types.keys() - mapped:
        add(MappingFinding("COLUMN_NOT_IN_MAPPING", t, c, "cột DWH trên catalog không có mục trong mapping"))
    for t, c in mapped - cat_types.keys():
        add(MappingFinding("MAPPING_NOT_IN_CATALOG", t, c, "mục mapping không có cột tương ứng trên catalog"))

    for e in m.columns:
        if (e.classification == "SOURCE_COLUMN" and e.key in cat_types and e.source is not None
                and e.source.table is not None and e.source.column is not None):
            info = snap.column(e.source.table, e.source.column)
            observed = cat_types[e.key]
            if info is not None and not _type_compatible(info.type_sql, observed):
                add(MappingFinding("TYPE_MISMATCH", e.dwh_table, e.dwh_column,
                                   f"kiểu DWH {observed!r} khác kiểu nguồn {info.type_sql!r} "
                                   f"của {e.source.table}.{e.source.column}"))
        for x in e.inputs or ():
            if isinstance(x, DwhInput) and (x.dwh_table, x.dwh_column) not in cat_types:
                add(MappingFinding("DWH_INPUT_UNKNOWN", e.dwh_table, e.dwh_column,
                                   f"input {x.dwh_table}.{x.dwh_column} không có trên catalog"))
        if e.lookup is not None and (e.lookup.dimension, e.lookup.natural_key) not in cat_types:
            add(MappingFinding("DWH_INPUT_UNKNOWN", e.dwh_table, e.dwh_column,
                               f"lookup {e.lookup.dimension}.{e.lookup.natural_key} không có trên catalog"))
    return sorted(found)


def run_mapping_checker(
    m: SourceMapping,
    catalog: CatalogSnapshot | None,
    snapshot: SourceSnapshot | Mapping[str, Any],
    meanings: Any = None,
) -> list[MappingFinding]:
    """Mapping_Checker: ``validate_offline`` + ``check_against_catalog`` (bỏ phần catalog khi ``None``)."""
    snap = _as_snapshot(snapshot)
    found = set(validate_offline(m, snap, meanings))
    if catalog is not None:
        found.update(check_against_catalog(m, catalog, snap))
    return sorted(found)
