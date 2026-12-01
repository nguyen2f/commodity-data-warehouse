"""Unit test cho ``ensure_doc`` và hành vi khi marker hỏng của ``dwh_warehouse.design_doc``.

Req 21.2 (khung Design_Doc khi file chưa có, finding ``DOC_SKELETON_CREATED``) và Req 21.5 (marker
thiếu/lặp/lồng → không ghi đè file, có finding). Mọi file nằm trong ``tmp_path``; test không đọc
hay ghi Design_Doc thật. Mapping và manifest là dữ liệu tổng hợp tối thiểu.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from dwh_warehouse.design_doc import (
    BLOCK_HEADINGS,
    BLOCKS,
    REQUIRED_HEADINGS,
    DocMarkerError,
    begin_marker,
    check_doc,
    end_marker,
    ensure_doc,
    marker_findings,
    replace_blocks,
    skeleton,
    update_doc,
)
from dwh_warehouse.manifest import ManifestColumn, ManifestKey, ManifestTable, SchemaManifest
from dwh_warehouse.mapping import MappingEntry, SourceMapping

MAPPING = SourceMapping(
    format="dwh-source-mapping",
    version=1,
    load_start_date="2024-01-01",
    columns=(MappingEntry("dim_x", "x_key", "TECHNICAL", technical_kind="SURROGATE_KEY"),),
    dropped_attributes=(),
)

MANIFEST = SchemaManifest(
    format="dwh-schema-manifest",
    version=1,
    schemas=("dwh",),
    tables=(
        ManifestTable(
            schema="dwh",
            name="dim_x",
            entity="dimension",
            expected_rows=0,
            columns=(ManifestColumn("x_key", "bigint", True, "ALWAYS", None),),
            primary_key=ManifestKey("pk_dim_x", ("x_key",)),
            unique=(),
            foreign_keys=(),
            checks=(),
            indexes=(),
        ),
    ),
)


def _pair(name: str) -> str:
    return begin_marker(name) + "\n" + end_marker(name) + "\n"


def _codes(findings) -> set[str]:
    return {f.code for f in findings}


# ---------------------------------------------------------------------------
# ensure_doc
# ---------------------------------------------------------------------------


def test_ensure_doc_creates_skeleton_with_headings_and_markers(tmp_path: Path) -> None:
    path = tmp_path / "docs" / "DESIGN.md"
    finding = ensure_doc(path)

    assert finding is not None
    assert finding.code == "DOC_SKELETON_CREATED"
    assert path.is_file()
    text = path.read_text(encoding="utf-8")
    assert text == skeleton()

    heading_lines = [ln[3:] for ln in text.splitlines() if ln.startswith("## ")]
    for h in REQUIRED_HEADINGS:
        assert heading_lines.count(h) == 1, h

    for name in BLOCKS:
        assert text.count(begin_marker(name)) == 1, name
        assert text.count(end_marker(name)) == 1, name
        assert text.index(begin_marker(name)) < text.index(end_marker(name))
        # Cặp marker nằm trong mục heading tương ứng (sau heading đó, trước heading kế tiếp).
        heading_pos = text.index(f"## {BLOCK_HEADINGS[name]}\n")
        next_heading = text.find("\n## ", heading_pos + 1)
        assert heading_pos < text.index(begin_marker(name))
        assert next_heading == -1 or text.index(end_marker(name)) < next_heading

    assert marker_findings(text) == []
    assert not {"HEADING_MISSING"} & _codes(check_doc(text, MAPPING))


def test_ensure_doc_leaves_existing_file_untouched(tmp_path: Path) -> None:
    path = tmp_path / "DESIGN.md"
    original = "viết tay\r\nkhông có marker\n".encode("utf-8")
    path.write_bytes(original)

    assert ensure_doc(path) is None
    assert path.read_bytes() == original


def test_update_doc_on_new_path_creates_writes_and_is_idempotent(tmp_path: Path) -> None:
    path = tmp_path / "DESIGN.md"
    first = update_doc(path, MAPPING, MANIFEST)

    assert first.created is True
    assert first.written is True
    assert "DOC_SKELETON_CREATED" in _codes(first.findings)
    text = path.read_text(encoding="utf-8")
    assert marker_findings(text) == []
    assert not {c for c in _codes(first.findings) if c.startswith(("MARKER_", "HEADING_", "MAPPING_"))}

    second = update_doc(path, MAPPING, MANIFEST)
    assert second.created is False
    assert second.written is False
    assert second.findings == ()
    assert path.read_text(encoding="utf-8") == text


# ---------------------------------------------------------------------------
# Marker hỏng → không ghi đè, có finding
# ---------------------------------------------------------------------------


def _missing(doc: str) -> str:
    return doc.replace(_pair("schema_manifest"), "")


def _duplicate(doc: str) -> str:
    return doc + "\n" + _pair("dropped_attributes")


def _nested(doc: str) -> str:
    doc = doc.replace(_pair("star_schema"), "")
    return doc.replace(begin_marker("column_mapping") + "\n",
                       begin_marker("column_mapping") + "\n" + _pair("star_schema"))


def _unbalanced(doc: str) -> str:
    return doc.replace(end_marker("star_schema") + "\n", "")


def _unknown(doc: str) -> str:
    return doc + "\n<!-- dwh:generated:begin khoi_la -->\n"


BROKEN = [
    pytest.param(_missing, "MARKER_MISSING", id="missing"),
    pytest.param(_duplicate, "MARKER_DUPLICATE", id="duplicate"),
    pytest.param(_nested, "MARKER_NESTED", id="nested"),
    pytest.param(_unbalanced, "MARKER_UNBALANCED", id="unbalanced"),
    pytest.param(_unknown, "MARKER_UNKNOWN", id="unknown"),
]


@pytest.mark.parametrize(("breaker", "code"), BROKEN)
def test_broken_markers_never_overwrite_file(tmp_path: Path, breaker, code: str) -> None:
    doc = breaker(skeleton().replace("_Cần viết._", "Văn bản viết tay | giữ nguyên."))
    assert doc != skeleton()
    path = tmp_path / "DESIGN.md"
    path.write_bytes(doc.encode("utf-8"))
    before = path.read_bytes()

    result = update_doc(path, MAPPING, MANIFEST)

    assert result.created is False
    assert result.written is False
    assert not result.ok
    assert code in _codes(result.findings)
    assert path.read_bytes() == before

    with pytest.raises(DocMarkerError) as exc:
        replace_blocks(doc, {name: "nội dung\n" for name in BLOCKS})
    assert code in _codes(exc.value.findings)
    assert code in _codes(marker_findings(doc))


def test_broken_marker_finding_points_at_marker_line() -> None:
    doc = _duplicate(skeleton())
    lines = doc.splitlines()
    expected = {i for i, ln in enumerate(lines, start=1)
                if re.fullmatch(re.escape(begin_marker("dropped_attributes")), ln)}
    dup_lines = {f.line for f in marker_findings(doc)
                 if f.code == "MARKER_DUPLICATE" and "begin" in f.detail}
    assert len(expected) == 2
    assert dup_lines == expected
