"""Vệ sinh công bố Phase 4 và append phần còn thiếu của ``.gitignore``/``README.md`` (Req 13, 11.3).

Phạm vi quét (Phase4_Committable_File): file Committable theo
``git ls-files -z --cached --others --exclude-standard`` thuộc ``analytics/**`` trừ
``analytics/local/**``, cộng ``PHASE4_EXTRA_FILES`` và hai file gốc ``README.md``, ``.gitignore``
(quét toàn bộ nội dung, không chỉ phần Phase 4 append; chặt hơn, giống Phase 2/3).

=========================================  ===================================================  ======================
Quy tắc                                    File áp dụng                                         ``kind``
=========================================  ===================================================  ======================
Secret, IP private, host nguồn             Mọi file trong phạm vi (``hygiene.scan_text`` Phase  ``PRIVATE_IP``,
                                           2 với ``find_secrets``/``find_private_ips`` Phase 1)  ``PASSWORD_VALUE``,
                                                                                                ``CONNECTION_URI``,
                                                                                                ``PASSWORD_ASSIGNMENT``,
                                                                                                ``HOST_VALUE``
Tên schema nguồn, ``<bảng>.<cột>`` nguồn   Mọi file trong phạm vi (``find_source_refs``)        ``SOURCE_SCHEMA_NAME``,
                                                                                                ``SOURCE_COLUMN_REF``
String literal SQL bằng giá trị mã         ``*.sql`` (``find_code_literals`` Phase 2)           ``CODE_VALUE_LITERAL``,
                                                                                                ``LEX_ERROR``
Chuỗi ``"..."`` bằng giá trị mã            ``*.pq``, ``*.dax`` (``find_quoted_code_values``)    ``CODE_VALUE_LITERAL``
IP literal, IPv6 loopback, ``localhost``   ``analytics/powerbi/**`` (``find_host_literals``)    ``HOST_LITERAL``
Local_Only_Artifact bị ignore              ``REQUIRED_IGNORED`` (``git check-ignore``)          ``NOT_IGNORED``
Local_Only_Artifact lọt vào Committable    File ``analytics/local/**`` còn trong danh sách      ``LOCAL_ONLY_VISIBLE``
                                           Committable sau khi append ``.gitignore``
=========================================  ===================================================  ======================

Bảo mật (Req 13.2, 13.5):

- Tên schema nguồn, Core_Tables và giá trị mã đọc lúc chạy từ Phase1_Snapshot qua
  ``hygiene.source_names_from_snapshot`` của Phase 2; module này không chứa literal nào trong số đó.
- Env_File chỉ được đọc trong bộ nhớ, qua ``hygiene.read_scan_secrets`` của Phase 2; bộ parse bọc
  ``parse_env_file`` của Phase 1 giữ lại thêm mật khẩu và host (không loopback) của đích ``DWH_DB_*``
  ngay ở lần đọc đó. Không in, không log, không ghi giá trị nào.
- ``HygieneFinding`` chỉ có ``file``, ``line``, ``kind``.
- Mọi lệnh git đi qua ``GitRunner`` của Phase 1 (allow-list lệnh chỉ đọc); ``GitGuardViolation``
  được raise lên cho CLI.

Phần append (``plan_gitignore``, ``plan_readme``, ``append_missing``) là hàm thuần; ``apply_appends``
chỉ mở file ở chế độ ``"a"`` và không ghi khi không thiếu gì.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from .models import HygieneFinding, HygieneResult
from .paths import (
    ANALYTICS_DIR,
    CHECKPOINT_P4_PATH,
    DASHBOARD_PATH,
    ENV_RESOLUTION,
    KPI_RESULTS_PATH,
    LOCAL_GUIDE_PATH,
    MOCKUP_PATH,
    POWERBI_DIR,
    RECONCILIATION_PATH,
    REPO_ROOT,
    SNAPSHOT_PATH,
    VIEW_MIGRATION_PATH,
    WAREHOUSE_DIR,
    environment,
)

__all__ = [
    "APPEND_TARGETS",
    "AppendError",
    "GITIGNORE_LINES",
    "GITIGNORE_PATTERN",
    "PHASE4_EXTRA_FILES",
    "PHASE4_ROOT_FILES",
    "PHASE4_SCOPE_DIRS",
    "README_HEADING",
    "REQUIRED_IGNORED",
    "append_missing",
    "apply_appends",
    "find_host_literals",
    "find_quoted_code_values",
    "is_phase4_committable",
    "load_snapshot",
    "plan_gitignore",
    "plan_readme",
    "read_scan_secrets_p4",
    "run_hygiene",
]


def _rel(path: Path) -> str:
    return path.relative_to(REPO_ROOT).as_posix()


def _norm(relpath: str) -> str:
    p = relpath.replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


# ---------------------------------------------------------------------------
# Phạm vi
# ---------------------------------------------------------------------------

PHASE4_SCOPE_DIRS: tuple[str, ...] = (_rel(ANALYTICS_DIR),)

# Env_Local_Root của cả ba môi trường (dev, stg, uat), không phụ thuộc Current_Branch (dwh-env-config
# Req 11.2, D-EC-7).
_ACTIVE_ROOTS = ENV_RESOLUTION.roots
_ENV_ROOTS = tuple(environment.roots_for(e, REPO_ROOT) for e in environment.VALID_ENVS)
_LOCAL_PREFIXES = tuple(_rel(r.analytics_local) + "/" for r in _ENV_ROOTS)


def _in_env(roots: Any, root_name: str, path: Path) -> str:
    """``path`` (trong Env_Local_Root ``root_name`` của Active_Environment) đặt lại vào ``roots``."""
    return _rel(getattr(roots, root_name) / path.relative_to(getattr(_ACTIVE_ROOTS, root_name)))


_POWERBI_PREFIX = _rel(POWERBI_DIR) + "/"

PHASE4_EXTRA_FILES: tuple[str, ...] = (
    _rel(VIEW_MIGRATION_PATH),
    _rel(WAREHOUSE_DIR / "tests" / "unit" / "test_migration_set.py"),
    # Test Phase 2 được Phase 4 sửa ở checkpoint 5 (cũng có trong ``report_p4.PHASE4_COMMITTABLE``).
    _rel(WAREHOUSE_DIR / "tests" / "unit" / "test_appenders.py"),
    _rel(WAREHOUSE_DIR / "tests" / "integration" / "test_apply_and_verify.py"),
    _rel(WAREHOUSE_DIR / "tests" / "integration" / "test_mapping_checker_real.py"),
    _rel(WAREHOUSE_DIR / "tests" / "integration" / "test_reapply_idempotent.py"),
)

# File gốc Phase 4 chỉ append; được quét toàn bộ nội dung.
PHASE4_ROOT_FILES: tuple[str, ...] = (".gitignore", "README.md")

# Local_Only_Artifact bắt buộc bị ``.gitignore`` bỏ qua (Req 13.4), lặp cho cả ba môi trường theo thứ tự
# dev, stg, uat. Đường dẫn chưa tồn tại vẫn kiểm được.
_REQUIRED_LOCAL: tuple[tuple[str, Path], ...] = (
    ("analytics_local", KPI_RESULTS_PATH),
    ("analytics_local", RECONCILIATION_PATH),
    ("analytics_local", CHECKPOINT_P4_PATH),
    ("analytics_local", MOCKUP_PATH),
    ("analytics_local", DASHBOARD_PATH),
    ("docs", LOCAL_GUIDE_PATH),
)
REQUIRED_IGNORED: tuple[str, ...] = tuple(
    _in_env(roots, name, path) for roots in _ENV_ROOTS for name, path in _REQUIRED_LOCAL
)

_SCOPE_PREFIXES = tuple(d + "/" for d in PHASE4_SCOPE_DIRS)
_QUOTED_CODE_SUFFIXES = (".pq", ".dax")
_SQL_SUFFIX = ".sql"

# Lệnh git chỉ đọc, khớp nguyên vẹn allow-list ``git_guard.ALLOWED_GIT`` của Phase 1.
_CMD_COMMITTABLE: tuple[str, ...] = ("ls-files", "-z", "--cached", "--others", "--exclude-standard")

_GIT_UNAVAILABLE_FILE = "."
_ENV_FILE = ".env"
_SNAPSHOT_RELPATH = _rel(SNAPSHOT_PATH)

# Biến của đích External Phase 3, thêm vào tập so khớp của Phase 2.
_DWH_PASSWORD_VARS: tuple[str, ...] = ("DWH_DB_PASSWORD",)
_DWH_HOST_VARS: tuple[str, ...] = ("DWH_DB_HOST",)


def is_phase4_committable(relpath: str) -> bool:
    """``analytics/**`` trừ ``analytics/local/**``, ``PHASE4_EXTRA_FILES`` hoặc ``PHASE4_ROOT_FILES``."""
    p = _norm(relpath)
    if p in PHASE4_EXTRA_FILES or p in PHASE4_ROOT_FILES:
        return True
    return p.startswith(_SCOPE_PREFIXES) and not p.startswith(_LOCAL_PREFIXES)


def _is_local_only(relpath: str) -> bool:
    p = _norm(relpath)
    return any(p.startswith(prefix) and len(p) > len(prefix) for prefix in _LOCAL_PREFIXES)


# ---------------------------------------------------------------------------
# Quy tắc thuần
# ---------------------------------------------------------------------------

_COMMENT_QUOTED = re.compile(r'"([^"\n]*)"')


def _quoted_strings(text: str) -> list[tuple[int, str]]:
    """``(dòng bắt đầu, giá trị)`` của mọi chuỗi ``"..."`` (``""`` là dấu nháy kép) trong M/DAX.

    Ngoài comment, bộ tách bỏ qua ``//`` tới cuối dòng và ``/* ... */`` để dấu nháy lẻ trong comment
    không làm lệch cặp nháy. Trong comment, chuỗi ``"..."`` trên cùng một dòng vẫn được trả về
    (giá trị mã nằm trong comment cũng không được công bố).
    """
    out: list[tuple[int, str]] = []
    n = len(text)
    i = 0
    line = 1

    def comment_strings(segment: str, first_line: int) -> None:
        for offset, part in enumerate(segment.split("\n")):
            for m in _COMMENT_QUOTED.finditer(part):
                out.append((first_line + offset, m.group(1)))

    while i < n:
        c = text[i]
        if c == "\n":
            line += 1
            i += 1
            continue
        if text.startswith("//", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
            comment_strings(text[i:j], line)
            i = j
            continue
        if text.startswith("/*", i):
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            comment_strings(text[i:j], line)
            line += text.count("\n", i, j)
            i = j
            continue
        if c == '"':
            start_line = line
            buf: list[str] = []
            j = i + 1
            while j < n:
                if text[j] == '"':
                    if j + 1 < n and text[j + 1] == '"':
                        buf.append('"')
                        j += 2
                        continue
                    break
                buf.append(text[j])
                j += 1
            line += text.count("\n", i, min(j, n))
            out.append((start_line, "".join(buf)))
            i = j + 1
            continue
        i += 1
    return out


def find_quoted_code_values(text: str, code_values: Iterable[str]) -> list[int]:
    """Số dòng (tăng dần, không trùng) có chuỗi ``"..."`` của M/DAX **bằng** một giá trị mã.

    So sánh nguyên văn (cùng quy tắc ``find_code_literals`` của Phase 2); giá trị mã rỗng bị bỏ qua.
    Không trả giá trị nào.
    """
    values = frozenset(v for v in code_values if v)
    if not values:
        return []
    return sorted({line for line, value in _quoted_strings(text) if value in values})


_IPV4_CANDIDATE = re.compile(r"(?<![\d.])\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}(?!\.?\d)", re.ASCII)
_IPV6_CANDIDATE = re.compile(r"(?<![0-9A-Za-z:])[0-9A-Fa-f]{0,4}(?::[0-9A-Fa-f]{0,4}){2,7}(?![0-9A-Za-z:])")
_LOOPBACK_NAME = re.compile(r"(?<![\w.-])local" r"host(?![\w-])", re.IGNORECASE)


def _line_has_host_literal(line: str) -> bool:
    if _LOOPBACK_NAME.search(line):
        return True
    for m in _IPV4_CANDIDATE.finditer(line):
        try:
            ipaddress.IPv4Address(m.group(0))
        except ValueError:
            continue
        return True
    for m in _IPV6_CANDIDATE.finditer(line):
        try:
            if ipaddress.IPv6Address(m.group(0)).is_loopback:
                return True
        except ValueError:
            continue
    return False


def find_host_literals(text: str) -> list[int]:
    """Số dòng (tăng dần) có IPv4 literal hợp lệ bất kỳ, IPv6 loopback hoặc tên loopback.

    Dùng cho ``analytics/powerbi/**``: mẫu Power BI chỉ được nhận host qua tham số ``DwhServer``.
    Chuỗi phiên bản 3 nhóm (``0.1.4``) hay 5 nhóm trở lên không bị nhận nhầm. Không trả chuỗi nào.
    """
    return [lineno for lineno, line in enumerate(text.split("\n"), start=1) if _line_has_host_literal(line)]


# ---------------------------------------------------------------------------
# Append .gitignore / README.md (Req 13.3)
# ---------------------------------------------------------------------------

# Mẫu Legacy_Layout cố định (không theo nhánh); ``analytics/local.*/`` của stg/uat đã có trong ``.gitignore``.
GITIGNORE_PATTERN = _rel(environment.roots_for("dev", REPO_ROOT).analytics_local) + "/"  # "analytics/local/"
GITIGNORE_LINES: tuple[str, ...] = (
    "# Phase 4 local-only (KPI_Results_File, Reconciliation_File, Dashboard_Mockup, Checkpoint_Report_P4)",
    GITIGNORE_PATTERN,
)
_GITIGNORE_EQUIVALENTS = frozenset(
    {GITIGNORE_PATTERN, GITIGNORE_PATTERN.rstrip("/"), "/" + GITIGNORE_PATTERN, "/" + GITIGNORE_PATTERN.rstrip("/")}
)

README_HEADING = "## Phân tích và Power BI (Phase 4)"

_UV_BASE = "uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10"
_UV_TEST = f"{_UV_BASE} --with pyyaml==6.0.2 --with pytest==8.3.4 --with hypothesis==6.122.3"
_CLI = "python -B -m dwh_analytics"

_README_LINES: tuple[str, ...] = (
    README_HEADING,
    "",
    "Analytics_Tool (`analytics/dwh_analytics`) tạo schema `mart` với các Analytics_View tính sẵn KPI"
    " (`warehouse/migrations/007_create_analytics_views.sql`), đối soát mọi view với một mô hình Python"
    " độc lập tính từ bảng Fact, và sinh mẫu Power BI cùng một mockup dashboard tĩnh.",
    "Tool chỉ kết nối DWH cục bộ (Embedded_PG bền `warehouse/local/dwh_pg/`, địa chỉ loopback);"
    " không kết nối CCP_DB, không chạy lại ETL và không chạy `git add`, `git commit` hay `git push`.",
    "Khi `.env` đặt `DWH_DB_*`, lệnh `mart-apply` và `reconcile` từ chối chạy.",
    "",
    "### Chuẩn bị",
    "",
    "1. Cài `uv`. Mọi lệnh ghim Python 3.12 và phiên bản từng thư viện; không cần cài PostgreSQL.",
    "2. DWH cục bộ đã được Phase 3 nạp dữ liệu.",
    "3. Power BI Desktop (nếu có) chạy trên cùng máy; xem `analytics/powerbi/README.md`.",
    "",
    "### Lệnh chạy",
    "",
    "Chạy trong thư mục `analytics`:",
    "",
    "```powershell",
    "# Lint tĩnh View_Migration và mẫu Power BI (không cần database)",
    f"{_UV_BASE} {_CLI} lint",
    "",
    "# Áp dụng Migration_Set (gồm 007) lên DWH cục bộ; số dòng mọi bảng phải không đổi",
    f"{_UV_BASE} {_CLI} mart-apply",
    "",
    "# Đối soát read-only mọi Analytics_View với mô hình tham chiếu",
    f"{_UV_BASE} {_CLI} reconcile",
    "",
    "# Sinh mockup dashboard, hướng dẫn Power BI cục bộ, quét vệ sinh công bố và báo cáo",
    f"{_UV_BASE} {_CLI} mockup",
    f"{_UV_BASE} {_CLI} guide",
    f"{_UV_BASE} {_CLI} hygiene",
    f"{_UV_BASE} {_CLI} report",
    "",
    "# Chuỗi đầy đủ: lint, mart-apply, reconcile, mockup, guide, hygiene, report",
    f"{_UV_BASE} {_CLI} run",
    "",
    "# Chạy test đầy đủ (gồm integration test trên Embedded_PG tạm với dữ liệu tổng hợp)",
    f"{_UV_TEST} python -B -m pytest tests -q",
    "",
    "# Chạy test nhanh, bỏ test cần Embedded_PG và git thật",
    f'{_UV_TEST} python -B -m pytest tests -q -m "not embedded_pg and not git"',
    "```",
    "",
    "### File chỉ lưu cục bộ của Phase 4",
    "",
    "Các file sau chứa số liệu hoặc giá trị kết nối cục bộ và bị `.gitignore` bỏ qua:",
    "",
    f"- `{_rel(KPI_RESULTS_PATH)}` (KPI_Results_File)",
    f"- `{_rel(RECONCILIATION_PATH)}` (Reconciliation_File)",
    f"- `{_rel(CHECKPOINT_P4_PATH)}` (Checkpoint_Report_P4)",
    f"- `{_rel(MOCKUP_PATH)}` (Dashboard_Mockup)",
    f"- `{_rel(LOCAL_GUIDE_PATH)}` (hướng dẫn Power BI kèm giá trị kết nối cục bộ)",
    "",
    "Tool kiểm tra trạng thái này bằng các lệnh git chỉ đọc (`git status`, `git ls-files`, `git check-ignore`).",
    "Data_Engineer tự quyết định commit, push và dựng file Power BI.",
)

APPEND_TARGETS: tuple[str, ...] = PHASE4_ROOT_FILES

_BOM = "\ufeff"


def _strip_bom(text: str) -> str:
    return text[1:] if text.startswith(_BOM) else text


def _detect_newline(text: str) -> str:
    idx = text.find("\n")
    if idx > 0 and text[idx - 1] == "\r":
        return "\r\n"
    return "\n"


def _render_append(existing: str, lines: Iterable[str], *, blank_line_before: bool = False) -> str:
    """Ghép ``lines`` theo kiểu xuống dòng của ``existing``; luôn kết thúc bằng xuống dòng."""
    nl = _detect_newline(existing)
    body = _strip_bom(existing)
    prefix = ""
    if body and not body.endswith(("\n", "\r")):
        prefix += nl
    if blank_line_before and body:
        prefix += nl
    return prefix + nl.join(lines) + nl


def plan_gitignore(text: str) -> str | None:
    """Phần cần append vào ``.gitignore`` để có ``analytics/local/``; ``None`` khi đã có.

    Dòng comment (``# analytics/local/``) không được tính.
    """
    if any(line.strip() in _GITIGNORE_EQUIVALENTS for line in _strip_bom(text).splitlines()):
        return None
    return _render_append(text, GITIGNORE_LINES)


def plan_readme(text: str) -> str | None:
    """Mục Phase 4 cần append vào ``README.md``; ``None`` khi heading ``README_HEADING`` đã có."""
    if any(line.strip() == README_HEADING for line in _strip_bom(text).splitlines()):
        return None
    return _render_append(text, _README_LINES, blank_line_before=True)


def append_missing(gitignore_text: str, readme_text: str) -> tuple[str | None, str | None]:
    """Nội dung mới của ``.gitignore`` và ``README.md`` sau khi append phần còn thiếu (thuần).

    Mỗi phần tử là nội dung đầy đủ (nội dung cũ là tiền tố) hoặc ``None`` khi file không cần đổi.
    Áp dụng lần hai trên kết quả trả ``(None, None)``.
    """
    g = plan_gitignore(gitignore_text)
    r = plan_readme(readme_text)
    return (
        None if g is None else gitignore_text + g,
        None if r is None else readme_text + r,
    )


class AppendError(OSError):
    """Không append được một file gốc (không kèm nội dung file)."""


_PLANS = {".gitignore": plan_gitignore, "README.md": plan_readme}


def _read_existing(target: Path, relpath: str) -> str:
    if target.is_symlink():
        raise AppendError(f"{relpath} là symlink, không append")
    if not target.exists():
        return ""
    if not target.is_file():
        raise AppendError(f"{relpath} không phải file thường")
    try:
        with open(target, "r", encoding="utf-8", newline="") as fh:
            return fh.read()
    except UnicodeDecodeError as exc:
        raise AppendError(f"{relpath} không phải UTF-8") from exc


def apply_appends(repo_root: str | os.PathLike[str] = REPO_ROOT) -> tuple[str, ...]:
    """Append phần còn thiếu vào ``.gitignore`` và ``README.md`` của ``repo_root``.

    Chỉ mở ghi ở chế độ ``"a"``; file không thiếu gì thì không mở ghi; không xóa hay ghi đè dòng cũ.
    Trả đường dẫn tương đối của các file đã append.
    """
    root = Path(repo_root)
    if not root.is_dir():
        raise AppendError("repo_root không phải thư mục")
    appended: list[str] = []
    for relpath in APPEND_TARGETS:
        target = root / relpath
        payload = _PLANS[relpath](_read_existing(target, relpath))
        if payload is None:
            continue
        with open(target, "a", encoding="utf-8", newline="") as fh:
            fh.write(payload)
        appended.append(relpath)
    return tuple(appended)


# ---------------------------------------------------------------------------
# Giá trị Secret cần so khớp (chỉ trong bộ nhớ)
# ---------------------------------------------------------------------------


def _is_unset(value: str | None) -> bool:
    if value is None:
        return True
    v = value.strip()
    return not v or (len(v) >= 2 and v.startswith("<") and v.endswith(">"))


def _is_loopback_host(host: str) -> bool:
    h = host.strip().strip("[]")
    if _LOOPBACK_NAME.fullmatch(h):
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def read_scan_secrets_p4(env_path: Path, reused: Any, environ: Mapping[str, str] | None = None) -> Any:
    """``ScanSecrets`` của Phase 2 cộng mật khẩu và host (không loopback) của đích ``DWH_DB_*``.

    Env_File chỉ được đọc một lần, bên trong ``hygiene.read_scan_secrets`` của Phase 2. Giá trị chỉ
    nằm trong bộ nhớ (``repr`` của ``ScanSecrets`` đã che); không in, không log, không ghi.
    """
    env = os.environ if environ is None else environ
    captured: dict[str, str] = {}
    wanted = _DWH_PASSWORD_VARS + _DWH_HOST_VARS

    def _parse(text: str) -> dict[str, str]:
        parsed = reused.parse_env_file(text)
        captured.update({k: parsed[k] for k in wanted if k in parsed})
        return parsed

    secrets = reused.read_scan_secrets(env_path, _parse, env)
    for source in (captured, env):
        for name in _DWH_PASSWORD_VARS:
            value = source.get(name)
            if not _is_unset(value) and value not in secrets.passwords:
                secrets.passwords.append(value)
        for name in _DWH_HOST_VARS:
            value = source.get(name)
            if _is_unset(value):
                continue
            host = value.strip()
            if not _is_loopback_host(host) and host not in secrets.hosts:
                secrets.hosts.append(host)
    captured.clear()
    return secrets


# ---------------------------------------------------------------------------
# run_hygiene
# ---------------------------------------------------------------------------


def _read_text(full: Path) -> str | None:
    """Nội dung văn bản của file thường; ``None`` với symlink, file nhị phân (có NUL) hoặc lỗi đọc."""
    try:
        if full.is_symlink() or not full.is_file():
            return None
        data = full.read_bytes()
    except OSError:
        return None
    if b"\x00" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def _parse_nul(out: bytes | None) -> list[str]:
    return [x.decode("utf-8", errors="replace") for x in (out or b"").split(b"\x00") if x]


def _stdin_paths(paths: Iterable[str]) -> bytes:
    return b"".join(p.encode("utf-8") + b"\x00" for p in paths)


def load_snapshot(path: Path = SNAPSHOT_PATH) -> Mapping[str, Any] | None:
    """Đọc Phase1_Snapshot (Local_Only_Artifact, chỉ đọc); ``None`` khi thiếu hoặc không đọc được."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, Mapping) else None


def run_hygiene(
    repo_root: Path,
    snapshot: Mapping[str, Any] | None,
    env_path: Path | None = None,
    git_runner: Any | None = None,
    *,
    apply_append: bool = True,
    reused: Any | None = None,
    environ: Mapping[str, str] | None = None,
) -> HygieneResult:
    """Append phần còn thiếu (khi ``apply_append``) rồi quét Phase4_Committable_File của ``repo_root``.

    - ``snapshot``: Phase1_Snapshot đã đọc, nguồn duy nhất của tên schema nguồn, Core_Tables và giá
      trị mã (Req 13.2). ``None`` hoặc thiếu khóa → finding ``SNAPSHOT_MISSING``/``SNAPSHOT_INVALID``
      và bỏ các quy tắc cần tên nguồn.
    - ``env_path``: mặc định ``<repo_root>/.env``; chỉ đọc trong bộ nhớ qua ``read_scan_secrets_p4``.
    - ``git_runner``: ``GitRunner`` Phase 1 có ``allowed_repo = repo_root``; mặc định tạo mới.
    - ``apply_append``: ``False`` để chỉ quét, không ghi file nào.
    - ``reused``: namespace ``Reused``; mặc định ``reuse.reused()``.

    ``HygieneResult.ignored_ok`` đúng khi ``git check-ignore`` chạy được và mọi đường dẫn
    ``REQUIRED_IGNORED`` bị bỏ qua. ``GitGuardViolation`` được raise lên.
    """
    if reused is None:
        from .reuse import reused as _reused

        reused = _reused()
    p2 = reused.hygiene
    root = Path(repo_root)
    runner = git_runner if git_runner is not None else reused.GitRunner(root)
    findings: list[HygieneFinding] = []

    def add(file: str, line: int | None, kind: str) -> None:
        findings.append(HygieneFinding(file=file, line=line, kind=kind))

    # 1. Append .gitignore/README.md trước, để phần append cũng được quét và check-ignore thấy mẫu mới.
    appended: tuple[str, ...] = apply_appends(root) if apply_append else ()

    # 2. Tên nguồn và giá trị mã từ Phase1_Snapshot.
    names = None
    if snapshot is None:
        add(_SNAPSHOT_RELPATH, None, "SNAPSHOT_MISSING")
    else:
        try:
            names = p2.source_names_from_snapshot(snapshot)
        except ValueError:
            add(_SNAPSHOT_RELPATH, None, "SNAPSHOT_INVALID")

    # 3. Phase4_Committable_File.
    res = runner.run(_CMD_COMMITTABLE)
    listed: list[str] = []
    if res.ok:
        listed = sorted({_norm(p) for p in _parse_nul(res.stdout)})
    else:
        add(_GIT_UNAVAILABLE_FILE, None, "GIT_UNAVAILABLE")
    for rel in listed:
        if _is_local_only(rel):
            add(rel, None, "LOCAL_ONLY_VISIBLE")
    scope = [rel for rel in listed if is_phase4_committable(rel) and (root / rel).is_file()]

    secrets = read_scan_secrets_p4(env_path if env_path is not None else root / _ENV_FILE, reused, environ)
    lex_error = reused.SqlLexError
    for rel in scope:
        text = _read_text(root / rel)
        if text is None:
            continue
        for f in p2.scan_text(rel, text, secrets, reused.find_secrets, reused.find_private_ips):
            if getattr(f, "severity", "ERROR") == "ERROR":
                add(rel, f.line, f.kind)
        lower = rel.lower()
        if lower.startswith(_POWERBI_PREFIX):
            for line in find_host_literals(text):
                add(rel, line, "HOST_LITERAL")
        if names is None:
            continue
        for line, kind in reused.find_source_refs(text, names.source_schema, names.core_tables):
            add(rel, line, kind)
        if lower.endswith(_SQL_SUFFIX):
            try:
                lines = reused.find_code_literals(text, names.code_values)
            except lex_error as exc:
                add(rel, getattr(exc, "line", None), "LEX_ERROR")
                lines = []
            for line in lines:
                add(rel, line, "CODE_VALUE_LITERAL")
        elif lower.endswith(_QUOTED_CODE_SUFFIXES):
            for line in find_quoted_code_values(text, names.code_values):
                add(rel, line, "CODE_VALUE_LITERAL")
    del secrets  # giá trị không rời khỏi vòng quét

    # 4. git check-ignore cho Local_Only_Artifact bắt buộc.
    res = runner.run(tuple(reused.git_guard.CHECK_IGNORE), stdin=_stdin_paths(REQUIRED_IGNORED))
    ignored_ok = False
    if res.ok:
        ignored = {_norm(p) for p in _parse_nul(res.stdout)}
        missing = [p for p in REQUIRED_IGNORED if p not in ignored]
        for p in missing:
            add(p, None, "NOT_IGNORED")
        ignored_ok = not missing
    else:
        add(_GIT_UNAVAILABLE_FILE, None, "GIT_UNAVAILABLE")

    unique = sorted(set(findings), key=lambda f: (f.file, f.line or 0, f.kind))
    return HygieneResult(findings=tuple(unique), appended=appended, ignored_ok=ignored_ok)
