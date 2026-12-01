"""Helper Markdown/Mermaid dùng chung cho 4 Discovery_Docs (design component 20).

Req 7.6, 7.7, 8.8, 11.4, 11.5, 13.3, 13.7.

Module thuần: không I/O, không kết nối DB. Output có thứ tự xác định (D8).

- ``md_escape`` / ``md_unescape``: escape khả nghịch cho một ô bảng Markdown. Sau escape, ô không
  chứa ``|``, ký tự xuống dòng (mọi ký tự mà ``str.splitlines`` coi là ngắt dòng), backtick hay
  backslash ở dạng thô, nên mỗi dòng bảng có đúng số cột như header.
- ``md_table``: bảng GFM ``| a | b |``; mỗi ô được ``md_escape``.
- ``er_mermaid``: sơ đồ ER ``erDiagram`` cho quan hệ FK vật lý và quan hệ có Key_Side_Column
  (``relationships.select_for_er``). Cạnh ``LIVE`` nét liền (``--``), cạnh ``INFERRED`` nét đứt
  (``..``). Hai quan hệ ngược chiều của cùng cặp bảng–cột gộp thành một cạnh ``||..||``.
- ``non_key_pairs_table``: bảng "Cặp cột cùng tên chưa xác định khóa" (Req 7.7).
- ``require_source_tag`` / ``MissingSourceTag``: mọi bảng, cột, quan hệ render phải mang tag
  thuộc ``{LIVE, INFERRED}`` (Req 11.4, 11.5).
- ``minmax_display``: ``SKIPPED_PII`` / ``LOCAL_ONLY`` / ``N/A`` / ``TIMEOUT`` / giá trị (Req 13.7).
- ``render_samples``: renderer giá trị duy nhất, chỉ nhận ``SampleValue`` hợp lệ (Req 13.3).
- ``with_method``: hiển thị Profiling_Method cạnh mỗi số đo (Req 8.8).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from typing import Any

from ..meanings import FREE_TEXT_TYPES, SAMPLE_KIND_BY_CLASS
from ..models import ColumnInfo, MinMaxDisplay, Relationship, SampleValue, SourceTag
from ..relationships import non_key_pairs, select_for_er

__all__ = [
    "EMPTY_CELL",
    "EMPTY_STRING_DISPLAY",
    "InvalidMethod",
    "InvalidSampleValue",
    "MissingSourceTag",
    "NON_KEY_PAIRS_HEADERS",
    "ORPHAN_METHODS",
    "PROFILING_METHODS",
    "SOURCE_TAGS",
    "er_edges",
    "er_mermaid",
    "fenced",
    "fmt_count",
    "fmt_ratio",
    "md_escape",
    "md_table",
    "md_unescape",
    "mermaid_label",
    "mermaid_name",
    "minmax_display",
    "minmax_kind",
    "non_key_pairs_table",
    "render_samples",
    "require_source_tag",
    "value_display",
    "with_method",
]

SOURCE_TAGS: frozenset[str] = frozenset({"LIVE", "INFERRED"})
PROFILING_METHODS: frozenset[str] = frozenset({"FULL", "SAMPLED", "TIMEOUT"})
ORPHAN_METHODS: frozenset[str] = PROFILING_METHODS | {"NOT_APPLICABLE"}
SAMPLE_KINDS: frozenset[str] = frozenset({"BUSINESS_ID", "ACCOUNT_NO", "CODE_VALUE"})

EMPTY_CELL = "—"
# Hiển thị giá trị dữ liệu là chuỗi rỗng (khác NULL), để ô bảng hoặc danh sách không bị trống.
EMPTY_STRING_DISPLAY = "(chuỗi rỗng)"


def value_display(value: str) -> str:
    """Giá trị dữ liệu để hiển thị: chuỗi rỗng thành ``EMPTY_STRING_DISPLAY``, còn lại giữ nguyên."""
    return EMPTY_STRING_DISPLAY if value == "" else value


class MissingSourceTag(ValueError):
    """Mục tài liệu thiếu Fact_Source_Tag hoặc tag ngoài ``{LIVE, INFERRED}``."""


class InvalidSampleValue(ValueError):
    """Giá trị đưa vào renderer không phải ``SampleValue`` hợp lệ (Req 13.3)."""


class InvalidMethod(ValueError):
    """Profiling_Method thiếu hoặc không hợp lệ (Req 8.8)."""


# ---------------------------------------------------------------------------
# Escape ô Markdown
# ---------------------------------------------------------------------------

# Ký tự ngắt dòng theo str.splitlines (trừ "\n", được render thành <br>).
_LINE_BREAKS = ("\r", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029")

# ``>`` không được escape: trong ô bảng GFM và giữa dòng, ``>`` không mở thẻ HTML hay blockquote,
# nên giữ dạng thô cho dễ đọc khi xem file Markdown chưa render. ``<`` vẫn được escape.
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
    """Escape khả nghịch một ô bảng Markdown; ``md_unescape(md_escape(s)) == s``.

    ``None`` thành chuỗi rỗng; giá trị không phải chuỗi được ``str()``.
    """
    text = "" if cell is None else str(cell)
    return "".join(_ESCAPES.get(ch, ch) for ch in text)


def md_unescape(cell: str) -> str:
    """Nghịch đảo của ``md_escape``."""
    return _UNESCAPE_RE.sub(lambda m: _UNESCAPES[m.group(0)], cell)


def md_table(headers: Sequence[Any], rows: Iterable[Sequence[Any]]) -> str:
    """Bảng GFM. Mỗi dòng có dạng ``| c1 | c2 |`` (một khoảng trắng đệm hai bên mỗi ô).

    Raise ``ValueError`` khi không có header hoặc một dòng có số ô khác số header.
    Kết quả kết thúc bằng ``\\n``.
    """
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
    """Khối code có rào ```` ``` ````; dùng rào dài hơn mọi chuỗi backtick trong nội dung."""
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    body = text if text.endswith("\n") else text + "\n"
    return f"{fence}{lang}\n{body}{fence}\n"


# ---------------------------------------------------------------------------
# Fact_Source_Tag
# ---------------------------------------------------------------------------


def require_source_tag(item: Any, what: str = "mục") -> SourceTag:
    """Trả tag của ``item`` (chuỗi tag hoặc object có ``source_tag``); thiếu/sai → ``MissingSourceTag``."""
    tag = item if isinstance(item, str) or item is None else getattr(item, "source_tag", None)
    if tag not in SOURCE_TAGS:
        raise MissingSourceTag(f"{what}: thiếu Fact_Source_Tag hợp lệ (nhận {tag!r})")
    return tag  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# Profiling_Method và số đo
# ---------------------------------------------------------------------------


def fmt_count(value: int | None) -> str:
    return EMPTY_CELL if value is None else str(int(value))


def fmt_ratio(value: float | None, digits: int = 2) -> str:
    """Tỷ lệ dạng phần trăm, ví dụ ``0.1234`` → ``12.34%``."""
    return EMPTY_CELL if value is None else f"{value * 100:.{digits}f}%"


def with_method(value: Any, method: Any, *, allowed: Iterable[str] = PROFILING_METHODS) -> str:
    """Số đo kèm Profiling_Method, ví dụ ``12.34% (FULL)``; ``None`` → ``— (TIMEOUT)``.

    ``method`` ngoài ``allowed`` → ``InvalidMethod``.
    """
    allowed_set = frozenset(allowed)
    if method not in allowed_set:
        raise InvalidMethod(f"Profiling_Method không hợp lệ: {method!r}")
    text = EMPTY_CELL if value is None or value == "" else str(value)
    return f"{text} ({method})"


# ---------------------------------------------------------------------------
# min / max
# ---------------------------------------------------------------------------


def minmax_kind(col: ColumnInfo) -> MinMaxDisplay:
    """Cách hiển thị ``min``/``max`` của cột (Req 8.3, 8.10, 13.7).

    Thứ tự: PII → ``SKIPPED_PII``; Free_Text_Column → ``LOCAL_ONLY`` (kể cả cột kiểu ký tự chưa
    được phân loại, để không lộ giá trị); kiểu không so sánh được → ``N/A``; timeout → ``TIMEOUT``;
    còn lại → ``VALUE``.
    """
    p = col.profile
    if col.is_pii or col.value_class == "PII" or p.minmax_status == "SKIPPED_PII":
        return "SKIPPED_PII"
    if col.value_class == "FREE_TEXT" or (
        col.value_class is None and (col.data_type or "").lower() in FREE_TEXT_TYPES
    ):
        return "LOCAL_ONLY"
    if p.minmax_status == "N/A":
        return "N/A"
    if p.minmax_status == "TIMEOUT" or p.method == "TIMEOUT":
        return "TIMEOUT"
    return "VALUE"


def minmax_display(col: ColumnInfo) -> tuple[str, str]:
    """``(min, max)`` để hiển thị; giá trị thật chỉ khi ``minmax_kind == VALUE``."""
    kind = minmax_kind(col)
    if kind != "VALUE":
        return kind, kind
    p = col.profile
    lo = EMPTY_CELL if p.min_value is None else value_display(p.min_value)
    hi = EMPTY_CELL if p.max_value is None else value_display(p.max_value)
    return lo, hi


# ---------------------------------------------------------------------------
# Giá trị mẫu
# ---------------------------------------------------------------------------


def _check_sample(s: Any, col: ColumnInfo | None, table: str | None) -> SampleValue:
    if not isinstance(s, SampleValue):
        raise InvalidSampleValue(f"chỉ nhận SampleValue, nhận {type(s).__name__}")
    if s.kind not in SAMPLE_KINDS:
        raise InvalidSampleValue(f"loại SampleValue không hợp lệ: {s.kind!r}")
    if not isinstance(s.value, str):
        raise InvalidSampleValue("SampleValue.value phải là chuỗi")
    if col is not None:
        if col.is_pii or col.value_class == "PII":
            raise InvalidSampleValue(f"{s.table}.{s.column}: cột PII không có giá trị mẫu")
        expected = SAMPLE_KIND_BY_CLASS.get(col.value_class or "")
        if expected is None or s.kind != expected:
            raise InvalidSampleValue(
                f"{s.table}.{s.column}: loại {s.kind} không khớp lớp giá trị {col.value_class}"
            )
        if s.column.lower() != col.name.lower():
            raise InvalidSampleValue(f"SampleValue thuộc cột {s.column}, không phải {col.name}")
    if table is not None and s.table.lower() != table.lower():
        raise InvalidSampleValue(f"SampleValue thuộc bảng {s.table}, không phải {table}")
    return s


def render_samples(
    samples: Iterable[Any],
    col: ColumnInfo | None = None,
    *,
    table: str | None = None,
    empty: str = EMPTY_CELL,
) -> str:
    """Ghép giá trị mẫu (chưa escape Markdown; ``md_table`` escape khi đưa vào ô).

    Mỗi phần tử phải là ``SampleValue`` loại ``BUSINESS_ID``/``ACCOUNT_NO``/``CODE_VALUE``. Khi có
    ``col``: cột không được là PII, ``kind`` phải khớp ``value_class`` của cột và ``column`` phải
    trùng tên cột; khi có ``table``: ``SampleValue.table`` phải trùng. Vi phạm → ``InvalidSampleValue``.
    Danh sách rỗng → ``empty``. Giá trị là chuỗi rỗng hiển thị ``EMPTY_STRING_DISPLAY``.
    """
    checked = [_check_sample(s, col, table) for s in samples]
    if not checked:
        return empty
    return ", ".join(value_display(s.value) for s in checked)


# ---------------------------------------------------------------------------
# Mermaid ER
# ---------------------------------------------------------------------------

_SAFE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SAFE_LABEL_CHARS = re.compile(r"[A-Za-z0-9_ .,:()\-]")


def _mermaid_encode(text: str) -> str:
    """Thay ký tự ngoài tập an toàn bằng mã thực thể Mermaid ``#<số>;``."""
    return "".join(ch if _SAFE_LABEL_CHARS.fullmatch(ch) else f"#{ord(ch)};" for ch in text)


def mermaid_name(name: str) -> str:
    """Tên entity an toàn: giữ nguyên khi là identifier đơn giản, ngược lại bọc ``"..."``
    với mọi ký tự đặc biệt (gồm ``"``, ``#``, xuống dòng) mã hóa thành ``#<số>;``."""
    if _SAFE_NAME_RE.fullmatch(name):
        return name
    return '"' + _mermaid_encode(name) + '"'


def mermaid_label(text: str) -> str:
    """Nhãn cạnh luôn bọc ``"..."``; ký tự đặc biệt mã hóa thành ``#<số>;``."""
    return '"' + _mermaid_encode(text) + '"'


def _end(table: str, cols: Sequence[str]) -> tuple[str, tuple[str, ...]]:
    return table, tuple(cols)


def er_edges(rels: Iterable[Relationship]) -> list[dict[str, Any]]:
    """Cạnh ER sau khi lọc ``select_for_er`` và gộp hai chiều.

    Mỗi cạnh: ``parent``, ``child`` (tuple ``(bảng, cột)``), ``source_tag`` (``LIVE`` nếu có quan
    hệ LIVE trong nhóm), ``bidirectional``, ``match_rules``, ``relationships``. Khóa gộp là cặp
    không thứ tự hai đầu bảng–cột. Thứ tự xác định theo khóa.
    """
    groups: dict[frozenset, list[Relationship]] = {}
    for r in select_for_er(rels):
        require_source_tag(r, f"quan hệ {r.from_table} -> {r.to_table}")
        key = frozenset({_end(r.from_table, r.from_columns), _end(r.to_table, r.to_columns)})
        groups.setdefault(key, []).append(r)

    edges: list[dict[str, Any]] = []
    for members in groups.values():
        first = min(members, key=lambda r: (r.to_table, r.from_table, r.to_columns, r.from_columns))
        parent = _end(first.to_table, first.to_columns)
        child = _end(first.from_table, first.from_columns)
        directions = {(_end(r.to_table, r.to_columns), _end(r.from_table, r.from_columns)) for r in members}
        bidirectional = parent != child and (child, parent) in directions
        tag = "LIVE" if any(r.source_tag == "LIVE" for r in members) else "INFERRED"
        rules = sorted({r.match_rule for r in members})
        edges.append({
            "parent": parent, "child": child, "source_tag": tag,
            "bidirectional": bidirectional, "match_rules": rules, "relationships": members,
        })
    edges.sort(key=lambda e: (e["parent"], e["child"]))
    return edges


def er_mermaid(rels: Iterable[Relationship]) -> str:
    """Thân sơ đồ ``erDiagram`` (không kèm rào code; dùng ``fenced(..., "mermaid")``).

    Cạnh: ``<cha> <card> <con> : "<cột con> -> <cột cha> (<tag>, <quy tắc>)"``. ``card`` là
    ``||--o{`` (LIVE) / ``||..o{`` (INFERRED); cạnh gộp hai chiều dùng ``||--||`` / ``||..||``.
    """
    lines = ["erDiagram"]
    edges = er_edges(rels)
    if not edges:
        lines.append("    %% không có quan hệ để vẽ")
    for e in edges:
        (ptable, pcols), (ctable, ccols) = e["parent"], e["child"]
        line_style = "--" if e["source_tag"] == "LIVE" else ".."
        right = "||" if e["bidirectional"] else "o{"
        label = (
            f"{', '.join(ccols)} -> {', '.join(pcols)} "
            f"({e['source_tag']}, {'/'.join(e['match_rules'])})"
        )
        lines.append(
            f"    {mermaid_name(ptable)} ||{line_style}{right} {mermaid_name(ctable)} : {mermaid_label(label)}"
        )
    return "\n".join(lines) + "\n"


NON_KEY_PAIRS_HEADERS = ("Bảng A", "Cột A", "Bảng B", "Cột B", "Quy tắc ghép tên", "Fact_Source_Tag", "Ghi chú")


def non_key_pairs_table(rels: Iterable[Relationship]) -> str:
    """Bảng "Cặp cột cùng tên chưa xác định khóa" (Req 7.7): mỗi quan hệ ``INFERRED`` không có
    Key_Side_Column đúng một dòng, theo thứ tự xác định. Danh sách rỗng vẫn trả bảng có header."""
    pairs = sorted(
        non_key_pairs(rels),
        key=lambda r: (r.from_table, r.from_columns, r.to_table, r.to_columns),
    )
    rows = [
        [
            r.from_table, ", ".join(r.from_columns), r.to_table, ", ".join(r.to_columns),
            r.match_rule, require_source_tag(r, f"cặp {r.from_table}/{r.to_table}"),
            r.note or "CẦN XÁC NHẬN",
        ]
        for r in pairs
    ]
    return md_table(NON_KEY_PAIRS_HEADERS, rows)
