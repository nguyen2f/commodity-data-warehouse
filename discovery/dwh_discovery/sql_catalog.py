"""Catalog truy vấn đọc từ ``discovery/sql/Qxx_*.sql`` (Req 3.3, 3.4; design component 5).

- Mỗi file có header ``-- qid: <stem>`` và ``-- purpose: ...``; qid là tên file không đuôi
  (ví dụ ``Q00_session_checks``). File được nạp **lúc chạy**, không nhúng SQL trong mã nguồn.
- ``statements(qid)`` trả các câu lệnh của qid (đã bỏ comment, không có ``;`` cuối).
  ``Q00_session_checks`` có nhiều câu ``SHOW``; các qid khác có đúng một câu.
- Placeholder ``{name}``: identifier (``IDENT_PLACEHOLDERS``, ghép bằng ``sql.Identifier``)
  hoặc fragment (``FRAGMENT_PLACEHOLDERS``). Bind param ``%(name)s`` do driver ghép.
- Fragment chỉ được dựng từ hằng/template cố định trong module này:
  ``{sample}`` ∈ ``SAMPLE_FRAGMENTS``; ``{exprs}`` là ``ExprList`` do ``build_exprs`` dựng
  (tối đa ``MAX_EXPRS_PER_STATEMENT`` biểu thức, alias ``e<n>``); ``{cols}`` là ``ColumnList``
  do ``column_list`` dựng.
- ``render_preview`` dựng chuỗi SQL cuối cùng **không cần kết nối** theo đúng quy tắc quote
  của psycopg2/PostgreSQL (``standard_conforming_strings = on``), dùng cho test guard.
  Runtime vẫn dùng ``cursor.mogrify`` (xem ``connection.ReadOnlySession.query``).

Module không mở kết nối; chỉ dùng ``psycopg2.sql`` để dựng ``Composable``.
"""

from __future__ import annotations

import math
import re
import string
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from psycopg2 import sql

__all__ = [
    "ALLOWED_SQL_LITERALS",
    "FRAGMENT_PLACEHOLDERS",
    "IDENT_PLACEHOLDERS",
    "MAX_EXPRS_PER_STATEMENT",
    "SAMPLE_FRAGMENTS",
    "SAMPLE_NONE",
    "SAMPLE_SYSTEM",
    "SQL_DIR",
    "CatalogEntry",
    "CatalogError",
    "ColumnList",
    "Expr",
    "ExprBatch",
    "ExprKind",
    "ExprList",
    "build_exprs",
    "chunk_exprs",
    "column_list",
    "distinct_count",
    "distinct_tuple_count",
    "entry",
    "escape_percent_in_identifiers",
    "load_catalog",
    "max_text",
    "min_text",
    "non_null_count",
    "null_rows",
    "placeholders_of",
    "bind_params_of",
    "preview",
    "qids",
    "quote_ident",
    "quote_literal",
    "render_composable",
    "render_preview",
    "split_statements",
    "statements",
    "validate_call",
]

SQL_DIR: Path = Path(__file__).resolve().parent.parent / "sql"

MAX_EXPRS_PER_STATEMENT = 25

# String literal được phép xuất hiện trong file SQL (Req 3.5; lint ở task 7.4).
ALLOWED_SQL_LITERALS: frozenset[str] = frozenset(
    {"r", "p", "v", "m", "f", "S", "a", "i", "c", "u", "pg_catalog.pg_class"}
)

IDENT_PLACEHOLDERS: frozenset[str] = frozenset({
    "schema", "table", "col",
    "cschema", "ctable", "ccol", "pschema", "ptable", "pcol",
    "allcode_table", "cdtype", "cdname", "cdval",
})
FRAGMENT_PLACEHOLDERS: frozenset[str] = frozenset({"exprs", "sample", "cols"})

SAMPLE_NONE = sql.SQL("")
SAMPLE_SYSTEM = sql.SQL("TABLESAMPLE SYSTEM (1)")
SAMPLE_FRAGMENTS: tuple[sql.SQL, sql.SQL] = (SAMPLE_NONE, SAMPLE_SYSTEM)

_BIND_RE = re.compile(r"%\((\w+)\)s")
_PERCENT_RE = re.compile(r"%(?:\((\w+)\)s|%|.?)", re.DOTALL)
_HEADER_RE = re.compile(r"^--\s*(qid|purpose)\s*:\s*(.*?)\s*$")


class CatalogError(ValueError):
    """File catalog sai cấu trúc hoặc lời gọi không khớp placeholder của câu lệnh."""


# ---------------------------------------------------------------------------
# Nạp file
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CatalogEntry:
    qid: str
    purpose: str
    path: Path
    statements: tuple[str, ...]
    placeholders: frozenset[str]
    bind_params: frozenset[str]


def split_statements(text: str) -> list[str]:
    """Tách văn bản SQL thành câu lệnh theo ``;`` ngoài string/quoted identifier/comment.

    Comment ``--`` và ``/* */`` (lồng nhau) bị bỏ; câu rỗng bị bỏ; kết quả không có ``;``.
    String/comment/identifier không đóng raise ``CatalogError``.
    """
    out: list[str] = []
    buf: list[str] = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if text.startswith("--", i):
            while i < n and text[i] not in "\r\n":
                i += 1
            continue
        if text.startswith("/*", i):
            depth = 0
            start = i
            while i < n:
                if text.startswith("/*", i):
                    depth += 1
                    i += 2
                elif text.startswith("*/", i):
                    depth -= 1
                    i += 2
                    if depth == 0:
                        break
                else:
                    i += 1
            if depth != 0:
                raise CatalogError(f"comment không đóng tại vị trí {start}")
            buf.append(" ")
            continue
        if c in "'\"":
            j = i + 1
            while True:
                if j >= n:
                    raise CatalogError(f"chuỗi {c} không đóng tại vị trí {i}")
                if text[j] == c:
                    if j + 1 < n and text[j + 1] == c:
                        j += 2
                        continue
                    break
                j += 1
            buf.append(text[i:j + 1])
            i = j + 1
            continue
        if c == ";":
            stmt = "".join(buf).strip()
            if stmt:
                out.append(stmt)
            buf = []
            i += 1
            continue
        buf.append(c)
        i += 1
    stmt = "".join(buf).strip()
    if stmt:
        out.append(stmt)
    return out


def placeholders_of(text: str) -> frozenset[str]:
    """Tên placeholder ``{name}`` trong câu lệnh; từ chối ``{}``, ``{0}``, format spec, conversion."""
    names: set[str] = set()
    try:
        parsed = list(string.Formatter().parse(text))
    except ValueError as exc:
        raise CatalogError(f"placeholder không hợp lệ: {exc}") from None
    for _literal, field, spec, conv in parsed:
        if field is None:
            continue
        if not field or field.isdigit() or not field.isidentifier():
            raise CatalogError(f"placeholder phải là tên: {{{field}}}")
        if spec or conv:
            raise CatalogError(f"placeholder {{{field}}} không được có format spec/conversion")
        names.add(field)
    return frozenset(names)


def bind_params_of(text: str) -> frozenset[str]:
    """Tên bind param ``%(name)s``; ký tự ``%`` khác (trừ ``%%``) raise ``CatalogError``."""
    names: set[str] = set()
    for m in _PERCENT_RE.finditer(text):
        if m.group(1):
            names.add(m.group(1))
        elif m.group(0) != "%%":
            raise CatalogError("ký tự % chỉ được dùng cho bind param %(name)s")
    return frozenset(names)


def _parse_file(path: Path) -> CatalogEntry:
    text = path.read_text(encoding="utf-8")
    header: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if not stripped.startswith("--"):
            break
        m = _HEADER_RE.match(stripped)
        if m and m.group(1) not in header:
            header[m.group(1)] = m.group(2)
    qid = path.stem
    if header.get("qid") != qid:
        raise CatalogError(f"{path.name}: header '-- qid:' phải bằng '{qid}'")
    if not header.get("purpose"):
        raise CatalogError(f"{path.name}: thiếu header '-- purpose:'")
    stmts = tuple(split_statements(text))
    if not stmts:
        raise CatalogError(f"{path.name}: không có câu lệnh")
    placeholders: set[str] = set()
    binds: set[str] = set()
    for s in stmts:
        placeholders |= placeholders_of(s)
        binds |= bind_params_of(s)
    unknown = placeholders - IDENT_PLACEHOLDERS - FRAGMENT_PLACEHOLDERS
    if unknown:
        raise CatalogError(f"{path.name}: placeholder không được phép: {sorted(unknown)}")
    return CatalogEntry(qid, header["purpose"], path, stmts, frozenset(placeholders), frozenset(binds))


@lru_cache(maxsize=8)
def _load_dir(directory: str) -> dict[str, CatalogEntry]:
    root = Path(directory)
    if not root.is_dir():
        raise CatalogError(f"không tìm thấy thư mục SQL catalog: {root.name}")
    entries: dict[str, CatalogEntry] = {}
    for path in sorted(root.glob("Q*.sql")):
        e = _parse_file(path)
        entries[e.qid] = e
    return entries


def load_catalog(directory: Path | str | None = None) -> dict[str, CatalogEntry]:
    """Nạp mọi ``Q*.sql`` trong ``directory`` (mặc định ``discovery/sql``); có cache theo thư mục."""
    root = Path(directory) if directory is not None else SQL_DIR
    return dict(_load_dir(str(root.resolve())))


def qids(directory: Path | str | None = None) -> list[str]:
    return sorted(load_catalog(directory))


def entry(qid: str, directory: Path | str | None = None) -> CatalogEntry:
    catalog = load_catalog(directory)
    if qid not in catalog:
        raise KeyError(f"qid không có trong catalog: {qid}")
    return catalog[qid]


def statements(qid: str, directory: Path | str | None = None) -> list[str]:
    """API cho ``connection.default_sql_source``: các câu lệnh (chưa ghép) của ``qid``."""
    return list(entry(qid, directory).statements)


# ---------------------------------------------------------------------------
# Template biểu thức cố định cho {exprs} (Q11, Q12) và danh sách cột cho {cols} (Q18)
# ---------------------------------------------------------------------------

ExprKind = Literal["NON_NULL_COUNT", "DISTINCT_COUNT", "MIN_TEXT", "MAX_TEXT", "NULL_ROWS", "DISTINCT_TUPLE"]

_ARITY: dict[str, tuple[int, int]] = {
    "NON_NULL_COUNT": (1, 1),
    "DISTINCT_COUNT": (1, 1),
    "MIN_TEXT": (1, 1),
    "MAX_TEXT": (1, 1),
    "NULL_ROWS": (1, 3),
    "DISTINCT_TUPLE": (2, 3),
}


def _check_name(name: Any) -> str:
    if not isinstance(name, str) or not name or "\x00" in name:
        raise ValueError("tên cột phải là chuỗi không rỗng, không chứa NUL")
    return name


@dataclass(frozen=True)
class Expr:
    """Một biểu thức dựng từ template cố định; ``columns`` là tên cột (chưa quote)."""

    kind: ExprKind
    columns: tuple[str, ...]

    def __post_init__(self) -> None:
        if self.kind not in _ARITY:
            raise ValueError(f"loại biểu thức không hỗ trợ: {self.kind}")
        lo, hi = _ARITY[self.kind]
        if not lo <= len(self.columns) <= hi:
            raise ValueError(f"{self.kind} cần {lo}..{hi} cột, nhận {len(self.columns)}")
        for c in self.columns:
            _check_name(c)

    def composable(self, alias: str) -> sql.Composed:
        cols = [sql.Identifier(c) for c in self.columns]
        a = sql.Identifier(alias)
        if self.kind == "NON_NULL_COUNT":
            return sql.SQL("count({c}) AS {a}").format(c=cols[0], a=a)
        if self.kind == "DISTINCT_COUNT":
            return sql.SQL("count(DISTINCT {c}) AS {a}").format(c=cols[0], a=a)
        if self.kind == "MIN_TEXT":
            return sql.SQL("min({c})::text AS {a}").format(c=cols[0], a=a)
        if self.kind == "MAX_TEXT":
            return sql.SQL("max({c})::text AS {a}").format(c=cols[0], a=a)
        if self.kind == "NULL_ROWS":
            cond = sql.SQL(" OR ").join(sql.SQL("{c} IS NULL").format(c=c) for c in cols)
            return sql.SQL("count(*) FILTER (WHERE {cond}) AS {a}").format(cond=cond, a=a)
        # DISTINCT_TUPLE
        tup = sql.SQL(", ").join(cols)
        cond = sql.SQL(" AND ").join(sql.SQL("{c} IS NOT NULL").format(c=c) for c in cols)
        return sql.SQL("count(DISTINCT ({tup})) FILTER (WHERE {cond}) AS {a}").format(
            tup=tup, cond=cond, a=a
        )


def non_null_count(col: str) -> Expr:
    return Expr("NON_NULL_COUNT", (col,))


def distinct_count(col: str) -> Expr:
    return Expr("DISTINCT_COUNT", (col,))


def min_text(col: str) -> Expr:
    return Expr("MIN_TEXT", (col,))


def max_text(col: str) -> Expr:
    return Expr("MAX_TEXT", (col,))


def null_rows(*cols: str) -> Expr:
    return Expr("NULL_ROWS", tuple(cols))


def distinct_tuple_count(*cols: str) -> Expr:
    return Expr("DISTINCT_TUPLE", tuple(cols))


class ExprList(sql.Composed):
    """Fragment ``{exprs}``: chỉ do ``build_exprs`` tạo."""


class ColumnList(sql.Composed):
    """Fragment ``{cols}``: danh sách ``sql.Identifier`` ngăn cách bằng ``, `` do ``column_list`` tạo."""


@dataclass(frozen=True)
class ExprBatch:
    fragment: ExprList
    aliases: tuple[str, ...]
    exprs: tuple[Expr, ...]

    def values(self, row: Mapping[str, Any]) -> list[tuple[Expr, Any]]:
        """Ghép giá trị của ``row`` (theo alias) với biểu thức tương ứng."""
        return [(e, row.get(a)) for a, e in zip(self.aliases, self.exprs)]


def build_exprs(exprs: Sequence[Expr]) -> ExprBatch:
    """Dựng fragment ``{exprs}`` với alias ``e1..eN``; 1 ≤ N ≤ ``MAX_EXPRS_PER_STATEMENT``."""
    items = tuple(exprs)
    if not items:
        raise ValueError("cần ít nhất một biểu thức")
    if len(items) > MAX_EXPRS_PER_STATEMENT:
        raise ValueError(f"tối đa {MAX_EXPRS_PER_STATEMENT} biểu thức mỗi câu lệnh, nhận {len(items)}")
    for e in items:
        if not isinstance(e, Expr):
            raise TypeError("phần tử phải là Expr dựng từ template cố định")
    aliases = tuple(f"e{i}" for i in range(1, len(items) + 1))
    seq: list[sql.Composable] = []
    for i, (e, a) in enumerate(zip(items, aliases)):
        if i:
            seq.append(sql.SQL(", "))
        seq.append(e.composable(a))
    return ExprBatch(ExprList(seq), aliases, items)


def chunk_exprs(exprs: Sequence[Expr], limit: int = MAX_EXPRS_PER_STATEMENT) -> list[list[Expr]]:
    """Chia danh sách biểu thức thành các nhóm ≤ ``limit`` (giữ thứ tự)."""
    if not 1 <= limit <= MAX_EXPRS_PER_STATEMENT:
        raise ValueError(f"limit phải trong 1..{MAX_EXPRS_PER_STATEMENT}")
    items = list(exprs)
    return [items[i:i + limit] for i in range(0, len(items), limit)]


def column_list(names: Sequence[str]) -> ColumnList:
    """Fragment ``{cols}`` cho Q18; caller chỉ truyền cột đã xác nhận qua Q16."""
    cols = [_check_name(n) for n in names]
    if not cols:
        raise ValueError("cần ít nhất một cột")
    seq: list[sql.Composable] = []
    for i, c in enumerate(cols):
        if i:
            seq.append(sql.SQL(", "))
        seq.append(sql.Identifier(c))
    return ColumnList(seq)


# ---------------------------------------------------------------------------
# Kiểm tra lời gọi
# ---------------------------------------------------------------------------


def _check_fragment(name: str, value: Any) -> None:
    if name == "sample":
        if not any(value == s for s in SAMPLE_FRAGMENTS) or type(value) is not sql.SQL:
            raise CatalogError("{sample} chỉ nhận SAMPLE_NONE hoặc SAMPLE_SYSTEM")
    elif name == "exprs":
        if not isinstance(value, ExprList):
            raise CatalogError("{exprs} phải do build_exprs dựng")
        n_exprs = sum(1 for part in value.seq if not (type(part) is sql.SQL and part.string == ", "))
        if not 1 <= n_exprs <= MAX_EXPRS_PER_STATEMENT:
            raise CatalogError(f"{{exprs}} vượt giới hạn {MAX_EXPRS_PER_STATEMENT} biểu thức")
    elif name == "cols":
        if not isinstance(value, ColumnList):
            raise CatalogError("{cols} phải do column_list dựng")
    else:  # pragma: no cover - đã lọc theo FRAGMENT_PLACEHOLDERS
        raise CatalogError(f"fragment không được phép: {name}")
    _reject_unsafe_parts(value)


def _reject_unsafe_parts(value: sql.Composable) -> None:
    if isinstance(value, sql.Composed):
        for part in value.seq:
            _reject_unsafe_parts(part)
    elif not isinstance(value, (sql.SQL, sql.Identifier)):
        raise CatalogError("fragment chỉ được chứa sql.SQL và sql.Identifier")


def validate_call(
    text: str,
    params: Mapping[str, Any] | None = None,
    idents: Mapping[str, Any] | None = None,
    fragments: Mapping[str, Any] | None = None,
) -> None:
    """Kiểm tra lời gọi khớp placeholder/bind param của câu lệnh ``text`` (raise ``CatalogError``).

    - Mọi placeholder phải được cung cấp đúng loại (identifier hoặc fragment), không thừa.
    - Fragment đúng loại cố định (``_check_fragment``).
    - Câu có bind param thì ``params`` phải có đủ tên; câu không có bind param thì ``params`` rỗng.
    """
    idents = dict(idents or {})
    fragments = dict(fragments or {})
    params = dict(params or {})
    needed = placeholders_of(text)
    binds = bind_params_of(text)
    bad_ident = set(idents) - IDENT_PLACEHOLDERS
    bad_frag = set(fragments) - FRAGMENT_PLACEHOLDERS
    if bad_ident or bad_frag:
        raise CatalogError(f"placeholder sai loại: {sorted(bad_ident | bad_frag)}")
    provided = set(idents) | set(fragments)
    if set(idents) & set(fragments):
        raise CatalogError("placeholder trùng giữa idents và fragments")
    missing = needed - provided
    extra = provided - needed
    if missing or extra:
        raise CatalogError(f"placeholder không khớp: thiếu {sorted(missing)}, thừa {sorted(extra)}")
    for k, v in fragments.items():
        _check_fragment(k, v)
    missing_binds = binds - set(params)
    if missing_binds:
        raise CatalogError(f"thiếu bind param: {sorted(missing_binds)}")
    if params and not binds:
        raise CatalogError("câu lệnh không có bind param nhưng params không rỗng")


# ---------------------------------------------------------------------------
# Quote thuần Python (khớp psycopg2 với standard_conforming_strings = on)
# ---------------------------------------------------------------------------


def quote_ident(*parts: str) -> str:
    """Quote identifier như ``PQescapeIdentifier``: luôn bao ``"``, ``"`` → ``""``; nối bằng ``.``."""
    if not parts:
        raise ValueError("cần ít nhất một phần identifier")
    out = []
    for p in parts:
        _check_name(p)
        out.append('"' + p.replace('"', '""') + '"')
    return ".".join(out)


def quote_literal(value: Any) -> str:
    """Quote giá trị bind param như adapter mặc định của psycopg2.

    ``None`` → ``NULL``; ``bool`` → ``true``/``false``; số âm có khoảng trắng đứng trước;
    ``NaN``/``Infinity`` → ``'NaN'::float``...; ``str`` → ``'...'`` (``'`` → ``''``, không
    escape ``\\`` vì ``standard_conforming_strings = on``); ``list`` → ``ARRAY[...]``,
    list rỗng → ``'{}'``.
    """
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return f" {value}" if value < 0 else str(value)
    if isinstance(value, float):
        if math.isnan(value):
            return "'NaN'::float"
        if math.isinf(value):
            return "'-Infinity'::float" if value < 0 else "'Infinity'::float"
        text = repr(value)
        return f" {text}" if value < 0 else text
    if isinstance(value, Decimal):
        if value.is_nan():
            return "'NaN'::numeric"
        text = str(value)
        return f" {text}" if text.startswith("-") else text
    if isinstance(value, str):
        if "\x00" in value:
            raise ValueError("chuỗi không được chứa NUL")
        return "'" + value.replace("'", "''") + "'"
    if isinstance(value, list):
        if not value:
            return "'{}'"
        return "ARRAY[" + ",".join(quote_literal(v) for v in value) + "]"
    raise TypeError(f"kiểu bind param không hỗ trợ trong preview: {type(value).__name__}")


def render_composable(value: sql.Composable) -> str:
    """Chuỗi SQL của ``Composable`` (SQL, Identifier, Composed) không cần kết nối."""
    if isinstance(value, sql.Composed):
        return "".join(render_composable(p) for p in value.seq)
    if isinstance(value, sql.Identifier):
        return quote_ident(*value.strings)
    if isinstance(value, sql.SQL):
        return value.string
    raise TypeError(f"Composable không hỗ trợ trong preview: {type(value).__name__}")


def escape_percent_in_identifiers(value: sql.Composable) -> sql.Composable:
    """Thay ``Identifier`` chứa ``%`` bằng ``sql.SQL`` đã quote với ``%`` → ``%%``.

    Dùng khi câu lệnh có bind param: driver diễn giải ``%`` trong chuỗi sau khi ghép, nên
    ``%`` nằm trong identifier phải được escape để không bị ghép tham số vào giữa identifier.
    """
    if isinstance(value, sql.Composed):
        return sql.Composed([escape_percent_in_identifiers(p) for p in value.seq])
    if isinstance(value, sql.Identifier) and any("%" in s for s in value.strings):
        return sql.SQL(quote_ident(*value.strings).replace("%", "%%"))
    return value


def _apply_params(text: str, params: Mapping[str, Any]) -> str:
    def repl(m: re.Match[str]) -> str:
        if m.group(1):
            return quote_literal(params[m.group(1)])
        if m.group(0) == "%%":
            return "%"
        raise CatalogError("ký tự % không hợp lệ trong câu lệnh có bind param")

    return _PERCENT_RE.sub(repl, text)


def _as_ident(name: str, value: Any) -> sql.Identifier:
    if isinstance(value, sql.Identifier):
        return value
    if isinstance(value, str):
        return sql.Identifier(value)
    if isinstance(value, tuple) and value and all(isinstance(p, str) for p in value):
        return sql.Identifier(*value)
    raise TypeError(f"identifier '{name}' phải là str, tuple[str, ...] hoặc sql.Identifier")


def render_preview(
    text: str,
    params: Mapping[str, Any] | None = None,
    idents: Mapping[str, Any] | None = None,
    fragments: Mapping[str, Any] | None = None,
) -> str:
    """Chuỗi SQL cuối cùng mà ``mogrify`` sẽ tạo cho ``text``, không cần kết nối.

    Cùng quy trình với runtime: ``validate_call`` → ghép placeholder (identifier được quote) →
    nếu có ``params``: escape ``%`` trong identifier rồi ghép bind param.
    """
    validate_call(text, params, idents, fragments)
    args: dict[str, sql.Composable] = {k: _as_ident(k, v) for k, v in (idents or {}).items()}
    args.update(fragments or {})
    composed: sql.Composable = sql.SQL(text).format(**args)
    if not params:
        return render_composable(composed)
    return _apply_params(render_composable(escape_percent_in_identifiers(composed)), params)


def preview(
    qid: str,
    params: Mapping[str, Any] | None = None,
    idents: Mapping[str, Any] | None = None,
    fragments: Mapping[str, Any] | None = None,
    *,
    directory: Path | str | None = None,
) -> list[str]:
    """``render_preview`` cho mọi câu lệnh của ``qid`` trong catalog."""
    return [render_preview(s, params, idents, fragments) for s in statements(qid, directory)]
