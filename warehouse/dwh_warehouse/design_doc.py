"""Khối sinh tự động của Design_Doc (Req 21.1, 21.3, 21.4, 21.5, 21.6, 21.8; D10).

Design_Doc (``docs/DATA_WAREHOUSE_DESIGN.md``) là Local_Only_Artifact. Phần văn xuôi do Data_Engineer
viết tay; module này chỉ thay nội dung giữa các cặp marker::

    <!-- dwh:generated:begin <tên> -->
    ...nội dung sinh tự động...
    <!-- dwh:generated:end <tên> -->

với ``<tên>`` thuộc ``BLOCKS``. Văn bản ngoài marker (kể cả chính dòng marker) giữ nguyên từng ký tự.

Hàm công khai
-------------
- ``render_block(name, mapping, manifest, meanings, snapshot)``: thuần, nội dung một khối.
- ``render_blocks(...)``: thuần, nội dung cả 4 khối.
- ``mapping_rows(...)``: thuần, các dòng của bảng ánh xạ (một dòng cho mỗi mục ``columns`` của
  Source_Mapping_File, theo thứ tự trong file).
- ``marker_findings(doc)``: thuần, marker thiếu/lặp/lồng/không cân bằng/không rõ tên.
- ``replace_blocks(doc, blocks)``: thuần; raise ``DocMarkerError`` khi marker hỏng.
- ``parse_mapping_table(doc)``: thuần, đọc lại bảng ánh xạ từ khối ``column_mapping``.
- ``check_doc(doc, mapping, ...)``: thuần, heading bắt buộc và đối chiếu bảng ánh xạ với
  Source_Mapping_File từng dòng (Req 21.5).
- ``skeleton()``, ``ensure_doc(path)``: khung Design_Doc khi file chưa có (``DOC_SKELETON_CREATED``).
- ``update_doc(path, ...)``: I/O; không ghi đè file khi marker hỏng.
- ``render_questions_section(mapping)``: thuần, danh sách câu hỏi Phase 2 (đã trả lời / còn mở) để
  phần viết tay dùng lại; không phải khối có marker.

Escape ô bảng dùng cùng bảng thay thế với ``md_escape``/``md_table`` của Phase 1
(``discovery/dwh_discovery/docgen/markdown.py``). Bản sao cục bộ được dùng thay cho import vì module
Phase 1 kéo theo các module discovery khác; ``discovery/`` không bị sửa.

Module không chứa tên schema nguồn, tên bảng nguồn hay giá trị mã (PA-09): mọi giá trị nguồn đến từ
Source_Mapping_File, Phase1_Snapshot và Confirmed_Meanings_File lúc chạy. Heading bắt buộc chỉ dùng
tên DWH và thuật ngữ chung.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .manifest import ManifestTable, SchemaManifest
from .mapping import (
    DwhInput,
    GeneratedInput,
    MappingEntry,
    SourceInput,
    SourceMapping,
    SourceSnapshot,
    snapshot_from_raw,
    split_questions,
)

__all__ = [
    "BLOCKS",
    "DOC_FINDING_CODES",
    "DocFinding",
    "DocFormatError",
    "DocMarkerError",
    "DocUpdateResult",
    "DROPPED_HEADERS",
    "EMPTY_CELL",
    "MANIFEST_SUMMARY_HEADERS",
    "MAPPING_HEADERS",
    "MARKER_RE",
    "MappingRow",
    "REQUIRED_HEADINGS",
    "BLOCK_HEADINGS",
    "begin_marker",
    "check_doc",
    "end_marker",
    "ensure_doc",
    "fenced",
    "manifest_json",
    "mapping_rows",
    "marker_findings",
    "md_escape",
    "md_table",
    "md_unescape",
    "parse_mapping_table",
    "render_block",
    "render_blocks",
    "render_questions_section",
    "replace_blocks",
    "skeleton",
    "update_doc",
]

BLOCKS: tuple[str, ...] = ("star_schema", "column_mapping", "dropped_attributes", "schema_manifest")

# Heading bắt buộc của phần viết tay (mục "Design_Doc" của design). Chỉ tên DWH và thuật ngữ chung.
REQUIRED_HEADINGS: tuple[str, ...] = (
    "Tổng quan",
    "Star Schema",
    "Grain, khóa và SCD của từng bảng",
    "Surrogate_Key và Unknown_Member",
    "Date_Range, Load_Start_Date và dim_time",
    "Quy ước Migration_File, đặt tên và Audit_Column",
    "Quy tắc nạp cho Phase 3",
    "dim_commodity và bằng chứng E-2, E-3",
    "Hiện trạng DEV của nguồn khớp lệnh",
    "Định nghĩa tổng hợp ngày và mã Mua/Bán",
    "Bảng etl.data_quality_log",
    "Ánh xạ cột",
    "Dropped_Attribute",
    "Schema_Manifest",
    "Giả định PA-01 đến PA-14 và trạng thái",
    "Câu hỏi Phase 2 và câu trả lời",
)

# Heading chứa từng khối trong khung Design_Doc.
BLOCK_HEADINGS: dict[str, str] = {
    "star_schema": "Star Schema",
    "column_mapping": "Ánh xạ cột",
    "dropped_attributes": "Dropped_Attribute",
    "schema_manifest": "Schema_Manifest",
}

EMPTY_CELL = "—"

MAPPING_HEADERS: tuple[str, ...] = (
    "Bảng DWH", "Cột DWH", "Kiểu", "Phân loại", "Bảng nguồn", "Cột nguồn", "Kiểu nguồn",
    "Loại suy dẫn", "Diễn giải",
)
DROPPED_HEADERS: tuple[str, ...] = ("Bảng plan", "Thuộc tính", "Trạng thái", "Bằng chứng")
MANIFEST_SUMMARY_HEADERS: tuple[str, ...] = (
    "Schema", "Bảng", "Số cột", "Primary key", "Unique", "Foreign key", "CHECK", "Index",
    "Số dòng sau migration",
)

DOC_FINDING_CODES: tuple[str, ...] = (
    "DOC_SKELETON_CREATED",
    "MARKER_MISSING", "MARKER_DUPLICATE", "MARKER_NESTED", "MARKER_UNBALANCED", "MARKER_UNKNOWN",
    "HEADING_MISSING",
    "MAPPING_TABLE_MISSING", "MAPPING_TABLE_MALFORMED",
    "MAPPING_ROW_MISSING", "MAPPING_ROW_EXTRA", "MAPPING_ROW_MISMATCH", "MAPPING_ROW_DUPLICATE",
    "MAPPING_ROW_ORDER",
)

# Nhận cả biến thể khoảng trắng để marker gõ sai không bị bỏ qua lặng lẽ.
MARKER_RE = re.compile(r"<!--\s*dwh:generated:([A-Za-z_]+)\s+([^\s>]+)\s*-->")


def begin_marker(name: str) -> str:
    return f"<!-- dwh:generated:begin {name} -->"


def end_marker(name: str) -> str:
    return f"<!-- dwh:generated:end {name} -->"


# ---------------------------------------------------------------------------
# Lỗi và finding
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DocFinding:
    """Vi phạm của Design_Doc. ``line`` là số dòng (1-based) trong Design_Doc khi xác định được;
    ``key`` là tên khối, heading hoặc ``<bảng DWH>.<cột DWH>``."""

    code: str
    line: int | None
    key: str | None
    detail: str


def _sort_findings(items: Iterable[DocFinding]) -> list[DocFinding]:
    uniq = set(items)
    return sorted(uniq, key=lambda f: (f.line if f.line is not None else 0, f.code, f.key or "", f.detail))


class DocMarkerError(ValueError):
    """Marker của Design_Doc hỏng; ``findings`` liệt kê từng vi phạm."""

    def __init__(self, findings: Sequence[DocFinding]) -> None:
        self.findings = tuple(findings)
        super().__init__("; ".join(f"{f.code} {f.key or ''} (dòng {f.line})".strip() for f in self.findings))


class DocFormatError(ValueError):
    """Bảng ánh xạ trong Design_Doc thiếu hoặc sai cấu trúc; ``findings`` liệt kê lý do."""

    def __init__(self, findings: Sequence[DocFinding]) -> None:
        self.findings = tuple(findings)
        super().__init__("; ".join(f"{f.code}: {f.detail}" for f in self.findings))


# ---------------------------------------------------------------------------
# Markdown helper (cùng quy tắc escape với Phase 1)
# ---------------------------------------------------------------------------

_LINE_BREAKS = ("\r", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029")
_ESCAPES: dict[str, str] = {
    "&": "&amp;",
    "<": "&lt;",
    "|": "&#124;",
    "`": "&#96;",
    "\\": "&#92;",
    "\n": "<br>",
    **{ch: f"&#{ord(ch)};" for ch in _LINE_BREAKS},
}
_UNESCAPES: dict[str, str] = {v: k for k, v in _ESCAPES.items()}
_UNESCAPE_RE = re.compile("|".join(re.escape(k) for k in sorted(_UNESCAPES, key=len, reverse=True)))


def md_escape(cell: Any) -> str:
    """Escape khả nghịch một ô bảng; ``md_unescape(md_escape(s)) == s``. ``None`` → chuỗi rỗng."""
    text = "" if cell is None else str(cell)
    return "".join(_ESCAPES.get(ch, ch) for ch in text)


def md_unescape(cell: str) -> str:
    return _UNESCAPE_RE.sub(lambda m: _UNESCAPES[m.group(0)], cell)


def md_table(headers: Sequence[Any], rows: Iterable[Sequence[Any]]) -> str:
    """Bảng GFM ``| a | b |``, mỗi ô qua ``md_escape``; kết thúc bằng ``\\n``."""
    hdr = [md_escape(h) for h in headers]
    if not hdr:
        raise ValueError("md_table: cần ít nhất một header")
    lines = ["| " + " | ".join(hdr) + " |", "| " + " | ".join("---" for _ in hdr) + " |"]
    for i, row in enumerate(rows):
        cells = list(row)
        if len(cells) != len(hdr):
            raise ValueError(f"md_table: dòng {i} có {len(cells)} ô, cần {len(hdr)}")
        lines.append("| " + " | ".join(md_escape(c) for c in cells) + " |")
    return "\n".join(lines) + "\n"


def fenced(text: str, lang: str = "") -> str:
    """Khối code có rào dài hơn mọi chuỗi backtick trong nội dung."""
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    body = text if text.endswith("\n") else text + "\n"
    return f"{fence}{lang}\n{body}{fence}\n"


def _split_row(line: str) -> list[str] | None:
    """Tách một dòng bảng ``| a | b |`` thành ô đã unescape; ``None`` khi không phải dòng bảng."""
    s = line.strip()
    if len(s) < 2 or not s.startswith("|") or not s.endswith("|"):
        return None
    # Ô đã escape không chứa ``|`` thô, nên tách theo ``|`` an toàn. Bỏ đúng một khoảng trắng đệm.
    cells = []
    for part in s[1:-1].split("|"):
        if part.startswith(" "):
            part = part[1:]
        if part.endswith(" "):
            part = part[:-1]
        cells.append(md_unescape(part))
    return cells


_SEPARATOR_RE = re.compile(r"^\s*:?-{3,}:?\s*$")


# ---------------------------------------------------------------------------
# Mermaid
# ---------------------------------------------------------------------------

_SAFE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SAFE_LABEL_CHARS = re.compile(r"[A-Za-z0-9_ .,:()\-]")


def _mermaid_encode(text: str) -> str:
    return "".join(ch if _SAFE_LABEL_CHARS.fullmatch(ch) else f"#{ord(ch)};" for ch in text)


def _mermaid_name(name: str) -> str:
    return name if _SAFE_NAME_RE.fullmatch(name) else '"' + _mermaid_encode(name) + '"'


def _mermaid_label(text: str) -> str:
    return '"' + _mermaid_encode(text) + '"'


def _mermaid_type(type_sql: str) -> str:
    t = re.sub(r"[^A-Za-z0-9_]+", "_", type_sql).strip("_")
    return t if t and re.match(r"[A-Za-z_]", t) else "type_" + (t or "unknown")


# ---------------------------------------------------------------------------
# Dữ liệu tra cứu từ Phase1_Snapshot và Confirmed_Meanings_File
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _SourceInfo:
    types: dict[tuple[str, str], str]
    meanings: dict[tuple[str, str], str]


def _source_info(snapshot: Any) -> _SourceInfo:
    """Kiểu (``type_sql``) và ``meaning.text`` của cột nguồn.

    ``snapshot`` là JSON Phase1_Snapshot đã parse, ``SourceSnapshot`` (chỉ có kiểu) hoặc ``None``.
    """
    if snapshot is None:
        return _SourceInfo({}, {})
    if isinstance(snapshot, SourceSnapshot):
        types = {(t, c): info.type_sql for t, cols in snapshot.tables.items()
                 for c, info in cols.items() if info.type_sql is not None}
        return _SourceInfo(types, {})
    snap = snapshot_from_raw(snapshot)
    types = {(t, c): info.type_sql for t, cols in snap.tables.items()
             for c, info in cols.items() if info.type_sql is not None}
    meanings: dict[tuple[str, str], str] = {}
    core = snapshot.get("core_tables") if isinstance(snapshot, Mapping) else None
    items = core.items() if isinstance(core, Mapping) else enumerate(core or [])
    for key, t in items:
        if not isinstance(t, Mapping):
            continue
        tname = t.get("name", key)
        for c in t.get("columns") or []:
            if not isinstance(c, Mapping) or not isinstance(c.get("name"), str):
                continue
            text = _meaning_text(c.get("meaning"))
            if text:
                meanings[(str(tname), c["name"])] = text
    return _SourceInfo(types, meanings)


def _meaning_text(raw: Any) -> str | None:
    if isinstance(raw, str):
        return raw if raw.strip() else None
    if isinstance(raw, Mapping):
        text = raw.get("text")
        if isinstance(text, str) and text.strip():
            return text
    return None


def _confirmed_meanings(meanings: Any) -> dict[str, str]:
    """``"<bảng>.<cột>" → meaning`` từ Confirmed_Meanings_File (``{columns: {...}}``) hoặc ``None``."""
    if meanings is None:
        return {}
    cols = meanings.get("columns") if isinstance(meanings, Mapping) else None
    if not isinstance(cols, Mapping):
        return {}
    out: dict[str, str] = {}
    for k, v in cols.items():
        text = _meaning_text(v.get("meaning") if isinstance(v, Mapping) else v)
        if isinstance(k, str) and text:
            out[k] = text
    return out


# ---------------------------------------------------------------------------
# Bảng ánh xạ
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MappingRow:
    """Một dòng bảng ánh xạ (giá trị chưa escape). Ô không có giá trị là ``EMPTY_CELL``."""

    dwh_table: str
    dwh_column: str
    data_type: str
    classification: str
    source_table: str
    source_column: str
    source_type: str
    derivation: str
    meaning: str

    @property
    def key(self) -> tuple[str, str]:
        return (self.dwh_table, self.dwh_column)

    def cells(self) -> tuple[str, ...]:
        return (self.dwh_table, self.dwh_column, self.data_type, self.classification, self.source_table,
                self.source_column, self.source_type, self.derivation, self.meaning)


_ROW_FIELDS = ("dwh_table", "dwh_column", "data_type", "classification", "source_table", "source_column",
               "source_type", "derivation", "meaning")


def _cell(value: str | None) -> str:
    return EMPTY_CELL if value is None or value == "" else value


def _refs(e: MappingEntry) -> list[tuple[str | None, str | None, bool]]:
    """Tham chiếu đầu vào của mục: ``(nhãn bảng, cột, là cột nguồn)``."""
    refs: list[tuple[str | None, str | None, bool]] = []
    if e.source is not None:
        refs.append((e.source.table, e.source.column, True))
    for x in e.inputs or ():
        if isinstance(x, SourceInput):
            refs.append((x.source_table, x.source_column, True))
        elif isinstance(x, DwhInput):
            refs.append((f"dwh.{x.dwh_table}", x.dwh_column, False))
        elif isinstance(x, GeneratedInput):
            refs.append((None, f"{x.generated} (DWH tự sinh)", False))
    return refs


def _manifest_types(manifest: SchemaManifest | None) -> dict[tuple[str, str], str]:
    if manifest is None:
        return {}
    return {(t.name, c.name): c.type for t in manifest.tables if t.schema == "dwh" for c in t.columns}


def mapping_rows(
    mapping: SourceMapping,
    manifest: SchemaManifest | None = None,
    meanings: Any = None,
    snapshot: Any = None,
) -> list[MappingRow]:
    """Thuần: một dòng cho mỗi mục ``columns`` của Source_Mapping_File, theo thứ tự trong file.

    - Kiểu: ``type`` của cột trong Schema_Manifest (schema ``dwh``).
    - Phân loại: ``classification``, kèm ``role`` trong ngoặc khi có.
    - Bảng/Cột nguồn: ``source`` rồi ``inputs`` (input DWH ghi ``dwh.<bảng>``, input tự sinh ghi tên
      bộ sinh). Nhiều bảng thì cột ghi ``<bảng>.<cột>``.
    - Kiểu nguồn: ``type_sql`` của từng cột nguồn trong Phase1_Snapshot.
    - Loại suy dẫn: ``derivation`` (hoặc ``technical_kind``), kèm ``(Fact_Grain_Date)`` và đích lookup.
    - Diễn giải: theo cột nguồn đầu tiên, lấy từ Confirmed_Meanings_File, rồi ``meaning.text`` của
      Phase1_Snapshot, rồi ``EMPTY_CELL``.
    """
    dwh_types = _manifest_types(manifest)
    info = _source_info(snapshot)
    confirmed = _confirmed_meanings(meanings)
    rows: list[MappingRow] = []
    for e in mapping.columns:
        refs = _refs(e)
        tables = list(dict.fromkeys(t for t, _, _ in refs if t))
        if len(tables) <= 1:
            cols = [c or EMPTY_CELL for _, c, _ in refs]
        else:
            cols = [f"{t}.{c or EMPTY_CELL}" if t else (c or EMPTY_CELL) for t, c, _ in refs]
        src_refs = [(t, c) for t, c, is_src in refs if is_src and t and c]
        src_types = [info.types.get((t, c), EMPTY_CELL) for t, c in src_refs]

        classification = e.classification + (f" ({e.role})" if e.role else "")
        derivation = e.derivation or e.technical_kind
        if derivation is not None:
            if e.fact_grain_date:
                derivation += " (Fact_Grain_Date)"
            if e.lookup is not None:
                derivation += f" → {e.lookup.dimension}.{e.lookup.natural_key}"

        meaning = None
        if src_refs:
            t, c = src_refs[0]
            meaning = confirmed.get(f"{t}.{c}") or info.meanings.get((t, c))

        rows.append(MappingRow(
            dwh_table=e.dwh_table,
            dwh_column=e.dwh_column,
            data_type=_cell(dwh_types.get(e.key)),
            classification=_cell(classification),
            source_table=_cell(", ".join(tables)),
            source_column=_cell(", ".join(cols)),
            source_type=_cell(", ".join(src_types)),
            derivation=_cell(derivation),
            meaning=_cell(meaning),
        ))
    return rows


# ---------------------------------------------------------------------------
# render_block
# ---------------------------------------------------------------------------


def _star_edges(manifest: SchemaManifest) -> list[tuple[str, str, str]]:
    """``(Dimension cha, bảng con, cột FK)``: mỗi FK từ bảng ``dwh`` tới bảng ``dwh.dim_*`` một cạnh."""
    edges: list[tuple[str, str, str]] = []
    for t in manifest.tables:
        if t.schema != "dwh":
            continue
        for fk in t.foreign_keys:
            schema, _, name = fk.ref_table.partition(".")
            if schema == "dwh" and name.startswith("dim_"):
                edges.append((name, t.name, ", ".join(fk.columns)))
    return edges


def _render_star_schema(manifest: SchemaManifest) -> str:
    lines = ["erDiagram"]
    for t in manifest.tables:
        if t.schema != "dwh":
            continue
        types = {c.name: c.type for c in t.columns}
        lines.append(f"    {_mermaid_name(t.name)} {{")
        for col in t.primary_key.columns:
            lines.append(f"        {_mermaid_type(types.get(col, 'unknown'))} {_mermaid_name(col)} PK")
        lines.append("    }")
    for parent, child, cols in _star_edges(manifest):
        lines.append(f"    {_mermaid_name(parent)} ||--o{{ {_mermaid_name(child)} : {_mermaid_label(cols)}")
    return fenced("\n".join(lines) + "\n", "mermaid")


def _render_column_mapping(mapping, manifest, meanings, snapshot) -> str:
    rows = mapping_rows(mapping, manifest, meanings, snapshot)
    return md_table(MAPPING_HEADERS, [r.cells() for r in rows])


def _render_dropped(mapping: SourceMapping) -> str:
    rows = [(d.plan_table, d.attribute, _cell(d.status), _cell(d.evidence)) for d in mapping.dropped_attributes]
    return md_table(DROPPED_HEADERS, rows)


def _table_json(t: ManifestTable) -> dict[str, Any]:
    out: dict[str, Any] = {"schema": t.schema, "name": t.name, "entity": t.entity,
                           "expected_rows": t.expected_rows}
    if t.comment is not None:
        out["comment"] = t.comment
    cols = []
    for c in t.columns:
        cj: dict[str, Any] = {"name": c.name, "type": c.type, "not_null": c.not_null,
                              "identity": c.identity, "default": c.default}
        if c.comment is not None:
            cj["comment"] = c.comment
        cols.append(cj)
    out["columns"] = cols
    out["primary_key"] = {"name": t.primary_key.name, "columns": list(t.primary_key.columns)}
    out["unique"] = [{"name": u.name, "columns": list(u.columns)} for u in t.unique]
    out["foreign_keys"] = [{"name": f.name, "columns": list(f.columns), "ref_table": f.ref_table,
                            "ref_columns": list(f.ref_columns)} for f in t.foreign_keys]
    out["checks"] = list(t.checks)
    out["indexes"] = [{"name": x.name, "columns": list(x.columns), "unique": x.unique,
                       "predicate": x.predicate} for x in t.indexes]
    return out


def manifest_json(manifest: SchemaManifest) -> str:
    """Thuần: Schema_Manifest dạng JSON theo định dạng ``warehouse/schema_manifest.json``.

    ``<!--`` được viết thành ``\\u003c!--`` (JSON tương đương) để nội dung không tạo marker giả.
    """
    doc = {"format": manifest.format, "version": manifest.version, "schemas": list(manifest.schemas),
           "tables": [_table_json(t) for t in manifest.tables]}
    return json.dumps(doc, ensure_ascii=False, indent=2).replace("<!--", "\\u003c!--") + "\n"


def _render_manifest(manifest: SchemaManifest) -> str:
    rows = [
        (t.schema, t.name, len(t.columns), t.primary_key.name, len(t.unique), len(t.foreign_keys),
         len(t.checks), len(t.indexes), t.expected_rows)
        for t in manifest.tables
    ]
    return md_table(MANIFEST_SUMMARY_HEADERS, rows) + "\n" + fenced(manifest_json(manifest), "json")


def render_block(
    name: str,
    mapping: SourceMapping,
    manifest: SchemaManifest,
    meanings: Any = None,
    snapshot: Any = None,
) -> str:
    """Thuần: nội dung khối ``name`` (không gồm marker), kết thúc bằng ``\\n``.

    - ``star_schema``: Mermaid ``erDiagram``: mọi bảng ``dwh`` kèm Surrogate_Key, một cạnh cho mỗi FK
      từ bảng ``dwh`` tới ``dwh.dim_*`` (FK Audit_Column tới ``etl`` không vẽ).
    - ``column_mapping``: bảng 9 cột ``MAPPING_HEADERS`` (``mapping_rows``).
    - ``dropped_attributes``: bảng ``DROPPED_HEADERS`` theo ``dropped_attributes``.
    - ``schema_manifest``: bảng tóm tắt và JSON đầy đủ của Schema_Manifest.
    """
    if name == "star_schema":
        body = _render_star_schema(manifest)
    elif name == "column_mapping":
        body = _render_column_mapping(mapping, manifest, meanings, snapshot)
    elif name == "dropped_attributes":
        body = _render_dropped(mapping)
    elif name == "schema_manifest":
        body = _render_manifest(manifest)
    else:
        raise ValueError(f"khối không hỗ trợ: {name!r}")
    if MARKER_RE.search(body):
        raise ValueError(f"nội dung khối {name} chứa chuỗi dạng marker")
    return body


def render_blocks(mapping: SourceMapping, manifest: SchemaManifest, meanings: Any = None,
                  snapshot: Any = None) -> dict[str, str]:
    return {name: render_block(name, mapping, manifest, meanings, snapshot) for name in BLOCKS}


# ---------------------------------------------------------------------------
# Marker
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Marker:
    kind: str
    name: str
    start: int
    end: int
    line: int


def _line_of(doc: str, pos: int) -> int:
    return doc.count("\n", 0, pos) + 1


def _scan_markers(doc: str) -> list[_Marker]:
    return [_Marker(m.group(1), m.group(2), m.start(), m.end(), _line_of(doc, m.start()))
            for m in MARKER_RE.finditer(doc)]


def marker_findings(doc: str) -> list[DocFinding]:
    """Thuần: vi phạm marker. Rỗng khi và chỉ khi mỗi khối trong ``BLOCKS`` có đúng một cặp
    begin/end theo đúng thứ tự, không cặp nào lồng hoặc chồng lên cặp khác, và không có marker lạ."""
    found: list[DocFinding] = []
    markers = _scan_markers(doc)
    known: list[_Marker] = []
    for mk in markers:
        if mk.kind not in ("begin", "end") or mk.name not in BLOCKS:
            found.append(DocFinding("MARKER_UNKNOWN", mk.line, mk.name, f"marker không hợp lệ ({mk.kind} {mk.name})"))
        else:
            known.append(mk)

    for name in BLOCKS:
        begins = [m for m in known if m.name == name and m.kind == "begin"]
        ends = [m for m in known if m.name == name and m.kind == "end"]
        if not begins and not ends:
            found.append(DocFinding("MARKER_MISSING", None, name, "thiếu cặp marker"))
            continue
        if len(begins) > 1:
            found.extend(DocFinding("MARKER_DUPLICATE", m.line, name, "marker begin lặp") for m in begins)
        if len(ends) > 1:
            found.extend(DocFinding("MARKER_DUPLICATE", m.line, name, "marker end lặp") for m in ends)
        if not begins:
            found.append(DocFinding("MARKER_UNBALANCED", ends[0].line, name, "thiếu marker begin"))
        if not ends:
            found.append(DocFinding("MARKER_UNBALANCED", begins[0].line, name, "thiếu marker end"))
        if len(begins) == 1 and len(ends) == 1 and ends[0].start < begins[0].start:
            found.append(DocFinding("MARKER_UNBALANCED", ends[0].line, name, "marker end đứng trước begin"))

    open_marker: _Marker | None = None
    for mk in known:
        if mk.kind == "begin":
            if open_marker is not None:
                found.append(DocFinding("MARKER_NESTED", mk.line, mk.name,
                                        f"marker begin nằm trong khối {open_marker.name}"))
            else:
                open_marker = mk
        elif open_marker is not None:
            if mk.name == open_marker.name:
                open_marker = None
            else:
                found.append(DocFinding("MARKER_NESTED", mk.line, mk.name,
                                        f"marker end nằm trong khối {open_marker.name}"))
    return _sort_findings(found)


def _block_spans(doc: str) -> dict[str, tuple[int, int]]:
    """``tên → (đầu nội dung, cuối nội dung)``; chỉ gọi khi ``marker_findings`` rỗng."""
    spans: dict[str, tuple[int, int]] = {}
    begins = {m.name: m for m in _scan_markers(doc) if m.kind == "begin"}
    for m in _scan_markers(doc):
        if m.kind == "end":
            spans[m.name] = (begins[m.name].end, m.start)
    return spans


def replace_blocks(doc: str, blocks: Mapping[str, str]) -> str:
    """Thuần: thay nội dung giữa marker của từng khối trong ``blocks``.

    Nội dung mới là ``"\\n" + body`` (``body`` được thêm ``\\n`` cuối nếu thiếu), nên marker end luôn
    ở đầu dòng. Văn bản ngoài marker giữ nguyên; áp dụng hai lần cho cùng kết quả. Marker hỏng →
    ``DocMarkerError``; tên khối lạ hoặc nội dung chứa marker → ``ValueError``.
    """
    unknown = sorted(set(blocks) - set(BLOCKS))
    if unknown:
        raise ValueError(f"khối không hỗ trợ: {unknown}")
    problems = marker_findings(doc)
    if problems:
        raise DocMarkerError(problems)
    for name, body in blocks.items():
        if MARKER_RE.search(body):
            raise ValueError(f"nội dung khối {name} chứa chuỗi dạng marker")
    spans = _block_spans(doc)
    out: list[str] = []
    pos = 0
    for name in sorted(blocks, key=lambda n: spans[n][0]):
        start, end = spans[name]
        body = blocks[name]
        if not body.endswith("\n"):
            body += "\n"
        out.append(doc[pos:start])
        out.append("\n" + body)
        pos = end
    out.append(doc[pos:])
    return "".join(out)


def _block_content(doc: str, name: str) -> tuple[str, int] | None:
    """Nội dung khối và số dòng (1-based) của dòng đầu nội dung; ``None`` khi marker hỏng/thiếu."""
    if marker_findings(doc):
        begins = [m for m in _scan_markers(doc) if m.kind == "begin" and m.name == name]
        ends = [m for m in _scan_markers(doc) if m.kind == "end" and m.name == name]
        if len(begins) != 1 or len(ends) != 1 or ends[0].start < begins[0].end:
            return None
        start, end = begins[0].end, ends[0].start
    else:
        start, end = _block_spans(doc)[name]
    return doc[start:end], _line_of(doc, start)


# ---------------------------------------------------------------------------
# parse_mapping_table / check_doc
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _ParsedTable:
    rows: list[tuple[int, MappingRow]]
    problems: list[DocFinding]


def _parse_mapping_block(doc: str) -> _ParsedTable:
    block = _block_content(doc, "column_mapping")
    if block is None:
        return _ParsedTable([], [DocFinding("MAPPING_TABLE_MISSING", None, "column_mapping",
                                            "không đọc được khối column_mapping (marker thiếu hoặc hỏng)")])
    content, first_line = block
    lines = content.splitlines()
    idx = next((i for i, ln in enumerate(lines) if ln.strip().startswith("|")), None)
    if idx is None:
        return _ParsedTable([], [DocFinding("MAPPING_TABLE_MISSING", first_line, "column_mapping",
                                            "khối column_mapping không có bảng")])
    header = _split_row(lines[idx])
    problems: list[DocFinding] = []
    if header is None or tuple(header) != MAPPING_HEADERS:
        problems.append(DocFinding("MAPPING_TABLE_MALFORMED", first_line + idx, "column_mapping",
                                   f"header bảng ánh xạ phải là {list(MAPPING_HEADERS)}"))
    sep = _split_row(lines[idx + 1]) if idx + 1 < len(lines) else None
    if sep is None or len(sep) != len(MAPPING_HEADERS) or not all(_SEPARATOR_RE.match(c) for c in sep):
        problems.append(DocFinding("MAPPING_TABLE_MALFORMED", first_line + idx + 1, "column_mapping",
                                   "thiếu dòng phân cách header"))
        data_start = idx + 1
    else:
        data_start = idx + 2
    rows: list[tuple[int, MappingRow]] = []
    for i in range(data_start, len(lines)):
        ln = lines[i]
        if not ln.strip():
            if any(x.strip() for x in lines[i + 1:]):
                problems.append(DocFinding("MAPPING_TABLE_MALFORMED", first_line + i, "column_mapping",
                                           "bảng ánh xạ bị ngắt bởi dòng trống"))
            break
        cells = _split_row(ln)
        if cells is None or len(cells) != len(MAPPING_HEADERS):
            problems.append(DocFinding("MAPPING_TABLE_MALFORMED", first_line + i, "column_mapping",
                                       f"dòng bảng cần {len(MAPPING_HEADERS)} ô"))
            continue
        rows.append((first_line + i, MappingRow(*cells)))
    return _ParsedTable(rows, problems)


def parse_mapping_table(doc: str) -> list[MappingRow]:
    """Thuần: các dòng của bảng ánh xạ trong khối ``column_mapping`` (giá trị đã unescape).

    Khối thiếu, header sai hoặc dòng sai số ô → ``DocFormatError``.
    """
    parsed = _parse_mapping_block(doc)
    if parsed.problems:
        raise DocFormatError(parsed.problems)
    return [r for _, r in parsed.rows]


_HEADING_RE = re.compile(r"^ {0,3}#{1,6}[ \t]+(.*?)[ \t]*#*[ \t]*$")
_NUMBERING_RE = re.compile(r"^(?:\d+(?:\.\d+)*\.?|[IVXLC]+\.)\s+")


def _headings(doc: str) -> dict[str, int]:
    out: dict[str, int] = {}
    in_fence: str | None = None
    for i, ln in enumerate(doc.splitlines(), start=1):
        fence = re.match(r"^ {0,3}(`{3,}|~{3,})", ln)
        if fence:
            mark = fence.group(1)
            if in_fence is None:
                in_fence = mark
            elif mark[0] == in_fence[0] and len(mark) >= len(in_fence):
                in_fence = None
            continue
        if in_fence is not None:
            continue
        m = _HEADING_RE.match(ln)
        if m:
            text = _NUMBERING_RE.sub("", m.group(1).strip())
            out.setdefault(text, i)
    return out


def _compared_fields(manifest: Any, meanings: Any, snapshot: Any) -> tuple[str, ...]:
    skip: set[str] = set()
    if manifest is None:
        skip.add("data_type")
    if snapshot is None:
        skip.add("source_type")
    if snapshot is None and meanings is None:
        skip.add("meaning")
    return tuple(f for f in _ROW_FIELDS if f not in skip)


def check_doc(
    doc: str,
    mapping: SourceMapping,
    manifest: SchemaManifest | None = None,
    meanings: Any = None,
    snapshot: Any = None,
) -> list[DocFinding]:
    """Thuần: kiểm Design_Doc (Req 21.5).

    - Marker (``marker_findings``) và heading bắt buộc (``REQUIRED_HEADINGS``, bỏ qua số thứ tự đầu
      heading; heading trong code block không tính).
    - Bảng ánh xạ so từng dòng với ``mapping_rows(mapping, manifest, meanings, snapshot)`` theo khóa
      ``(bảng DWH, cột DWH)``: thiếu, thừa, lặp, khác ô, sai thứ tự. Ô ``Kiểu`` chỉ so khi có
      ``manifest``; ``Kiểu nguồn`` khi có ``snapshot``; ``Diễn giải`` khi có ``snapshot`` hoặc
      ``meanings``. Finding nêu số dòng của dòng bảng trong Design_Doc.
    """
    found: list[DocFinding] = list(marker_findings(doc))
    headings = _headings(doc)
    for h in REQUIRED_HEADINGS:
        if h not in headings:
            found.append(DocFinding("HEADING_MISSING", None, h, "thiếu heading bắt buộc"))

    parsed = _parse_mapping_block(doc)
    found.extend(parsed.problems)
    if any(p.code == "MAPPING_TABLE_MISSING" for p in parsed.problems):
        return _sort_findings(found)

    fields = _compared_fields(manifest, meanings, snapshot)
    expected = mapping_rows(mapping, manifest, meanings, snapshot)
    exp_by_key: dict[tuple[str, str], list[MappingRow]] = {}
    for r in expected:
        exp_by_key.setdefault(r.key, []).append(r)
    obs_by_key: dict[tuple[str, str], list[tuple[int, MappingRow]]] = {}
    for line, r in parsed.rows:
        obs_by_key.setdefault(r.key, []).append((line, r))

    def label(k: tuple[str, str]) -> str:
        return f"{k[0]}.{k[1]}"

    for k, exp_rows in exp_by_key.items():
        obs_rows = obs_by_key.get(k, [])
        if not obs_rows:
            found.append(DocFinding("MAPPING_ROW_MISSING", None, label(k),
                                    "cột DWH có trong Source_Mapping_File nhưng không có dòng trong bảng"))
            continue
        if len(obs_rows) != len(exp_rows):
            found.extend(DocFinding("MAPPING_ROW_DUPLICATE", line, label(k),
                                    f"{len(obs_rows)} dòng, Source_Mapping_File có {len(exp_rows)} mục")
                         for line, _ in obs_rows)
        for (line, o), e in zip(obs_rows, exp_rows):
            diffs = [MAPPING_HEADERS[_ROW_FIELDS.index(f)] for f in fields if getattr(o, f) != getattr(e, f)]
            if diffs:
                found.append(DocFinding("MAPPING_ROW_MISMATCH", line, label(k),
                                        f"ô khác Source_Mapping_File: {', '.join(diffs)}"))
    for k, obs_rows in obs_by_key.items():
        if k not in exp_by_key:
            found.extend(DocFinding("MAPPING_ROW_EXTRA", line, label(k),
                                    "dòng không có mục tương ứng trong Source_Mapping_File")
                         for line, _ in obs_rows)

    obs_order = [r.key for _, r in parsed.rows if r.key in exp_by_key]
    exp_order = [r.key for r in expected if r.key in obs_by_key]
    if obs_order != exp_order and sorted(obs_order) == sorted(exp_order):
        first = next(i for i, (a, b) in enumerate(zip(obs_order, exp_order)) if a != b)
        line = next(ln for ln, r in parsed.rows if r.key == obs_order[first])
        found.append(DocFinding("MAPPING_ROW_ORDER", line, label(obs_order[first]),
                                "thứ tự dòng khác thứ tự trong Source_Mapping_File"))
    return _sort_findings(found)


# ---------------------------------------------------------------------------
# Câu hỏi Phase 2 (dùng cho phần viết tay)
# ---------------------------------------------------------------------------


def render_questions_section(mapping: SourceMapping) -> str:
    """Thuần: hai bảng câu hỏi Phase 2 (đã trả lời, còn mở) từ ``open_questions`` (``split_questions``)."""
    answered, pending = split_questions(mapping)
    headers = ("Mã", "Câu hỏi", "Trạng thái", "Câu trả lời")
    parts = ["Đã trả lời:\n\n", md_table(headers, [(q.code, q.text, q.status, _cell(q.answer)) for q in answered]),
             "\nCòn mở:\n\n", md_table(headers, [(q.code, q.text, q.status, _cell(q.answer)) for q in pending])]
    return "".join(parts)


# ---------------------------------------------------------------------------
# Khung Design_Doc và I/O
# ---------------------------------------------------------------------------

_SKELETON_TITLE = "# Thiết kế Data Warehouse (Phase 2)"
_SKELETON_NOTE = (
    "> Local_Only_Artifact: không commit. Nội dung giữa các marker `dwh:generated` do Warehouse_Tool "
    "sinh lại mỗi lần chạy `verify`; phần còn lại do Data_Engineer viết tay."
)
_TODO = "_Cần viết._"


def skeleton() -> str:
    """Thuần: khung Design_Doc gồm mọi ``REQUIRED_HEADINGS`` và 4 cặp marker rỗng."""
    blocks_by_heading = {h: n for n, h in BLOCK_HEADINGS.items()}
    parts = [_SKELETON_TITLE, "", _SKELETON_NOTE, ""]
    for h in REQUIRED_HEADINGS:
        parts += [f"## {h}", "", _TODO, ""]
        name = blocks_by_heading.get(h)
        if name is not None:
            parts += [begin_marker(name), end_marker(name), ""]
    return "\n".join(parts)


def _read(path: Path) -> str:
    with open(path, encoding="utf-8", newline="") as fh:
        return fh.read()


def ensure_doc(path: Path) -> DocFinding | None:
    """Tạo khung Design_Doc khi ``path`` chưa tồn tại và trả ``DOC_SKELETON_CREATED``; file đã có
    thì không đụng tới và trả ``None``. Không bao giờ ghi đè (mở chế độ ``x``)."""
    path = Path(path)
    if path.exists():
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(path, "x", encoding="utf-8", newline="") as fh:
            fh.write(skeleton())
    except FileExistsError:
        return None
    return DocFinding("DOC_SKELETON_CREATED", None, path.name,
                      "Design_Doc chưa có; đã tạo khung, phần viết tay cần hoàn thiện")


@dataclass(frozen=True)
class DocUpdateResult:
    created: bool
    written: bool
    findings: tuple[DocFinding, ...]

    @property
    def ok(self) -> bool:
        return not self.findings


def update_doc(
    path: Path,
    mapping: SourceMapping,
    manifest: SchemaManifest,
    meanings: Any = None,
    snapshot: Any = None,
) -> DocUpdateResult:
    """Tạo khung nếu cần, thay các khối sinh tự động rồi chạy ``check_doc``.

    Marker hỏng → không ghi file, trả finding marker (và heading). File chỉ được ghi khi nội dung đổi.
    """
    path = Path(path)
    created = ensure_doc(path)
    pre = [created] if created is not None else []
    text = _read(path)
    if marker_findings(text):
        return DocUpdateResult(created is not None, False,
                               tuple(_sort_findings(pre + check_doc(text, mapping, manifest, meanings, snapshot))))
    new = replace_blocks(text, render_blocks(mapping, manifest, meanings, snapshot))
    written = False
    if new != text:
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write(new)
        written = True
    findings = pre + check_doc(new, mapping, manifest, meanings, snapshot)
    return DocUpdateResult(created is not None, written, tuple(_sort_findings(findings)))
