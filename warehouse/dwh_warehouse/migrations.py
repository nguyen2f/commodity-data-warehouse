"""Tìm và lint tĩnh Migration_File (Req 16.1, 16.5, 16.6, 18.4, 18.7).

- ``discover(names)``: thuần. Xét mọi tên kết thúc bằng ``.sql`` (không phân biệt hoa thường),
  bỏ qua tên khác. Vi phạm: ``BAD_NAME`` (tên không khớp ``FILENAME_RE``), ``DUPLICATE_NUMBER``
  (mọi tên hợp lệ có cùng ``NNN``), ``MISSING_REQUIRED`` (thiếu một trong ``REQUIRED_PREFIX``).
  Có vi phạm thì danh sách áp dụng rỗng.
- ``lint(name, sql)``: thuần, dùng ``sql_lexer``. Từ khóa trong comment, string literal, quoted
  identifier hoặc thân dollar-quote không được tính.
- ``load_migration_set(dir)``: đọc mọi file thường trong thư mục, ``discover``, đọc UTF-8 không BOM,
  tính sha256 trên byte gốc.

Secret, host trong Migration_File do ``hygiene`` phát hiện (Req 16.6), không lặp lại ở đây.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Literal

from .models import MigrationFile
from .sql_lexer import SqlLexError, Token, split_statements, tokenize

__all__ = [
    "ALLOWED_SCHEMAS",
    "DiscoveryResult",
    "DiscoveryViolation",
    "FILENAME_RE",
    "FORBIDDEN_KEYWORDS",
    "LintFinding",
    "MigrationSet",
    "REQUIRED_PREFIX",
    "discover",
    "lint",
    "lint_migration_set",
    "load_migration_set",
]

# ``[0-9]`` thay cho ``\d``: ``\d`` của ``str`` pattern khớp cả chữ số Unicode (ví dụ ``٠``, ``０``).
FILENAME_RE = re.compile(r"^([0-9]{3})_([a-z0-9]+(?:_[a-z0-9]+)*)\.sql$")
REQUIRED_PREFIX = (
    "001_create_technical_tables.sql",
    "002_create_dimensions.sql",
    "003_create_facts.sql",
)

FORBIDDEN_KEYWORDS = frozenset(
    {"drop", "truncate", "delete", "begin", "commit", "rollback", "savepoint", "release",
     "vacuum", "copy", "concurrently"}
)
ALLOWED_SCHEMAS = frozenset({"dwh", "etl"})

ViolationCode = Literal["BAD_NAME", "DUPLICATE_NUMBER", "MISSING_REQUIRED", "BAD_ENCODING"]
LintCode = Literal[
    "FORBIDDEN_KEYWORD", "DOLLAR_QUOTE", "PSQL_META", "UNQUALIFIED_CREATE",
    "NON_IDEMPOTENT_CREATE", "NON_IDEMPOTENT_INSERT", "LEX_ERROR",
]

_VIOLATION_ORDER = {"BAD_NAME": 0, "DUPLICATE_NUMBER": 1, "MISSING_REQUIRED": 2, "BAD_ENCODING": 3}
_UTF8_BOM = b"\xef\xbb\xbf"


# ---------------------------------------------------------------------------
# Kiểu kết quả
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DiscoveryViolation:
    code: ViolationCode
    name: str
    detail: str | None = None


@dataclass(frozen=True)
class DiscoveryResult:
    """``files``: tên Migration_File theo ``NNN`` tăng dần; rỗng khi có vi phạm."""

    files: tuple[str, ...]
    violations: tuple[DiscoveryViolation, ...]

    @property
    def ok(self) -> bool:
        return not self.violations


@dataclass(frozen=True)
class MigrationSet:
    """``files`` rỗng khi có vi phạm tên hoặc mã hóa (không file nào được áp dụng)."""

    files: tuple[MigrationFile, ...]
    violations: tuple[DiscoveryViolation, ...]

    @property
    def ok(self) -> bool:
        return not self.violations


@dataclass(frozen=True)
class LintFinding:
    """``detail``: từ khóa hoặc loại câu lệnh và tên đối tượng DWH; không chứa nội dung string."""

    file: str
    line: int
    code: LintCode
    detail: str


# ---------------------------------------------------------------------------
# discover
# ---------------------------------------------------------------------------


def discover(names: Iterable[str]) -> DiscoveryResult:
    """Phân loại tên file trong ``warehouse/migrations/`` (thuần, không I/O).

    ``DUPLICATE_NUMBER`` chỉ xét các tên khớp ``FILENAME_RE`` (tên sai mẫu đã là ``BAD_NAME``)
    và báo mọi tên mang số trùng. Tên trùng lặp nguyên văn trong đầu vào được tính một lần.
    """
    sql_names = sorted({n for n in names if n.lower().endswith(".sql")})
    violations: list[DiscoveryViolation] = []
    by_number: dict[int, list[str]] = {}
    for name in sql_names:
        m = FILENAME_RE.match(name)
        if m is None:
            violations.append(DiscoveryViolation("BAD_NAME", name))
            continue
        by_number.setdefault(int(m.group(1)), []).append(name)
    for number, group in by_number.items():
        if len(group) > 1:
            violations.extend(DiscoveryViolation("DUPLICATE_NUMBER", n, f"{number:03d}") for n in group)
    present = set(sql_names)
    violations.extend(DiscoveryViolation("MISSING_REQUIRED", r) for r in REQUIRED_PREFIX if r not in present)
    if violations:
        violations.sort(key=lambda v: (_VIOLATION_ORDER[v.code], v.name))
        return DiscoveryResult((), tuple(violations))
    ordered = tuple(group[0] for _, group in sorted(by_number.items()))
    return DiscoveryResult(ordered, ())


# ---------------------------------------------------------------------------
# lint
# ---------------------------------------------------------------------------


def _is_punct(tok: Token, ch: str) -> bool:
    return tok.kind == "OTHER" and tok.value == ch


def _words(stmt: list[Token], i: int, *names: str) -> bool:
    """True khi ``stmt[i:i+len(names)]`` là đúng chuỗi WORD ``names`` (không phân biệt hoa thường)."""
    if i + len(names) > len(stmt):
        return False
    return all(stmt[i + k].is_word(n) for k, n in enumerate(names))


def _parse_name(stmt: list[Token], i: int) -> tuple[tuple[str, ...], int] | None:
    """Đọc tên có dấu chấm tại ``i``; WORD được fold về chữ thường, QUOTED_IDENT giữ nguyên."""
    parts: list[str] = []
    while i < len(stmt) and stmt[i].kind in ("WORD", "QUOTED_IDENT"):
        tok = stmt[i]
        parts.append(tok.folded if tok.kind == "WORD" else tok.value)
        i += 1
        if i + 1 < len(stmt) and _is_punct(stmt[i], "."):
            i += 1
            continue
        break
    return (tuple(parts), i) if parts else None


def _qualified(parts: tuple[str, ...], n_parts: int) -> bool:
    return len(parts) == n_parts and parts[0] in ALLOWED_SCHEMAS


def _show(parts: tuple[str, ...] | None) -> str:
    return ".".join(parts) if parts else "?"


def _forbidden_token(stmt: list[Token]) -> Token | None:
    for k, tok in enumerate(stmt):
        if tok.kind != "WORD":
            continue
        if tok.folded in FORBIDDEN_KEYWORDS:
            return tok
        if tok.folded == "start" and k + 1 < len(stmt) and stmt[k + 1].is_word("transaction"):
            return tok
    return None


def _has_if_not_exists(stmt: list[Token], i: int) -> bool:
    return _words(stmt, i, "if", "not", "exists")


def _lint_create_table(file: str, stmt: list[Token], j: int, out: list[LintFinding]) -> None:
    line = stmt[0].line
    if _has_if_not_exists(stmt, j):
        j += 3
    else:
        out.append(LintFinding(file, line, "NON_IDEMPOTENT_CREATE", "CREATE TABLE"))
    parsed = _parse_name(stmt, j)
    if parsed is None or not _qualified(parsed[0], 2):
        out.append(LintFinding(file, line, "UNQUALIFIED_CREATE", f"CREATE TABLE {_show(parsed and parsed[0])}"))
    # Bảng được tham chiếu bởi FOREIGN KEY / REFERENCES cũng phải có tiền tố schema.
    for k, tok in enumerate(stmt):
        if tok.is_word("references"):
            ref = _parse_name(stmt, k + 1)
            if ref is None or not _qualified(ref[0], 2):
                out.append(LintFinding(file, tok.line, "UNQUALIFIED_CREATE", f"REFERENCES {_show(ref and ref[0])}"))


def _lint_create_index(file: str, stmt: list[Token], j: int, out: list[LintFinding]) -> None:
    line = stmt[0].line
    if _has_if_not_exists(stmt, j):
        j += 3
    else:
        out.append(LintFinding(file, line, "NON_IDEMPOTENT_CREATE", "CREATE INDEX"))
    # Tên index (tùy chọn) rồi ON [ONLY] <bảng>.
    if not (j < len(stmt) and stmt[j].is_word("on")):
        parsed_idx = _parse_name(stmt, j)
        if parsed_idx is not None:
            j = parsed_idx[1]
    if not (j < len(stmt) and stmt[j].is_word("on")):
        out.append(LintFinding(file, line, "UNQUALIFIED_CREATE", "CREATE INDEX ?"))
        return
    j += 1
    if j < len(stmt) and stmt[j].is_word("only"):
        j += 1
    parsed = _parse_name(stmt, j)
    if parsed is None or not _qualified(parsed[0], 2):
        out.append(LintFinding(file, line, "UNQUALIFIED_CREATE", f"CREATE INDEX ON {_show(parsed and parsed[0])}"))


def _depth0_indexes(stmt: list[Token]) -> list[int]:
    """Chỉ số các token nằm ngoài mọi cặp ngoặc tròn."""
    out: list[int] = []
    depth = 0
    for k, tok in enumerate(stmt):
        if _is_punct(tok, "("):
            if depth == 0:
                out.append(k)
            depth += 1
        elif _is_punct(tok, ")"):
            depth = max(depth - 1, 0)
            if depth == 0:
                out.append(k)
        elif depth == 0:
            out.append(k)
    return out


def _has_on_conflict_do_nothing(stmt: list[Token], start: int) -> bool:
    """``ON CONFLICT ( ... ) DO NOTHING`` ở mức ngoặc 0, sau vị trí ``start``."""
    top = [k for k in _depth0_indexes(stmt) if k > start]
    for pos, k in enumerate(top):
        if not (stmt[k].is_word("on") and pos + 2 < len(top)):
            continue
        if not stmt[top[pos + 1]].is_word("conflict"):
            continue
        open_k = top[pos + 2]
        if not _is_punct(stmt[open_k], "(") or pos + 3 >= len(top):
            continue
        close_k = top[pos + 3]
        if not _is_punct(stmt[close_k], ")") or close_k == open_k + 1:
            continue
        if _words(stmt, close_k + 1, "do", "nothing"):
            return True
    return False


def _lint_insert(file: str, stmt: list[Token], k_insert: int, out: list[LintFinding]) -> None:
    line = stmt[k_insert].line
    j = k_insert + 1
    parsed = None
    if j < len(stmt) and stmt[j].is_word("into"):
        parsed = _parse_name(stmt, j + 1)
    if parsed is None or not _qualified(parsed[0], 2):
        out.append(LintFinding(file, line, "UNQUALIFIED_CREATE", f"INSERT INTO {_show(parsed and parsed[0])}"))
    if not _has_on_conflict_do_nothing(stmt, k_insert):
        out.append(LintFinding(file, line, "NON_IDEMPOTENT_INSERT", f"INSERT INTO {_show(parsed and parsed[0])}"))


def _lint_comment(file: str, stmt: list[Token], out: list[LintFinding]) -> None:
    if not _words(stmt, 1, "on") or len(stmt) < 3:
        return
    kind = stmt[2]
    if kind.is_word("table"):
        parsed = _parse_name(stmt, 3)
        if parsed is None or not _qualified(parsed[0], 2):
            out.append(LintFinding(file, stmt[0].line, "UNQUALIFIED_CREATE", f"COMMENT ON TABLE {_show(parsed and parsed[0])}"))
    elif kind.is_word("column"):
        parsed = _parse_name(stmt, 3)
        if parsed is None or not _qualified(parsed[0], 3):
            out.append(LintFinding(file, stmt[0].line, "UNQUALIFIED_CREATE", f"COMMENT ON COLUMN {_show(parsed and parsed[0])}"))
    # Đối tượng khác (SCHEMA, INDEX, CONSTRAINT...) không thuộc quy tắc UNQUALIFIED_CREATE.


def _lint_structure(file: str, stmt: list[Token], out: list[LintFinding]) -> None:
    first = stmt[0]
    if first.is_word("create"):
        j = 1
        if _words(stmt, j, "schema"):
            if not _has_if_not_exists(stmt, j + 1):
                out.append(LintFinding(file, first.line, "NON_IDEMPOTENT_CREATE", "CREATE SCHEMA"))
            return
        k = j
        while k < len(stmt) and stmt[k].kind == "WORD" and stmt[k].folded in {"global", "local", "temp", "temporary", "unlogged"}:
            k += 1
        if _words(stmt, k, "table"):
            _lint_create_table(file, stmt, k + 1, out)
            return
        if _words(stmt, j, "unique"):
            j += 1
        if _words(stmt, j, "index"):
            _lint_create_index(file, stmt, j + 1, out)
        return
    if first.is_word("insert"):
        _lint_insert(file, stmt, 0, out)
        return
    if first.is_word("with"):
        for k in _depth0_indexes(stmt):
            if stmt[k].is_word("insert"):
                _lint_insert(file, stmt, k, out)
                return
        return
    if first.is_word("comment"):
        _lint_comment(file, stmt, out)


def lint(name: str, sql: str) -> list[LintFinding]:
    """Lint tĩnh một Migration_File (thuần).

    Mỗi câu lệnh bị cấm sinh đúng một finding, theo thứ tự ưu tiên ``PSQL_META`` (token ``\\``,
    luôn là câu lệnh riêng), ``DOLLAR_QUOTE`` (có token ``$``), ``FORBIDDEN_KEYWORD``; khi đó
    không kiểm tra cấu trúc của câu lệnh đó. Câu lệnh còn lại được kiểm ``UNQUALIFIED_CREATE``,
    ``NON_IDEMPOTENT_CREATE``, ``NON_IDEMPOTENT_INSERT`` (có thể nhiều finding mỗi câu).
    Lỗi lexer trả đúng một finding ``LEX_ERROR``.
    """
    try:
        tokens = tokenize(sql)
    except SqlLexError as exc:
        return [LintFinding(name, exc.line, "LEX_ERROR", exc.code)]
    findings: list[LintFinding] = []
    for stmt in split_statements(tokens):
        if stmt[0].kind == "BACKSLASH":
            findings.append(LintFinding(name, stmt[0].line, "PSQL_META", "\\"))
            continue
        dollar = next((t for t in stmt if t.kind == "DOLLAR"), None)
        if dollar is not None:
            findings.append(LintFinding(name, dollar.line, "DOLLAR_QUOTE", "$"))
            continue
        bad = _forbidden_token(stmt)
        if bad is not None:
            keyword = "START TRANSACTION" if bad.folded == "start" else bad.folded.upper()
            findings.append(LintFinding(name, bad.line, "FORBIDDEN_KEYWORD", keyword))
            continue
        _lint_structure(name, stmt, findings)
    return findings


# ---------------------------------------------------------------------------
# load
# ---------------------------------------------------------------------------


def load_migration_set(directory: Path) -> MigrationSet:
    """Đọc Migration_Set từ ``directory``; không áp dụng file nào khi có vi phạm.

    File phải là UTF-8 hợp lệ không có BOM (vi phạm ``BAD_ENCODING``). ``sha256`` tính trên
    byte gốc; ``sql`` giữ nguyên kiểu xuống dòng của file.
    """
    names = [p.name for p in directory.iterdir() if p.is_file()]
    result = discover(names)
    if not result.ok:
        return MigrationSet((), result.violations)
    files: list[MigrationFile] = []
    bad: list[DiscoveryViolation] = []
    for name in result.files:
        path = directory / name
        raw = path.read_bytes()
        if raw.startswith(_UTF8_BOM):
            bad.append(DiscoveryViolation("BAD_ENCODING", name, "BOM"))
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            bad.append(DiscoveryViolation("BAD_ENCODING", name, "UTF8"))
            continue
        m = FILENAME_RE.match(name)
        assert m is not None  # discover đã bảo đảm
        files.append(MigrationFile(int(m.group(1)), name, path, text, hashlib.sha256(raw).hexdigest()))
    if bad:
        return MigrationSet((), tuple(bad))
    return MigrationSet(tuple(files), ())


def lint_migration_set(mset: MigrationSet) -> list[LintFinding]:
    """Lint mọi file của ``mset`` theo thứ tự áp dụng."""
    out: list[LintFinding] = []
    for f in mset.files:
        out.extend(lint(f.name, f.sql))
    return out
