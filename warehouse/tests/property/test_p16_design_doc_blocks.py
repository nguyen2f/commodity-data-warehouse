"""Property 16: Khối sinh tự động của Design_Doc.

**Validates: Requirements 21.1, 21.4, 21.5, 21.6, 21.8**

Sinh Source_Mapping_File, Schema_Manifest, Phase1_Snapshot thu gọn và Confirmed_Meanings_File tổng hợp
(ô chứa ``|``, xuống dòng, backtick, Unicode, cả chuỗi dạng marker) và một Design_Doc có phần viết tay
ngẫu nhiên bao quanh 4 cặp marker đặt theo thứ tự ngẫu nhiên, nội dung cũ giữa marker ngẫu nhiên. Kiểm:

(a) ``parse_mapping_table(replace_blocks(doc, blocks))`` trả đúng các dòng do mô hình tham chiếu trong
    file này tính từ Source_Mapping_File, mỗi cột DWH một dòng, theo thứ tự trong file;
(b) văn bản ngoài marker giữ nguyên từng ký tự (cả khi chỉ thay một tập con khối);
(c) ``replace_blocks`` áp dụng hai lần cho kết quả giống lần một;
(d) khối ``star_schema`` có đúng một cạnh cho mỗi FK từ bảng ``dwh`` tới bảng ``dwh.dim_*``, không cạnh khác;
(e) khối ``dropped_attributes`` chứa đúng các mục ``dropped_attributes``;
(f) sửa một ô bất kỳ của bảng ánh xạ đã sinh làm ``check_doc`` (truyền đủ manifest, meanings, snapshot)
    báo đúng dòng đó và không dòng nào khác.

Mọi tên nguồn là tổng hợp; không đọc hay ghi file nào.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

from hypothesis import HealthCheck, assume, event, given, settings
from hypothesis import strategies as st

from dwh_warehouse.design_doc import (
    BLOCKS,
    DROPPED_HEADERS,
    MAPPING_HEADERS,
    MARKER_RE,
    REQUIRED_HEADINGS,
    begin_marker,
    check_doc,
    end_marker,
    md_escape,
    md_unescape,
    parse_mapping_table,
    render_blocks,
    replace_blocks,
)
from dwh_warehouse.manifest import (
    ManifestColumn,
    ManifestForeignKey,
    ManifestKey,
    ManifestTable,
    SchemaManifest,
)
from dwh_warehouse.mapping import (
    DroppedAttribute,
    DwhInput,
    GeneratedInput,
    Lookup,
    MappingEntry,
    SourceInput,
    SourceMapping,
    SourceRef,
)
from dwh_warehouse.models import IndexSpec

_SETTINGS = settings(
    max_examples=200,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large, HealthCheck.filter_too_much],
)

EMPTY = "—"

# ---------------------------------------------------------------------------
# Chuỗi tổng hợp
# ---------------------------------------------------------------------------

TRICKY = (
    "a|b", "x\ny", "`mã`", "``x``", "Đơn giá ✓", "—", " lề ", "&#124;", "&amp;", "<br>", "a\r\nb",
    "u\u2028v", "tab\tx", "\\", "<!-- dwh:generated:end column_mapping -->", "<!-- ghi chú -->",
)
_txt = st.one_of(
    st.text(st.characters(blacklist_categories=("Cs",)), min_size=1, max_size=10),
    st.sampled_from(TRICKY),
)
_opt_txt = st.one_of(st.none(), _txt)

DWH_TABLE_POOL = ("dim_alpha", "dim_β eta", "dim_x|y", "dim_`q`", "fact_one", "fact_hai\nba",
                  "dimension_z", "dim", "dimx")
SRC_TABLES = ("src_alpha", "src_beta", "nguồn γ", "s|t`u`")
SRC_COLS = ("c_one", "c_two", "cột\nhai", "c|`3`")
CLASSES = ("SOURCE_COLUMN", "TECHNICAL_COLUMN", "DERIVED_COLUMN")
DERIVATIONS = ("DIMENSION_LOOKUP", "DATE_KEY", "TIME_KEY", "CALENDAR_ATTRIBUTE", "AGGREGATE")
TECH_KINDS = ("SURROGATE_KEY", "SCD2", "AUDIT")
GENERATED = ("DATE_RANGE", "SECONDS_OF_DAY")
TYPES = ("integer", "bigint", "date", "text", "character varying(20)", "numeric(20,6)",
         "timestamp(3) without time zone", "kiểu|lạ `x`")

_dwh_table = st.one_of(st.sampled_from(DWH_TABLE_POOL), _txt)
_src_table = st.one_of(st.sampled_from(SRC_TABLES), _txt)
_src_col = st.one_of(st.sampled_from(SRC_COLS), _txt)
_input = st.one_of(
    st.sampled_from(GENERATED).map(GeneratedInput),
    st.builds(SourceInput, _src_table, _src_col),
    st.builds(DwhInput, _dwh_table, _txt),
)
_meaning_val = st.one_of(_txt, st.sampled_from(["", "   "]))

# Phần viết tay: Unicode tùy ý và các mảnh gần giống marker/bảng/fence.
HAND_FRAGMENTS = (
    "\n", "\r\n", "\r", "\n\n", "## Ghi chú\n", "| a | b |\n", "| --- | --- |\n", "```\n", "~~~\n",
    "<!-- ghi chú -->", "<!-- dwh:generated", "dwh:generated:begin star_schema", "-->", "\u2028",
    "`", "Đơn vị ✓", "<br>", "&#124;", "    ", "<!-- dwh:generated:begin -->",
)
_hand = st.lists(
    st.one_of(st.text(st.characters(blacklist_categories=("Cs",)), max_size=15), st.sampled_from(HAND_FRAGMENTS)),
    max_size=6,
).map("".join).filter(lambda s: not MARKER_RE.search(s))

HEADINGS_TEXT = "# Tài liệu\n\n" + "".join(f"## {h}\n\n" for h in REQUIRED_HEADINGS)


# ---------------------------------------------------------------------------
# Kịch bản
# ---------------------------------------------------------------------------


@st.composite
def _entry(draw, table: str, column: str) -> MappingEntry:
    return MappingEntry(
        dwh_table=table,
        dwh_column=column,
        classification=draw(st.one_of(st.sampled_from(CLASSES), _txt)),
        source=draw(st.one_of(st.none(), st.builds(SourceRef, st.one_of(st.none(), _src_table),
                                                   st.one_of(st.none(), _src_col)))),
        role=draw(_opt_txt),
        note=draw(_opt_txt),
        derivation=draw(st.one_of(st.none(), st.sampled_from(DERIVATIONS), _txt)),
        inputs=draw(st.one_of(st.none(), st.lists(_input, max_size=3).map(tuple))),
        fact_grain_date=draw(st.sampled_from([None, True, False])),
        lookup=draw(st.one_of(st.none(), st.builds(Lookup, _dwh_table, _txt))),
        technical_kind=draw(st.one_of(st.none(), st.sampled_from(TECH_KINDS), _txt)),
    )


@st.composite
def _mapping(draw) -> SourceMapping:
    tables = draw(st.lists(_dwh_table, min_size=1, max_size=4, unique=True))
    keys = draw(st.lists(st.tuples(st.sampled_from(tables), _txt), min_size=1, max_size=8, unique=True))
    entries = tuple(draw(_entry(t, c)) for t, c in keys)
    dropped = tuple(draw(st.lists(st.builds(DroppedAttribute, _txt, _txt,
                                            st.one_of(st.none(), st.just(""), _txt),
                                            st.one_of(st.none(), st.just(""), _txt)), max_size=4)))
    return SourceMapping("dwh-source-mapping", 1, "2026-01-01", entries, dropped)


@st.composite
def _manifest(draw, mapping: SourceMapping) -> SchemaManifest:
    dwh_names = list(dict.fromkeys(e.dwh_table for e in mapping.columns))
    dwh_names += [n for n in draw(st.lists(_dwh_table, max_size=3, unique=True)) if n not in dwh_names]
    etl_names = draw(st.lists(st.one_of(st.sampled_from((*DWH_TABLE_POOL, "etl_job_log")), _txt),
                              max_size=3, unique=True))
    keys = [("dwh", n) for n in dwh_names] + [("etl", n) for n in etl_names]
    tables = []
    for ti, (schema, name) in enumerate(keys):
        cols: dict[str, str] = {f"sk_{ti}": "integer"}
        if schema == "dwh":
            for e in mapping.columns:
                if e.dwh_table == name and draw(st.sampled_from([True, True, True, False])):
                    cols.setdefault(e.dwh_column, draw(st.sampled_from(TYPES)))
        for c in draw(st.lists(_txt, max_size=2)):
            cols.setdefault(c, draw(st.sampled_from(TYPES)))
        fks = tuple(
            ManifestForeignKey(f"fk_{ti}_{i}", tuple(fcols), f"{rs}.{rn}", ("sk",))
            for i, ((rs, rn), fcols) in enumerate(draw(st.lists(
                st.tuples(st.sampled_from(keys), st.lists(_txt, min_size=1, max_size=2)), max_size=3)))
        )
        idx = tuple(IndexSpec(f"ix_{ti}_{i}", (c,), draw(st.booleans()), draw(st.one_of(st.none(), _txt)))
                    for i, c in enumerate(draw(st.lists(st.sampled_from(sorted(cols)), max_size=2))))
        tables.append(ManifestTable(
            schema=schema, name=name, entity=draw(st.sampled_from(["dimension", "fact", "etl"])),
            expected_rows=draw(st.integers(0, 100)),
            columns=tuple(ManifestColumn(c, ty, draw(st.booleans()), "", draw(st.one_of(st.none(), _txt)),
                                         draw(st.one_of(st.none(), _txt))) for c, ty in cols.items()),
            primary_key=ManifestKey(f"pk_{ti}", (f"sk_{ti}",)),
            unique=tuple(ManifestKey(f"uq_{ti}_{i}", (c,)) for i, c in
                         enumerate(draw(st.lists(st.sampled_from(sorted(cols)), max_size=1)))),
            foreign_keys=fks,
            checks=tuple(draw(st.lists(_txt, max_size=1))),
            indexes=idx,
            comment=draw(st.one_of(st.none(), _txt)),
        ))
    return SchemaManifest("dwh-schema-manifest", 1, ("dwh", "etl"), tuple(tables))


@st.composite
def _snapshot(draw) -> tuple[dict[str, Any], dict[tuple[str, str], tuple[str | None, str | None]]]:
    """JSON Phase1_Snapshot thu gọn và mô hình ``(bảng, cột) → (type_sql, meaning.text)``."""
    model: dict[tuple[str, str], tuple[str | None, str | None]] = {}
    raw_tables = []
    for t in draw(st.lists(st.sampled_from(SRC_TABLES), unique=True)):
        cols, attrs = [], []
        for c in draw(st.lists(st.sampled_from(SRC_COLS), min_size=1, unique=True)):
            ty = draw(st.one_of(st.none(), st.sampled_from(TYPES)))
            mtext = draw(st.one_of(st.none(), _meaning_val))
            col: dict[str, Any] = {"name": c, "is_pii": draw(st.booleans())}
            if mtext is not None:
                col["meaning"] = draw(st.sampled_from([mtext, {"text": mtext}]))
            cols.append(col)
            if ty is not None:
                attrs.append({"name": c, "type_sql": ty})
            model[(t, c)] = (ty, mtext if mtext is not None and mtext.strip() else None)
        raw_tables.append({"name": t, "columns": cols, "attributes": attrs})
    core: Any = raw_tables if draw(st.booleans()) else {tb["name"]: tb for tb in raw_tables}
    return {"source_schema": "src_synth", "core_tables": core}, model


@st.composite
def _meanings(draw) -> tuple[dict[str, Any], dict[str, str]]:
    raw: dict[str, Any] = {}
    model: dict[str, str] = {}
    for k in draw(st.lists(st.sampled_from([f"{t}.{c}" for t in SRC_TABLES for c in SRC_COLS]), unique=True)):
        text = draw(_meaning_val)
        raw[k] = draw(st.sampled_from([{"meaning": text, "is_pii": False}, text]))
        if text.strip():
            model[k] = text
    return {"columns": raw}, model


# ---------------------------------------------------------------------------
# Mô hình tham chiếu cho bảng ánh xạ (theo docstring của ``mapping_rows``)
# ---------------------------------------------------------------------------


def _c(v: str | None) -> str:
    return EMPTY if v is None or v == "" else v


def ref_rows(mapping: SourceMapping, manifest: SchemaManifest, snap_model, conf_model) -> list[tuple[str, ...]]:
    dwh_types = {(t.name, c.name): c.type for t in manifest.tables if t.schema == "dwh" for c in t.columns}
    out = []
    for e in mapping.columns:
        refs: list[tuple[str | None, str | None, bool]] = []
        if e.source is not None:
            refs.append((e.source.table, e.source.column, True))
        for x in e.inputs or ():
            if isinstance(x, SourceInput):
                refs.append((x.source_table, x.source_column, True))
            elif isinstance(x, DwhInput):
                refs.append(("dwh." + x.dwh_table, x.dwh_column, False))
            else:
                refs.append((None, f"{x.generated} (DWH tự sinh)", False))
        tables = list(dict.fromkeys(t for t, _, _ in refs if t))
        if len(tables) <= 1:
            cols = [c or EMPTY for _, c, _ in refs]
        else:
            cols = [f"{t}.{c or EMPTY}" if t else (c or EMPTY) for t, c, _ in refs]
        src = [(t, c) for t, c, is_src in refs if is_src and t and c]
        src_types = [(snap_model.get((t, c)) or (None, None))[0] or EMPTY for t, c in src]
        meaning = None
        if src:
            t, c = src[0]
            meaning = conf_model.get(f"{t}.{c}") or (snap_model.get((t, c)) or (None, None))[1]
        deriv = e.derivation or e.technical_kind
        if deriv is not None:
            deriv += " (Fact_Grain_Date)" if e.fact_grain_date else ""
            deriv += f" → {e.lookup.dimension}.{e.lookup.natural_key}" if e.lookup is not None else ""
        out.append((
            e.dwh_table, e.dwh_column, _c(dwh_types.get((e.dwh_table, e.dwh_column))),
            _c(e.classification + (f" ({e.role})" if e.role else "")),
            _c(", ".join(tables)), _c(", ".join(cols)), _c(", ".join(src_types)), _c(deriv), _c(meaning),
        ))
    return out


# ---------------------------------------------------------------------------
# Đọc khối từ Design_Doc (độc lập với module)
# ---------------------------------------------------------------------------


def _assemble(segs: list[str], order: tuple[str, ...], inner: dict[str, str]) -> tuple[str, list[tuple[int, int]]]:
    parts, spans, pos = [segs[0]], [], len(segs[0])
    for i, name in enumerate(order):
        for piece, is_marker in ((begin_marker(name), True), (inner[name], False),
                                 (end_marker(name), True), (segs[i + 1], False)):
            if is_marker:
                spans.append((pos, pos + len(piece)))
            parts.append(piece)
            pos += len(piece)
    return "".join(parts), spans


def _block(doc: str, name: str) -> tuple[int, str]:
    start = doc.index(begin_marker(name)) + len(begin_marker(name))
    return start, doc[start:doc.index(end_marker(name))]


def _table_rows(content: str) -> list[list[str]]:
    """Dòng bảng GFM (header và dòng dữ liệu, bỏ dòng phân cách) của nội dung khối, ô đã unescape."""
    lines = content.split("\n")
    i = next(k for k, ln in enumerate(lines) if ln.startswith("|"))
    rows = []
    for k in range(i, len(lines)):
        ln = lines[k]
        if not ln.startswith("|"):
            break
        if k == i + 1:
            continue
        rows.append([md_unescape(p[1:-1]) for p in ln.split("|")[1:-1]])
    return rows


_EDGE_RE = re.compile(r'^    ("[^"]*"|[A-Za-z_][A-Za-z0-9_]*) \|\|--o\{ ("[^"]*"|[A-Za-z_][A-Za-z0-9_]*) : ("[^"]*")$')


def _mm_decode(tok: str) -> str:
    if tok.startswith('"'):
        return re.sub(r"#(\d+);", lambda m: chr(int(m.group(1))), tok[1:-1])
    return tok


# ---------------------------------------------------------------------------
# Property
# ---------------------------------------------------------------------------


@_SETTINGS
@given(data=st.data())
def test_design_doc_generated_blocks(data) -> None:
    d = data.draw
    mapping = d(_mapping(), label="mapping")
    manifest = d(_manifest(mapping), label="manifest")
    snapshot, snap_model = d(_snapshot(), label="snapshot")
    meanings, conf_model = d(_meanings(), label="meanings")

    order = tuple(d(st.permutations(BLOCKS), label="order"))
    segs = [HEADINGS_TEXT + d(_hand)] + [d(_hand) for _ in BLOCKS]
    stale = {n: d(_hand, label=f"stale {n}") for n in BLOCKS}
    doc, spans = _assemble(segs, order, stale)
    assume([m.span() for m in MARKER_RE.finditer(doc)] == spans)

    blocks = render_blocks(mapping, manifest, meanings, snapshot)
    assert set(blocks) == set(BLOCKS)
    out = replace_blocks(doc, blocks)

    # (b) ngoài marker giữ nguyên từng ký tự; nội dung khối là "\n" + body.
    expected_out, _ = _assemble(segs, order, {n: "\n" + blocks[n] for n in BLOCKS})
    assert out == expected_out
    assert out.encode("utf-8") == expected_out.encode("utf-8")
    subset = d(st.sets(st.sampled_from(BLOCKS)), label="subset")
    partial = replace_blocks(doc, {n: blocks[n] for n in subset})
    assert partial == _assemble(segs, order, {n: "\n" + blocks[n] if n in subset else stale[n] for n in BLOCKS})[0]

    # (c) idempotent.
    assert replace_blocks(out, blocks) == out
    assert replace_blocks(partial, {n: blocks[n] for n in subset}) == partial

    # (a) bảng ánh xạ đọc lại đúng từng dòng của Source_Mapping_File.
    expected_rows = ref_rows(mapping, manifest, snap_model, conf_model)
    parsed = parse_mapping_table(out)
    assert [r.cells() for r in parsed] == expected_rows
    assert [r.key for r in parsed] == [(e.dwh_table, e.dwh_column) for e in mapping.columns]
    assert check_doc(out, mapping, manifest, meanings, snapshot) == []

    # (d) mỗi FK dwh → dwh.dim_* đúng một cạnh, không cạnh khác.
    _, star = _block(out, "star_schema")
    assert star.startswith("\n```mermaid\nerDiagram\n")
    edge_lines = [ln for ln in star.split("\n") if "||--o{" in ln]
    edges = []
    for ln in edge_lines:
        m = _EDGE_RE.match(ln)
        assert m is not None, ln
        edges.append(tuple(_mm_decode(g) for g in m.groups()))
    ref_edges = [
        (fk.ref_table[len("dwh."):], t.name, ", ".join(fk.columns))
        for t in manifest.tables if t.schema == "dwh"
        for fk in t.foreign_keys if fk.ref_table.startswith("dwh.dim_")
    ]
    assert Counter(edges) == Counter(ref_edges)
    event(f"star edges: {'0' if not ref_edges else '1+'}")

    # (e) Dropped_Attribute đúng các mục, đúng thứ tự.
    _, dropped = _block(out, "dropped_attributes")
    rows = _table_rows(dropped)
    assert tuple(rows[0]) == DROPPED_HEADERS
    assert [tuple(r) for r in rows[1:]] == [
        (x.plan_table, x.attribute, _c(x.status), _c(x.evidence)) for x in mapping.dropped_attributes
    ]

    # (f) sửa một ô của bảng ánh xạ → check_doc báo đúng dòng đó.
    start, content = _block(out, "column_mapping")
    lines = content.split("\n")
    assert lines[0] == "" and tuple(_table_rows(content)[0]) == MAPPING_HEADERS
    i = d(st.integers(0, len(expected_rows) - 1), label="row")
    j = d(st.integers(0, len(MAPPING_HEADERS) - 1), label="cell")
    new_val = d(st.one_of(_txt, st.just(""), st.just(EMPTY)), label="new value")
    cells = list(expected_rows[i])
    assume(new_val != cells[j])
    cells[j] = new_val
    new_key = (cells[0], cells[1])
    expected_keys = {r[:2] for r in expected_rows}
    if j < 2:
        assume(new_key not in expected_keys)
    row_pos = start + len("\n".join(lines[:3 + i])) + 1
    row_end = out.index("\n", row_pos)
    assert out[row_pos:row_end] == lines[3 + i]
    mutated = out[:row_pos] + "| " + " | ".join(md_escape(c) for c in cells) + " |" + out[row_end:]
    line_no = out.count("\n", 0, row_pos) + 1

    event(f"mutated cell: {MAPPING_HEADERS[j]}")
    findings = check_doc(mutated, mapping, manifest, meanings, snapshot)
    assert {f.line for f in findings if f.line is not None} == {line_no}, findings
    old_label = f"{expected_rows[i][0]}.{expected_rows[i][1]}"
    if j < 2:
        assert {(f.code, f.line) for f in findings} == {("MAPPING_ROW_EXTRA", line_no), ("MAPPING_ROW_MISSING", None)}
        assert {f.key for f in findings if f.code == "MAPPING_ROW_MISSING"} == {old_label}
    else:
        assert [(f.code, f.line, f.key) for f in findings] == [("MAPPING_ROW_MISMATCH", line_no, old_label)]
        # Chỉ đúng ô đã sửa được nêu.
        assert findings[0].detail.endswith(": " + MAPPING_HEADERS[j])
