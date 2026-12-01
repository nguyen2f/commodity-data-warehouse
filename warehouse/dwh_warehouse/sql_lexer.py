"""Lexer SQL tối giản cho Migration_File (Req 16.5, 22.5).

Dùng cho ``migrations.lint`` (từ khóa cấm, dollar-quote, meta-command psql, tiền tố schema)
và ``hygiene.find_code_literals`` (literal trùng giá trị mã). Mô-đun thuần Python, không I/O.

Quy tắc theo lexer của PostgreSQL 16 (``scan.l``) và psql, trong phạm vi lint cần:

- Comment ``-- ...`` tới hết dòng; comment ``/* ... */`` lồng nhau (``/*`` bên trong tăng độ
  sâu). Comment bị bỏ, không sinh token.
- String ``'...'`` với escape ``''``; giả định ``standard_conforming_strings = on`` nên ``\\`` là
  ký tự thường. String ``E'...'``/``e'...'`` xử lý escape ``\\`` kiểu PostgreSQL (``\\n``,
  ``\\'``, octal, ``\\x``, ``\\u``/``\\U``). Hai literal liền nhau không được nối lại.
- Quoted identifier ``"..."`` với escape ``""``; identifier rỗng ``""`` là lỗi như PostgreSQL.
- Dollar-quote ``$tag$ ... $tag$`` (tag rỗng hoặc ``[A-Za-z_\\x80-][A-Za-z0-9_\\x80-]*``) thành
  một token ``DOLLAR`` có ``value`` là phần thân. ``$`` lẻ (ví dụ ``$1``) cũng là token ``DOLLAR``
  với ``value`` rỗng. ``$`` bên trong identifier (``a$b``) thuộc identifier như PostgreSQL.
- ``\\`` ngoài string/comment là meta-command psql: token ``BACKSLASH`` phủ từ ``\\`` tới hết
  dòng (``value`` là phần sau ``\\``), và ``split_statements`` coi nó là một câu lệnh riêng.
- Word: ``[A-Za-z_\\x80-][A-Za-z0-9_$\\x80-]*``. Số và mọi ký tự còn lại là ``OTHER``.

Comment, string, quoted identifier hoặc dollar-quote không đóng raise ``SqlLexError``.
Số dòng tính từ 1, đếm theo ký tự ``\\n`` trước vị trí bắt đầu token (``\\r\\n`` là một dòng).
"""

from __future__ import annotations

import bisect
import re
from dataclasses import dataclass
from typing import Iterable, Literal

__all__ = [
    "SqlLexError",
    "Token",
    "TokenKind",
    "render_string_literal",
    "split_statements",
    "string_literals",
    "tokenize",
]

TokenKind = Literal["WORD", "STRING", "QUOTED_IDENT", "DOLLAR", "BACKSLASH", "SEMICOLON", "OTHER"]


@dataclass(frozen=True)
class Token:
    """Một token của văn bản SQL.

    - ``text``: văn bản gốc của token (gồm dấu nháy, tiền tố ``E``, tag dollar...).
    - ``value``: ``WORD`` giữ nguyên hoa thường; ``STRING``/``QUOTED_IDENT`` đã unescape;
      ``DOLLAR`` là phần thân (rỗng với ``$`` lẻ); ``BACKSLASH`` là phần sau ``\\``;
      ``SEMICOLON``/``OTHER`` bằng ``text``.
    - ``line``: dòng bắt đầu token, tính từ 1.
    """

    kind: TokenKind
    text: str
    value: str
    line: int

    @property
    def folded(self) -> str:
        """``value`` lower-case theo ASCII (cách PostgreSQL fold identifier chưa quote)."""
        return _ascii_lower(self.value)

    def is_word(self, *names: str) -> bool:
        """True khi là ``WORD`` có giá trị (không phân biệt hoa thường) thuộc ``names``."""
        return self.kind == "WORD" and self.folded in {_ascii_lower(n) for n in names}


class SqlLexError(ValueError):
    """Không tách được token (comment, string, quoted identifier, dollar-quote không đóng...)."""

    def __init__(self, code: str, line: int) -> None:
        super().__init__(f"{code} tại dòng {line}")
        self.code = code
        self.line = line


# ---------------------------------------------------------------------------
# Tiện ích ký tự
# ---------------------------------------------------------------------------

# Khoảng trắng theo scan.l của PostgreSQL 16: space, \t, \n, \r, \f, \v.
_WHITESPACE = frozenset(" \t\n\r\f\v")
_HEX = frozenset("0123456789abcdefABCDEF")
_OCT = frozenset("01234567")
_SIMPLE_ESCAPES = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}

_NUMBER_RE = re.compile(
    r"0[xX][0-9A-Fa-f_]+"
    r"|0[oO][0-7_]+"
    r"|0[bB][01_]+"
    r"|(?:\d[\d_]*(?:\.(?!\.)[\d_]*)?|\.\d[\d_]*)(?:[eE][+-]?\d[\d_]*)?"
)


def _ascii_lower(text: str) -> str:
    return "".join(chr(ord(c) + 32) if "A" <= c <= "Z" else c for c in text)


def _is_ident_start(c: str) -> bool:
    return ("a" <= c <= "z") or ("A" <= c <= "Z") or c == "_" or ord(c) >= 0x80


def _is_ident_cont(c: str) -> bool:
    return _is_ident_start(c) or ("0" <= c <= "9") or c == "$"


def _is_dolq_cont(c: str) -> bool:
    return _is_ident_start(c) or ("0" <= c <= "9")


class _Lines:
    """Đổi vị trí ký tự sang số dòng (1-based) bằng tìm nhị phân trên vị trí ``\\n``."""

    def __init__(self, sql: str) -> None:
        self._newlines = [i for i, c in enumerate(sql) if c == "\n"]

    def at(self, pos: int) -> int:
        return bisect.bisect_left(self._newlines, pos) + 1


# ---------------------------------------------------------------------------
# Đọc từng loại token
# ---------------------------------------------------------------------------


def _skip_block_comment(sql: str, i: int, lines: _Lines) -> int:
    """``sql[i:i+2] == '/*'``; trả vị trí sau ``*/`` khớp (comment lồng nhau)."""
    start = i
    depth = 0
    n = len(sql)
    while i < n:
        if sql.startswith("/*", i):
            depth += 1
            i += 2
        elif sql.startswith("*/", i):
            depth -= 1
            i += 2
            if depth == 0:
                return i
        else:
            i += 1
    raise SqlLexError("UNTERMINATED_COMMENT", lines.at(start))


def _read_standard_string(sql: str, i: int, lines: _Lines) -> tuple[str, int]:
    """``sql[i] == "'"``; trả (giá trị đã unescape, vị trí sau dấu nháy đóng)."""
    start = i
    i += 1
    out: list[str] = []
    n = len(sql)
    while i < n:
        c = sql[i]
        if c == "'":
            if i + 1 < n and sql[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            return "".join(out), i + 1
        out.append(c)
        i += 1
    raise SqlLexError("UNTERMINATED_STRING", lines.at(start))


def _read_escape_string(sql: str, i: int, lines: _Lines, token_start: int) -> tuple[str, int]:
    """``sql[i] == "'"`` sau tiền tố ``E``; xử lý escape ``\\`` kiểu PostgreSQL."""
    i += 1
    out: list[str] = []
    n = len(sql)
    while i < n:
        c = sql[i]
        if c == "'":
            if i + 1 < n and sql[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            return "".join(out), i + 1
        if c != "\\":
            out.append(c)
            i += 1
            continue
        if i + 1 >= n:
            break
        e = sql[i + 1]
        if e in _SIMPLE_ESCAPES:
            out.append(_SIMPLE_ESCAPES[e])
            i += 2
        elif e in _OCT:
            j = i + 1
            while j < n and j < i + 4 and sql[j] in _OCT:
                j += 1
            out.append(chr(int(sql[i + 1:j], 8) & 0xFF))
            i = j
        elif e == "x" and i + 2 < n and sql[i + 2] in _HEX:
            j = i + 2
            while j < n and j < i + 4 and sql[j] in _HEX:
                j += 1
            out.append(chr(int(sql[i + 2:j], 16)))
            i = j
        elif e in "uU":
            width = 4 if e == "u" else 8
            digits = sql[i + 2:i + 2 + width]
            if len(digits) != width or not all(d in _HEX for d in digits):
                raise SqlLexError("INVALID_UNICODE_ESCAPE", lines.at(i))
            code = int(digits, 16)
            if code == 0 or code > 0x10FFFF or 0xD800 <= code <= 0xDFFF:
                raise SqlLexError("INVALID_UNICODE_ESCAPE", lines.at(i))
            out.append(chr(code))
            i += 2 + width
        else:
            out.append(e)  # gồm \\ và \'
            i += 2
    raise SqlLexError("UNTERMINATED_STRING", lines.at(token_start))


def _read_quoted_ident(sql: str, i: int, lines: _Lines) -> tuple[str, int]:
    """``sql[i] == '"'``; trả (identifier đã unescape, vị trí sau dấu nháy đóng)."""
    start = i
    i += 1
    out: list[str] = []
    n = len(sql)
    while i < n:
        c = sql[i]
        if c == '"':
            if i + 1 < n and sql[i + 1] == '"':
                out.append('"')
                i += 2
                continue
            if not out:
                raise SqlLexError("EMPTY_QUOTED_IDENTIFIER", lines.at(start))
            return "".join(out), i + 1
        out.append(c)
        i += 1
    raise SqlLexError("UNTERMINATED_QUOTED_IDENTIFIER", lines.at(start))


def _dollar_delimiter(sql: str, i: int) -> str | None:
    """``sql[i] == '$'``; trả delimiter ``$tag$`` nếu tại ``i`` là mở dollar-quote, ngược lại None."""
    n = len(sql)
    j = i + 1
    if j < n and sql[j] == "$":
        return "$$"
    if j < n and _is_ident_start(sql[j]):
        j += 1
        while j < n and _is_dolq_cont(sql[j]):
            j += 1
        if j < n and sql[j] == "$":
            return sql[i:j + 1]
    return None


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


def tokenize(sql: str) -> list[Token]:
    """Tách ``sql`` thành token, bỏ khoảng trắng và comment.

    Raise ``SqlLexError`` khi comment, string, quoted identifier hoặc dollar-quote không đóng,
    identifier rỗng ``""`` hoặc escape ``\\u``/``\\U`` sai trong ``E'...'``.
    """
    lines = _Lines(sql)
    tokens: list[Token] = []
    i = 0
    n = len(sql)
    while i < n:
        c = sql[i]
        if c in _WHITESPACE:
            i += 1
            continue
        if sql.startswith("--", i):
            while i < n and sql[i] != "\n":
                i += 1
            continue
        if sql.startswith("/*", i):
            i = _skip_block_comment(sql, i, lines)
            continue
        line = lines.at(i)
        if c in "eE" and i + 1 < n and sql[i + 1] == "'":
            value, j = _read_escape_string(sql, i + 1, lines, i)
            tokens.append(Token("STRING", sql[i:j], value, line))
            i = j
            continue
        if _is_ident_start(c):
            j = i + 1
            while j < n and _is_ident_cont(sql[j]):
                j += 1
            tokens.append(Token("WORD", sql[i:j], sql[i:j], line))
            i = j
            continue
        if c == "'":
            value, j = _read_standard_string(sql, i, lines)
            tokens.append(Token("STRING", sql[i:j], value, line))
            i = j
            continue
        if c == '"':
            value, j = _read_quoted_ident(sql, i, lines)
            tokens.append(Token("QUOTED_IDENT", sql[i:j], value, line))
            i = j
            continue
        if c == "$":
            delim = _dollar_delimiter(sql, i)
            if delim is None:
                tokens.append(Token("DOLLAR", "$", "", line))
                i += 1
                continue
            body_start = i + len(delim)
            end = sql.find(delim, body_start)
            if end < 0:
                raise SqlLexError("UNTERMINATED_DOLLAR_QUOTE", line)
            j = end + len(delim)
            tokens.append(Token("DOLLAR", sql[i:j], sql[body_start:end], line))
            i = j
            continue
        if c == "\\":
            j = i
            while j < n and sql[j] not in "\r\n":
                j += 1
            tokens.append(Token("BACKSLASH", sql[i:j], sql[i + 1:j], line))
            i = j
            continue
        if c == ";":
            tokens.append(Token("SEMICOLON", ";", ";", line))
            i += 1
            continue
        if c.isascii() and (c.isdigit() or (c == "." and i + 1 < n and sql[i + 1].isascii() and sql[i + 1].isdigit())):
            m = _NUMBER_RE.match(sql, i)
            j = m.end() if m is not None else i + 1
            tokens.append(Token("OTHER", sql[i:j], sql[i:j], line))
            i = j
            continue
        tokens.append(Token("OTHER", c, c, line))
        i += 1
    return tokens


def split_statements(tokens: Iterable[Token]) -> list[list[Token]]:
    """Chia token thành câu lệnh theo ``;`` (không giữ token ``;``), bỏ câu lệnh rỗng.

    Token ``BACKSLASH`` (meta-command psql, phủ tới hết dòng) luôn là một câu lệnh riêng:
    phần token trước nó kết thúc thành một câu lệnh, phần sau bắt đầu câu lệnh mới.
    Không theo dõi độ sâu ngoặc (Migration_Set không dùng ``CREATE RULE``).
    """
    statements: list[list[Token]] = []
    current: list[Token] = []
    for tok in tokens:
        if tok.kind == "SEMICOLON":
            if current:
                statements.append(current)
            current = []
        elif tok.kind == "BACKSLASH":
            if current:
                statements.append(current)
            statements.append([tok])
            current = []
        else:
            current.append(tok)
    if current:
        statements.append(current)
    return statements


def string_literals(sql: str) -> list[tuple[int, str]]:
    """Trả ``(dòng, giá trị đã unescape)`` của mọi string literal theo thứ tự xuất hiện.

    Gồm ``'...'``, ``E'...'`` và phần thân dollar-quote; không gồm comment, quoted identifier
    hay ``$`` lẻ. Raise ``SqlLexError`` như ``tokenize``.
    """
    out: list[tuple[int, str]] = []
    for tok in tokenize(sql):
        if tok.kind == "STRING" or (tok.kind == "DOLLAR" and tok.text != "$"):
            out.append((tok.line, tok.value))
    return out


def render_string_literal(value: str) -> str:
    """Render ``value`` thành string literal chuẩn ``'...'`` (``'`` → ``''``)."""
    return "'" + value.replace("'", "''") + "'"
