"""Property 19: Quét tên schema nguồn và tham chiếu cột nguồn.

**Validates: Requirements 22.4, 23.3**

Sinh tên schema nguồn, tập Core_Tables và tên cột hoàn toàn tổng hợp (tiền tố cố định ``s``/``t``/``c``
để tên schema không bao giờ trùng một token bảng, cột hay từ đệm), dựng một Phase1_Snapshot thu gọn
và lấy tên qua ``source_names_from_snapshot`` (D18: tên đọc lúc chạy). Văn bản ghép từ các dòng ngẫu
nhiên; mỗi dòng gồm các đoạn cách nhau bằng ký tự phân tách không phải chữ và không phải dấu chấm:

- được tính: ``<schema>`` với hoa/thường ngẫu nhiên → ``SOURCE_SCHEMA_NAME``;
  ``<core_table>.<cột>`` → ``SOURCE_COLUMN_REF``;
- gần giống, không được tính: ``dwh.fact_<core_table>.<cột>``, ``<core_table>_x.<cột>`` (hậu tố chọn
  sao cho không trùng Core_Tables), ``<schema>x``, ``x<schema>``, từ đệm.

Kỳ vọng tính từ chính cấu trúc đã sinh: tập ``(dòng, kind)`` là hợp các kind của đoạn được tính trên
từng dòng; ``find_source_refs`` phải trả đúng tập đó, đã sắp, không lặp, không chứa giá trị nào.

Thêm phạm vi H2: ``is_phase2_committable`` đúng với mô hình ``warehouse/**`` trừ ``warehouse/local/**``,
cộng bốn file gốc (Compose_File, ``README.md``, ``.env.example``, ``.gitignore``).

Mọi chuỗi mẫu được ghép lúc chạy; file không chứa tên nguồn thật.
"""

from __future__ import annotations

from dataclasses import dataclass

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from dwh_warehouse.hygiene import (
    PHASE2_ROOT_FILES,
    find_source_refs,
    is_phase2_committable,
    source_names_from_snapshot,
)

_SETTINGS = settings(
    max_examples=300,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)

SCHEMA_KIND = "SOURCE_SCHEMA_NAME"
COLUMN_KIND = "SOURCE_COLUMN_REF"

_ALNUM = "abcdefghijklmnopqrstuvwxyz0123456789"
_IDENT_TAIL = _ALNUM + "_"

# Ký tự phân tách: không phải ký tự chữ (\w) và không phải dấu chấm.
SEPARATORS = [" ", "  ", "\t", ", ", "(", ")", " = ", "'", '"', ";", " -- ", "::", "|", "/", "[", "]", ": "]
# Từ đệm: không trùng schema (tiền tố khác ``s``), không có dấu chấm, gồm cả chữ Unicode.
FILLERS = ["w", "word", "WHERE", "wx_1", "q9", "dwh", "fact_", "_x", "x", "42", "dữ", "liệu", "Ünï", "->"]

# ---------------------------------------------------------------------------
# Sinh tên tổng hợp
# ---------------------------------------------------------------------------

schemas = st.text(_ALNUM, min_size=1, max_size=6).map(lambda s: "s" + s)
tables = st.text(_IDENT_TAIL, min_size=0, max_size=6).map(lambda s: "t" + s)
columns = st.text(_IDENT_TAIL, min_size=0, max_size=6).map(lambda s: "c" + s)


@dataclass(frozen=True)
class Segment:
    text: str
    kinds: frozenset[str]


def _random_case(draw: st.DrawFn, word: str) -> str:
    flags = draw(st.lists(st.booleans(), min_size=len(word), max_size=len(word)))
    return "".join(ch.upper() if up else ch for ch, up in zip(word, flags))


def _suffixed_table(table: str, core: frozenset[str]) -> str:
    """``<table>_x`` (thêm ``x`` cho tới khi không trùng Core_Tables)."""
    name = table + "_x"
    while name in core:
        name += "x"
    return name


@st.composite
def segments(draw: st.DrawFn, schema: str, core: tuple[str, ...]) -> Segment:
    core_set = frozenset(core)
    choice = draw(st.sampled_from(["schema", "colref", "fact", "suffix", "schema_suffix", "schema_prefix", "filler"]))
    if choice == "schema":
        return Segment(_random_case(draw, schema), frozenset({SCHEMA_KIND}))
    if choice == "filler":
        return Segment(draw(st.sampled_from(FILLERS)), frozenset())
    if choice in ("schema_suffix", "schema_prefix"):
        cased = _random_case(draw, schema)
        extra = draw(st.sampled_from(["x", "X", "_", "1", "é"]))
        text = cased + extra if choice == "schema_suffix" else extra + cased
        return Segment(text, frozenset())
    table = draw(st.sampled_from(core))
    col = draw(columns)
    if choice == "colref":
        return Segment(f"{table}.{col}", frozenset({COLUMN_KIND}))
    if choice == "fact":
        return Segment(".".join(["dwh", "fact_" + table, col]), frozenset())
    return Segment(f"{_suffixed_table(table, core_set)}.{col}", frozenset())


@st.composite
def lines(draw: st.DrawFn, schema: str, core: tuple[str, ...]) -> tuple[str, frozenset[str]]:
    segs = draw(st.lists(segments(schema, core), min_size=0, max_size=6))
    parts: list[str] = []
    if draw(st.booleans()):
        parts.append(draw(st.sampled_from(SEPARATORS)))
    for i, seg in enumerate(segs):
        if i:
            parts.append(draw(st.sampled_from(SEPARATORS)))
        parts.append(seg.text)
    if draw(st.booleans()):
        parts.append(draw(st.sampled_from(SEPARATORS)))
    kinds = frozenset().union(*(s.kinds for s in segs)) if segs else frozenset()
    return "".join(parts), kinds


@st.composite
def scenarios(draw: st.DrawFn) -> tuple[dict, str, list[tuple[int, str]]]:
    schema = draw(schemas)
    core = tuple(draw(st.lists(tables, min_size=1, max_size=4, unique=True)))
    pad_left = draw(st.sampled_from(["", " ", "\t"]))
    pad_right = draw(st.sampled_from(["", " ", "\n"]))
    snapshot = {
        "source_schema": pad_left + schema + pad_right,
        "core_tables": {t: {"columns": {}} for t in core},
        "allcode": {"values": [{"cdval": "Z"}]},
    }
    body = draw(st.lists(lines(schema, core), min_size=0, max_size=12))
    eol = draw(st.sampled_from(["\n", "\r\n"]))
    text = eol.join(line for line, _ in body)
    if body and draw(st.booleans()):
        text += eol
    expected = sorted({(i, kind) for i, (_, kinds) in enumerate(body, start=1) for kind in kinds})
    return snapshot, text, expected


# ---------------------------------------------------------------------------
# Property 19: find_source_refs
# ---------------------------------------------------------------------------


@_SETTINGS
@given(scenarios())
def test_find_source_refs_matches_model(scenario: tuple[dict, str, list[tuple[int, str]]]) -> None:
    snapshot, text, expected = scenario
    names = source_names_from_snapshot(snapshot)
    assert names.source_schema == snapshot["source_schema"].strip()
    assert names.core_tables == tuple(sorted(snapshot["core_tables"]))

    found = find_source_refs(text, names.source_schema, names.core_tables)

    assert found == expected
    assert found == sorted(set(found))
    for line, kind in found:
        assert isinstance(line, int) and line >= 1
        assert kind in (SCHEMA_KIND, COLUMN_KIND)


def test_find_source_refs_examples() -> None:
    schema = "s" + "qz"
    table = "t" + "rade"
    col = "c" + "_px"
    text = "\n".join(
        [
            f"select {schema.upper()}",  # 1: schema hoa
            f"{table}.{col} = 1",  # 2: tham chiếu cột
            ".".join(["dwh", "fact_" + table, col]),  # 3: gần giống
            f"{table}_x.{col}",  # 4: gần giống
            f"{schema}x x{schema} {schema}_",  # 5: gần giống
            f"({schema}) {table}.{col}",  # 6: cả hai
            "",  # 7: rỗng
        ]
    )
    assert find_source_refs(text, schema, [table]) == [
        (1, SCHEMA_KIND),
        (2, COLUMN_KIND),
        (6, COLUMN_KIND),
        (6, SCHEMA_KIND),
    ]
    assert find_source_refs(text, "", []) == []


# ---------------------------------------------------------------------------
# Phạm vi H2: is_phase2_committable
# ---------------------------------------------------------------------------

_ROOT_FILES = {"docker-compose.yml", "README.md", ".env.example", ".gitignore"}


def _model_norm(path: str) -> str:
    p = path.replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def _model_phase2(path: str) -> bool:
    p = _model_norm(path)
    if p in _ROOT_FILES:
        return True
    return p.startswith("warehouse/") and not p.startswith("warehouse/local/")


_PREFIXES = [
    "",
    "./",
    "warehouse/",
    "./warehouse/",
    "warehouse\\",
    "warehouse/local/",
    "warehouse\\local\\",
    "warehouse/localx/",
    "warehouse/tests/",
    "warehouse/migrations/",
    "discovery/",
    "discovery/output/",
    "docs/",
    "sub/",
    "warehousex/",
    "Warehouse/",
]
_NAMES = sorted(_ROOT_FILES) + ["readme.md", "README.md.bak", ".env", "x.py", "a.sql", "n.md", "local", "w.json"]


@st.composite
def relpaths(draw: st.DrawFn) -> str:
    prefix = draw(st.sampled_from(_PREFIXES))
    mid = draw(st.lists(st.text("abcxyz_", min_size=1, max_size=4), max_size=2))
    name = draw(st.sampled_from(_NAMES))
    return prefix + "".join(m + "/" for m in mid) + name


def test_phase2_root_files_constant() -> None:
    assert set(PHASE2_ROOT_FILES) == _ROOT_FILES


@_SETTINGS
@given(relpaths())
def test_is_phase2_committable_matches_model(path: str) -> None:
    assert is_phase2_committable(path) is _model_phase2(path)
