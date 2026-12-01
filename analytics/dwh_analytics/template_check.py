"""Template_Checker: kiểm tĩnh Power_BI_Template (M) và DAX_Measures (Req 11.1, 11.2, 11.6).

Mọi hàm thuần, không làm I/O. Một bộ tách token nhỏ cho mỗi ngôn ngữ bỏ qua comment và tách chuỗi,
nên tham chiếu nằm trong comment hay trong chuỗi DAX không bị tính:

- M: comment ``//`` tới cuối dòng và ``/* ... */``; chuỗi ``"..."`` (``""`` là dấu nháy kép);
  định danh có dấu chấm (``PostgreSQL.Database``) và định danh trích dẫn ``#"..."``.
- DAX: comment ``//``, ``--`` tới cuối dòng và ``/* ... */``; chuỗi ``"..."``; tên bảng trích dẫn
  ``'...'`` (``''`` là dấu nháy đơn); tên cột hay measure ``[...]`` (``]]`` là dấu ngoặc vuông đóng).

Tham chiếu được nhận:

- M: ``Item = "<view>"`` (kind ``view``) và ``Schema = "<schema>"`` (kind ``schema``).
- DAX: ``<bảng>[<cột>]`` và ``'<bảng>'[<cột>]`` viết liền (kind ``column``); sau từ khóa
  ``MEASURE``/``COLUMN`` là định nghĩa (kind ``measure``), chỉ kiểm bảng chứa. ``[<measure>]``
  không có bảng không phải tham chiếu cột nên không bị kiểm.

Finding chỉ gồm file, dòng, mã và tên view/cột/tham số; không bao giờ chứa giá trị mặc định của
tham số (có thể là host).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from .view_manifest import ViewManifest

__all__ = [
    "PARAMETERS",
    "TemplateFinding",
    "TemplateRef",
    "check_parameters",
    "check_queries",
    "check_refs",
    "check_templates",
    "dax_refs",
    "m_refs",
]

#: Tham số bắt buộc của Power_BI_Template (Req 11.1).
PARAMETERS: tuple[str, ...] = ("DwhServer", "DwhDatabase")

DEFAULT_M_FILE = "analytics/powerbi/connection_template.pq"
DEFAULT_DAX_FILE = "analytics/powerbi/measures.dax"

_DAX_DEFINE_KEYWORDS = frozenset({"MEASURE", "COLUMN"})


@dataclass(frozen=True)
class TemplateRef:
    """Một tham chiếu trong mẫu Power BI.

    ``kind``: ``view`` (``Item`` của M), ``schema`` (``Schema`` của M; ``table`` là tên schema),
    ``column`` (``bảng[cột]`` của DAX) hoặc ``measure`` (định nghĩa ``MEASURE bảng[tên]``). Khi để
    trống, ``column`` khác ``None`` nghĩa là ``column``, ngược lại là ``view``.
    """

    file: str
    line: int
    table: str
    column: str | None = None
    kind: str = ""

    @property
    def effective_kind(self) -> str:
        if self.kind:
            return self.kind
        return "column" if self.column is not None else "view"


@dataclass(frozen=True)
class TemplateFinding:
    """Vi phạm của mẫu Power BI. ``line`` = 0 nghĩa là vi phạm mức file (ví dụ thiếu tham số)."""

    file: str
    line: int
    code: str
    detail: str

    def __str__(self) -> str:
        return f"{self.file}:{self.line}:{self.code}: {self.detail}"


# ---------------------------------------------------------------------------
# Tách token
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Tok:
    kind: str  # ident | string | quoted | bracket | punct
    value: str
    line: int
    start: int
    end: int


def _read_delimited(text: str, i: int, close: str) -> tuple[str, int]:
    """Đọc từ ``i`` (ngay sau ký tự mở) tới ký tự ``close``; ``close`` lặp đôi là ký tự thường.

    Trả (giá trị đã giải mã, vị trí ngay sau ký tự đóng). Không đóng thì đọc tới cuối văn bản.
    """
    n = len(text)
    out: list[str] = []
    while i < n:
        c = text[i]
        if c == close:
            if i + 1 < n and text[i + 1] == close:
                out.append(close)
                i += 2
                continue
            return "".join(out), i + 1
        out.append(c)
        i += 1
    return "".join(out), n


def _is_ident_start(c: str) -> bool:
    return c == "_" or c.isalpha()


def _is_ident_char(c: str) -> bool:
    return c == "_" or c.isalnum()


def _tokenize(text: str, dialect: str) -> list[_Tok]:
    """Tách token M (``dialect="m"``) hoặc DAX (``dialect="dax"``), bỏ khoảng trắng và comment."""
    toks: list[_Tok] = []
    n = len(text)
    i = 0
    line = 1
    while i < n:
        c = text[i]
        if c == "\n":
            line += 1
            i += 1
            continue
        if c.isspace():
            i += 1
            continue
        if text.startswith("//", i) or (dialect == "dax" and text.startswith("--", i)):
            j = text.find("\n", i)
            i = n if j < 0 else j
            continue
        if text.startswith("/*", i):
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            line += text.count("\n", i, j)
            i = j
            continue
        start, start_line = i, line
        if c == '"':
            value, j = _read_delimited(text, i + 1, '"')
            kind = "string"
        elif dialect == "m" and text.startswith('#"', i):
            value, j = _read_delimited(text, i + 2, '"')
            kind = "ident"
        elif dialect == "dax" and c == "'":
            value, j = _read_delimited(text, i + 1, "'")
            kind = "quoted"
        elif dialect == "dax" and c == "[":
            value, j = _read_delimited(text, i + 1, "]")
            kind = "bracket"
        elif _is_ident_start(c):
            j = i + 1
            while j < n:
                if _is_ident_char(text[j]):
                    j += 1
                elif dialect == "m" and text[j] == "." and j + 1 < n and _is_ident_start(text[j + 1]):
                    j += 1
                else:
                    break
            value = text[i:j]
            kind = "ident"
        elif c.isdigit():
            j = i + 1
            while j < n and (text[j].isalnum() or text[j] in "._"):
                j += 1
            value = text[i:j]
            kind = "number"
        else:
            value, j, kind = c, i + 1, "punct"
        line += text.count("\n", start, j)
        toks.append(_Tok(kind, value, start_line, start, j))
        i = j
    return toks


# ---------------------------------------------------------------------------
# Tìm tham chiếu
# ---------------------------------------------------------------------------


def m_refs(text: str, file: str = DEFAULT_M_FILE) -> list[TemplateRef]:
    """Tham chiếu ``Item = "<view>"`` và ``Schema = "<schema>"`` ngoài comment của văn bản M."""
    toks = _tokenize(text, "m")
    refs: list[TemplateRef] = []
    for k in range(len(toks) - 2):
        key, eq, val = toks[k], toks[k + 1], toks[k + 2]
        if key.kind != "ident" or key.value not in ("Item", "Schema"):
            continue
        if eq.kind != "punct" or eq.value != "=" or val.kind != "string":
            continue
        kind = "view" if key.value == "Item" else "schema"
        refs.append(TemplateRef(file=file, line=key.line, table=val.value, column=None, kind=kind))
    return refs


def dax_refs(text: str, file: str = DEFAULT_DAX_FILE) -> list[TemplateRef]:
    """Tham chiếu ``bảng[cột]`` và ``'bảng'[cột]`` (viết liền) ngoài comment và chuỗi của DAX."""
    toks = _tokenize(text, "dax")
    refs: list[TemplateRef] = []
    for k in range(len(toks) - 1):
        tab, col = toks[k], toks[k + 1]
        if tab.kind not in ("ident", "quoted") or col.kind != "bracket" or col.start != tab.end:
            continue
        prev = toks[k - 1] if k > 0 else None
        is_def = prev is not None and prev.kind == "ident" and prev.value.upper() in _DAX_DEFINE_KEYWORDS
        refs.append(
            TemplateRef(
                file=file,
                line=tab.line,
                table=tab.value,
                column=col.value,
                kind="measure" if is_def else "column",
            )
        )
    return refs


# ---------------------------------------------------------------------------
# Kiểm
# ---------------------------------------------------------------------------


def check_refs(refs: Iterable[TemplateRef], vm: ViewManifest) -> list[TemplateFinding]:
    """Một finding cho mỗi tham chiếu không có trong View_Manifest.

    - ``schema`` khác schema của manifest → ``TPL_SCHEMA``.
    - ``view``/``column``/``measure`` có bảng không phải view của manifest → ``TPL_UNKNOWN_VIEW``.
    - ``column`` có cột không thuộc view và không phải measure/cột được định nghĩa trên cùng bảng
      trong cùng tập tham chiếu → ``TPL_UNKNOWN_COLUMN``.
    """
    refs = list(refs)
    columns = {v.name: frozenset(v.column_names) for v in vm.views}
    defined = {(r.table, r.column) for r in refs if r.effective_kind == "measure"}
    findings: list[TemplateFinding] = []
    for r in refs:
        kind = r.effective_kind
        if kind == "schema":
            if r.table != vm.schema:
                findings.append(TemplateFinding(r.file, r.line, "TPL_SCHEMA", f"schema {r.table!r} khác {vm.schema!r}"))
            continue
        if r.table not in columns:
            findings.append(TemplateFinding(r.file, r.line, "TPL_UNKNOWN_VIEW", f"view {r.table!r} không có trong View_Manifest"))
            continue
        if kind == "column" and r.column not in columns[r.table] and (r.table, r.column) not in defined:
            findings.append(
                TemplateFinding(r.file, r.line, "TPL_UNKNOWN_COLUMN", f"cột {r.table}[{r.column}] không có trong View_Manifest")
            )
    return findings


def _record_has_parameter_flag(toks: Sequence[_Tok], k: int) -> bool:
    """``toks[k]`` là ``[`` mở record ``meta``; record có ``IsParameterQuery = true`` ở mức ngoài cùng."""
    depth = 0
    j = k
    while j < len(toks):
        t = toks[j]
        if t.kind == "punct" and t.value in "[{(":
            depth += 1
        elif t.kind == "punct" and t.value in "]})":
            depth -= 1
            if depth == 0:
                return False
        elif (
            depth == 1
            and t.kind == "ident"
            and t.value == "IsParameterQuery"
            and j + 2 < len(toks)
            and toks[j + 1].kind == "punct"
            and toks[j + 1].value == "="
            and toks[j + 2].kind == "ident"
            and toks[j + 2].value == "true"
        ):
            return True
        j += 1
    return False


def check_parameters(m_text: str, file: str = DEFAULT_M_FILE) -> list[TemplateFinding]:
    """Kiểm khai báo tham số ``DwhServer`` và ``DwhDatabase`` của Power_BI_Template (Req 11.1).

    Khai báo hợp lệ có dạng ``<Tên> = "" meta [IsParameterQuery = true, ...]`` (giá trị mặc định
    rỗng hoặc ``null``). Mã finding:

    - ``TPL_PARAM_MISSING`` (dòng 0): không có khai báo ``<Tên> = ...`` ngoài comment.
    - ``TPL_PARAM_DEFAULT``: giá trị mặc định không phải ``""`` hay ``null`` (không in giá trị).
    - ``TPL_PARAM_META``: thiếu ``meta [IsParameterQuery = true]``.
    """
    toks = _tokenize(m_text, "m")
    findings: list[TemplateFinding] = []
    for name in PARAMETERS:
        decls = [
            k
            for k in range(len(toks) - 1)
            if toks[k].kind == "ident"
            and toks[k].value == name
            and toks[k + 1].kind == "punct"
            and toks[k + 1].value == "="
            and not (k + 2 < len(toks) and toks[k + 2].kind == "punct" and toks[k + 2].value in "=>")
        ]
        if not decls:
            findings.append(TemplateFinding(file, 0, "TPL_PARAM_MISSING", f"thiếu khai báo tham số {name}"))
            continue
        for k in decls:
            line = toks[k].line
            val = toks[k + 2] if k + 2 < len(toks) else None
            empty = val is not None and (
                (val.kind == "string" and val.value == "") or (val.kind == "ident" and val.value == "null")
            )
            if not empty:
                findings.append(
                    TemplateFinding(file, line, "TPL_PARAM_DEFAULT", f"tham số {name} phải có giá trị mặc định rỗng")
                )
                continue
            meta_ok = (
                k + 4 < len(toks)
                and toks[k + 3].kind == "ident"
                and toks[k + 3].value == "meta"
                and toks[k + 4].kind == "punct"
                and toks[k + 4].value == "["
                and _record_has_parameter_flag(toks, k + 4)
            )
            if not meta_ok:
                findings.append(
                    TemplateFinding(file, line, "TPL_PARAM_META", f"tham số {name} thiếu meta [IsParameterQuery = true]")
                )
    return findings


def check_queries(m_text: str, vm: ViewManifest, file: str = DEFAULT_M_FILE) -> list[TemplateFinding]:
    """Power_BI_Template có ``PostgreSQL.Database`` và một ``Item`` cho mỗi view của manifest (Req 11.1).

    ``TPL_NO_SOURCE`` (dòng 0) khi không gọi ``PostgreSQL.Database``; ``TPL_MISSING_QUERY`` (dòng 0)
    cho mỗi view của manifest không có ``Item = "<view>"``.
    """
    toks = _tokenize(m_text, "m")
    findings: list[TemplateFinding] = []
    if not any(t.kind == "ident" and t.value == "PostgreSQL.Database" for t in toks):
        findings.append(TemplateFinding(file, 0, "TPL_NO_SOURCE", "không có lời gọi PostgreSQL.Database"))
    items = {r.table for r in m_refs(m_text, file) if r.kind == "view"}
    for name in vm.names:
        if name not in items:
            findings.append(TemplateFinding(file, 0, "TPL_MISSING_QUERY", f"không có truy vấn cho view {name!r}"))
    return findings


def check_templates(
    m_text: str,
    dax_text: str,
    vm: ViewManifest,
    *,
    m_file: str = DEFAULT_M_FILE,
    dax_file: str = DEFAULT_DAX_FILE,
) -> list[TemplateFinding]:
    """Mọi finding của Power_BI_Template và DAX_Measures, sắp theo (file, dòng, mã)."""
    findings = (
        check_parameters(m_text, m_file)
        + check_queries(m_text, vm, m_file)
        + check_refs(m_refs(m_text, m_file) + dax_refs(dax_text, dax_file), vm)
    )
    return sorted(findings, key=lambda f: (f.file, f.line, f.code, f.detail))
