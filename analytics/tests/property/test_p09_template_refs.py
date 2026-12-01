"""Property test cho Template_Checker (design Property 9, Req 11.2, 11.6).

Generator riêng của file dựng văn bản M và DAX từng dòng, mỗi dòng gồm vài phần tử:

- tham chiếu thật: M ``Item = "<view>"``/``Schema = "<schema>"``; DAX ``bảng[cột]``, ``'bảng'[cột]``
  và định nghĩa ``MEASURE bảng[tên] = 0`` (bảng/cột lấy từ View_Manifest thật hoặc tên lạ);
- phần tử không phải tham chiếu: lời gọi hàm, ``[measure]`` không có bảng, chuỗi chứa văn bản giống
  tham chiếu, ``Schema = <định danh>``;
- comment chứa tham chiếu: ``//``, ``--`` (chỉ DAX) tới cuối dòng và ``/* ... */`` một hoặc nhiều dòng.

Mô hình kỳ vọng tính từ metadata lúc sinh (dòng, bảng, cột, loại) của các tham chiếu ngoài comment,
không đọc lại văn bản. Văn bản tên lạ không chứa ``*`` (để không đóng ``/* */`` sớm) và không chứa
xuống dòng.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_analytics.template_check import DEFAULT_DAX_FILE, DEFAULT_M_FILE, check_refs, dax_refs, m_refs
from dwh_analytics.view_manifest import load_view_manifest

VM = load_view_manifest()
VIEW_NAMES = VM.names
VIEW_COLUMNS = {v.name: v.column_names for v in VM.views}
ALL_COLUMNS = tuple(sorted({c for cols in VIEW_COLUMNS.values() for c in cols}))
# Tên measure dùng chung cho định nghĩa và tham chiếu để hai bên hay trùng nhau.
MEASURE_NAMES = ("Số lệnh", "KL khớp Mua", "Thị phần thành viên", "a]b", "x")

_ALPHABET = "abcxyzABCXYZ019_ -.,;:'\"[]()/#đĐệơưáẠ"
_DAX_KEYWORDS = frozenset({"MEASURE", "COLUMN"})

unknown_text = st.text(alphabet=_ALPHABET, min_size=1, max_size=12)
unknown_bare_table = st.from_regex(r"[A-Za-z_][A-Za-z0-9_]{0,10}", fullmatch=True).filter(
    lambda s: s not in VIEW_NAMES and s.upper() not in _DAX_KEYWORDS
)


def _bracket(name: str) -> str:
    return "[" + name.replace("]", "]]") + "]"


def _quoted_table(name: str) -> str:
    return "'" + name.replace("'", "''") + "'"


def _string(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


@dataclass(frozen=True)
class Ref:
    """Metadata của một tham chiếu: ``kind`` ∈ {view, schema, column, measure}."""

    table: str
    column: str | None
    kind: str


@dataclass(frozen=True)
class Piece:
    """Một phần tử trên dòng: văn bản và tham chiếu (``None`` khi không phải tham chiếu thật)."""

    text: str
    ref: Ref | None = None


# ---------------------------------------------------------------------------
# DAX
# ---------------------------------------------------------------------------


@st.composite
def dax_ref(draw: st.DrawFn) -> Piece:
    quoted = draw(st.booleans())
    table = draw(st.sampled_from(VIEW_NAMES) | (unknown_text if quoted else unknown_bare_table))
    own = VIEW_COLUMNS.get(table, ALL_COLUMNS)
    column = draw(
        st.sampled_from(own) | st.sampled_from(ALL_COLUMNS) | st.sampled_from(MEASURE_NAMES) | unknown_text
    )
    keyword = draw(st.sampled_from((None, None, None, "MEASURE", "COLUMN", "measure")))
    ref_text = (_quoted_table(table) if quoted else table) + _bracket(column)
    if keyword is None:
        return Piece(ref_text, Ref(table, column, "column"))
    return Piece(f"{keyword} {ref_text} = 0", Ref(table, column, "measure"))


@st.composite
def dax_filler(draw: st.DrawFn) -> Piece:
    choice = draw(st.sampled_from(("call", "measure", "all", "string")))
    if choice == "call":
        return Piece("DIVIDE ( 1, 2 )")
    if choice == "measure":
        return Piece("CALCULATE ( " + _bracket(draw(st.sampled_from(MEASURE_NAMES) | unknown_text)) + " )")
    if choice == "all":
        return Piece("ALL ( " + draw(st.sampled_from(VIEW_NAMES) | unknown_bare_table) + " )")
    return Piece(_string(draw(dax_ref()).text))


@st.composite
def block_comment(draw: st.DrawFn, ref_strategy) -> Piece:
    inner = [draw(ref_strategy).text for _ in range(draw(st.integers(1, 2)))]
    sep = draw(st.sampled_from((" ", "\n")))
    return Piece("/* " + sep.join(inner) + " */")


@st.composite
def dax_line(draw: st.DrawFn) -> list[Piece]:
    pieces = draw(st.lists(dax_ref() | dax_filler() | block_comment(dax_ref()), max_size=3))
    if draw(st.booleans()):
        marker = draw(st.sampled_from(("//", "--")))
        pieces.append(Piece(f"{marker} " + " ".join(draw(dax_ref()).text for _ in range(draw(st.integers(1, 2))))))
    return pieces


# ---------------------------------------------------------------------------
# M
# ---------------------------------------------------------------------------


@st.composite
def m_ref(draw: st.DrawFn) -> Piece:
    if draw(st.booleans()):
        view = draw(st.sampled_from(VIEW_NAMES) | unknown_text)
        return Piece(f"Item = {_string(view)}", Ref(view, None, "view"))
    schema = draw(st.just(VM.schema) | unknown_text)
    return Piece(f"Schema = {_string(schema)}", Ref(schema, None, "schema"))


@st.composite
def m_filler(draw: st.DrawFn) -> Piece:
    choice = draw(st.sampled_from(("source", "schema_ident", "string")))
    if choice == "source":
        return Piece("Source = PostgreSQL.Database ( DwhServer, DwhDatabase )")
    if choice == "schema_ident":
        return Piece("Schema = DwhSchema")
    return Piece(_string(draw(m_ref()).text))


@st.composite
def m_line(draw: st.DrawFn) -> list[Piece]:
    pieces = draw(st.lists(m_ref() | m_filler() | block_comment(m_ref()), max_size=3))
    if pieces and draw(st.booleans()):
        pieces = [Piece("Nav = Source{[ " + pieces[0].text, pieces[0].ref), *pieces[1:]]
        pieces[-1] = Piece(pieces[-1].text + " ]}[Data]", pieces[-1].ref)
    if draw(st.booleans()):
        pieces.append(Piece("// " + " ".join(draw(m_ref()).text for _ in range(draw(st.integers(1, 2))))))
    return pieces


# ---------------------------------------------------------------------------
# Dựng văn bản và mô hình
# ---------------------------------------------------------------------------


def render(lines: list[list[Piece]], sep: str) -> tuple[str, list[tuple[int, Ref]]]:
    """Ghép dòng thành văn bản; trả (văn bản, [(dòng, tham chiếu) của mọi tham chiếu ngoài comment])."""
    text = ""
    refs: list[tuple[int, Ref]] = []
    for pieces in lines:
        for i, piece in enumerate(pieces):
            if i:
                text += sep
            if piece.ref is not None:
                # Với ``Nav = Source{[ Item = ...``, tham chiếu nằm cùng dòng với đầu phần tử.
                refs.append((text.count("\n") + 1, piece.ref))
            text += piece.text
        text += "\n"
    return text, refs


def expected_findings(m: list[tuple[int, Ref]], dax: list[tuple[int, Ref]]) -> list[tuple[str, int, str, str]]:
    """(file, dòng, mã, chuỗi phải có trong detail) cho mỗi tham chiếu không có trong manifest."""
    defined = {(r.table, r.column) for _, r in dax if r.kind == "measure"}
    out: list[tuple[str, int, str, str]] = []
    for file, refs in ((DEFAULT_M_FILE, m), (DEFAULT_DAX_FILE, dax)):
        for line, r in refs:
            if r.kind == "schema":
                if r.table != VM.schema:
                    out.append((file, line, "TPL_SCHEMA", repr(r.table)))
            elif r.table not in VIEW_COLUMNS:
                out.append((file, line, "TPL_UNKNOWN_VIEW", repr(r.table)))
            elif r.kind == "column" and r.column not in VIEW_COLUMNS[r.table] and (r.table, r.column) not in defined:
                out.append((file, line, "TPL_UNKNOWN_COLUMN", f"{r.table}[{r.column}]"))
    return out


# Feature: dwh-phase4-analytics, Property 9: Kiểm tham chiếu của mẫu Power BI
@settings(max_examples=100, deadline=None)
@given(
    st.lists(m_line(), min_size=1, max_size=8),
    st.lists(dax_line(), min_size=1, max_size=8),
)
def test_check_refs_reports_exactly_unknown_refs_outside_comments(m_lines, dax_lines) -> None:
    """**Validates: Requirements 11.2, 11.6**"""
    m_text, m_expected = render(m_lines, ", ")
    dax_text, dax_expected = render(dax_lines, " + ")

    found_m = m_refs(m_text)
    found_dax = dax_refs(dax_text)

    # Tham chiếu được nhận đúng là các tham chiếu ngoài comment và chuỗi, đúng dòng và loại.
    assert sorted((r.line, r.table, r.column, r.effective_kind) for r in found_m) == sorted(
        (line, r.table, r.column, r.kind) for line, r in m_expected
    )
    assert sorted((r.line, r.table, r.column, r.effective_kind) for r in found_dax) == sorted(
        (line, r.table, r.column, r.kind) for line, r in dax_expected
    )
    assert all(r.file == DEFAULT_M_FILE for r in found_m)
    assert all(r.file == DEFAULT_DAX_FILE for r in found_dax)

    findings = check_refs(found_m + found_dax, VM)
    expected = expected_findings(m_expected, dax_expected)

    # Mỗi tham chiếu không có trong manifest đúng một finding, đúng file, dòng và mã.
    assert Counter((f.file, f.line, f.code) for f in findings) == Counter(e[:3] for e in expected)
    for file, line, code, needle in expected:
        assert any(
            f.file == file and f.line == line and f.code == code and needle in f.detail for f in findings
        ), (file, line, code, needle, findings)

    # Hàm thuần: gọi lại cho cùng kết quả.
    assert check_refs(found_m + found_dax, VM) == findings
