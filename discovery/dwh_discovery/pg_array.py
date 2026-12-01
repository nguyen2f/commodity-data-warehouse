"""Đọc/ghi literal mảng một chiều của PostgreSQL (Requirement 8.4).

Dùng cho ``pg_stats.most_common_vals::text`` (Q09): giá trị trả về là văn bản dạng
``{a,b,"c d",NULL,"NULL",""}``. Quy tắc theo ``array_out``/``array_in`` của PostgreSQL:

- Phần tử ngăn cách bằng ``delimiter`` (mặc định ``,``; kiểu ``box`` dùng ``;``).
- Phần tử được đặt trong ``"..."`` khi rỗng, bằng ``NULL`` (không phân biệt hoa thường),
  hoặc chứa ``{``, ``}``, ``"``, ``\\``, ký tự phân cách hay khoảng trắng.
  Bên trong dấu nháy, ``\\`` và ``"`` được escape bằng ``\\``.
- ``NULL`` không quote (không phân biệt hoa thường) là phần tử null, trả về ``None``.
- Phần tử không quote bỏ khoảng trắng đầu/cuối; ``\\x`` trong phần tử không quote cho ``x``.
- Tiền tố chiều ``[lo:hi]=`` (khi cận dưới khác 1) được bỏ qua.

Mảng lồng (phần tử là ``{...}`` không quote) không phải dạng một chiều; parser giữ nguyên
văn bản của mảng con làm một phần tử chuỗi để không làm mất dữ liệu.
"""

from __future__ import annotations

__all__ = ["PgArrayError", "parse_pg_array", "render_pg_array"]

# Khoảng trắng theo array_isspace() của PostgreSQL.
_PG_SPACE = frozenset(" \t\n\r\v\f")
_SPECIAL = frozenset('{}"\\')


class PgArrayError(ValueError):
    """Literal mảng không đúng cú pháp."""


def _needs_quote(value: str, delimiter: str) -> bool:
    if value == "" or value.lower() == "null":
        return True
    return any(ch in _SPECIAL or ch in _PG_SPACE or ch == delimiter for ch in value)


def _quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def render_pg_array(values: list[str | None], delimiter: str = ",") -> str:
    """Render danh sách thành literal mảng một chiều; ``None`` thành ``NULL`` không quote."""
    if len(delimiter) != 1 or delimiter in _SPECIAL or delimiter in _PG_SPACE:
        raise ValueError("delimiter phải là một ký tự không đặc biệt")
    parts: list[str] = []
    for v in values:
        if v is None:
            parts.append("NULL")
        elif not isinstance(v, str):
            raise TypeError("phần tử phải là str hoặc None")
        elif _needs_quote(v, delimiter):
            parts.append(_quote(v))
        else:
            parts.append(v)
    return "{" + delimiter.join(parts) + "}"


def _strip_dimensions(text: str) -> str:
    """Bỏ tiền tố ``[lo:hi]...=`` nếu có."""
    if not text.startswith("["):
        return text
    eq = text.find("=")
    if eq == -1:
        raise PgArrayError("thiếu '=' sau phần khai báo chiều")
    return text[eq + 1 :].lstrip("".join(_PG_SPACE))


def parse_pg_array(text: str, delimiter: str = ",") -> list[str | None]:
    """Parse literal mảng một chiều thành danh sách chuỗi, ``NULL`` không quote → ``None``."""
    if not isinstance(text, str):
        raise TypeError("text phải là str")
    if len(delimiter) != 1 or delimiter in _SPECIAL or delimiter in _PG_SPACE:
        raise ValueError("delimiter phải là một ký tự không đặc biệt")

    s = _strip_dimensions(text.strip("".join(_PG_SPACE)))
    n = len(s)
    if n < 2 or s[0] != "{" or s[-1] != "}":
        raise PgArrayError("literal mảng phải nằm trong '{' và '}'")

    i = 1
    end = n - 1  # vị trí '}' đóng
    out: list[str | None] = []

    def skip_space(pos: int) -> int:
        while pos < end and s[pos] in _PG_SPACE:
            pos += 1
        return pos

    i = skip_space(i)
    if i == end:
        return out  # mảng rỗng "{}"

    while True:
        i = skip_space(i)
        if i >= end:
            raise PgArrayError("thiếu phần tử sau dấu phân cách")
        ch = s[i]
        if ch == '"':
            buf: list[str] = []
            i += 1
            while True:
                if i >= end:
                    raise PgArrayError("chuỗi trong nháy kép không đóng")
                c = s[i]
                if c == "\\":
                    if i + 1 >= end:
                        raise PgArrayError("escape '\\' ở cuối literal")
                    buf.append(s[i + 1])
                    i += 2
                elif c == '"':
                    i += 1
                    break
                else:
                    buf.append(c)
                    i += 1
            out.append("".join(buf))
            i = skip_space(i)
        elif ch == "{":
            # Mảng con: giữ nguyên văn bản (kể cả phần trong nháy) làm một phần tử.
            start = i
            depth = 0
            in_quote = False
            while i < end:
                c = s[i]
                if in_quote:
                    if c == "\\":
                        i += 1
                    elif c == '"':
                        in_quote = False
                elif c == '"':
                    in_quote = True
                elif c == "{":
                    depth += 1
                elif c == "}":
                    depth -= 1
                    if depth == 0:
                        i += 1
                        break
                i += 1
            else:
                raise PgArrayError("mảng con không đóng")
            out.append(s[start:i])
            i = skip_space(i)
        else:
            buf = []
            trailing_raw = 0  # số ký tự khoảng trắng chưa escape ở cuối buf
            escaped = False  # giống PostgreSQL: có escape thì không phải NULL
            while i < end and s[i] != delimiter:
                c = s[i]
                if c == "\\":
                    if i + 1 >= end:
                        raise PgArrayError("escape '\\' ở cuối literal")
                    buf.append(s[i + 1])
                    trailing_raw = 0
                    escaped = True
                    i += 2
                    continue
                if c in '{}"':
                    raise PgArrayError(f"ký tự {c!r} không hợp lệ trong phần tử không quote")
                buf.append(c)
                trailing_raw = trailing_raw + 1 if c in _PG_SPACE else 0
                i += 1
            if trailing_raw:
                del buf[-trailing_raw:]
            if not buf and not escaped:
                raise PgArrayError("phần tử không quote bị rỗng")
            token = "".join(buf)
            out.append(None if not escaped and token.lower() == "null" else token)

        if i == end:
            return out
        if s[i] != delimiter:
            raise PgArrayError(f"cần dấu phân cách {delimiter!r} giữa các phần tử")
        i += 1
