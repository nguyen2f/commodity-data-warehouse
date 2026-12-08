"""Vệ sinh công bố cho sản phẩm Phase 3 và append phần còn thiếu của 3 file gốc.

(Design Phase 3 mục 14, D14; Req 18.1–18.6, 19.3, 19.4, 19.5.)

Năm bước của ``run_hygiene`` dùng lại quy tắc Phase 1 (``secret_scan``, ``private_ip``, ``git_guard``)
và Phase 2 (``hygiene.scan_text``, ``find_source_refs``, ``find_code_literals``, ``evaluate_git``);
không viết lại scanner nào:

====  ===========================================================  ==========================================
Bước  Tập file                                                     Quy tắc / kind
====  ===========================================================  ==========================================
H1    Phase3_Committable_File: ``etl/**`` trừ ``etl/local/**``,     ``PRIVATE_IP``, ``PASSWORD_VALUE``,
      cộng ``README.md``, ``.env.example``, ``.gitignore``          ``CONNECTION_URI``, ``PASSWORD_ASSIGNMENT``,
                                                                    ``HOST_VALUE``
H2    Như H1                                                        ``SOURCE_SCHEMA_NAME``, ``SOURCE_COLUMN_REF``
H3    Khung SQL trích xuất ``etl/etl_pipeline/sql/*.sql``           ``CODE_VALUE_LITERAL`` (``LEX_ERROR``)
H4    Extract_Plan, Checkpoint_Report_P3, Persistent_DWH_Dir        ``git check-ignore -z --stdin`` →
                                                                    ``NOT_IGNORED``
H5    Toàn repo                                                     ``TRACKED``, ``STAGED``, ``UNTRACKED_VISIBLE``
                                                                    cho Local_Only_Artifact (gồm ``etl/local/``)
====  ===========================================================  ==========================================

Tập Committable lấy từ ``git ls-files -z --cached --others --exclude-standard`` (file bị
``.gitignore`` bỏ qua như ``etl/local/``, ``.hypothesis/``, ``__pycache__/`` không bị quét). Ba file
gốc được quét toàn bộ nội dung, không chỉ phần Phase 3 append (chặt hơn, giống Phase 2).

Bảo mật (Req 18.5, 18.6):

- Env_File chỉ được đọc qua ``hygiene.read_scan_secrets`` của Phase 2. Bộ parse truyền vào giữ lại
  thêm ``DWH_DB_PASSWORD`` và ``DWH_DB_HOST`` (không loopback) trong bộ nhớ, ngay ở lần đọc đó.
  Giá trị chỉ nằm trong ``ScanSecrets`` (``repr`` đã che), không in, không log, không ghi ra file.
- ``HygieneFinding`` chỉ gồm ``file``, ``line``, ``kind``, ``severity``.
- Mọi lệnh git đi qua ``GitRunner`` của Phase 1 (allow-list lệnh chỉ đọc); ``GitGuardViolation``
  được raise lên.

Tên schema nguồn, Core_Tables và giá trị mã đọc từ Phase1_Snapshot lúc chạy; module này không chứa
literal nào trong số đó.

Phần appenders (``plan_gitignore``, ``plan_env_example``, ``plan_readme``, ``apply_appends``) là hàm
thuần + ghi ở chế độ ``"a"``: thêm ``etl/local/`` vào ``.gitignore``, biến ``DWH_DB_*`` còn thiếu vào
``.env.example`` với placeholder ``<...>``, mục Phase 3 vào ``README.md``. Áp dụng lần hai không đổi gì.
"""

from __future__ import annotations

import importlib
import json
import os
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config_etl import is_unset, normalize_host
from .paths import (
    CHECKPOINT_P3_PATH,
    ENV_PATH,
    ENV_RESOLUTION,
    ETL_DIR,
    EXTRACT_PLAN_PATH,
    PERSISTENT_DWH_DIR,
    REPO_ROOT,
    SNAPSHOT_PATH,
    SQL_DIR,
    environment,
)

__all__ = [
    "APPEND_TARGETS",
    "AppendError",
    "AppendResult",
    "CHECK_IDS",
    "ENV_EXAMPLE_COMMENT",
    "ENV_EXAMPLE_VARS",
    "EXTRA_HOST_VARS",
    "EXTRA_PASSWORD_VARS",
    "GITIGNORE_LINES",
    "GITIGNORE_PATTERN",
    "PHASE3_ROOT_FILES",
    "README_HEADING",
    "REQUIRED_IGNORED",
    "apply_appends",
    "hygiene_command",
    "is_etl_sql_file",
    "is_local_only_path",
    "is_phase3_committable",
    "load_snapshot",
    "plan_env_example",
    "plan_gitignore",
    "plan_readme",
    "read_scan_secrets_etl",
    "run_hygiene",
]

# ---------------------------------------------------------------------------
# Phạm vi
# ---------------------------------------------------------------------------


def _rel(path: Path) -> str:
    return path.relative_to(REPO_ROOT).as_posix()


_ETL_PREFIX = _rel(ETL_DIR) + "/"
_SQL_RELDIR = _rel(SQL_DIR)

# Env_Local_Root của cả ba môi trường (dev, stg, uat), không phụ thuộc Current_Branch (dwh-env-config
# Req 11.2, D-EC-7).
_ACTIVE_ROOTS = ENV_RESOLUTION.roots
_ENV_ROOTS = tuple(environment.roots_for(e, REPO_ROOT) for e in environment.VALID_ENVS)
_ETL_LOCAL_PREFIXES = tuple(_rel(r.etl_local) + "/" for r in _ENV_ROOTS)


def _in_env(roots: Any, root_name: str, path: Path) -> str:
    """``path`` (trong Env_Local_Root ``root_name`` của Active_Environment) đặt lại vào ``roots``."""
    return _rel(getattr(roots, root_name) / path.relative_to(getattr(_ACTIVE_ROOTS, root_name)))


PHASE3_ROOT_FILES: frozenset[str] = frozenset({"README.md", ".env.example", ".gitignore"})

# H4: Local_Only_Artifact bắt buộc bị ignore (Req 18.4), lặp cho cả ba môi trường theo thứ tự dev,
# stg, uat. Đường dẫn chưa tồn tại vẫn kiểm được.
_REQUIRED_LOCAL: tuple[tuple[str, Path], ...] = (
    ("etl_local", EXTRACT_PLAN_PATH),
    ("etl_local", CHECKPOINT_P3_PATH),
    ("warehouse_local", PERSISTENT_DWH_DIR),
)
REQUIRED_IGNORED: tuple[str, ...] = tuple(
    _in_env(roots, name, path) for roots in _ENV_ROOTS for name, path in _REQUIRED_LOCAL
)

CHECK_IDS: tuple[str, ...] = (
    "H01_SECRET_IP_HOST",
    "H02_SOURCE_REFERENCES",
    "H03_CODE_LITERALS",
    "H04_CHECK_IGNORE",
    "H05_GIT_TRACKED_STATUS",
)
_H1, _H2, _H3, _H4, _H5 = CHECK_IDS

# Lệnh git chỉ đọc, khớp nguyên vẹn allow-list ``git_guard.ALLOWED_GIT`` của Phase 1.
_CMD_COMMITTABLE: tuple[str, ...] = ("ls-files", "-z", "--cached", "--others", "--exclude-standard")
_CMD_TRACKED: tuple[str, ...] = ("ls-files", "-z")
_CMD_STATUS: tuple[str, ...] = ("status", "--porcelain=v1", "-z", "--untracked-files=all")

_GIT_UNAVAILABLE_FILE = "."
_ENV_FILE = ".env"

# Biến Phase 3 thêm vào tập so khớp của Phase 2 (CCP_DB_*, EXCHANGE_DB_*).
EXTRA_PASSWORD_VARS: tuple[str, ...] = ("DWH_DB_PASSWORD",)
EXTRA_HOST_VARS: tuple[str, ...] = ("DWH_DB_HOST",)
_LOOPBACK = normalize_host("localhost")


def _norm(relpath: str) -> str:
    p = relpath.replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def is_phase3_committable(relpath: str) -> bool:
    """``etl/**`` trừ ``etl/local[.<env>]/**``, hoặc một trong ``PHASE3_ROOT_FILES``."""
    p = _norm(relpath)
    if p in PHASE3_ROOT_FILES:
        return True
    return p.startswith(_ETL_PREFIX) and not p.startswith(_ETL_LOCAL_PREFIXES)


def is_etl_sql_file(relpath: str) -> bool:
    """File ``.sql`` nằm ngay trong ``etl/etl_pipeline/sql/`` (phạm vi H3)."""
    p = _norm(relpath)
    head, _, name = p.rpartition("/")
    return head == _SQL_RELDIR and name.lower().endswith(".sql")


def is_local_only_path(relpath: str, phase2_is_local_only: Callable[[str], bool]) -> bool:
    """Quy tắc Local_Only_Artifact của Phase 2 cộng mọi file dưới ``etl/local[.<env>]/``."""
    p = _norm(relpath)
    if phase2_is_local_only(p):
        return True
    if p.endswith("/"):
        return False
    return any(p.startswith(prefix) and len(p) > len(prefix) for prefix in _ETL_LOCAL_PREFIXES)


# ---------------------------------------------------------------------------
# Giá trị cần so khớp (chỉ trong bộ nhớ)
# ---------------------------------------------------------------------------


def _is_loopback(host: str) -> bool:
    return normalize_host(host) == _LOOPBACK


def read_scan_secrets_etl(
    env_path: Path,
    reused: Any,
    environ: Mapping[str, str] | None = None,
) -> Any:
    """``ScanSecrets`` của Phase 2 cộng ``DWH_DB_PASSWORD`` và ``DWH_DB_HOST`` (khi không loopback).

    Env_File chỉ được đọc một lần, bên trong ``hygiene.read_scan_secrets`` của Phase 2; bộ parse bọc
    ``parse_env_file`` của Phase 1 giữ lại thêm hai biến trên trong bộ nhớ. Giá trị cùng tên trong
    ``environ`` (mặc định ``os.environ``) cũng được thêm. Bỏ giá trị rỗng/placeholder. Host loopback
    không được so khớp (``localhost`` xuất hiện hợp lệ trong tài liệu). Không in, không log, không ghi.
    """
    env = os.environ if environ is None else environ
    captured: dict[str, str] = {}
    wanted = EXTRA_PASSWORD_VARS + EXTRA_HOST_VARS

    def _parse(text: str) -> dict[str, str]:
        parsed = reused.parse_env_file(text)
        captured.update({k: parsed[k] for k in wanted if k in parsed})
        return parsed

    secrets = reused.hygiene.read_scan_secrets(env_path, _parse, env)
    for source in (captured, env):
        for name in EXTRA_PASSWORD_VARS:
            value = source.get(name)
            if not is_unset(value) and value not in secrets.passwords:
                secrets.passwords.append(value)
        for name in EXTRA_HOST_VARS:
            value = source.get(name)
            if is_unset(value):
                continue
            host = value.strip()
            if not _is_loopback(host) and host not in secrets.hosts:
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


def _stdin_paths(paths: Iterable[str]) -> bytes:
    return b"".join(p.encode("utf-8") + b"\x00" for p in paths)


def _publication() -> Any:
    """Module ``publication`` của Phase 1 (``parse_nul_list``, ``parse_status_z``)."""
    return importlib.import_module("dwh_discovery.publication")


def run_hygiene(
    repo_root: Path,
    snapshot: Mapping[str, Any],
    env_path: Path | None = None,
    git_runner: Any | None = None,
    *,
    reused: Any | None = None,
    environ: Mapping[str, str] | None = None,
) -> Any:
    """Chạy H1–H5 trên Git_Repo ``repo_root``; trả ``hygiene.HygieneResult`` của Phase 2.

    - ``snapshot``: Phase1_Snapshot đã đọc (nguồn duy nhất của tên schema nguồn, Core_Tables, mã).
    - ``env_path``: mặc định ``<repo_root>/.env``; chỉ đọc qua ``read_scan_secrets_etl``.
    - ``git_runner``: ``GitRunner`` Phase 1 có ``allowed_repo = repo_root``; mặc định tạo mới.
    - ``reused``: ``ReusedModules``; mặc định ``load_reused_modules()``.

    ``GitGuardViolation`` được raise lên. ``ValueError`` khi snapshot thiếu tên nguồn.
    """
    if reused is None:
        from .reuse import load_reused_modules

        reused = load_reused_modules()
    p2 = reused.hygiene
    pub = _publication()
    parse_nul = pub.parse_nul_list

    root = Path(repo_root)
    names = p2.source_names_from_snapshot(snapshot)
    runner = git_runner if git_runner is not None else reused.GitRunner(root)

    steps: dict[str, list[Any]] = {cid: [] for cid in CHECK_IDS}
    scanned: dict[str, int] = {cid: 0 for cid in CHECK_IDS}

    def finding(file: str, line: int | None, kind: str, severity: str = "ERROR") -> Any:
        return p2.HygieneFinding(file=file, line=line, kind=kind, severity=severity)

    def git_unavailable(*check_ids: str) -> None:
        for cid in check_ids:
            steps[cid].append(finding(_GIT_UNAVAILABLE_FILE, None, "GIT_UNAVAILABLE"))

    # Phase3_Committable_File
    res = runner.run(_CMD_COMMITTABLE)
    scope: list[str] = []
    if res.ok:
        scope = sorted(
            {_norm(p) for p in parse_nul(res.stdout) if is_phase3_committable(p) and (root / p).is_file()}
        )
    else:
        git_unavailable(_H1, _H2, _H3)

    texts: dict[str, str] = {}
    for rel in scope:
        text = _read_text(root / rel)
        if text is not None:
            texts[rel] = text

    # H1: Secret, IP, host
    secrets = read_scan_secrets_etl(env_path if env_path is not None else root / _ENV_FILE, reused, environ)
    if not secrets.passwords or not secrets.hosts:
        steps[_H1].append(finding(_ENV_FILE, None, "NO_SECRET_VALUES", "INFO"))
    for rel, text in texts.items():
        scanned[_H1] += 1
        steps[_H1].extend(p2.scan_text(rel, text, secrets, reused.find_secrets, reused.find_private_ips))
    del secrets  # giá trị không rời khỏi bước H1

    # H2: tên schema nguồn, <core_table>.<cột>
    for rel, text in texts.items():
        scanned[_H2] += 1
        for line, kind in p2.find_source_refs(text, names.source_schema, names.core_tables):
            steps[_H2].append(finding(rel, line, kind))

    # H3: literal trùng giá trị mã trong khung SQL trích xuất
    lex_error = _lex_error()
    for rel, text in texts.items():
        if not is_etl_sql_file(rel):
            continue
        scanned[_H3] += 1
        try:
            lines = p2.find_code_literals(text, names.code_values)
        except lex_error as exc:
            steps[_H3].append(finding(rel, getattr(exc, "line", None), "LEX_ERROR"))
            continue
        for line in lines:
            steps[_H3].append(finding(rel, line, "CODE_VALUE_LITERAL"))

    # H4: check-ignore cho Local_Only_Artifact bắt buộc
    res = runner.run(tuple(reused.CHECK_IGNORE), stdin=_stdin_paths(REQUIRED_IGNORED))
    check_ignore_ok = res.ok
    ignored = frozenset(_norm(p) for p in parse_nul(res.stdout)) if res.ok else frozenset()
    scanned[_H4] = len(REQUIRED_IGNORED)

    # H5: ls-files + status
    res = runner.run(_CMD_TRACKED)
    tracked = tuple(parse_nul(res.stdout)) if res.ok else ()
    list_ok = res.ok
    res = runner.run(_CMD_STATUS)
    status = tuple(pub.parse_status_z(res.stdout)) if res.ok else ()
    list_ok = list_ok and res.ok
    scanned[_H5] = len(tracked)

    if check_ignore_ok:
        for path in REQUIRED_IGNORED:
            if path not in ignored:
                steps[_H4].append(finding(path, None, "NOT_IGNORED"))
    else:
        git_unavailable(_H4)

    def local_only(p: str) -> bool:
        return is_local_only_path(p, p2.is_local_only_path)

    for path in tracked:
        if local_only(path):
            steps[_H5].append(finding(_norm(path), None, "TRACKED"))
    for entry in status:
        local = next((_norm(p) for p in (entry.path, getattr(entry, "orig_path", None)) if p and local_only(p)), None)
        if local is None:
            continue
        if entry.index_status == "?" and entry.worktree_status == "?":
            steps[_H5].append(finding(local, None, "UNTRACKED_VISIBLE"))
        elif entry.index_status not in (" ", "?", "!"):
            steps[_H5].append(finding(local, None, "STAGED"))
    if not list_ok:
        git_unavailable(_H5)

    def sorted_unique(fs: Iterable[Any]) -> tuple[Any, ...]:
        return tuple(sorted(set(fs), key=lambda f: (f.file, f.line or 0, f.kind, f.severity)))

    return p2.HygieneResult(
        steps={cid: sorted_unique(fs) for cid, fs in steps.items()},
        files_scanned=scanned,
    )


def _lex_error() -> type[BaseException]:
    return importlib.import_module("dwh_warehouse.sql_lexer").SqlLexError


def load_snapshot(path: Path = SNAPSHOT_PATH) -> Mapping[str, Any]:
    """Đọc Phase1_Snapshot (Local_Only_Artifact, chỉ đọc)."""
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


# ---------------------------------------------------------------------------
# Appenders: .gitignore, .env.example, README.md (Req 18.1, 19.3, 19.4, 19.5)
# ---------------------------------------------------------------------------

GITIGNORE_PATTERN = "etl/local/"
GITIGNORE_LINES: tuple[str, ...] = (
    "# Phase 3 local-only (Extract_Plan, Checkpoint_Report_P3, run.log)",
    GITIGNORE_PATTERN,
)
_GITIGNORE_EQUIVALENTS = frozenset({"etl/local/", "etl/local", "/etl/local/", "/etl/local"})

ENV_EXAMPLE_COMMENT = "# DWH target cho ETL (Phase 3); để trống DWH_DB_HOST thì dùng Embedded_PG bền"
ENV_EXAMPLE_VARS: dict[str, str] = {
    "DWH_DB_HOST": "<host_dwh>",
    "DWH_DB_PORT": "<cong_dwh>",
    "DWH_DB_NAME": "<ten_database_dwh>",
    "DWH_DB_USER": "<user_dwh>",
    "DWH_DB_PASSWORD": "<mat_khau_dwh>",
}

README_HEADING = "## Pipeline ETL nạp DWH (Phase 3)"

_UV_BASE = "uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10"
_UV_TEST = f"{_UV_BASE} --with pytest==8.3.4 --with hypothesis==6.122.3"
_CLI = "python -B -m etl_pipeline"

_README_LINES: tuple[str, ...] = (
    README_HEADING,
    "",
    "ETL_Tool (`etl/etl_pipeline`) đọc CCP_DB DEV qua phiên read-only của Phase 1, biến đổi dữ liệu,"
    " tra Surrogate_Key rồi nạp vào DWH đích theo Star_Schema của Phase 2.",
    "Pipeline chạy tăng dần theo watermark (`etl.etl_watermark`) hoặc backfill theo khoảng ngày,"
    " chạy lại cùng cửa sổ cho cùng nội dung DWH, ghi `etl.etl_job_log` cho mỗi lần chạy"
    " và `etl.data_quality_log` cho mỗi ngoại lệ dữ liệu.",
    "Tool không ghi vào database nguồn, không chạy Docker và không chạy `git add`, `git commit` hay `git push`.",
    "",
    "### Chuẩn bị",
    "",
    "1. Cài `uv`. Mọi lệnh ghim Python 3.12 và phiên bản từng thư viện; không cần cài PostgreSQL.",
    "2. Điền `CCP_DB_*` trong `.env` (xem `.env.example`).",
    "3. DWH đích mặc định là Embedded_PG bền, data dir `warehouse/local/dwh_pg/`, chỉ nghe địa chỉ loopback"
    " và không bị xóa khi dừng.",
    "   Khi đặt đủ `DWH_DB_HOST`, `DWH_DB_PORT`, `DWH_DB_NAME`, `DWH_DB_USER`, `DWH_DB_PASSWORD`,"
    " ETL_Tool nạp vào PostgreSQL đó; tool từ chối đích trùng host và cổng của CCP_DB.",
    "",
    "### Lệnh chạy",
    "",
    "Chạy trong thư mục `etl`:",
    "",
    "```powershell",
    "# Khởi chạy / xem trạng thái / dừng Embedded_PG bền (không nạp dữ liệu)",
    f"{_UV_BASE} {_CLI} dwh-start",
    f"{_UV_BASE} {_CLI} dwh-status",
    f"{_UV_BASE} {_CLI} dwh-stop",
    "",
    "# Chạy ETL tăng dần theo watermark",
    f"{_UV_BASE} {_CLI} run",
    "",
    "# Backfill theo khoảng ngày (không lùi watermark đã lưu)",
    f"{_UV_BASE} {_CLI} backfill --start-date 2026-01-01 --end-date 2026-12-31",
    "",
    "# Quét vệ sinh công bố cho etl/ và append phần còn thiếu của .gitignore, .env.example, README.md",
    f"{_UV_BASE} {_CLI} hygiene",
    "",
    "# Chạy test đầy đủ (gồm integration test khởi chạy Embedded_PG trên nguồn tổng hợp)",
    f"{_UV_TEST} python -B -m pytest tests -q",
    "",
    "# Chạy test nhanh, bỏ test cần Embedded_PG",
    f'{_UV_TEST} python -B -m pytest tests -q -m "not embedded_pg"',
    "```",
    "",
    "Test không kết nối CCP_DB: integration test dùng nguồn tổng hợp trong Embedded_PG.",
    "",
    "### File chỉ lưu cục bộ của Phase 3",
    "",
    "Các file sau chứa tên nguồn hoặc kết quả chạy và bị `.gitignore` bỏ qua:",
    "",
    "- `etl/local/extract_plan.json` (Extract_Plan)",
    "- `etl/local/checkpoint_report_p3.md` (Checkpoint_Report_P3)",
    "- `etl/local/run.log`",
    "- `warehouse/local/dwh_pg/` (data dir của Embedded_PG bền)",
    "",
    "Tool kiểm tra trạng thái này bằng các lệnh git chỉ đọc (`git status`, `git ls-files`, `git check-ignore`).",
    "Data_Engineer tự quyết định chạy lên database thật, commit và push.",
)

APPEND_TARGETS: dict[str, str] = {
    "GITIGNORE": ".gitignore",
    "ENV_EXAMPLE": ".env.example",
    "README": "README.md",
}

_BOM = "\ufeff"


def _strip_bom(text: str) -> str:
    return text[1:] if text.startswith(_BOM) else text


def _detect_newline(text: str) -> str:
    idx = text.find("\n")
    if idx > 0 and text[idx - 1] == "\r":
        return "\r\n"
    return "\n"


def _render_append(existing: str, lines: list[str], *, blank_line_before: bool = False) -> str:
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
    """Phần cần append vào ``.gitignore`` để có ``etl/local/``; ``None`` khi đã có (Req 18.1)."""
    if any(line.strip() in _GITIGNORE_EQUIVALENTS for line in _strip_bom(text).splitlines()):
        return None
    return _render_append(text, list(GITIGNORE_LINES))


def _env_names(existing: str) -> set[str]:
    names: set[str] = set()
    for raw in _strip_bom(existing).splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key = line.split("=", 1)[0].strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        if key:
            names.add(key)
    return names


def _missing_env_vars(existing: str) -> list[str]:
    present = _env_names(existing)
    return [k for k in ENV_EXAMPLE_VARS if k not in present]


def plan_env_example(text: str) -> str | None:
    """Biến ``DWH_DB_*`` còn thiếu, placeholder ``<...>``; ``None`` khi đủ (Req 19.4)."""
    missing = _missing_env_vars(text)
    if not missing:
        return None
    lines = [ENV_EXAMPLE_COMMENT, *(f"{k}={ENV_EXAMPLE_VARS[k]}" for k in missing)]
    return _render_append(text, lines, blank_line_before=True)


def plan_readme(text: str) -> str | None:
    """Mục Phase 3 cần append vào ``README.md``; ``None`` khi heading đã có (Req 19.3)."""
    if any(line.strip() == README_HEADING for line in _strip_bom(text).splitlines()):
        return None
    return _render_append(text, list(_README_LINES), blank_line_before=True)


class AppendError(OSError):
    """Không append được một file gốc."""


@dataclass(frozen=True)
class AppendResult:
    appended: tuple[str, ...]
    unchanged: tuple[str, ...]
    env_vars_added: tuple[str, ...]


_PLANS: dict[str, Callable[[str], str | None]] = {
    "GITIGNORE": plan_gitignore,
    "ENV_EXAMPLE": plan_env_example,
    "README": plan_readme,
}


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


def apply_appends(repo_root: str | os.PathLike[str] = REPO_ROOT) -> AppendResult:
    """Append phần còn thiếu vào ``.gitignore``, ``.env.example``, ``README.md``.

    Chỉ mở ghi ở chế độ ``"a"``; file không cần đổi thì không mở ghi; không xóa hay ghi đè dòng cũ.
    """
    root = Path(repo_root)
    if not root.is_dir():
        raise AppendError("repo_root không phải thư mục")
    appended: list[str] = []
    unchanged: list[str] = []
    env_added: list[str] = []
    for key, relpath in APPEND_TARGETS.items():
        target = root / relpath
        existing = _read_existing(target, relpath)
        payload = _PLANS[key](existing)
        if payload is None:
            unchanged.append(relpath)
            continue
        with open(target, "a", encoding="utf-8", newline="") as fh:
            fh.write(payload)
        appended.append(relpath)
        if key == "ENV_EXAMPLE":
            env_added.extend(_missing_env_vars(existing))
    return AppendResult(tuple(appended), tuple(unchanged), tuple(env_added))


# ---------------------------------------------------------------------------
# Lệnh CLI ``hygiene``
# ---------------------------------------------------------------------------


def hygiene_command(
    repo_root: Path = REPO_ROOT,
    *,
    apply: bool = True,
    snapshot_path: Path = SNAPSHOT_PATH,
    env_path: Path = ENV_PATH,
    out: Callable[[str], None] = print,
) -> int:
    """Append (khi ``apply``) rồi quét; in ``file:dòng kind`` của mỗi finding. Trả 0 khi đạt, 4 khi không.

    Output chỉ gồm đường dẫn tương đối, số dòng và kind; không có giá trị nào.
    """
    if apply:
        res = apply_appends(repo_root)
        for rel in res.appended:
            out(f"APPENDED {rel}")
    result = run_hygiene(Path(repo_root), load_snapshot(snapshot_path), env_path)
    for f in result.findings:
        loc = f.file if f.line is None else f"{f.file}:{f.line}"
        out(f"{f.severity} {loc} {f.kind}")
    out("HYGIENE PASSED" if result.passed else "HYGIENE FAILED")
    return 0 if result.passed else 4
