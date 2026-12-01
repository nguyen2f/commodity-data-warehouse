"""SQL allow-list guard (Req 3.1, 3.2).

Chốt chặn cuối của lớp read-only: mọi câu lệnh, sau ``cursor.mogrify``, phải qua
``check`` trước khi tới driver. Quy tắc theo nguyên tắc default deny, đánh giá theo thứ tự:

1. Tokenizer bỏ comment ``--`` và ``/* */`` (lồng nhau); nhận diện string ``'...'``
   (escape ``''``), ``E'...'`` (escape ``\\``), quoted identifier ``"..."`` (escape ``""``),
   số, word, toán tử, dấu câu, ``::``. String/comment/quoted identifier không đóng,
   dollar-quote (mọi ký tự ``$`` không nằm trong word), ký tự NUL và ký tự lạ bị từ chối.
2. Đúng **một** câu lệnh không rỗng (cho phép một ``;`` cuối).
3. Word đầu tiên thuộc ``{SELECT, WITH, SHOW, SET}``.
4. Không word chưa quote nào thuộc ``FORBIDDEN_WORDS``.
5. Word đứng ngay trước ``(`` (có thể có tiền tố ``pg_catalog.``) phải thuộc
   ``ALLOWED_FUNCTIONS``, thuộc ``PAREN_KEYWORDS``, hoặc có token liền trước là ``::``/``AS``.
   Quoted identifier trước ``(`` và tiền tố schema khác ``pg_catalog`` bị từ chối.
   Bổ sung (hardening): toán tử chỉ được thuộc ``ALLOWED_OPERATORS``, vì toán tử do người
   dùng định nghĩa có thể gọi function bất kỳ mà không cần dấu ``(``.
6. ``SET [SESSION] <param> {=|TO} <value>``: ``param`` thuộc 4 tham số cho phép;
   ``default_transaction_read_only`` chỉ nhận ``on``.
7. ``SHOW <một word>``.

Giả định: server dùng ``standard_conforming_strings = on`` (mặc định từ PostgreSQL 9.1),
nên trong string ``'...'`` dấu ``\\`` là ký tự thường.

Mô-đun thuần Python, không import driver, không kết nối DB.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Literal

__all__ = [
    "ALLOWED_FIRST_WORDS",
    "ALLOWED_FUNCTIONS",
    "ALLOWED_OPERATORS",
    "ALLOWED_SET_PARAMS",
    "FORBIDDEN_WORDS",
    "PAREN_KEYWORDS",
    "GuardDecision",
    "GuardTokenizeError",
    "GuardViolation",
    "Token",
    "TokenKind",
    "assert_allowed",
    "check",
    "tokenize",
]

# ---------------------------------------------------------------------------
# Danh sách cấu hình (tên lower-case; so khớp không phân biệt hoa thường theo ASCII)
# ---------------------------------------------------------------------------

ALLOWED_FIRST_WORDS: frozenset[str] = frozenset({"select", "with", "show", "set"})

FORBIDDEN_WORDS: frozenset[str] = frozenset(
    w.lower()
    for w in (
        "INSERT", "UPDATE", "DELETE", "MERGE", "CREATE", "ALTER", "DROP", "TRUNCATE",
        "GRANT", "REVOKE", "COPY", "CALL", "DO", "VACUUM", "ANALYZE", "ANALYSE",
        "REFRESH", "INTO", "LOCK", "SHARE", "EXECUTE", "PREPARE", "DEALLOCATE",
        "LISTEN", "NOTIFY", "UNLISTEN", "COMMENT", "SECURITY", "REINDEX", "CLUSTER",
        "DISCARD", "RESET", "IMPORT", "LOAD", "CHECKPOINT", "BEGIN", "COMMIT",
        "ROLLBACK", "START", "SAVEPOINT", "RELEASE", "ABORT", "REASSIGN",
    )
)

ALLOWED_FUNCTIONS: frozenset[str] = frozenset({
    "count", "min", "max", "sum", "avg", "round", "greatest", "least", "lower", "upper",
    "length", "left", "version", "current_database", "now", "format_type",
    "pg_get_constraintdef", "pg_get_indexdef", "pg_get_expr", "pg_get_partkeydef",
    "pg_get_serial_sequence", "pg_relation_size", "pg_total_relation_size",
    "pg_indexes_size", "pg_size_pretty", "obj_description", "col_description",
    "array_agg", "string_agg", "unnest", "array_length", "array_position",
})

PAREN_KEYWORDS: frozenset[str] = frozenset({
    "and", "or", "not", "on", "using", "in", "exists", "any", "all", "some", "as", "from",
    "join", "where", "select", "when", "then", "else", "filter", "over", "values",
    "lateral", "system", "array", "cast", "coalesce", "nullif", "ordinality", "distinct",
})

# Toán tử built-in cần cho catalog truy vấn (so sánh, số học, nối chuỗi).
ALLOWED_OPERATORS: frozenset[str] = frozenset({
    "=", "<>", "!=", "<", ">", "<=", ">=", "+", "-", "*", "/", "%", "||",
})

ALLOWED_SET_PARAMS: frozenset[str] = frozenset({
    "default_transaction_read_only", "statement_timeout", "lock_timeout", "application_name",
})

ALLOWED_FUNCTION_SCHEMA = "pg_catalog"

# ---------------------------------------------------------------------------
# Kiểu dữ liệu
# ---------------------------------------------------------------------------

TokenKind = Literal["WORD", "QIDENT", "STRING", "NUMBER", "OP", "PUNCT"]


@dataclass(frozen=True)
class Token:
    """Một token của câu lệnh SQL.

    - ``WORD``: identifier/keyword chưa quote, ``value`` giữ nguyên hoa thường.
    - ``QIDENT``: quoted identifier, ``value`` đã unescape (``""`` → ``"``).
    - ``STRING``: string literal, ``value`` đã unescape.
    - ``NUMBER``: hằng số, ``value`` là văn bản gốc.
    - ``OP``: toán tử (``=``, ``<>``, ``||``...).
    - ``PUNCT``: ``(`` ``)`` ``,`` ``;`` ``.`` ``[`` ``]`` ``:`` ``::``.
    """

    kind: TokenKind
    value: str
    pos: int
    raw: str

    @property
    def folded(self) -> str:
        """Giá trị lower-case theo ASCII (cách PostgreSQL fold identifier chưa quote)."""
        return _ascii_lower(self.value)

    def is_word(self, *names: str) -> bool:
        return self.kind == "WORD" and self.folded in names

    def is_punct(self, value: str) -> bool:
        return self.kind == "PUNCT" and self.value == value


@dataclass(frozen=True)
class GuardDecision:
    allowed: bool
    reason: str | None  # ví dụ "FORBIDDEN_KEYWORD:INSERT"

    @staticmethod
    def allow() -> "GuardDecision":
        return GuardDecision(True, None)

    @staticmethod
    def deny(reason: str) -> "GuardDecision":
        return GuardDecision(False, reason)


class GuardTokenizeError(ValueError):
    """Không tokenize được câu lệnh (string/comment không đóng, dollar-quote, NUL...)."""

    def __init__(self, code: str, pos: int) -> None:
        super().__init__(f"{code} tại vị trí {pos}")
        self.code = code
        self.pos = pos


class GuardViolation(Exception):
    """Câu lệnh bị guard từ chối. Chỉ mang SQL đã mask và lý do.

    ``sql`` được mask bằng ``dwh_discovery.masking.mask`` khi có ``secrets``;
    truyền SQL đã mask sẵn và bỏ trống ``secrets`` cũng được.
    """

    def __init__(self, reason: str, sql: str | None = None, secrets: Iterable[str] = ()) -> None:
        masked = _mask(sql, secrets) if sql is not None else None
        self.reason = reason
        self.sql = masked
        msg = f"SQL guard từ chối câu lệnh ({reason})"
        if masked is not None:
            msg += f": {masked}"
        super().__init__(msg)


def _mask(text: str, secrets: Iterable[str]) -> str:
    secret_list = [s for s in secrets if s]
    if not secret_list:
        return text
    from dwh_discovery.masking import mask  # import trễ: masking.py là module độc lập

    return mask(text, secret_list)


# ---------------------------------------------------------------------------
# Tokenizer
# ---------------------------------------------------------------------------

_WHITESPACE = " \t\n\r\f\v"
_OP_CHARS = "+-*/<>=~!@#%^&|`?"
_OP_SPECIAL = "~!@#%^&|`?"
_PUNCT_CHARS = "(),;[]."

_NUMBER_RE = re.compile(
    r"0[xX][0-9A-Fa-f_]+"
    r"|0[oO][0-7_]+"
    r"|0[bB][01_]+"
    r"|(?:\d[\d_]*(?:\.(?!\.)[\d_]*)?|\.\d[\d_]*)(?:[eE][+-]?\d[\d_]*)?"
)


def _ascii_lower(text: str) -> str:
    return "".join(chr(ord(c) + 32) if "A" <= c <= "Z" else c for c in text)


def _ascii_upper(text: str) -> str:
    return "".join(chr(ord(c) - 32) if "a" <= c <= "z" else c for c in text)


def _is_ident_start(c: str) -> bool:
    return ("a" <= c <= "z") or ("A" <= c <= "Z") or c == "_" or ord(c) >= 0x80


def _is_ident_cont(c: str) -> bool:
    return _is_ident_start(c) or ("0" <= c <= "9") or c == "$"


def _skip_block_comment(sql: str, i: int) -> int:
    """``sql[i:i+2] == '/*'``; trả vị trí sau ``*/`` tương ứng (hỗ trợ lồng nhau)."""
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
    raise GuardTokenizeError("UNTERMINATED_COMMENT", start)


def _read_standard_string(sql: str, i: int) -> tuple[str, int]:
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
    raise GuardTokenizeError("UNTERMINATED_STRING", start)


_SIMPLE_ESCAPES = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}


def _read_escape_string(sql: str, i: int) -> tuple[str, int]:
    """``sql[i] == "'"`` sau tiền tố ``E``; xử lý escape ``\\`` kiểu PostgreSQL."""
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
        if c == "\\":
            if i + 1 >= n:
                break
            e = sql[i + 1]
            if e in _SIMPLE_ESCAPES:
                out.append(_SIMPLE_ESCAPES[e])
                i += 2
            elif e in "01234567":
                j = i + 1
                while j < n and j < i + 4 and sql[j] in "01234567":
                    j += 1
                out.append(chr(int(sql[i + 1:j], 8) & 0xFF))
                i = j
            elif e == "x" and i + 2 < n and sql[i + 2] in "0123456789abcdefABCDEF":
                j = i + 2
                while j < n and j < i + 4 and sql[j] in "0123456789abcdefABCDEF":
                    j += 1
                out.append(chr(int(sql[i + 2:j], 16)))
                i = j
            elif e in "uU":
                width = 4 if e == "u" else 8
                digits = sql[i + 2:i + 2 + width]
                if len(digits) != width or not all(d in "0123456789abcdefABCDEF" for d in digits):
                    raise GuardTokenizeError("INVALID_UNICODE_ESCAPE", i)
                code = int(digits, 16)
                if code > 0x10FFFF or code == 0:
                    raise GuardTokenizeError("INVALID_UNICODE_ESCAPE", i)
                out.append(chr(code))
                i += 2 + width
            else:
                out.append(e)
                i += 2
            continue
        out.append(c)
        i += 1
    raise GuardTokenizeError("UNTERMINATED_STRING", start)


def _read_quoted_ident(sql: str, i: int) -> tuple[str, int]:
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
                raise GuardTokenizeError("EMPTY_QUOTED_IDENTIFIER", start)
            return "".join(out), i + 1
        out.append(c)
        i += 1
    raise GuardTokenizeError("UNTERMINATED_QUOTED_IDENTIFIER", start)


def _read_operator(sql: str, i: int) -> int:
    """Trả vị trí kết thúc toán tử bắt đầu tại ``i`` theo quy tắc lexer PostgreSQL."""
    n = len(sql)
    j = i
    while j < n and sql[j] in _OP_CHARS:
        if j > i and (sql.startswith("--", j) or sql.startswith("/*", j)):
            break
        j += 1
    # Toán tử nhiều ký tự không được kết thúc bằng + hoặc - trừ khi chứa ký tự đặc biệt.
    while j - i > 1 and sql[j - 1] in "+-" and not any(ch in _OP_SPECIAL for ch in sql[i:j]):
        j -= 1
    return j


def tokenize(sql: str) -> list[Token]:
    """Tách ``sql`` thành token, bỏ khoảng trắng và comment.

    Raise ``GuardTokenizeError`` khi gặp NUL, dollar-quote/``$``, string, comment hoặc
    quoted identifier không đóng, hoặc ký tự không nhận diện được.
    """
    if "\x00" in sql:
        raise GuardTokenizeError("NUL_CHAR", sql.index("\x00"))
    tokens: list[Token] = []
    i = 0
    n = len(sql)
    while i < n:
        c = sql[i]
        if c in _WHITESPACE:
            i += 1
            continue
        if sql.startswith("--", i):
            while i < n and sql[i] not in "\r\n":
                i += 1
            continue
        if sql.startswith("/*", i):
            i = _skip_block_comment(sql, i)
            continue
        if c == "$":
            raise GuardTokenizeError("DOLLAR_QUOTE", i)
        if c in "eE" and i + 1 < n and sql[i + 1] == "'":
            value, j = _read_escape_string(sql, i + 1)
            tokens.append(Token("STRING", value, i, sql[i:j]))
            i = j
            continue
        if _is_ident_start(c):
            j = i + 1
            while j < n and _is_ident_cont(sql[j]):
                j += 1
            tokens.append(Token("WORD", sql[i:j], i, sql[i:j]))
            i = j
            continue
        if c == "'":
            value, j = _read_standard_string(sql, i)
            tokens.append(Token("STRING", value, i, sql[i:j]))
            i = j
            continue
        if c == '"':
            value, j = _read_quoted_ident(sql, i)
            tokens.append(Token("QIDENT", value, i, sql[i:j]))
            i = j
            continue
        if c.isascii() and (c.isdigit() or (c == "." and i + 1 < n and sql[i + 1].isascii() and sql[i + 1].isdigit())):
            m = _NUMBER_RE.match(sql, i)
            assert m is not None  # bắt đầu bằng chữ số hoặc ".<số>" luôn khớp
            j = m.end()
            if j < n and (_is_ident_cont(sql[j])):
                raise GuardTokenizeError("TRAILING_JUNK_AFTER_NUMBER", i)
            tokens.append(Token("NUMBER", sql[i:j], i, sql[i:j]))
            i = j
            continue
        if c == ":":
            if sql.startswith("::", i):
                tokens.append(Token("PUNCT", "::", i, "::"))
                i += 2
            else:
                tokens.append(Token("PUNCT", ":", i, ":"))
                i += 1
            continue
        if c in _PUNCT_CHARS:
            tokens.append(Token("PUNCT", c, i, c))
            i += 1
            continue
        if c in _OP_CHARS:
            j = _read_operator(sql, i)
            tokens.append(Token("OP", sql[i:j], i, sql[i:j]))
            i = j
            continue
        raise GuardTokenizeError("UNEXPECTED_CHAR", i)
    return tokens


# ---------------------------------------------------------------------------
# check
# ---------------------------------------------------------------------------


def check(sql: str | bytes) -> GuardDecision:
    """Quyết định câu lệnh có được gửi tới CCP_DB hay không (default deny)."""
    if isinstance(sql, (bytes, bytearray)):
        try:
            sql = bytes(sql).decode("utf-8")
        except UnicodeDecodeError:
            return GuardDecision.deny("TOKENIZE_ERROR:INVALID_UTF8")
    if not isinstance(sql, str):
        return GuardDecision.deny("NOT_A_STRING")

    # Quy tắc 1: tokenize.
    try:
        tokens = tokenize(sql)
    except GuardTokenizeError as exc:
        return GuardDecision.deny(f"TOKENIZE_ERROR:{exc.code}")

    # Quy tắc 2: đúng một câu lệnh, cho phép một ';' cuối.
    if tokens and tokens[-1].is_punct(";"):
        tokens = tokens[:-1]
    if not tokens:
        return GuardDecision.deny("EMPTY_STATEMENT")
    if any(t.is_punct(";") for t in tokens):
        return GuardDecision.deny("MULTIPLE_STATEMENTS")

    # Quy tắc 3: word đầu tiên.
    first = tokens[0]
    if first.kind != "WORD" or first.folded not in ALLOWED_FIRST_WORDS:
        label = _ascii_upper(first.value) if first.kind == "WORD" else first.kind
        return GuardDecision.deny(f"FIRST_TOKEN_NOT_ALLOWED:{label}")

    # Quy tắc 4: từ khóa cấm (chỉ word chưa quote).
    for t in tokens:
        if t.kind == "WORD" and t.folded in FORBIDDEN_WORDS:
            return GuardDecision.deny(f"FORBIDDEN_KEYWORD:{_ascii_upper(t.value)}")

    # Quy tắc 5: lời gọi function và toán tử.
    reason = _check_calls_and_operators(tokens)
    if reason is not None:
        return GuardDecision.deny(reason)

    # Quy tắc 6, 7: SET và SHOW.
    if first.folded == "set":
        reason = _check_set(tokens)
        if reason is not None:
            return GuardDecision.deny(reason)
    elif first.folded == "show":
        if len(tokens) != 2 or tokens[1].kind != "WORD":
            return GuardDecision.deny("SHOW_NOT_ALLOWED")

    return GuardDecision.allow()


def _check_calls_and_operators(tokens: list[Token]) -> str | None:
    for idx, t in enumerate(tokens):
        if t.kind == "OP":
            if t.value not in ALLOWED_OPERATORS:
                return f"FORBIDDEN_OPERATOR:{t.value}"
            continue
        if not t.is_punct("(") or idx == 0:
            continue
        prev = tokens[idx - 1]
        if prev.kind == "QIDENT":
            return "QUOTED_IDENTIFIER_CALL"
        if prev.kind != "WORD":
            continue
        name = prev.folded
        before = tokens[idx - 2] if idx >= 2 else None
        if before is not None and before.is_punct("."):
            # Lời gọi có tiền tố schema: chỉ pg_catalog.<function trong allow-list>.
            schema = tokens[idx - 3] if idx >= 3 else None
            if schema is None or schema.kind != "WORD" or schema.folded != ALLOWED_FUNCTION_SCHEMA:
                return "FUNCTION_SCHEMA_NOT_ALLOWED"
            if idx >= 4 and tokens[idx - 4].is_punct("."):
                return "FUNCTION_SCHEMA_NOT_ALLOWED"
            if name not in ALLOWED_FUNCTIONS:
                return f"FUNCTION_NOT_ALLOWED:{_ascii_upper(prev.value)}"
            continue
        if name in ALLOWED_FUNCTIONS or name in PAREN_KEYWORDS:
            continue
        if before is not None and (before.is_punct("::") or before.is_word("as")):
            continue
        return f"FUNCTION_NOT_ALLOWED:{_ascii_upper(prev.value)}"
    return None


def _check_set(tokens: list[Token]) -> str | None:
    i = 1
    if i < len(tokens) and tokens[i].is_word("session"):
        i += 1
    if i >= len(tokens) or tokens[i].kind != "WORD":
        return "SET_NOT_ALLOWED"
    param = tokens[i].folded
    if param not in ALLOWED_SET_PARAMS:
        return f"SET_PARAM_NOT_ALLOWED:{_ascii_upper(tokens[i].value)}"
    i += 1
    if i >= len(tokens) or not (
        (tokens[i].kind == "OP" and tokens[i].value == "=") or tokens[i].is_word("to")
    ):
        return "SET_NOT_ALLOWED"
    value = tokens[i + 1:]
    if not _is_single_set_value(value):
        return "SET_VALUE_NOT_ALLOWED"
    if param == "default_transaction_read_only" and not (
        len(value) == 1 and value[0].is_word("on")
    ):
        return "SET_READ_ONLY_OFF_NOT_ALLOWED"
    return None


def _is_single_set_value(value: list[Token]) -> bool:
    if len(value) == 1:
        return value[0].kind in ("WORD", "NUMBER", "STRING")
    if len(value) == 2:
        return value[0].kind == "OP" and value[0].value in ("+", "-") and value[1].kind == "NUMBER"
    return False


def assert_allowed(sql: str | bytes, secrets: Iterable[str] = ()) -> None:
    """Raise ``GuardViolation`` (SQL đã mask) khi ``check`` từ chối câu lệnh."""
    decision = check(sql)
    if not decision.allowed:
        text = sql.decode("utf-8", errors="replace") if isinstance(sql, (bytes, bytearray)) else str(sql)
        raise GuardViolation(decision.reason or "DENIED", text, secrets)
