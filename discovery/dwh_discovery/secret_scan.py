"""Quét Secret trong Git_Repo trước khi bàn giao (Requirement 19).

Phạm vi ``scan``: mọi file văn bản dưới ``root`` trừ Env_File (``root/.env``), thư mục
``.git/`` và các đường dẫn trong ``exclude``. Local_Only_Artifact (``docs/*.md``,
``discovery/output/**`` gồm Confirmed_Meanings_File) **được** quét. File nhị phân (có byte
NUL), symlink và file không đọc được không được quét và được ghi vào ``skipped_files``.

Finding chỉ gồm ``file`` (đường dẫn tương đối, dạng ``/``), ``line`` (bắt đầu từ 1) và
``kind``; không bao giờ chứa giá trị Secret hay nội dung dòng (Req 19.2).

Các loại finding:

``PASSWORD_VALUE``
    Giá trị ``CCP_DB_PASSWORD`` / ``EXCHANGE_DB_PASSWORD`` (khi có), ở dạng nguyên văn và
    các dạng URL-encoded do ``masking.secret_variants`` sinh ra. Quét trên toàn văn bản,
    kể cả file ``.py`` (password nằm trong comment cũng là rò rỉ).

    **Quy tắc ranh giới token.** Một lần xuất hiện chỉ được tính khi nó đứng riêng thành
    một token: nếu ký tự đầu của biến thể là chữ/số (``str.isalnum``) thì ký tự ngay trước
    nó không được là chữ/số; tương tự cho ký tự cuối và ký tự ngay sau. Ký tự đầu/cuối của
    biến thể không phải chữ/số thì phía đó không bị ràng buộc. ``_`` và mọi dấu câu được
    coi là ranh giới.

    Lý do: password ngắn dạng số có thể trùng ngẫu nhiên với chuỗi con của literal dài hơn
    trong mã nguồn (bảng chữ số ``"0123456789abcdef"`` của bộ giải mã escape, bảng ký tự
    trong test). Các chuỗi đó không làm lộ password, nhưng so khớp chuỗi con thuần sẽ làm
    lần chạy thật luôn "chưa đạt". Mọi ngữ cảnh mà một password thực sự xuất hiện như một
    giá trị đều có ranh giới: trong nháy (``"…"``, ``'…'``), sau ``=``/``:``, trong URI
    (``:…@``), sau khoảng trắng, đầu/cuối dòng, sau ``_`` (``PASS_…``), dạng URL-encoded.

    Trade-off: password bị dán liền với chữ/số khác (ví dụ ``ab<password>cd``) không được
    báo dưới dạng ``PASSWORD_VALUE``. Trường hợp này không phân biệt được với trùng ngẫu
    nhiên; phép gán mật khẩu vẫn bị ``PASSWORD_ASSIGNMENT`` bắt và URI có mật khẩu vẫn
    bị ``CONNECTION_URI`` bắt bất kể giá trị.

``CONNECTION_URI``
    URI ``postgres://`` / ``postgresql://`` có phần ``<user>:<mật khẩu>@``, hoặc chuỗi kết
    nối libpq dạng ``key=value`` có khóa mật khẩu với giá trị không phải placeholder, cùng
    ít nhất một khóa libpq khác (``host``, ``hostaddr``, ``port``, ``dbname``, ``user``)
    trên cùng dòng. URI được quét trên toàn văn bản. Trong file ``.py``, mẫu libpq chỉ xét
    nội dung string literal (kể cả docstring), vì lời gọi hàm có keyword argument như
    ``connect(host=..., user=..., <khóa mật khẩu>=biến)`` không phải chuỗi kết nối.

``PASSWORD_ASSIGNMENT``
    Từ khóa ``password``/``passwd``/``pwd`` (không phân biệt hoa thường), theo sau là
    ``=`` hoặc ``:`` và một giá trị không rỗng, không phải placeholder ``<...>`` (kể cả
    placeholder có khoảng trắng bên trong) và không phải giá trị đã che (chỉ gồm ``*``).
    Giá trị được bỏ nháy và dấu câu bao ngoài trước khi xét. Trong file ``.py`` chỉ xét
    nội dung string literal (gồm phần văn bản của f-string) **không phải docstring**:
    docstring là văn xuôi tài liệu giống comment, nơi cụm "mật khẩu: không log" là mô tả
    chứ không phải phép gán. Password thật nằm trong docstring vẫn bị ``PASSWORD_VALUE``
    bắt (quét toàn văn bản). Nếu file ``.py`` không tokenize/parse được thì mọi mẫu được
    xét trên toàn văn bản (thiên về an toàn).

Một dòng có thể sinh nhiều finding khác ``kind``; mỗi cặp ``(file, line, kind)`` xuất hiện
tối đa một lần. Kết quả được sắp theo ``(file, line, kind)``.

Module này không đọc Env_File; tập Secret được truyền vào từ ``AppConfig.secrets``.
"""

from __future__ import annotations

import ast
import io
import os
import re
import tokenize
from collections.abc import Iterable
from pathlib import Path

from dwh_discovery.masking import secret_variants
from dwh_discovery.models import SecretFinding, SecretScanResult

ENV_FILE_NAME = ".env"
GIT_DIR_NAME = ".git"

_CONNECTION_URI = re.compile(r"postgres(?:ql)?://[^:\s/]+:[^@\s]+@", re.IGNORECASE)
_LIBPQ_PASSWORD = re.compile(r"(?i)(?<![\w.])password\s*=\s*([^\s'\"]+)")
_LIBPQ_OTHER_KEY = re.compile(r"(?i)(?<![\w.])(?:host|hostaddr|port|dbname|user)\s*=\s*[^\s'\"]+")
# Nhánh đầu nhận nguyên placeholder có khoảng trắng bên trong, ví dụ ``<gia tri mau>``.
_PASSWORD_ASSIGNMENT = re.compile(r"(?i)(password|passwd|pwd)\s*[=:]\s*(<[^<>\n]*>|\S+)")

_VALUE_STRIP = "\"'`,;()[]{}"
# Giá trị chỉ là tham chiếu biến môi trường (`${NAME}` / `$NAME`, có thể bọc nháy) → không phải bí mật.
_ENV_VAR_REFERENCE = re.compile(r"""(["']?)\$(?:\{[A-Za-z_][A-Za-z0-9_]*\}|[A-Za-z_][A-Za-z0-9_]*)\1""")


# ---------------------------------------------------------------------------
# Hàm phụ trợ
# ---------------------------------------------------------------------------


def _line_starts(text: str) -> list[int]:
    starts = [0]
    pos = text.find("\n")
    while pos != -1:
        starts.append(pos + 1)
        pos = text.find("\n", pos + 1)
    return starts


def _line_of(starts: list[int], offset: int) -> int:
    lo, hi = 0, len(starts) - 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if starts[mid] <= offset:
            lo = mid
        else:
            hi = mid - 1
    return lo + 1


def _is_token(text: str, start: int, end: int) -> bool:
    """Quy tắc ranh giới token cho ``text[start:end]`` (xem docstring module)."""
    if text[start].isalnum() and start > 0 and text[start - 1].isalnum():
        return False
    if text[end - 1].isalnum() and end < len(text) and text[end].isalnum():
        return False
    return True


def _is_placeholder(value: str) -> bool:
    v = value.strip(_VALUE_STRIP)
    if not v:
        return True
    if v.startswith("<") and v.endswith(">"):
        return True
    return set(v) == {"*"}


def _password_value_lines(text: str, variants: list[str], starts: list[int]) -> set[int]:
    lines: set[int] = set()
    for v in variants:
        pos = text.find(v)
        while pos != -1:
            if _is_token(text, pos, pos + len(v)):
                lines.add(_line_of(starts, pos))
            pos = text.find(v, pos + 1)
    return lines


def _uri_in(line: str) -> bool:
    return _CONNECTION_URI.search(line) is not None


def _libpq_in(line: str) -> bool:
    if not _LIBPQ_OTHER_KEY.search(line):
        return False
    return any(not _is_placeholder(m.group(1)) for m in _LIBPQ_PASSWORD.finditer(line))


def _assignment_in(segment: str) -> bool:
    for m in _PASSWORD_ASSIGNMENT.finditer(segment):
        if not _is_placeholder(m.group(2)) and not _ENV_VAR_REFERENCE.fullmatch(m.group(2)):
            return True
    return False


def _docstring_starts(text: str) -> set[tuple[int, int]] | None:
    """Vị trí ``(dòng, cột)`` bắt đầu của docstring module/class/function; ``None`` nếu lỗi cú pháp."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return None
    starts: set[tuple[int, int]] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                starts.add((body[0].value.lineno, body[0].value.col_offset))
    return starts


def _python_string_segments(text: str) -> tuple[list[tuple[int, str]], list[tuple[int, str]]] | None:
    """Trả ``(mọi string literal, string literal không phải docstring)``.

    Mỗi phần tử là ``(dòng bắt đầu, nội dung token)``. ``None`` nếu không tokenize/parse được.
    """
    docstrings = _docstring_starts(text)
    if docstrings is None:
        return None
    fstring_middle = getattr(tokenize, "FSTRING_MIDDLE", None)
    all_segments: list[tuple[int, str]] = []
    code_segments: list[tuple[int, str]] = []
    try:
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type == tokenize.STRING or (fstring_middle is not None and tok.type == fstring_middle):
                seg = (tok.start[0], tok.string)
                all_segments.append(seg)
                if tok.type != tokenize.STRING or (tok.start[0], tok.start[1]) not in docstrings:
                    code_segments.append(seg)
    except (tokenize.TokenError, SyntaxError, IndentationError):
        return None
    return all_segments, code_segments


def _segment_lines(segments: list[tuple[int, str]], predicate) -> set[int]:
    lines: set[int] = set()
    for first_line, segment in segments:
        for offset, line in enumerate(segment.split("\n")):
            if predicate(line):
                lines.add(first_line + offset)
    return lines


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


def find_secrets(path: str, text: str, secrets: Iterable[str | None]) -> list[SecretFinding]:
    """Tìm Secret trong nội dung ``text`` của file ``path``. Finding không chứa giá trị."""
    if not text:
        return []
    found: set[tuple[int, str]] = set()
    variants = secret_variants(secrets)
    if variants:
        starts = _line_starts(text)
        found.update((n, "PASSWORD_VALUE") for n in _password_value_lines(text, variants, starts))
    whole = [(1, text)]
    py = _python_string_segments(text) if path.lower().endswith(".py") else None
    literal_segments, code_segments = py if py is not None else (whole, whole)

    uri_lines = _segment_lines(whole, _uri_in) | _segment_lines(literal_segments, _libpq_in)
    found.update((n, "CONNECTION_URI") for n in uri_lines)
    found.update((n, "PASSWORD_ASSIGNMENT") for n in _segment_lines(code_segments, _assignment_in))
    return [SecretFinding(file=path, line=n, kind=k) for n, k in sorted(found)]  # type: ignore[arg-type]


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("latin-1")  # không mất byte nào; password ASCII vẫn khớp


def _resolved(p: Path) -> Path:
    try:
        return p.resolve()
    except OSError:
        return p.absolute()


def scan(root: Path, secrets: Iterable[str | None], exclude: Iterable[Path] = ()) -> SecretScanResult:
    """Quét mọi file văn bản dưới ``root`` trừ ``root/.env``, ``.git/`` và ``exclude``.

    ``exclude`` có thể chứa file hoặc thư mục (tuyệt đối hoặc tương đối ``root``).
    ``passed`` đúng khi và chỉ khi không có finding (Req 19.2, 19.3).
    """
    root = Path(root)
    root_abs = _resolved(root)
    secret_list = [s for s in secrets if s]
    excluded = {_resolved(root / ENV_FILE_NAME)}
    for e in exclude:
        e = Path(e)
        excluded.add(_resolved(e if e.is_absolute() else root / e))

    def is_excluded(p: Path) -> bool:
        rp = _resolved(p)
        return any(rp == x or x in rp.parents for x in excluded)

    findings: list[SecretFinding] = []
    skipped: list[str] = []

    for dirpath, dirnames, filenames in os.walk(root_abs, followlinks=False):
        current = Path(dirpath)
        keep: list[str] = []
        for d in sorted(dirnames):
            full = current / d
            if d == GIT_DIR_NAME or is_excluded(full):
                continue
            if full.is_symlink():
                skipped.append(full.relative_to(root_abs).as_posix())
                continue
            keep.append(d)
        dirnames[:] = keep

        for name in sorted(filenames):
            full = current / name
            rel = full.relative_to(root_abs).as_posix()
            if name == GIT_DIR_NAME or is_excluded(full):  # .git có thể là file (worktree)
                continue
            if full.is_symlink():
                skipped.append(rel)
                continue
            try:
                data = full.read_bytes()
            except OSError:
                skipped.append(rel)
                continue
            if b"\x00" in data:
                skipped.append(rel)
                continue
            findings.extend(find_secrets(rel, _decode(data), secret_list))

    findings.sort(key=lambda f: (f.file, f.line, f.kind))
    skipped.sort()
    return SecretScanResult(passed=not findings, findings=findings, skipped_files=skipped)
