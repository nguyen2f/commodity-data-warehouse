"""Vệ sinh công bố cho sản phẩm Phase 2 (design mục 13, D18, D19; Req 1.6, 16.6, 21.10, 22, 23.3).

Năm bước của ``run_hygiene``:

====  ==========================================================  ==========================================
Bước  Tập file                                                    Quy tắc / kind
====  ==========================================================  ==========================================
H1    Committable_File (``git ls-files -z --cached --others        ``find_private_ips``, ``find_secrets`` với
      --exclude-standard``) + Design_Doc                           mật khẩu, giá trị host theo quy tắc ranh
                                                                   giới token của ``PASSWORD_VALUE``,
                                                                   ``reclassify_compose`` cho Compose_File →
                                                                   ``PRIVATE_IP``, ``PASSWORD_VALUE``,
                                                                   ``CONNECTION_URI``, ``PASSWORD_ASSIGNMENT``,
                                                                   ``HOST_VALUE`` (INFO ``ENV_VAR_REFERENCE``)
H2    Phase2_Committable_File: ``warehouse/**`` trừ                ``find_source_refs`` → ``SOURCE_SCHEMA_NAME``,
      ``warehouse/local/**``, Compose_File, ``README.md``,          ``SOURCE_COLUMN_REF``
      ``.env.example``, ``.gitignore``
H3    ``warehouse/migrations/*.sql``                               ``find_code_literals`` → ``CODE_VALUE_LITERAL``
H4    Design_Doc, Source_Mapping_File, Verification_Report,        ``git check-ignore -z --stdin`` →
      Checkpoint_Report_P2                                         ``NOT_IGNORED``
H5    Toàn repo                                                    ``git ls-files -z``, ``git status
                                                                   --porcelain=v1 -z --untracked-files=all`` →
                                                                   ``TRACKED``, ``STAGED``, ``UNTRACKED_VISIBLE``
====  ==========================================================  ==========================================

Phạm vi H2 theo đúng bảng của design: ba file ``README.md``, ``.env.example``, ``.gitignore`` được
quét toàn bộ nội dung (không chỉ phần Phase 2 append), nên một dòng Phase 1 có tên schema nguồn
trong các file này cũng là vi phạm.

Bảo mật (Req 22.3, 22.8):

- Chỉ ``read_scan_secrets`` đọc ``<Git_Repo>/.env`` (bằng ``parse_env_file`` của Phase 1) và các
  biến cùng tên trong ``os.environ``. Giá trị chỉ nằm trong ``ScanSecrets`` (``repr`` đã che), chỉ
  dùng để so khớp; module không in, không log, không ghi giá trị nào ra file.
- ``HygieneFinding`` chỉ gồm ``file``, ``line``, ``kind``, ``severity``: không có giá trị Secret,
  host, chuỗi IP, tên nguồn hay nội dung dòng.
- Mọi lệnh git đi qua ``GitRunner`` của Phase 1 (allow-list 4 lệnh chỉ đọc). ``GitGuardViolation``
  được raise lên để pipeline trả exit 3.

Tên schema nguồn, danh sách Core_Tables và giá trị mã đọc từ Phase1_Snapshot lúc chạy; mã nguồn
không chứa literal nào trong số đó (D18).
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dwh_warehouse.models import CheckResult, HygieneFinding, ScanSecrets
from dwh_warehouse.paths import (
    CHECKPOINT_REPORT_PATH,
    COMPOSE_PATH,
    DESIGN_DOC_PATH,
    ENV_RESOLUTION,
    MIGRATIONS_DIR,
    REPO_ROOT,
    SOURCE_MAPPING_PATH,
    VERIFICATION_REPORT_PATH,
    WAREHOUSE_DIR,
    environment,
)
from dwh_warehouse.sql_lexer import SqlLexError, string_literals

__all__ = [
    "CHECK_IDS",
    "CMD_COMMITTABLE",
    "CMD_STATUS",
    "CMD_TRACKED",
    "COMPOSE_RELPATH",
    "DESIGN_DOC_RELPATH",
    "ENV_REF_RE",
    "GitInputs",
    "HOST_VARS",
    "HygieneResult",
    "PASSWORD_VARS",
    "PHASE2_ROOT_FILES",
    "REQUIRED_IGNORED",
    "SourceNames",
    "evaluate_git",
    "find_code_literals",
    "find_source_refs",
    "is_env_reference",
    "is_local_only_path",
    "is_phase2_committable",
    "read_scan_secrets",
    "reclassify_compose",
    "run_hygiene",
    "scan_text",
    "source_names_from_snapshot",
]

# ---------------------------------------------------------------------------
# Hằng số
# ---------------------------------------------------------------------------

PASSWORD_VARS: tuple[str, ...] = ("CCP_DB_PASSWORD", "EXCHANGE_DB_PASSWORD")
HOST_VARS: tuple[str, ...] = ("CCP_DB_HOST", "EXCHANGE_DB_HOST")

# Lệnh git chỉ đọc, khớp nguyên vẹn allow-list của Phase 1 (git_guard.ALLOWED_GIT).
CMD_COMMITTABLE: tuple[str, ...] = ("ls-files", "-z", "--cached", "--others", "--exclude-standard")
CMD_TRACKED: tuple[str, ...] = ("ls-files", "-z")
CMD_STATUS: tuple[str, ...] = ("status", "--porcelain=v1", "-z", "--untracked-files=all")


def _rel(path: Path) -> str:
    return path.relative_to(REPO_ROOT).as_posix()


COMPOSE_RELPATH = _rel(COMPOSE_PATH)
DESIGN_DOC_RELPATH = _rel(DESIGN_DOC_PATH)
_WAREHOUSE_PREFIX = _rel(WAREHOUSE_DIR) + "/"
_MIGRATIONS_RELDIR = _rel(MIGRATIONS_DIR)

# Env_Local_Root của cả ba môi trường (dev, stg, uat), không phụ thuộc Current_Branch (dwh-env-config
# Req 11.2, D-EC-7). ``dev`` = Legacy_Layout: ``docs/`` chỉ ignore ``*.md`` ngay dưới; ``docs.<env>/``
# của stg/uat bị ignore toàn bộ (mẫu ``/docs.*/``).
_ACTIVE_ROOTS = ENV_RESOLUTION.roots
_ENV_ROOTS = tuple(environment.roots_for(e, REPO_ROOT) for e in environment.VALID_ENVS)
_LEGACY_DOCS_RELDIR = _rel(environment.roots_for("dev", REPO_ROOT).docs)
_NAMESPACED_DOCS_PREFIXES = tuple(
    _rel(environment.roots_for(e, REPO_ROOT).docs) + "/" for e in environment.VALID_ENVS if e != "dev"
)
_LOCAL_WORK_PREFIXES = tuple(_rel(r.warehouse_local) + "/" for r in _ENV_ROOTS)
_DISCOVERY_OUTPUT_PREFIXES = tuple(_rel(r.discovery_output) + "/" for r in _ENV_ROOTS)


def _in_env(roots: Any, root_name: str, path: Path) -> str:
    """``path`` (trong Env_Local_Root ``root_name`` của Active_Environment) đặt lại vào ``roots``."""
    return _rel(getattr(roots, root_name) / path.relative_to(getattr(_ACTIVE_ROOTS, root_name)))


# H4: các Local_Only_Artifact bắt buộc bị ignore (Req 22.6), lặp cho cả ba môi trường theo thứ tự
# dev, stg, uat. Đường dẫn chưa tồn tại vẫn kiểm được.
_REQUIRED_LOCAL: tuple[tuple[str, Path], ...] = (
    ("docs", DESIGN_DOC_PATH),
    ("warehouse_local", SOURCE_MAPPING_PATH),
    ("warehouse_local", VERIFICATION_REPORT_PATH),
    ("warehouse_local", CHECKPOINT_REPORT_PATH),
)
REQUIRED_IGNORED: tuple[str, ...] = tuple(
    _in_env(roots, name, path) for roots in _ENV_ROOTS for name, path in _REQUIRED_LOCAL
)

# H2: file ở gốc Git_Repo thuộc Phase2_Committable_File (ngoài ``warehouse/**``).
PHASE2_ROOT_FILES: frozenset[str] = frozenset({COMPOSE_RELPATH, "README.md", ".env.example", ".gitignore"})

_ENV_FILE = ".env"
_ENV_EXAMPLE = ".env.example"

CHECK_IDS: tuple[str, ...] = (
    "H01_SECRET_IP_HOST",
    "H02_SOURCE_REFERENCES",
    "H03_CODE_LITERALS",
    "H04_CHECK_IGNORE",
    "H05_GIT_TRACKED_STATUS",
)
_H1, _H2, _H3, _H4, _H5 = CHECK_IDS

_MAX_DETAILS = 200
_GIT_UNAVAILABLE_FILE = "."  # finding không gắn với file cụ thể (gốc Git_Repo)
_NOT_STAGED_INDEX = frozenset({" ", "?", "!"})

# D19: tham chiếu biến thuần ``${TÊN}``.
ENV_REF_RE = re.compile(r"^\$\{[A-Z_][A-Z0-9_]*\}$")

# Cùng regex và quy tắc placeholder với ``secret_scan`` của Phase 1, để ``reclassify_compose`` xét
# đúng các phép gán mà Phase 1 đã báo trên một dòng.
_PASSWORD_ASSIGNMENT = re.compile(r"(?i)(password|passwd|pwd)\s*[=:]\s*(<[^<>\n]*>|\S+)")
_P1_VALUE_STRIP = "\"'`,;()[]{}"
_QUOTES = ("'", '"')

FindSecrets = Callable[[str, str, Iterable[str | None]], list[Any]]
FindPrivateIps = Callable[[str], list[tuple[int, str]]]


# ---------------------------------------------------------------------------
# Giá trị cần so khớp (chỉ trong bộ nhớ)
# ---------------------------------------------------------------------------


def _is_unset(value: str | None) -> bool:
    """Rỗng, chỉ khoảng trắng hoặc placeholder ``<...>`` (cùng quy tắc ``config.is_unset`` Phase 1)."""
    if value is None:
        return True
    stripped = value.strip()
    if not stripped:
        return True
    return len(stripped) >= 2 and stripped.startswith("<") and stripped.endswith(">")


def _collect(names: Sequence[str], sources: Sequence[Mapping[str, str]], *, strip: bool) -> list[str]:
    out: list[str] = []
    for source in sources:
        for name in names:
            value = source.get(name)
            if value is None or _is_unset(value):
                continue
            v = value.strip() if strip else value
            if v not in out:
                out.append(v)
    return out


def read_scan_secrets(
    env_path: Path,
    parse_env_file: Callable[[str], dict[str, str]],
    environ: Mapping[str, str] | None = None,
) -> ScanSecrets:
    """Đọc giá trị mật khẩu và host từ ``env_path`` và ``environ`` (mặc định ``os.environ``).

    Lấy ``CCP_DB_PASSWORD``, ``EXCHANGE_DB_PASSWORD``, ``CCP_DB_HOST``, ``EXCHANGE_DB_HOST``; giá trị
    trong ``environ`` được thêm khi khác giá trị trong file. Bỏ giá trị rỗng/placeholder. File không có
    hoặc không đọc được thì chỉ dùng ``environ``. Không in, không log, không ghi giá trị nào.
    """
    env = os.environ if environ is None else environ
    file_vars: dict[str, str] = {}
    try:
        if env_path.is_file():
            file_vars = parse_env_file(env_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError):
        file_vars = {}
    sources = (file_vars, env)
    return ScanSecrets(
        passwords=_collect(PASSWORD_VARS, sources, strip=False),
        hosts=_collect(HOST_VARS, sources, strip=True),
    )


# ---------------------------------------------------------------------------
# H1: Secret, IP, host
# ---------------------------------------------------------------------------


def _norm(relpath: str) -> str:
    p = relpath.replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def _p1_is_placeholder(value: str) -> bool:
    v = value.strip(_P1_VALUE_STRIP)
    if not v:
        return True
    if v.startswith("<") and v.endswith(">"):
        return True
    return set(v) == {"*"}


def is_env_reference(value: str) -> bool:
    """``True`` khi ``value`` đúng dạng ``${TÊN}`` (cho phép một cặp nháy YAML bao ngoài)."""
    v = value
    if len(v) >= 2 and v[0] in _QUOTES and v[-1] == v[0]:
        v = v[1:-1]
    return ENV_REF_RE.fullmatch(v) is not None


def _line_is_env_reference_only(line: str) -> bool:
    """Mọi phép gán mật khẩu mà Phase 1 tính trên dòng đều là ``${TÊN}`` thuần."""
    counted = [m.group(2) for m in _PASSWORD_ASSIGNMENT.finditer(line) if not _p1_is_placeholder(m.group(2))]
    return bool(counted) and all(is_env_reference(v) for v in counted)


def reclassify_compose(findings: Iterable[HygieneFinding], path: str, text: str) -> list[HygieneFinding]:
    """D19 / Req 22.9: trong Compose_File, ``PASSWORD_ASSIGNMENT`` có giá trị ``${TÊN}`` → INFO.

    Chỉ áp dụng khi ``path`` là Compose_File ở gốc Git_Repo. Finding được đổi thành
    ``ENV_VAR_REFERENCE`` (INFO) khi và chỉ khi mọi phép gán mật khẩu được tính trên dòng đó có giá
    trị đúng dạng ``${TÊN}``. Mọi finding khác giữ nguyên.
    """
    items = list(findings)
    if _norm(path) != COMPOSE_RELPATH:
        return items
    lines = text.split("\n")
    out: list[HygieneFinding] = []
    for f in items:
        if (
            f.kind == "PASSWORD_ASSIGNMENT"
            and f.line is not None
            and 1 <= f.line <= len(lines)
            and _line_is_env_reference_only(lines[f.line - 1].rstrip("\r"))
        ):
            out.append(HygieneFinding(file=f.file, line=f.line, kind="ENV_VAR_REFERENCE", severity="INFO"))
        else:
            out.append(f)
    return out


def _sorted_unique(findings: Iterable[HygieneFinding]) -> list[HygieneFinding]:
    return sorted(set(findings), key=lambda f: (f.file, f.line or 0, f.kind, f.severity))


def scan_text(
    path: str,
    text: str,
    secrets: ScanSecrets,
    find_secrets: FindSecrets,
    find_private_ips: FindPrivateIps,
) -> list[HygieneFinding]:
    """H1 cho một file: Private_IP_Pattern, mật khẩu, connection string, phép gán, giá trị host.

    Dùng nguyên quy tắc ``find_secrets``/``find_private_ips`` của Phase 1. Giá trị host được so khớp
    bằng chính quy tắc ``PASSWORD_VALUE`` (nguyên văn + URL-encoded, ranh giới token) và báo
    ``HOST_VALUE``. Compose_File được ``reclassify_compose``. Kết quả không chứa giá trị nào.
    """
    rel = _norm(path)
    found: list[HygieneFinding] = []
    for line, kind in find_private_ips(text):
        found.append(HygieneFinding(file=rel, line=line, kind=kind, severity="ERROR"))
    for sf in find_secrets(rel, text, list(secrets.passwords)):
        found.append(HygieneFinding(file=rel, line=sf.line, kind=sf.kind, severity="ERROR"))
    if secrets.hosts:
        for sf in find_secrets(rel, text, list(secrets.hosts)):
            if sf.kind == "PASSWORD_VALUE":
                found.append(HygieneFinding(file=rel, line=sf.line, kind="HOST_VALUE", severity="ERROR"))
    return _sorted_unique(reclassify_compose(found, rel, text))


# ---------------------------------------------------------------------------
# H2: tên schema nguồn và tham chiếu <core_table>.<cột>
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SourceNames:
    """Tên nguồn đọc từ Phase1_Snapshot lúc chạy (không viết cứng trong mã, D18)."""

    source_schema: str
    core_tables: tuple[str, ...]
    code_values: frozenset[str] = field(repr=False)

    def __repr__(self) -> str:
        return (
            f"SourceNames(source_schema=<masked>, core_tables=<{len(self.core_tables)}>, "
            f"code_values=<{len(self.code_values)}>)"
        )


def source_names_from_snapshot(snapshot: Mapping[str, Any]) -> SourceNames:
    """Lấy tên schema nguồn, Core_Tables và tập ``cdval`` của Allcode_Table từ Phase1_Snapshot.

    Raise ``ValueError`` (không kèm giá trị) khi snapshot thiếu khóa hoặc sai kiểu.
    """
    try:
        schema = snapshot["source_schema"]
        tables = snapshot["core_tables"]
        values = snapshot["allcode"]["values"]
    except (KeyError, TypeError) as exc:
        raise ValueError("Phase1_Snapshot thiếu source_schema, core_tables hoặc allcode.values") from exc
    if not isinstance(schema, str) or not schema.strip():
        raise ValueError("Phase1_Snapshot.source_schema không hợp lệ")
    if not isinstance(tables, Mapping) or not tables:
        raise ValueError("Phase1_Snapshot.core_tables không hợp lệ")
    if not isinstance(values, list):
        raise ValueError("Phase1_Snapshot.allcode.values không hợp lệ")
    codes = {
        str(v["cdval"]) for v in values if isinstance(v, Mapping) and v.get("cdval") is not None
    }
    return SourceNames(
        source_schema=schema.strip(),
        core_tables=tuple(sorted(str(t) for t in tables)),
        code_values=frozenset(codes),
    )


def find_source_refs(text: str, source_schema: str, core_tables: Iterable[str]) -> list[tuple[int, str]]:
    """Trả ``[(dòng, kind), ...]``: ``SOURCE_SCHEMA_NAME`` và/hoặc ``SOURCE_COLUMN_REF``.

    - ``SOURCE_SCHEMA_NAME``: ``\\b<schema>\\b`` không phân biệt hoa thường.
    - ``SOURCE_COLUMN_REF``: ``(?<![\\w.])<core_table>\\.[a-z_][a-z0-9_]*\\b`` (``(?<![\\w.])`` loại
      ``dwh.fact_orders.order_key`` khỏi mẫu ``orders.``).

    Dòng đánh từ 1 theo ``\\n``; mỗi cặp ``(dòng, kind)`` tối đa một lần, sắp tăng dần. Không trả giá trị.
    """
    patterns: list[tuple[re.Pattern[str], str]] = []
    if source_schema:
        patterns.append((re.compile(rf"\b{re.escape(source_schema)}\b", re.IGNORECASE), "SOURCE_SCHEMA_NAME"))
    tables = sorted({t for t in core_tables if t}, key=lambda t: (-len(t), t))
    if tables:
        alternation = "|".join(re.escape(t) for t in tables)
        patterns.append((re.compile(rf"(?<![\w.])(?:{alternation})\.[a-z_][a-z0-9_]*\b"), "SOURCE_COLUMN_REF"))
    found: set[tuple[int, str]] = set()
    for lineno, line in enumerate(text.split("\n"), start=1):
        for pattern, kind in patterns:
            if pattern.search(line):
                found.add((lineno, kind))
    return sorted(found)


def is_phase2_committable(relpath: str) -> bool:
    """File thuộc phạm vi H2: ``warehouse/**`` trừ Local_Work_Dir, hoặc một file trong ``PHASE2_ROOT_FILES``."""
    p = _norm(relpath)
    if p in PHASE2_ROOT_FILES:
        return True
    return p.startswith(_WAREHOUSE_PREFIX) and not p.startswith(_LOCAL_WORK_PREFIXES)


# ---------------------------------------------------------------------------
# H3: literal trùng giá trị mã
# ---------------------------------------------------------------------------


def find_code_literals(sql: str, code_values: set[str] | frozenset[str]) -> list[int]:
    """Số dòng (tăng dần, không trùng) có string literal SQL **bằng** một giá trị mã.

    Literal lấy qua ``sql_lexer.string_literals`` (đã unescape, bỏ comment và quoted identifier).
    Raise ``SqlLexError`` khi văn bản không tách được token. Không trả giá trị nào.
    """
    return sorted({line for line, value in string_literals(sql) if value in code_values})


# ---------------------------------------------------------------------------
# H4, H5: trạng thái git của Local_Only_Artifact
# ---------------------------------------------------------------------------


def is_local_only_path(relpath: str) -> bool:
    """``True`` khi ``relpath`` (tương đối Git_Repo) là Local_Only_Artifact.

    Quy tắc Phase 1 (``publication.is_local_only_path``): ``.env`` hoặc ``.env.*`` trừ ``.env.example``
    ở mọi cấp; ``docs/<tên>.md`` ngay dưới ``docs/``; mọi file dưới ``discovery/output/``. Thêm cho
    Phase 2: mọi file dưới ``warehouse/local/``. Môi trường stg/uat (dwh-env-config Req 11.2): mọi file
    dưới ``docs.<env>/``, ``discovery/output.<env>/``, ``warehouse/local.<env>/``.
    """
    p = _norm(relpath)
    if not p or p.endswith("/"):
        return False
    name = p.rsplit("/", 1)[-1]
    if name == _ENV_FILE or (name.startswith(_ENV_FILE + ".") and name != _ENV_EXAMPLE):
        return True
    parts = p.split("/")
    if len(parts) == 2 and parts[0] == _LEGACY_DOCS_RELDIR and parts[1].endswith(".md") and len(parts[1]) > 3:
        return True
    for prefix in (*_NAMESPACED_DOCS_PREFIXES, *_DISCOVERY_OUTPUT_PREFIXES, *_LOCAL_WORK_PREFIXES):
        if p.startswith(prefix) and len(p) > len(prefix):
            return True
    return False


@dataclass(frozen=True)
class GitInputs:
    """Dữ liệu git đã thu thập cho ``evaluate_git``.

    ``status`` là các entry của ``parse_status_z`` Phase 1 (thuộc tính ``index_status``,
    ``worktree_status``, ``path``, ``orig_path``).
    """

    required: tuple[str, ...]
    ignored: frozenset[str]
    tracked: tuple[str, ...]
    status: tuple[Any, ...]
    git_ok: bool


def _local_only_of(entry: Any) -> str | None:
    if is_local_only_path(entry.path):
        return _norm(entry.path)
    orig = getattr(entry, "orig_path", None)
    if orig is not None and is_local_only_path(orig):
        return _norm(orig)
    return None


def evaluate_git(inputs: GitInputs) -> list[HygieneFinding]:
    """Hàm thuần (Property 20). Finding ``ERROR``:

    - ``NOT_IGNORED`` cho mỗi đường dẫn bắt buộc không có trong ``ignored``;
    - ``TRACKED`` cho mỗi đường dẫn tracked thỏa ``is_local_only_path``;
    - ``UNTRACKED_VISIBLE`` (``??``) / ``STAGED`` (cột index khác `` ``/``?``/``!``) cho mỗi entry
      ``git status`` có path hoặc path gốc local-only;
    - ``GIT_UNAVAILABLE`` khi ``git_ok`` sai.
    """
    findings: list[HygieneFinding] = []
    ignored = {_norm(p) for p in inputs.ignored}
    for path in inputs.required:
        if _norm(path) not in ignored:
            findings.append(HygieneFinding(file=_norm(path), line=None, kind="NOT_IGNORED", severity="ERROR"))
    for path in inputs.tracked:
        if is_local_only_path(path):
            findings.append(HygieneFinding(file=_norm(path), line=None, kind="TRACKED", severity="ERROR"))
    for entry in inputs.status:
        local = _local_only_of(entry)
        if local is None:
            continue
        if entry.index_status == "?" and entry.worktree_status == "?":
            findings.append(HygieneFinding(file=local, line=None, kind="UNTRACKED_VISIBLE", severity="ERROR"))
        elif entry.index_status not in _NOT_STAGED_INDEX:
            findings.append(HygieneFinding(file=local, line=None, kind="STAGED", severity="ERROR"))
    if not inputs.git_ok:
        findings.append(
            HygieneFinding(file=_GIT_UNAVAILABLE_FILE, line=None, kind="GIT_UNAVAILABLE", severity="ERROR")
        )
    return _sorted_unique(findings)


# ---------------------------------------------------------------------------
# run_hygiene
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HygieneResult:
    """Kết quả 5 bước. ``steps`` ánh xạ ``check_id`` → finding của bước đó (ERROR và INFO)."""

    steps: dict[str, tuple[HygieneFinding, ...]]
    files_scanned: dict[str, int]

    @property
    def findings(self) -> list[HygieneFinding]:
        return _sorted_unique(f for fs in self.steps.values() for f in fs)

    @property
    def errors(self) -> list[HygieneFinding]:
        return [f for f in self.findings if f.severity == "ERROR"]

    @property
    def info(self) -> list[HygieneFinding]:
        return [f for f in self.findings if f.severity == "INFO"]

    @property
    def passed(self) -> bool:
        return not self.errors

    def check_results(self) -> list[CheckResult]:
        """Một ``CheckResult`` cho mỗi bước H01..H05 (tối đa 200 chi tiết, chỉ file/dòng/kind)."""
        results: list[CheckResult] = []
        for check_id in CHECK_IDS:
            fs = self.steps.get(check_id, ())
            errors = [f for f in fs if f.severity == "ERROR"]
            details = tuple(
                {"file": f.file, "line": f.line, "kind": f.kind, "severity": f.severity} for f in fs[:_MAX_DETAILS]
            )
            if len(fs) > _MAX_DETAILS:
                details += ({"omitted": len(fs) - _MAX_DETAILS},)
            results.append(
                CheckResult(
                    check_id=check_id,
                    status="FAILED" if errors else "PASSED",
                    expected=0,
                    observed=len(errors),
                    details=details,
                )
            )
        return results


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


def run_hygiene(
    repo_root: Path,
    snapshot: Mapping[str, Any],
    phase1: Any,
    *,
    git: Any | None = None,
    env_path: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> HygieneResult:
    """Chạy H1–H5 trên Git_Repo ``repo_root``.

    - ``phase1``: ``Phase1Modules`` (``find_secrets``, ``find_private_ips``, ``GitRunner``,
      ``CHECK_IGNORE``, ``parse_nul_list``, ``parse_status_z``, ``parse_env_file``).
    - ``git``: ``GitRunner`` có ``allowed_repo = repo_root``; mặc định ``phase1.GitRunner(repo_root)``.
    - ``env_path``: mặc định ``<repo_root>/.env`` (đường dẫn cố định, chỉ đọc ở bước này).

    ``GitGuardViolation`` được raise lên (exit 3). ``ValueError`` khi snapshot thiếu tên nguồn.
    """
    root = Path(repo_root)
    names = source_names_from_snapshot(snapshot)
    runner = git if git is not None else phase1.GitRunner(root)
    parse_nul = phase1.parse_nul_list

    steps: dict[str, list[HygieneFinding]] = {cid: [] for cid in CHECK_IDS}
    scanned: dict[str, int] = {cid: 0 for cid in CHECK_IDS}

    def git_unavailable(*check_ids: str) -> None:
        for cid in check_ids:
            steps[cid].append(
                HygieneFinding(file=_GIT_UNAVAILABLE_FILE, line=None, kind="GIT_UNAVAILABLE", severity="ERROR")
            )

    # Committable_File
    res = runner.run(CMD_COMMITTABLE)
    committable: list[str] = []
    if res.ok:
        committable = sorted({_norm(p) for p in parse_nul(res.stdout) if (root / p).exists()})
    else:
        git_unavailable(_H1, _H2)

    # H1: Secret, IP, host trên Committable_File + Design_Doc
    secrets = read_scan_secrets(env_path if env_path is not None else root / _ENV_FILE, phase1.parse_env_file, environ)
    if not secrets.passwords or not secrets.hosts:
        steps[_H1].append(HygieneFinding(file=_ENV_FILE, line=None, kind="NO_SECRET_VALUES", severity="INFO"))
    h1_files = list(committable)
    if DESIGN_DOC_RELPATH not in h1_files and (root / DESIGN_DOC_RELPATH).is_file():
        h1_files.append(DESIGN_DOC_RELPATH)
    texts: dict[str, str] = {}
    for rel in h1_files:
        text = _read_text(root / rel)
        if text is None:
            continue
        texts[rel] = text
        scanned[_H1] += 1
        steps[_H1].extend(scan_text(rel, text, secrets, phase1.find_secrets, phase1.find_private_ips))
    del secrets  # giá trị không rời khỏi bước H1

    # H2: tên schema nguồn, <core_table>.<cột> trên Phase2_Committable_File
    for rel in committable:
        if not is_phase2_committable(rel) or rel not in texts:
            continue
        scanned[_H2] += 1
        for line, kind in find_source_refs(texts[rel], names.source_schema, names.core_tables):
            steps[_H2].append(HygieneFinding(file=rel, line=line, kind=kind, severity="ERROR"))

    # H3: literal trùng giá trị mã trong Migration_File
    mig_dir = root / _MIGRATIONS_RELDIR
    if mig_dir.is_dir():
        for full in sorted(mig_dir.iterdir()):
            if not full.name.lower().endswith(".sql"):
                continue
            rel = f"{_MIGRATIONS_RELDIR}/{full.name}"
            text = _read_text(full)
            if text is None:
                continue
            scanned[_H3] += 1
            try:
                lines = find_code_literals(text, names.code_values)
            except SqlLexError as exc:
                steps[_H3].append(HygieneFinding(file=rel, line=exc.line, kind="LEX_ERROR", severity="ERROR"))
                continue
            for line in lines:
                steps[_H3].append(HygieneFinding(file=rel, line=line, kind="CODE_VALUE_LITERAL", severity="ERROR"))

    # H4: check-ignore cho Local_Only_Artifact bắt buộc
    res = runner.run(tuple(phase1.CHECK_IGNORE), stdin=_stdin_paths(REQUIRED_IGNORED))
    check_ignore_ok = res.ok
    ignored = frozenset(_norm(p) for p in parse_nul(res.stdout)) if res.ok else frozenset()
    scanned[_H4] = len(REQUIRED_IGNORED)

    # H5: ls-files + status
    res = runner.run(CMD_TRACKED)
    tracked = tuple(parse_nul(res.stdout)) if res.ok else ()
    list_ok = res.ok
    res = runner.run(CMD_STATUS)
    status = tuple(phase1.parse_status_z(res.stdout)) if res.ok else ()
    list_ok = list_ok and res.ok
    scanned[_H5] = len(tracked)

    # check-ignore lỗi: không suy ra NOT_IGNORED từ tập rỗng, chỉ báo GIT_UNAVAILABLE ở H04.
    git_findings = evaluate_git(
        GitInputs(
            required=REQUIRED_IGNORED if check_ignore_ok else (),
            ignored=ignored,
            tracked=tracked,
            status=status,
            git_ok=True,
        )
    )
    for f in git_findings:
        steps[_H4 if f.kind == "NOT_IGNORED" else _H5].append(f)
    if not check_ignore_ok:
        git_unavailable(_H4)
    if not list_ok:
        git_unavailable(_H5)

    return HygieneResult(
        steps={cid: tuple(_sorted_unique(fs)) for cid, fs in steps.items()},
        files_scanned=scanned,
    )
