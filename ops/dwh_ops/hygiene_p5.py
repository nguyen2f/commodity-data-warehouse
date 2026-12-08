"""Vệ sinh công bố Phase 5 và append phần còn thiếu của ``.gitignore``/``README.md`` (Req 15).

Phạm vi quét (Phase5_Committable_File): file Committable theo
``git ls-files -z --cached --others --exclude-standard`` thuộc ``ops/**`` trừ ``ops/local/**``,
cộng hai file gốc ``README.md`` và ``.gitignore``.

=========================================  ===================================================  ======================
Quy tắc                                    File áp dụng                                         ``kind``
=========================================  ===================================================  ======================
Secret, IP private, host đã cấu hình       Mọi file trong phạm vi (``hygiene.scan_text`` Phase  ``PRIVATE_IP``,
                                           2 với ``find_secrets``/``find_private_ips`` Phase 1)  ``PASSWORD_VALUE``,
                                                                                                ``CONNECTION_URI``,
                                                                                                ``PASSWORD_ASSIGNMENT``,
                                                                                                ``HOST_VALUE``
Tên schema nguồn, ``<bảng>.<cột>`` nguồn   Mọi file trong phạm vi (``find_source_refs``)        ``SOURCE_SCHEMA_NAME``,
                                                                                                ``SOURCE_COLUMN_REF``
IP literal, IPv6 loopback, tên loopback    ``ops/**`` và phần Phase 5 của file gốc              ``HOST_LITERAL``
                                           (``find_host_literals`` Phase 4)
Đường dẫn tuyệt đối của máy                ``ops/**`` và phần Phase 5 của file gốc              ``LOCAL_PATH``
                                           (``find_local_paths``)
String literal SQL bằng giá trị mã         ``*.sql`` (``find_code_literals`` Phase 2)           ``CODE_VALUE_LITERAL``,
                                                                                                ``LEX_ERROR``
Chuỗi ``"..."`` bằng giá trị mã            ``*.json``, ``*.md``, ``*.ps1``                      ``CODE_VALUE_LITERAL``
                                           (``find_quoted_code_values`` Phase 4)
Local_Only_Artifact bị ignore              ``REQUIRED_IGNORED`` (``git check-ignore``)          ``NOT_IGNORED``
Local_Only_Artifact lọt vào Committable    File ``ops/local/**`` còn trong danh sách            ``LOCAL_ONLY_VISIBLE``
                                           Committable sau khi append ``.gitignore``
=========================================  ===================================================  ======================

``README.md`` và ``.gitignore`` được quét toàn bộ với quy tắc Secret/IP/host và tên nguồn (như Phase
2–4). Quy tắc riêng của Phase 5 (``HOST_LITERAL``, ``LOCAL_PATH``, ``CODE_VALUE_LITERAL`` dạng nháy
kép) chỉ áp dụng cho phần do Phase 5 append (mục ``README_HEADING`` và các dòng ``GITIGNORE_LINES``),
vì phần của các phase trước đã được hygiene của phase đó nghiệm thu.

Bảo mật (Req 15.2, 15.5):

- Tên schema nguồn, Core_Tables và giá trị mã đọc lúc chạy từ Phase1_Snapshot qua
  ``hygiene.source_names_from_snapshot`` của Phase 2; module này không chứa literal nào trong số đó.
- Env_File chỉ được đọc một lần, trong bộ nhớ, qua ``hygiene_p4.read_scan_secrets_p4`` (bọc
  ``hygiene.read_scan_secrets`` của Phase 2). Ngoài mật khẩu/host CCP_DB, Exchange_DB và
  ``DWH_DB_PASSWORD``/``DWH_DB_HOST`` mà hai hàm đó đã thu, module này thêm giá trị dẫn xuất từ
  ``DWH_DB_USER`` và nhãn dài của ``DWH_DB_HOST`` (mã định danh dự án của dịch vụ quản lý) vào tập
  host cần so khớp. Không in, không log, không ghi giá trị nào.
- ``HygieneFinding`` chỉ có ``file``, ``line``, ``kind``.
- Mọi lệnh git đi qua ``GitRunner`` của Phase 1 (allow-list lệnh chỉ đọc); ``GitGuardViolation``
  được raise lên cho CLI.

Phần append (``plan_gitignore``, ``plan_readme``, ``append_missing``) là hàm thuần; ``apply_appends``
chỉ mở file ở chế độ ``"a"`` và không ghi khi không thiếu gì.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from .models import HygieneFinding, HygieneResult
from .paths import (
    CHECKPOINT_P5_PATH,
    HEALTH_PATH,
    HISTORY_PATH,
    ENV_RESOLUTION,
    LOCAL_GUIDE_PATH,
    OPS_DIR,
    OPS_REPORT_PATH,
    PROMOTION_CHECK_PATH,
    REGISTER_SCRIPT_PATH,
    REPO_ROOT,
    RUN_LOG_PATH,
    RUNS_DIR,
    SCHEDULER_XML_PATH,
    SNAPSHOT_PATH,
    SOURCE_RECON_PATH,
    TEST_RESULTS_PATH,
    TESTS_LOG_DIR,
    environment,
)

__all__ = [
    "APPEND_TARGETS",
    "AppendError",
    "ENV_MAP_RELPATH",
    "find_env_map_keys",
    "GITIGNORE_LINES",
    "GITIGNORE_PATTERN",
    "PHASE5_ROOT_FILES",
    "PHASE5_SCOPE_DIRS",
    "README_HEADING",
    "REQUIRED_IGNORED",
    "append_missing",
    "apply_appends",
    "find_local_paths",
    "is_phase5_committable",
    "phase5_section_lines",
    "plan_gitignore",
    "plan_readme",
    "read_scan_secrets_p5",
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

PHASE5_SCOPE_DIRS: tuple[str, ...] = (_rel(OPS_DIR),)
_SCOPE_PREFIXES = tuple(d + "/" for d in PHASE5_SCOPE_DIRS)

# Env_Local_Root của cả ba môi trường (dev, stg, uat), không phụ thuộc Current_Branch (dwh-env-config
# Req 11.2, D-EC-7).
_ACTIVE_ROOTS = ENV_RESOLUTION.roots
_ENV_ROOTS = tuple(environment.roots_for(e, REPO_ROOT) for e in environment.VALID_ENVS)
_LOCAL_PREFIXES = tuple(_rel(r.ops_local) + "/" for r in _ENV_ROOTS)


def _in_env(roots: Any, root_name: str, path: Path) -> str:
    """``path`` (trong Env_Local_Root ``root_name`` của Active_Environment) đặt lại vào ``roots``."""
    return _rel(getattr(roots, root_name) / path.relative_to(getattr(_ACTIVE_ROOTS, root_name)))


# File gốc Phase 5 chỉ append; quét toàn bộ với quy tắc chung, quy tắc riêng chỉ trên phần Phase 5.
PHASE5_ROOT_FILES: tuple[str, ...] = (".gitignore", "README.md")

# Environment_Map_File (dwh-env-config Req 1.1, 8.3, 11.3): quét như ``ops/**`` và kiểm khóa.
ENV_MAP_RELPATH: str = environment.MAP_RELPATH.as_posix()

# Local_Only_Artifact bắt buộc bị ``.gitignore`` bỏ qua (Req 15.4), lặp cho cả ba môi trường theo thứ tự
# dev, stg, uat. Đường dẫn chưa tồn tại vẫn kiểm được.
_REQUIRED_LOCAL: tuple[tuple[str, Path], ...] = (
    ("ops_local", HISTORY_PATH),
    ("ops_local", SOURCE_RECON_PATH),
    ("ops_local", HEALTH_PATH),
    ("ops_local", SCHEDULER_XML_PATH),
    ("ops_local", REGISTER_SCRIPT_PATH),
    ("ops_local", CHECKPOINT_P5_PATH),
    ("docs", LOCAL_GUIDE_PATH),
)
REQUIRED_IGNORED: tuple[str, ...] = tuple(
    _in_env(roots, name, path) for roots in _ENV_ROOTS for name, path in _REQUIRED_LOCAL
)

_SQL_SUFFIX = ".sql"
_QUOTED_CODE_SUFFIXES = (".json", ".md", ".ps1")

# Lệnh git chỉ đọc, khớp nguyên vẹn allow-list ``git_guard.ALLOWED_GIT`` của Phase 1.
_CMD_COMMITTABLE: tuple[str, ...] = ("ls-files", "-z", "--cached", "--others", "--exclude-standard")

_GIT_UNAVAILABLE_FILE = "."
_ENV_FILE = ".env"
_SNAPSHOT_RELPATH = _rel(SNAPSHOT_PATH)


def is_phase5_committable(relpath: str) -> bool:
    """``ops/**`` trừ ``ops/local/**``, hoặc một file trong ``PHASE5_ROOT_FILES``."""
    p = _norm(relpath)
    if p in PHASE5_ROOT_FILES:
        return True
    return p.startswith(_SCOPE_PREFIXES) and not p.startswith(_LOCAL_PREFIXES)


def _is_local_only(relpath: str) -> bool:
    p = _norm(relpath)
    return any(p.startswith(prefix) and len(p) > len(prefix) for prefix in _LOCAL_PREFIXES)


def _key_line(text: str, key: str) -> int | None:
    """Số dòng (từ 1) đầu tiên chứa ``"<key>"``; ``None`` khi không tìm thấy."""
    needle = json.dumps(key)
    for lineno, line in enumerate(text.splitlines(), start=1):
        if needle in line:
            return lineno
    return None


def find_env_map_keys(text: str) -> list[tuple[int | None, str]]:
    """Khóa của Environment_Map_File nằm ngoài Req 1.1 → ``(dòng, "ENV_MAP_UNKNOWN_KEY")``.

    Khóa hợp lệ: gốc ``format``/``version``/``branches``/``environments``; mỗi Branch_Rule
    ``pattern``/``environment``; ``environments`` chỉ có ``dev``/``stg``/``uat``, mỗi mục chỉ có
    ``lookback_days``. Văn bản không phải JSON object → ``(None, "ENV_MAP_INVALID")``. Hàm thuần; kết quả
    chỉ có số dòng và loại, không có tên khóa hay giá trị.
    """
    try:
        doc = json.loads(_strip_bom(text))
    except ValueError:
        return [(None, "ENV_MAP_INVALID")]
    if not isinstance(doc, dict):
        return [(None, "ENV_MAP_INVALID")]
    unknown: list[str] = [k for k in doc if k not in environment.MAP_KEYS]
    branches = doc.get("branches")
    if isinstance(branches, list):
        for rule in branches:
            if isinstance(rule, dict):
                unknown.extend(k for k in rule if k not in environment.RULE_KEYS)
    envs = doc.get("environments")
    if isinstance(envs, dict):
        for name, cfg in envs.items():
            if name not in environment.VALID_ENVS:
                unknown.append(name)
            if isinstance(cfg, dict):
                unknown.extend(k for k in cfg if k not in environment.ENV_CONFIG_KEYS)
    return sorted({(_key_line(text, k), "ENV_MAP_UNKNOWN_KEY") for k in unknown}, key=lambda t: (t[0] or 0, t[1]))


# ---------------------------------------------------------------------------
# find_local_paths (thuần)
# ---------------------------------------------------------------------------

# Các regex dưới đây viết gạch chéo ngược trong lớp ký tự ``[\\]`` để chính file này không chứa
# chuỗi giống đường dẫn (file này cũng nằm trong phạm vi quét).
# Ký tự ổ đĩa + ':' + gạch chéo (ngược), không đứng liền sau chữ/số/``_``/``.``/``+``/``-`` (loại ``http:/``…).
_DRIVE = re.compile(r"(?<![A-Za-z0-9_.+-])[A-Za-z]:[\\/]")
# Tiền tố UNC: từ hai gạch chéo ngược trở lên (gồm dạng escape trong mã nguồn), tên máy, gạch chéo ngược.
_UNC = re.compile(r"(?<![\\\w])[\\]{2,}[\w$-][\w.$-]*[\\]")
# Đoạn thư mục người dùng: ``Users`` giữa các gạch chéo ngược, hoặc ``/home/``, rồi một tên.
_USER_DIR = re.compile(r"(?<![\w.-])(?:[\\]+Users[\\]+|/home/)(?=[^\s\\/:*?\"'<>|`()\[\]])")


def find_local_paths(text: str) -> list[int]:
    """Số dòng (tăng dần, không trùng) có đường dẫn tuyệt đối của máy.

    Nhận diện: ký tự ổ đĩa theo sau ``:`` và gạch chéo hoặc gạch chéo ngược (không đứng liền sau
    chữ/số); tiền tố UNC (hai gạch chéo ngược, tên máy, gạch chéo ngược); đoạn thư mục người dùng
    (``Users`` giữa hai gạch chéo ngược, hoặc ``/home/`` theo sau một tên). Đường dẫn tương đối, URL
    (``https://``) và ``C:`` đứng một mình không bị báo. Không trả chuỗi nào.
    """
    out: list[int] = []
    for lineno, line in enumerate(text.split("\n"), start=1):
        if _DRIVE.search(line) or _UNC.search(line) or _USER_DIR.search(line):
            out.append(lineno)
    return out


# ---------------------------------------------------------------------------
# Append .gitignore / README.md (Req 15.3)
# ---------------------------------------------------------------------------

# Mẫu Legacy_Layout cố định (không theo nhánh); ``ops/local.*/`` của stg/uat đã có trong ``.gitignore``.
GITIGNORE_PATTERN = _rel(environment.roots_for("dev", REPO_ROOT).ops_local) + "/"  # "ops/local/"
GITIGNORE_LINES: tuple[str, ...] = (
    "# Phase 5 local-only (Run_History, Step_Log, Ops_Report, Source_Reconciliation_File, Health_File,"
    " Scheduler_Definition, Checkpoint_Report_P5)",
    GITIGNORE_PATTERN,
)
_GITIGNORE_EQUIVALENTS = frozenset(
    {GITIGNORE_PATTERN, GITIGNORE_PATTERN.rstrip("/"), "/" + GITIGNORE_PATTERN, "/" + GITIGNORE_PATTERN.rstrip("/")}
)

README_HEADING = "## Vận hành (Phase 5)"

_UV_BASE = "uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10"
_UV_TEST = f"{_UV_BASE} --with pyyaml==6.0.2 --with pytest==8.3.4 --with hypothesis==6.122.3"
_CLI = "python -B -m dwh_ops"

_README_LINES: tuple[str, ...] = (
    README_HEADING,
    "",
    "Ops_Tool (`ops/dwh_ops`) chạy chuỗi vận hành hằng ngày khai báo trong `ops/jobs/daily_chain.json`"
    " (`dwh-ensure` → `etl` → `analytics` → `reconcile-source` → `health`) bằng subprocess với đúng lệnh"
    " `uv run` đã ghim của từng phase, có retry giới hạn khi CCP_DB không kết nối được, timeout mỗi bước,"
    " khóa chống chạy chồng và lịch sử chạy cục bộ.",
    "Ops_Tool chỉ đọc CCP_DB DEV qua lớp read-only của Phase 1, chỉ đọc DWH cục bộ (dữ liệu chỉ đổi qua"
    " lệnh Phase 3/Phase 4), không kết nối STG/UAT/PROD, không đăng ký Task Scheduler và không chạy"
    " `git add`, `git commit` hay `git push`. Khi `.env` đặt `DWH_DB_*`, lệnh `run`, `dwh-ensure`,"
    " `reconcile-source` và `health` từ chối chạy.",
    "Hướng dẫn vận hành và xử lý sự cố: `ops/README.md`; danh mục promote: `ops/PROMOTION_CHECKLIST.md`.",
    "",
    "### Lệnh chạy",
    "",
    "Chạy trong thư mục `ops` (PowerShell: đặt `$env:PYTHONIOENCODING = \"utf-8\"` trước):",
    "",
    "```powershell",
    "# Kiểm Job_Definition và in kế hoạch (không chạy bước nào, không kết nối database)",
    f"{_UV_BASE} {_CLI} plan",
    "",
    "# Chạy chuỗi hằng ngày",
    f"{_UV_BASE} {_CLI} run --job daily_chain",
    "",
    "# Từng bước riêng",
    f"{_UV_BASE} {_CLI} dwh-ensure",
    f"{_UV_BASE} {_CLI} reconcile-source",
    f"{_UV_BASE} {_CLI} health",
    "",
    "# Sinh Scheduler_Definition và script đăng ký (không đăng ký)",
    f"{_UV_BASE} {_CLI} scheduler --time 06:00",
    "",
    "# Chạy test Phase 2–5, kiểm điều kiện promote, hướng dẫn cục bộ, vệ sinh công bố, báo cáo",
    f"{_UV_BASE} {_CLI} test-all",
    f"{_UV_BASE} {_CLI} promotion-check",
    f"{_UV_BASE} {_CLI} guide",
    f"{_UV_BASE} {_CLI} hygiene",
    f"{_UV_BASE} {_CLI} checkpoint",
    "",
    "# Chạy test đầy đủ (gồm integration test trên Embedded_PG tạm với dữ liệu tổng hợp)",
    f"{_UV_TEST} python -B -m pytest tests -q",
    "",
    "# Chạy test nhanh, bỏ test cần Embedded_PG và git thật",
    f'{_UV_TEST} python -B -m pytest tests -q -m "not embedded_pg and not git"',
    "```",
    "",
    "### File chỉ lưu cục bộ của Phase 5",
    "",
    "Các file sau chứa số liệu, log hoặc đường dẫn của máy và bị `.gitignore` bỏ qua:",
    "",
    f"- `{_rel(HISTORY_PATH)}` (Run_History)",
    f"- `{_rel(RUNS_DIR)}/` (Step_Log của từng lần chạy)",
    f"- `{_rel(OPS_REPORT_PATH)}`, `{_rel(RUN_LOG_PATH)}` (Ops_Report, log của Ops_Tool)",
    f"- `{_rel(SOURCE_RECON_PATH)}` (Source_Reconciliation_File)",
    f"- `{_rel(HEALTH_PATH)}` (Health_File)",
    f"- `{_rel(TEST_RESULTS_PATH)}`, `{_rel(TESTS_LOG_DIR)}/` (Test_Results_Marker và log test)",
    f"- `{_rel(PROMOTION_CHECK_PATH)}` (Promotion_Check_File)",
    f"- `{_rel(SCHEDULER_XML_PATH)}`, `{_rel(REGISTER_SCRIPT_PATH)}` (Scheduler_Definition, Registration_Helper)",
    f"- `{_rel(CHECKPOINT_P5_PATH)}` (Checkpoint_Report_P5)",
    f"- `{_rel(LOCAL_GUIDE_PATH)}` (hướng dẫn vận hành kèm chi tiết cục bộ)",
    "",
    "Tool kiểm tra trạng thái này bằng các lệnh git chỉ đọc (`git status`, `git ls-files`, `git check-ignore`).",
    "Data_Engineer tự quyết định commit, push và việc đăng ký Task Scheduler.",
)

APPEND_TARGETS: tuple[str, ...] = PHASE5_ROOT_FILES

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
    """Phần cần append vào ``.gitignore`` để có ``ops/local/``; ``None`` khi đã có mẫu tương đương.

    Dòng comment (``# ops/local/``) không được tính.
    """
    if any(line.strip() in _GITIGNORE_EQUIVALENTS for line in _strip_bom(text).splitlines()):
        return None
    return _render_append(text, GITIGNORE_LINES)


def plan_readme(text: str) -> str | None:
    """Mục Phase 5 cần append vào ``README.md``; ``None`` khi heading ``README_HEADING`` đã có."""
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


def phase5_section_lines(relpath: str, text: str) -> frozenset[int]:
    """Số dòng thuộc phần Phase 5 của một file gốc (thuần).

    ``README.md``: từ dòng ``README_HEADING`` tới trước heading cấp 1–2 kế tiếp nằm ngoài khối
    code ```` ``` ```` (hoặc hết file).
    ``.gitignore``: các dòng bằng một phần tử của ``GITIGNORE_LINES``. File khác: rỗng.
    """
    p = _norm(relpath)
    lines = _strip_bom(text).split("\n")
    out: set[int] = set()
    if p == "README.md":
        inside = False
        in_fence = False
        for lineno, raw in enumerate(lines, start=1):
            line = raw.rstrip("\r")
            stripped = line.strip()
            if stripped.startswith("```"):
                in_fence = not in_fence
            elif not in_fence and stripped == README_HEADING:
                inside = True
            elif inside and not in_fence and re.match(r"#{1,2}\s", line):
                inside = False
            if inside:
                out.add(lineno)
    elif p == ".gitignore":
        wanted = set(GITIGNORE_LINES)
        for lineno, raw in enumerate(lines, start=1):
            if raw.rstrip("\r").strip() in wanted:
                out.add(lineno)
    return frozenset(out)


# ---------------------------------------------------------------------------
# Giá trị Secret/host cần so khớp (chỉ trong bộ nhớ)
# ---------------------------------------------------------------------------

_DWH_USER_VARS: tuple[str, ...] = ("DWH_DB_USER",)
_DWH_HOST_VARS: tuple[str, ...] = ("DWH_DB_HOST",)
# Tên role phổ biến: không phải định danh riêng, so khớp sẽ chỉ sinh finding giả.
_COMMON_ROLES = frozenset({"postgres", "admin", "root", "user", "dwh", "readonly"})
_MIN_DERIVED_LEN = 6
_LONG_LABEL_LEN = 16
_LABEL_RE = re.compile(r"[A-Za-z0-9]+")


def _is_unset(value: str | None) -> bool:
    if value is None:
        return True
    v = value.strip()
    return not v or (len(v) >= 2 and v.startswith("<") and v.endswith(">"))


def _derived_values(user_values: Iterable[str], host_values: Iterable[str]) -> list[str]:
    """Giá trị dẫn xuất cần quét thêm (thuần).

    - ``DWH_DB_USER``: toàn bộ giá trị (khi không phải role phổ biến) và phần sau dấu ``.`` đầu tiên
      (dạng ``<role>.<mã dự án>`` của connection pooler).
    - ``DWH_DB_HOST``: mọi nhãn chữ-số dài từ ``_LONG_LABEL_LEN`` ký tự (mã dự án trong host trực tiếp).
    Bỏ giá trị ngắn hơn ``_MIN_DERIVED_LEN``.
    """
    out: list[str] = []

    def add(v: str) -> None:
        v = v.strip()
        if len(v) >= _MIN_DERIVED_LEN and v.lower() not in _COMMON_ROLES and v not in out:
            out.append(v)

    for user in user_values:
        add(user)
        if "." in user:
            add(user.split(".", 1)[1])
    for host in host_values:
        for label in host.strip().strip("[]").split("."):
            if len(label) >= _LONG_LABEL_LEN and _LABEL_RE.fullmatch(label):
                add(label)
    return out


def read_scan_secrets_p5(env_path: Path, reused: Any, environ: Mapping[str, str] | None = None) -> Any:
    """``ScanSecrets`` của Phase 4 cộng giá trị dẫn xuất từ ``DWH_DB_USER``/``DWH_DB_HOST``.

    Env_File chỉ được đọc một lần, bên trong ``hygiene.read_scan_secrets`` của Phase 2 (gọi qua
    ``hygiene_p4.read_scan_secrets_p4``); bộ parse bọc ``parse_env_file`` của Phase 1 giữ lại
    ``DWH_DB_USER`` và ``DWH_DB_HOST`` ngay ở lần đọc đó. Giá trị chỉ nằm trong bộ nhớ (``repr`` của
    ``ScanSecrets`` đã che); không in, không log, không ghi.
    """
    env = os.environ if environ is None else environ
    captured: dict[str, str] = {}
    wanted = _DWH_USER_VARS + _DWH_HOST_VARS

    def _parse(text: str) -> dict[str, str]:
        parsed = reused.parse_env_file(text)
        captured.update({k: parsed[k] for k in wanted if k in parsed})
        return parsed

    proxy = SimpleNamespace(parse_env_file=_parse, read_scan_secrets=reused.read_scan_secrets)
    secrets = reused.hygiene_p4.read_scan_secrets_p4(env_path, proxy, env)

    users: list[str] = []
    hosts: list[str] = []
    for source in (captured, env):
        for name in _DWH_USER_VARS:
            value = source.get(name)
            if not _is_unset(value):
                users.append(value.strip())
        for name in _DWH_HOST_VARS:
            value = source.get(name)
            if not _is_unset(value):
                hosts.append(value.strip())
    for value in _derived_values(users, hosts):
        if value not in secrets.hosts:
            secrets.hosts.append(value)
    captured.clear()
    users.clear()
    hosts.clear()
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
    """Append phần còn thiếu (khi ``apply_append``) rồi quét Phase5_Committable_File của ``repo_root``.

    - ``snapshot``: Phase1_Snapshot đã đọc, nguồn duy nhất của tên schema nguồn, Core_Tables và giá
      trị mã (Req 15.2). ``None`` hoặc thiếu khóa → finding ``SNAPSHOT_MISSING``/``SNAPSHOT_INVALID``
      và bỏ các quy tắc cần tên nguồn.
    - ``env_path``: mặc định ``<repo_root>/.env``; chỉ đọc trong bộ nhớ qua ``read_scan_secrets_p5``.
    - ``git_runner``: ``GitRunner`` Phase 1 có ``allowed_repo = repo_root``; mặc định tạo mới.
    - ``apply_append``: ``False`` để chỉ quét, không ghi file nào.
    - ``reused``: namespace ``Reused``; mặc định ``reuse.reused()``.

    ``HygieneResult.ignored_ok`` đúng khi ``git check-ignore`` chạy được và mọi đường dẫn
    ``REQUIRED_IGNORED`` (cả ba môi trường) bị bỏ qua. ``GitGuardViolation`` được raise lên.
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
            names = reused.source_names_from_snapshot(snapshot)
        except ValueError:
            add(_SNAPSHOT_RELPATH, None, "SNAPSHOT_INVALID")

    # 3. Phase5_Committable_File.
    res = runner.run(_CMD_COMMITTABLE)
    listed: list[str] = []
    if res.ok:
        listed = sorted({_norm(p) for p in _parse_nul(res.stdout)})
    else:
        add(_GIT_UNAVAILABLE_FILE, None, "GIT_UNAVAILABLE")
    for rel in listed:
        if _is_local_only(rel):
            add(rel, None, "LOCAL_ONLY_VISIBLE")
    scope = [rel for rel in listed if is_phase5_committable(rel) and (root / rel).is_file()]

    secrets = read_scan_secrets_p5(env_path if env_path is not None else root / _ENV_FILE, reused, environ)
    lex_error = getattr(p2, "SqlLexError", ValueError)  # sql_lexer.SqlLexError (lớp con ValueError)
    for rel in scope:
        text = _read_text(root / rel)
        if text is None:
            continue
        lower = rel.lower()
        is_root = rel in PHASE5_ROOT_FILES
        section = phase5_section_lines(rel, text) if is_root else None

        def own(line: int | None) -> bool:
            """Quy tắc riêng Phase 5: mọi dòng của ``ops/**``; chỉ phần Phase 5 của file gốc."""
            return section is None or (line is not None and line in section)

        # Quy tắc chung: Secret, IP private, host đã cấu hình (toàn file).
        for f in p2.scan_text(rel, text, secrets, reused.find_secrets, reused.find_private_ips):
            if getattr(f, "severity", "ERROR") == "ERROR":
                add(rel, f.line, f.kind)
        # Quy tắc riêng Phase 5: IP literal/tên loopback và đường dẫn tuyệt đối của máy.
        for line in reused.find_host_literals(text):
            if own(line):
                add(rel, line, "HOST_LITERAL")
        for line in find_local_paths(text):
            if own(line):
                add(rel, line, "LOCAL_PATH")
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
            for line in reused.find_quoted_code_values(text, names.code_values):
                if own(line):
                    add(rel, line, "CODE_VALUE_LITERAL")

    # Environment_Map_File (dwh-env-config Req 8.3, 11.3): Secret, IP, host literal/tên loopback, đường
    # dẫn máy, tên nguồn, giá trị mã và khóa ngoài Req 1.1. File thiếu do Env_Guard báo (ENV_MAP_MISSING).
    map_text = _read_text(root / ENV_MAP_RELPATH)
    if map_text is not None:
        for f in p2.scan_text(ENV_MAP_RELPATH, map_text, secrets, reused.find_secrets, reused.find_private_ips):
            if getattr(f, "severity", "ERROR") == "ERROR":
                add(ENV_MAP_RELPATH, f.line, f.kind)
        for line in reused.find_host_literals(map_text):
            add(ENV_MAP_RELPATH, line, "HOST_LITERAL")
        for line in find_local_paths(map_text):
            add(ENV_MAP_RELPATH, line, "LOCAL_PATH")
        if names is not None:
            for line, kind in reused.find_source_refs(map_text, names.source_schema, names.core_tables):
                add(ENV_MAP_RELPATH, line, kind)
            for line in reused.find_quoted_code_values(map_text, names.code_values):
                add(ENV_MAP_RELPATH, line, "CODE_VALUE_LITERAL")
        for line, kind in find_env_map_keys(map_text):
            add(ENV_MAP_RELPATH, line, kind)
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
