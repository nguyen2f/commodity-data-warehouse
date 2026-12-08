"""Env_Resolver: cấu hình môi trường theo nhánh git (dwh-env-config, D-EC-1..5).

Module này là nguồn quy tắc duy nhất cho Phase 1–5:

- Environment_Map_File ``config/environments.json`` ánh xạ nhánh → Environment_Name
  (``dev``, ``stg``, ``uat``) và giữ cấu hình không bí mật (``lookback_days``).
- Current_Branch đọc từ ``<Git_Repo>/.git/HEAD`` (không gọi tiến trình git).
- Env_Secret_File: ``.env.<tên>``; riêng ``dev`` dùng ``.env`` khi không có ``.env.dev``.
- Env_Local_Root: ``dev`` = Legacy_Layout; ``stg``/``uat`` = thư mục anh em ``.<tên>``;
  không xác định được môi trường = Unresolved_Layout (hậu tố ``.unresolved``).
- Env_Marker ``.dwh_env.json`` ghi Environment_Name sở hữu một thư mục.

Phần đầu gồm các hàm **thuần** (không I/O); lớp I/O mỏng ở cuối file (``read_head``,
``load_map``, ``resolve_layout``, ``run_guard``, ``emit_guard``). Chỉ dùng thư viện chuẩn và không import
module khác của ``dwh_discovery`` để Phase 2–5 nạp qua ``sys.path`` mà không vòng import.

Mọi lỗi mang một mã ``ENV_*``; ``detail`` chỉ chứa tên khóa, tên quy tắc, Environment_Name,
tên nhánh hoặc tên file tương đối, không bao giờ chứa giá trị bí mật hay host.
"""

from __future__ import annotations

import json
import os
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Mapping, Sequence

# --------------------------------------------------------------------------- hằng

VALID_ENVS: tuple[str, ...] = ("dev", "stg", "uat")
UNSUPPORTED_ENVS: tuple[str, ...] = ("prod",)
MARKER_NAME = ".dwh_env.json"
EXPECTED_ENV_VAR = "DWH_ENV_EXPECTED"
MARKER_MAX_BYTES = 4096

MAP_FORMAT = "dwh-environments"
MAP_VERSION = 1
MARKER_FORMAT = "dwh-env-marker"
MARKER_VERSION = 1

REPO_ROOT = Path(__file__).resolve().parents[2]
MAP_RELPATH = Path("config") / "environments.json"
LEGACY_ENV_FILE = ".env"
UNRESOLVED_SUFFIX = "unresolved"
LOOKBACK_MIN = 0
LOOKBACK_MAX = 90
PREFIX_WILDCARD = "/*"

MAP_KEYS = frozenset({"format", "version", "branches", "environments"})
RULE_KEYS = frozenset({"pattern", "environment"})
ENV_CONFIG_KEYS = frozenset({"lookback_days"})
MARKER_KEYS = frozenset({"format", "version", "environment", "created_at"})

# Mã lỗi (bảng Error Handling của design).
ENV_MAP_MISSING = "ENV_MAP_MISSING"
ENV_MAP_INVALID = "ENV_MAP_INVALID"
ENV_PROD_UNSUPPORTED = "ENV_PROD_UNSUPPORTED"
ENV_NAME_INVALID = "ENV_NAME_INVALID"
ENV_GIT_LAYOUT_UNSUPPORTED = "ENV_GIT_LAYOUT_UNSUPPORTED"
ENV_BRANCH_DETACHED = "ENV_BRANCH_DETACHED"
ENV_HEAD_INVALID = "ENV_HEAD_INVALID"
ENV_BRANCH_UNMAPPED = "ENV_BRANCH_UNMAPPED"
ENV_EXPECTED_MISMATCH = "ENV_EXPECTED_MISMATCH"
ENV_SECRET_FILE_MISSING = "ENV_SECRET_FILE_MISSING"
ENV_FILE_OVERRIDE_MISMATCH = "ENV_FILE_OVERRIDE_MISMATCH"
ENV_LABEL_MISMATCH = "ENV_LABEL_MISMATCH"
ENV_SOURCE_SAME_AS_DEV = "ENV_SOURCE_SAME_AS_DEV"
ENV_MARKER_MISSING = "ENV_MARKER_MISSING"
ENV_MARKER_MISMATCH = "ENV_MARKER_MISMATCH"
ENV_MARKER_INVALID = "ENV_MARKER_INVALID"

# Kết quả parse_head.
HEAD_BRANCH = "BRANCH"
HEAD_DETACHED = "DETACHED"
HEAD_INVALID = "INVALID"

# Kết quả marker_decision.
MARKER_WRITE = "WRITE"
MARKER_ADOPT = "ADOPT"
MARKER_OK = "OK"
MARKER_REFUSE = "REFUSE"

# Legacy_Layout: tên trường LocalRoots → đường dẫn tương đối Git_Repo (thứ tự cố định).
LEGACY_LAYOUT: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "discovery_output": ("discovery", "output"),
        "warehouse_local": ("warehouse", "local"),
        "etl_local": ("etl", "local"),
        "analytics_local": ("analytics", "local"),
        "ops_local": ("ops", "local"),
        "docs": ("docs",),
    }
)

_HEAD_REF_PREFIX = "ref: refs/heads/"
_COMMIT_ID_RE = re.compile(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}")
# Tên nhánh / pattern: không rỗng, không khoảng trắng hay ký tự điều khiển.
_NO_SPACE_RE = re.compile(r"[^\s\x00-\x1f\x7f]+")


# --------------------------------------------------------------------------- lỗi


class EnvError(Exception):
    """Lỗi Env_Resolver mang mã ``ENV_*``; ``detail`` không chứa giá trị bí mật."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


class MapError(EnvError):
    """Environment_Map_File thiếu hoặc vi phạm quy tắc Req 1.3–1.6."""


class ResolveError(EnvError):
    """Không suy ra được Environment_Name (nhánh không khớp, tên môi trường lạ)."""


# --------------------------------------------------------------------------- mô hình


@dataclass(frozen=True)
class BranchRule:
    pattern: str  # tên chính xác hoặc "<prefix>/*"
    environment: str

    @property
    def is_prefix(self) -> bool:
        return self.pattern.endswith(PREFIX_WILDCARD)

    @property
    def prefix(self) -> str:
        """Tiền tố so khớp (gồm dấu ``/``) của rule ``<prefix>/*``; rỗng với rule chính xác."""
        return self.pattern[:-1] if self.is_prefix else ""


@dataclass(frozen=True)
class EnvironmentMap:
    branches: tuple[BranchRule, ...]
    lookback_days: Mapping[str, int]  # keyed by env


@dataclass(frozen=True)
class LocalRoots:
    discovery_output: Path
    warehouse_local: Path
    etl_local: Path
    analytics_local: Path
    ops_local: Path
    docs: Path

    @property
    def persistent_dwh(self) -> Path:
        return self.warehouse_local / "dwh_pg"

    def items(self) -> tuple[tuple[str, Path], ...]:
        """Các Env_Local_Root theo thứ tự của Legacy_Layout."""
        return tuple((name, getattr(self, name)) for name in LEGACY_LAYOUT)


@dataclass(frozen=True)
class EnvResolution:
    branch: str | None
    environment: str | None  # None khi có error
    label: str | None
    error: str | None  # mã ENV_*; None khi ok
    secret_file: Path | None  # None khi error hoặc thiếu secret
    roots: LocalRoots  # Unresolved_Layout khi error
    detail: str = ""


@dataclass(frozen=True)
class HeadResult:
    kind: str  # HEAD_BRANCH / HEAD_DETACHED / HEAD_INVALID
    branch: str | None = None

    @property
    def error(self) -> str | None:
        if self.kind == HEAD_BRANCH:
            return None
        return ENV_BRANCH_DETACHED if self.kind == HEAD_DETACHED else ENV_HEAD_INVALID


@dataclass(frozen=True)
class SecretChoice:
    path: Path | None  # file đã chọn; None khi không có
    expected_name: str  # tên file mong đợi ".env.<env>" (chỉ tên, không giá trị)
    error: str | None = None  # ENV_SECRET_FILE_MISSING hoặc None


@dataclass(frozen=True)
class MarkerFile:
    """Trạng thái file Env_Marker đã đọc (lớp I/O điền)."""

    is_regular_file: bool
    size: int
    content: bytes | None = field(default=None, repr=False)


@dataclass(frozen=True)
class RootState:
    exists: bool
    empty: bool  # True khi không tồn tại hoặc không có mục nào
    marker: MarkerFile | None = None  # None khi không có Env_Marker


@dataclass(frozen=True)
class MarkerAction:
    kind: str  # MARKER_WRITE / MARKER_ADOPT / MARKER_OK / MARKER_REFUSE
    code: str | None = None  # mã ENV_* khi REFUSE
    detail: str = ""

    @property
    def refused(self) -> bool:
        return self.kind == MARKER_REFUSE


@dataclass(frozen=True)
class SourceEndpoint:
    """Bộ (host, cổng, database) của CCP_DB; host không xuất hiện trong repr."""

    host: str = field(repr=False)
    port: str | int = field(repr=False)
    database: str = field(repr=False)


# --------------------------------------------------------------------------- validate_map


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _mentions_prod(doc: Any) -> bool:
    if not isinstance(doc, dict):
        return False
    envs = doc.get("environments")
    if isinstance(envs, dict) and any(k in UNSUPPORTED_ENVS for k in envs):
        return True
    branches = doc.get("branches")
    if isinstance(branches, list):
        for rule in branches:
            if isinstance(rule, dict) and rule.get("environment") in UNSUPPORTED_ENVS:
                return True
    return False


def _invalid(rule: str, key: str) -> MapError:
    return MapError(ENV_MAP_INVALID, f"rule={rule} key={key}")


def _check_pattern(pattern: Any, key: str) -> None:
    if not isinstance(pattern, str) or not _NO_SPACE_RE.fullmatch(pattern):
        raise _invalid("pattern_format", key)
    if pattern.endswith(PREFIX_WILDCARD):
        base = pattern[: -len(PREFIX_WILDCARD)]
        if not base or "*" in base:
            raise _invalid("pattern_format", key)
    elif "*" in pattern:
        raise _invalid("pattern_format", key)


def validate_map(doc: Any) -> EnvironmentMap:
    """Kiểm Environment_Map_File (Req 1.1, 1.3–1.6); raise ``MapError`` khi vi phạm.

    ``prod`` ở bất kỳ đâu (khóa ``environments`` hoặc ``environment`` của Branch_Rule) →
    ``ENV_PROD_UNSUPPORTED`` (kiểm trước mọi quy tắc khác); mọi vi phạm khác →
    ``ENV_MAP_INVALID`` với ``detail`` = ``rule=<quy tắc> key=<khóa>``.
    """
    if _mentions_prod(doc):
        raise MapError(ENV_PROD_UNSUPPORTED, "key=environments")
    if not isinstance(doc, dict):
        raise _invalid("document_object", "$")
    for key in doc:
        if key not in MAP_KEYS:
            raise _invalid("unknown_key", str(key))
    for key in sorted(MAP_KEYS):
        if key not in doc:
            raise _invalid("missing_key", key)
    if doc["format"] != MAP_FORMAT:
        raise _invalid("format_value", "format")
    if not _is_int(doc["version"]) or doc["version"] != MAP_VERSION:
        raise _invalid("version_value", "version")

    envs = doc["environments"]
    if not isinstance(envs, dict):
        raise _invalid("environments_object", "environments")
    lookback: dict[str, int] = {}
    for name, conf in envs.items():
        if name not in VALID_ENVS:
            raise MapError(ENV_MAP_INVALID, "rule=environment_name key=environments")
        key = f"environments.{name}"
        if not isinstance(conf, dict):
            raise _invalid("environment_object", key)
        for ck in conf:
            if ck not in ENV_CONFIG_KEYS:
                raise _invalid("unknown_key", f"{key}.{ck}")
        if "lookback_days" not in conf:
            raise _invalid("missing_key", f"{key}.lookback_days")
        days = conf["lookback_days"]
        if not _is_int(days) or not (LOOKBACK_MIN <= days <= LOOKBACK_MAX):
            raise _invalid("lookback_range", f"{key}.lookback_days")
        lookback[name] = days

    branches = doc["branches"]
    if not isinstance(branches, list):
        raise _invalid("branches_list", "branches")
    rules: list[BranchRule] = []
    seen: set[str] = set()
    for idx, item in enumerate(branches):
        key = f"branches[{idx}]"
        if not isinstance(item, dict):
            raise _invalid("rule_object", key)
        for rk in item:
            if rk not in RULE_KEYS:
                raise _invalid("unknown_key", f"{key}.{rk}")
        for rk in sorted(RULE_KEYS):
            if rk not in item:
                raise _invalid("missing_key", f"{key}.{rk}")
        pattern, env = item["pattern"], item["environment"]
        _check_pattern(pattern, f"{key}.pattern")
        if pattern in seen:
            raise _invalid("pattern_unique", f"{key}.pattern")
        seen.add(pattern)
        if not isinstance(env, str) or env not in lookback:
            raise _invalid("rule_environment_defined", f"{key}.environment")
        rule = BranchRule(pattern=pattern, environment=env)
        if rule.is_prefix and env != "dev":
            raise _invalid("prefix_only_dev", f"{key}.environment")
        rules.append(rule)

    for name in ("stg", "uat"):
        exact = sum(1 for r in rules if not r.is_prefix and r.environment == name)
        if exact != 1:
            raise _invalid("single_exact_rule", f"branches.{name}")

    return EnvironmentMap(branches=tuple(rules), lookback_days=MappingProxyType(lookback))


# --------------------------------------------------------------------------- HEAD / nhánh


def parse_head(text: str) -> HeadResult:
    """Parse nội dung ``.git/HEAD`` (Req 2.1, 2.3).

    Bỏ đúng một ký tự xuống dòng cuối (``\\n`` hoặc ``\\r\\n``). ``ref: refs/heads/X`` với ``X``
    không rỗng, không khoảng trắng/ký tự điều khiển → ``BRANCH X``; commit id hex 40/64 ký tự →
    ``DETACHED``; còn lại → ``INVALID``.
    """
    if not isinstance(text, str):
        return HeadResult(HEAD_INVALID)
    body = text
    if body.endswith("\r\n"):
        body = body[:-2]
    elif body.endswith("\n"):
        body = body[:-1]
    if body.startswith(_HEAD_REF_PREFIX):
        name = body[len(_HEAD_REF_PREFIX):]
        if _NO_SPACE_RE.fullmatch(name):
            return HeadResult(HEAD_BRANCH, name)
        return HeadResult(HEAD_INVALID)
    if _COMMIT_ID_RE.fullmatch(body):
        return HeadResult(HEAD_DETACHED)
    return HeadResult(HEAD_INVALID)


def resolve_env(branch: str, m: EnvironmentMap) -> str:
    """Suy ra Environment_Name từ nhánh (Req 2.4–2.6).

    Rule chính xác thắng; nếu không, rule ``<prefix>/*`` có tiền tố dài nhất mà nhánh bắt đầu
    bằng ``<prefix>/`` (và dài hơn tiền tố) thắng; không khớp → ``ENV_BRANCH_UNMAPPED``.
    """
    for rule in m.branches:
        if not rule.is_prefix and rule.pattern == branch:
            return rule.environment
    best: BranchRule | None = None
    for rule in m.branches:
        if rule.is_prefix and len(branch) > len(rule.prefix) and branch.startswith(rule.prefix):
            if best is None or len(rule.prefix) > len(best.prefix):
                best = rule
    if best is None:
        raise ResolveError(ENV_BRANCH_UNMAPPED, f"branch={branch}")
    return best.environment


def _check_env_name(env: Any) -> str:
    if isinstance(env, str) and env in VALID_ENVS:
        return env
    if isinstance(env, str) and env in UNSUPPORTED_ENVS:
        raise ResolveError(ENV_PROD_UNSUPPORTED, f"environment={env}")
    raise ResolveError(ENV_NAME_INVALID, "environment")


def label_of(env: str) -> str:
    """Env_Label = Environment_Name viết hoa (Req 2.8); env lạ → ``ResolveError``."""
    return _check_env_name(env).upper()


# --------------------------------------------------------------------------- secret


def secret_file_name(env: str) -> str:
    return f"{LEGACY_ENV_FILE}.{_check_env_name(env)}"


def select_secret(env: str, present: Callable[[Path], bool], repo: Path) -> SecretChoice:
    """Chọn Env_Secret_File ở gốc ``repo`` (Req 3.1–3.3).

    ``present(path)`` cho biết file có tồn tại (lớp I/O cung cấp; hàm này không đọc file).
    ``.env.<env>`` có → chọn nó. ``dev`` không có ``.env.dev`` mà có ``.env`` → ``.env``;
    không có cả hai → ``path=None`` không lỗi. ``stg``/``uat`` thiếu ``.env.<env>`` →
    ``ENV_SECRET_FILE_MISSING``; không bao giờ trả ``.env`` cho ``stg``/``uat``.
    """
    name = secret_file_name(env)
    candidate = repo / name
    if present(candidate):
        return SecretChoice(candidate, name)
    if env == "dev":
        legacy = repo / LEGACY_ENV_FILE
        if present(legacy):
            return SecretChoice(legacy, name)
        return SecretChoice(None, name)
    return SecretChoice(None, name, ENV_SECRET_FILE_MISSING)


# --------------------------------------------------------------------------- Env_Local_Root


def roots_for(env: str | None, repo: Path) -> LocalRoots:
    """Bộ Env_Local_Root (Req 4.1–4.3, 4.5).

    ``dev`` → Legacy_Layout; ``stg``/``uat`` → ``<dir>/<name>.<env>`` (``docs`` → ``docs.<env>``);
    ``None`` → Unresolved_Layout (hậu tố ``.unresolved``). Env lạ → ``ResolveError``.
    """
    if env is None:
        suffix: str | None = UNRESOLVED_SUFFIX
    else:
        suffix = None if _check_env_name(env) == "dev" else env
    paths: dict[str, Path] = {}
    for name, parts in LEGACY_LAYOUT.items():
        *parents, leaf = parts
        if suffix is not None:
            leaf = f"{leaf}.{suffix}"
        paths[name] = repo.joinpath(*parents, leaf)
    return LocalRoots(**paths)


# --------------------------------------------------------------------------- Env_Marker


def build_marker(env: str, created_at: str) -> str:
    """Nội dung JSON của Env_Marker cho ``env`` (lớp I/O ghi bằng mode ``"x"``)."""
    doc = {
        "format": MARKER_FORMAT,
        "version": MARKER_VERSION,
        "environment": _check_env_name(env),
        "created_at": created_at,
    }
    return json.dumps(doc, ensure_ascii=True, sort_keys=True) + "\n"


def parse_marker(content: bytes | None) -> str | None:
    """Environment_Name của một Env_Marker hợp lệ; ``None`` khi không hợp lệ."""
    if content is None or len(content) > MARKER_MAX_BYTES:
        return None
    try:
        doc = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(doc, dict) or set(doc) != MARKER_KEYS:
        return None
    if doc["format"] != MARKER_FORMAT:
        return None
    if not _is_int(doc["version"]) or doc["version"] != MARKER_VERSION:
        return None
    created = doc["created_at"]
    if not isinstance(created, str) or not created:
        return None
    env = doc["environment"]
    if not isinstance(env, str) or env not in VALID_ENVS:
        return None
    return env


def marker_decision(root_state: RootState, env: str, legacy: bool) -> MarkerAction:
    """Quyết định Env_Marker cho một root (Req 5.1–5.5); không bao giờ yêu cầu xóa hay dừng.

    Có marker: không phải file thường, quá ``MARKER_MAX_BYTES`` hoặc nội dung sai →
    ``REFUSE ENV_MARKER_INVALID``; bằng ``env`` → ``OK``; env khác → ``REFUSE ENV_MARKER_MISMATCH``.
    Không marker: root vắng hoặc rỗng → ``WRITE``; Legacy_Layout và ``env == "dev"`` → ``ADOPT``;
    còn lại → ``REFUSE ENV_MARKER_MISSING``.
    """
    active = _check_env_name(env)
    marker = root_state.marker
    if marker is not None:
        if not marker.is_regular_file or marker.size > MARKER_MAX_BYTES:
            return MarkerAction(MARKER_REFUSE, ENV_MARKER_INVALID, "marker")
        owner = parse_marker(marker.content)
        if owner is None:
            return MarkerAction(MARKER_REFUSE, ENV_MARKER_INVALID, "marker")
        if owner == active:
            return MarkerAction(MARKER_OK)
        return MarkerAction(
            MARKER_REFUSE, ENV_MARKER_MISMATCH, f"marker={owner} active={active}"
        )
    if not root_state.exists or root_state.empty:
        return MarkerAction(MARKER_WRITE)
    if legacy and active == "dev":
        return MarkerAction(MARKER_ADOPT)
    return MarkerAction(MARKER_REFUSE, ENV_MARKER_MISSING, "marker")


# --------------------------------------------------------------------------- Env_Secret_File


def check_label(env: str, env_label_value: str | None) -> str | None:
    """So ``ENV_LABEL`` với Env_Label (Req 6.1, 6.2); trả mã hoặc ``None``.

    Giá trị được bỏ khoảng trắng hai đầu; rỗng coi như vắng. ``dev``: vắng hoặc ``DEV``
    (không phân biệt hoa thường) → ``None``. ``stg``/``uat``: phải bằng Env_Label không phân
    biệt hoa thường. Kết quả chỉ là hằng mã, không bao giờ chứa giá trị đầu vào.
    """
    label = label_of(env)
    value = env_label_value.strip() if isinstance(env_label_value, str) else ""
    if not value:
        return None if env == "dev" else ENV_LABEL_MISMATCH
    return None if value.upper() == label else ENV_LABEL_MISMATCH


def _norm_port(port: str | int) -> str:
    text = str(port).strip()
    return str(int(text)) if text.isdigit() else text


def same_source_as_dev(sel: SourceEndpoint, dev: SourceEndpoint | None) -> bool:
    """True khi (host không phân biệt hoa thường, cổng, database) trùng DEV (Req 6.3)."""
    if dev is None:
        return False
    return (
        sel.host.strip().casefold() == dev.host.strip().casefold()
        and _norm_port(sel.port) == _norm_port(dev.port)
        and sel.database.strip() == dev.database.strip()
    )


# =========================================================================== lớp I/O
#
# Lớp mỏng đọc file và chạy Env_Guard (design mục 2–3). Mọi quyết định nằm ở hàm thuần
# phía trên. Không gọi tiến trình git, không kết nối database. Giá trị trong Env_Secret_File
# chỉ được parse trong bộ nhớ (``ENV_LABEL`` và bộ host/cổng/database của CCP_DB) và không
# bao giờ xuất hiện trong mã lỗi, ``detail``, output hay file.

GUARD_EXIT_CODE = 3
HEAD_MAX_BYTES = 4096
SECRET_MAX_BYTES = 1_048_576

ENV_LABEL_VAR = "ENV_LABEL"
CCP_HOST_VAR = "CCP_DB_HOST"
CCP_PORT_VAR = "CCP_DB_PORT"
CCP_NAME_VAR = "CCP_DB_NAME"
_ENDPOINT_VARS = (CCP_HOST_VAR, CCP_PORT_VAR, CCP_NAME_VAR)
_QUOTE_CHARS = ("'", '"')

# Đọc nội dung Env_Secret_File đã chọn trong ``run_guard`` (giá trị mặc định của tham số).
AUTO: Any = object()

# Giải thích tiếng Việt cho từng mã (in cùng dòng ``ENV_REFUSED``).
EXPLANATIONS: Mapping[str, str] = MappingProxyType(
    {
        ENV_MAP_MISSING: "thiếu Environment_Map_File config/environments.json",
        ENV_MAP_INVALID: "Environment_Map_File config/environments.json không hợp lệ",
        ENV_PROD_UNSUPPORTED: "môi trường prod không được hỗ trợ",
        ENV_NAME_INVALID: "tên môi trường không hợp lệ (chỉ dev, stg, uat)",
        ENV_GIT_LAYOUT_UNSUPPORTED: ".git không phải thư mục (worktree/submodule không hỗ trợ)",
        ENV_BRANCH_DETACHED: "HEAD đang tách rời (detached), hãy checkout một nhánh",
        ENV_HEAD_INVALID: "không đọc được nhánh hiện tại từ .git/HEAD",
        ENV_BRANCH_UNMAPPED: "nhánh hiện tại không khớp Branch_Rule nào trong config/environments.json",
        ENV_EXPECTED_MISMATCH: f"{EXPECTED_ENV_VAR} khác môi trường của nhánh hiện tại",
        ENV_SECRET_FILE_MISSING: "thiếu Env_Secret_File của môi trường",
        ENV_FILE_OVERRIDE_MISMATCH: "--env trỏ tới file khác Env_Secret_File của môi trường",
        ENV_LABEL_MISMATCH: f"{ENV_LABEL_VAR} trong Env_Secret_File không khớp môi trường",
        ENV_SOURCE_SAME_AS_DEV: "CCP_DB của Env_Secret_File trùng với DEV",
        ENV_MARKER_MISSING: "thư mục môi trường không rỗng nhưng thiếu Env_Marker",
        ENV_MARKER_MISMATCH: "Env_Marker thuộc môi trường khác",
        ENV_MARKER_INVALID: "Env_Marker không hợp lệ",
    }
)


class GitLayoutError(EnvError):
    """``<Git_Repo>/.git`` không phải thư mục (Req 2.2)."""

    def __init__(self, detail: str = "path=.git") -> None:
        super().__init__(ENV_GIT_LAYOUT_UNSUPPORTED, detail)


@dataclass(frozen=True)
class GuardResult:
    """Kết quả Env_Guard: chỉ mã, ``detail`` không bí mật và tên biến liên quan."""

    refused: bool
    code: str | None = None
    detail: str = ""
    variables: tuple[str, ...] = ()
    markers_written: tuple[Path, ...] = ()


# --------------------------------------------------------------------------- HEAD / map


def read_head(repo: Path) -> HeadResult:
    """Đọc ``<repo>/.git/HEAD`` dạng văn bản (không gọi git; Req 2.1–2.3).

    ``.git`` không phải thư mục → raise ``GitLayoutError`` (``ENV_GIT_LAYOUT_UNSUPPORTED``).
    HEAD thiếu, không đọc được, quá lớn hay không phải UTF-8 → ``HeadResult(INVALID)``.
    """
    git_dir = Path(repo) / ".git"
    if not git_dir.is_dir():
        raise GitLayoutError()
    head = git_dir / "HEAD"
    try:
        if not head.is_file():
            return HeadResult(HEAD_INVALID)
        with head.open("rb") as fh:
            raw = fh.read(HEAD_MAX_BYTES + 1)
        if len(raw) > HEAD_MAX_BYTES:
            return HeadResult(HEAD_INVALID)
        text = raw.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return HeadResult(HEAD_INVALID)
    return parse_head(text)


def load_map(repo: Path) -> EnvironmentMap:
    """Đọc và validate ``<repo>/config/environments.json`` (Req 1.3–1.7).

    Thiếu → ``MapError(ENV_MAP_MISSING)``; không đọc được/không phải JSON → ``ENV_MAP_INVALID``;
    vi phạm quy tắc → mã của ``validate_map``.
    """
    path = Path(repo) / MAP_RELPATH
    if not path.is_file():
        raise MapError(ENV_MAP_MISSING, f"path={MAP_RELPATH.as_posix()}")
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        raise MapError(ENV_MAP_INVALID, "rule=json key=$") from None
    return validate_map(doc)


# --------------------------------------------------------------------------- resolve_layout

_CACHE: dict[tuple[str, str | None], EnvResolution] = {}
_CACHE_LOCK = threading.Lock()


def clear_cache() -> None:
    """Xóa cache của ``resolve_layout`` (dùng trong test khi đổi ``.git/HEAD``)."""
    with _CACHE_LOCK:
        _CACHE.clear()


def _expected_of(environ: Mapping[str, str] | None) -> str | None:
    try:
        value = (os.environ if environ is None else environ).get(EXPECTED_ENV_VAR)
    except Exception:  # noqa: BLE001 - environ lạ không được làm resolve_layout raise
        return None
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()


def _unresolved(
    repo: Path, branch: str | None, code: str, detail: str = ""
) -> EnvResolution:
    try:
        roots = roots_for(None, repo)
    except Exception:  # noqa: BLE001
        roots = roots_for(None, REPO_ROOT)
    return EnvResolution(
        branch=branch,
        environment=None,
        label=None,
        error=code,
        secret_file=None,
        roots=roots,
        detail=detail,
    )


def _resolve_uncached(repo: Path, expected: str | None) -> EnvResolution:
    branch: str | None = None
    stage_code = ENV_HEAD_INVALID
    try:
        try:
            head = read_head(repo)
        except EnvError as exc:
            return _unresolved(repo, None, exc.code, exc.detail)
        if head.error is not None:
            return _unresolved(repo, None, head.error, "path=.git/HEAD")
        branch = head.branch
        stage_code = ENV_MAP_INVALID
        try:
            env_map = load_map(repo)
            env = resolve_env(branch or "", env_map)
            label = label_of(env)
        except EnvError as exc:
            return _unresolved(repo, branch, exc.code, exc.detail)
        if expected is not None and expected != env:
            shown = expected if expected in VALID_ENVS + UNSUPPORTED_ENVS else "?"
            return _unresolved(
                repo,
                branch,
                ENV_EXPECTED_MISMATCH,
                f"{EXPECTED_ENV_VAR}={shown} active={env}",
            )
        stage_code = ENV_SECRET_FILE_MISSING
        choice = select_secret(env, _is_regular_file, repo)
        if choice.error is not None:
            return _unresolved(repo, branch, choice.error, f"file={choice.expected_name}")
        return EnvResolution(
            branch=branch,
            environment=env,
            label=label,
            error=None,
            secret_file=choice.path,
            roots=roots_for(env, repo),
        )
    except Exception:  # noqa: BLE001 - resolve_layout không bao giờ raise
        return _unresolved(repo, branch, stage_code, "rule=io")


def resolve_layout(
    repo: Path = REPO_ROOT,
    environ: Mapping[str, str] | None = None,
    *,
    use_cache: bool = True,
) -> EnvResolution:
    """Env_Resolution cho ``repo`` (design mục 2); **không bao giờ raise**.

    Đọc ``.git/HEAD`` → tra Environment_Map_File → Active_Environment → kiểm
    ``DWH_ENV_EXPECTED`` (khác → ``ENV_EXPECTED_MISMATCH``) → chọn Env_Secret_File → Env_Local_Root.
    Mọi lỗi → ``error`` = mã ``ENV_*``, ``environment`` = ``None`` và Unresolved_Layout.
    ``environ`` mặc định ``os.environ`` (đọc lúc gọi). Kết quả cache theo ``(repo, expected)``.
    """
    expected = _expected_of(environ)
    try:
        repo_path = Path(repo)
        key = (str(repo_path.resolve()), expected)
    except Exception:  # noqa: BLE001
        return _unresolved(REPO_ROOT, None, ENV_HEAD_INVALID, "rule=repo_path")
    if use_cache:
        with _CACHE_LOCK:
            cached = _CACHE.get(key)
        if cached is not None:
            return cached
    result = _resolve_uncached(repo_path, expected)
    if use_cache:
        with _CACHE_LOCK:
            _CACHE[key] = result
    return result


# --------------------------------------------------------------------------- Env_Marker I/O


def _is_regular_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def read_root_state(root: Path) -> RootState:
    """Trạng thái một Env_Local_Root / Persistent_DWH_Dir cho ``marker_decision`` (chỉ đọc).

    Root tồn tại nhưng không phải thư mục được báo như một marker không hợp lệ.
    """
    root = Path(root)
    if not os.path.lexists(root):
        return RootState(exists=False, empty=True)
    if not root.is_dir():
        return RootState(exists=True, empty=False, marker=MarkerFile(False, 0))
    empty = True
    with os.scandir(root) as it:
        for _ in it:
            empty = False
            break
    marker_path = root / MARKER_NAME
    if not os.path.lexists(marker_path):
        return RootState(exists=True, empty=empty)
    st = os.lstat(marker_path)
    regular = marker_path.is_file() and not marker_path.is_symlink()
    if not regular or st.st_size > MARKER_MAX_BYTES:
        return RootState(True, False, MarkerFile(regular, st.st_size))
    with marker_path.open("rb") as fh:
        content = fh.read(MARKER_MAX_BYTES + 1)
    return RootState(True, False, MarkerFile(True, len(content), content))


def write_marker(root: Path, env: str, created_at: str | None = None) -> Path:
    """Ghi Env_Marker ``env`` vào ``root`` bằng mode ``"x"`` (không ghi đè).

    Tạo ``root`` nếu chưa có. ``FileExistsError`` được để nổi lên cho người gọi.
    """
    root = Path(root)
    if created_at is None:
        created_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    text = build_marker(env, created_at)
    root.mkdir(parents=True, exist_ok=True)
    path = root / MARKER_NAME
    with path.open("x", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    return path


# --------------------------------------------------------------------------- Env_Secret_File (bộ nhớ)


def _parse_env_text(text: str) -> dict[str, str]:
    """Parse ``KEY=VALUE`` giống ``config.parse_env_file`` (bản sao tối thiểu, chỉ thư viện chuẩn)."""
    if text.startswith("\ufeff"):
        text = text[1:]
    result: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if not sep:
            continue
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        if not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] in _QUOTE_CHARS and value[-1] == value[0]:
            value = value[1:-1]
        result[key] = value
    return result


def _value(values: Mapping[str, str], name: str) -> str | None:
    """Giá trị đã đặt (rỗng hoặc placeholder ``<...>`` coi như chưa đặt)."""
    value = values.get(name)
    if value is None:
        return None
    stripped = value.strip()
    if not stripped or (len(stripped) >= 2 and stripped[0] == "<" and stripped[-1] == ">"):
        return None
    return stripped


def _endpoint(values: Mapping[str, str]) -> SourceEndpoint | None:
    parts = [_value(values, name) for name in _ENDPOINT_VARS]
    if any(p is None for p in parts):
        return None
    host, port, database = parts
    return SourceEndpoint(host=host, port=port, database=database)  # type: ignore[arg-type]


def _read_secret(path: Path | None) -> str | None:
    """Nội dung một Env_Secret_File (chỉ trong bộ nhớ); ``None`` khi vắng/không đọc được."""
    if path is None or not _is_regular_file(path):
        return None
    try:
        with Path(path).open("rb") as fh:
            raw = fh.read(SECRET_MAX_BYTES + 1)
        if len(raw) > SECRET_MAX_BYTES:
            return None
        return raw.decode("utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return None


def dev_secret_path(repo: Path) -> Path | None:
    """Env_Secret_File của DEV ở ``repo`` (``.env.dev`` hoặc ``.env``); ``None`` khi không có."""
    return select_secret("dev", _is_regular_file, Path(repo)).path


# --------------------------------------------------------------------------- Env_Guard


def _repo_of(resolution: EnvResolution) -> Path:
    # Docs_Root luôn là "<repo>/docs[.<hậu tố>]".
    return resolution.roots.docs.parent


def _rel(path: Path, repo: Path) -> str:
    try:
        return Path(os.path.relpath(Path(path), repo)).as_posix()
    except ValueError:
        return Path(path).name


def _refuse(code: str, detail: str = "", variables: tuple[str, ...] = ()) -> GuardResult:
    return GuardResult(refused=True, code=code, detail=detail, variables=variables)


def run_guard(
    resolution: EnvResolution,
    roots_to_write: Sequence[Path] = (),
    roots_to_read: Sequence[Path] = (),
    secret_text: str | None = AUTO,
    *,
    dev_secret_text: str | None = AUTO,
) -> GuardResult:
    """Env_Guard (design mục 3; Req 5.1–5.8, 6.1–6.5).

    Thứ tự: lỗi của ``resolution`` → root chỉ đọc (marker env khác → ``ENV_MARKER_MISMATCH``)
    → root cần ghi (``marker_decision``) → ``check_label`` → (``stg``/``uat``) so CCP_DB với
    DEV (``ENV_SOURCE_SAME_AS_DEV``). Chỉ khi mọi kiểm tra đạt mới ghi Env_Marker (mode ``"x"``)
    cho root ``WRITE``/``ADOPT``; khi từ chối không tạo, ghi hay xóa file nào.

    ``secret_text``: nội dung Env_Secret_File đã đọc một lần; ``AUTO`` → đọc
    ``resolution.secret_file``; ``None`` → không có. ``dev_secret_text``: tương tự cho
    Env_Secret_File DEV (chỉ dùng với ``stg``/``uat``). Legacy ``docs/`` chỉ được kiểm, không
    ghi marker. Kết quả chỉ chứa mã, đường dẫn tương đối, Environment_Name và tên biến.
    """
    try:
        return _run_guard(resolution, roots_to_write, roots_to_read, secret_text, dev_secret_text)
    except Exception:  # noqa: BLE001 - lỗi I/O bất ngờ → từ chối, không lộ chi tiết
        return _refuse(ENV_MARKER_INVALID, "rule=io")


def _run_guard(
    resolution: EnvResolution,
    roots_to_write: Sequence[Path],
    roots_to_read: Sequence[Path],
    secret_text: str | None,
    dev_secret_text: str | None,
) -> GuardResult:
    if resolution.error is not None or resolution.environment is None:
        return _refuse(resolution.error or ENV_HEAD_INVALID, resolution.detail)
    env = resolution.environment
    repo = _repo_of(resolution)
    legacy = roots_for("dev", repo)
    legacy_roots = {Path(p) for _, p in legacy.items()} | {legacy.persistent_dwh}
    legacy_docs = Path(legacy.docs)

    # Root chỉ đọc của phase khác: chỉ từ chối khi có marker env khác; không ghi gì.
    for root in roots_to_read:
        action = marker_decision(read_root_state(root), env, Path(root) in legacy_roots)
        if action.refused and action.code in (ENV_MARKER_MISMATCH, ENV_MARKER_INVALID):
            return _refuse(action.code, f"root={_rel(root, repo)} {action.detail}".strip())

    # Root cần ghi: quyết định trước, ghi sau khi mọi kiểm tra đạt.
    pending: list[Path] = []
    for root in roots_to_write:
        root = Path(root)
        action = marker_decision(read_root_state(root), env, root in legacy_roots)
        if action.refused:
            return _refuse(action.code or ENV_MARKER_INVALID, f"root={_rel(root, repo)} {action.detail}".strip())
        if action.kind in (MARKER_WRITE, MARKER_ADOPT) and root != legacy_docs:
            if root not in pending:
                pending.append(root)

    # Env_Secret_File (chỉ trong bộ nhớ).
    if secret_text is AUTO:
        secret_text = _read_secret(resolution.secret_file)
    values = _parse_env_text(secret_text) if isinstance(secret_text, str) else {}
    if check_label(env, _value(values, ENV_LABEL_VAR)) is not None:
        return _refuse(ENV_LABEL_MISMATCH, f"var={ENV_LABEL_VAR}", (ENV_LABEL_VAR,))
    if env != "dev":
        if dev_secret_text is AUTO:
            dev_secret_text = _read_secret(dev_secret_path(repo))
        if isinstance(dev_secret_text, str):
            selected = _endpoint(values)
            dev = _endpoint(_parse_env_text(dev_secret_text))
            if selected is not None and same_source_as_dev(selected, dev):
                return _refuse(
                    ENV_SOURCE_SAME_AS_DEV,
                    "vars=" + ",".join(_ENDPOINT_VARS),
                    _ENDPOINT_VARS,
                )

    written: list[Path] = []
    for root in pending:
        try:
            written.append(write_marker(root, env))
        except FileExistsError:
            action = marker_decision(read_root_state(root), env, root in legacy_roots)
            if action.refused:
                return GuardResult(
                    refused=True,
                    code=action.code,
                    detail=f"root={_rel(root, repo)} {action.detail}".strip(),
                    markers_written=tuple(written),
                )
        except OSError:
            return GuardResult(
                refused=True,
                code=ENV_MARKER_INVALID,
                detail=f"root={_rel(root, repo)} rule=write",
                markers_written=tuple(written),
            )
    return GuardResult(refused=False, markers_written=tuple(written))


def environment_line(resolution: EnvResolution) -> str:
    """``ENVIRONMENT <Env_Label> (branch <Current_Branch>)`` (Req 7.3)."""
    return f"ENVIRONMENT {resolution.label} (branch {resolution.branch})"


def refused_line(code: str, detail: str = "") -> str:
    """``ENV_REFUSED <code> <giải thích tiếng Việt> [(detail)]`` trên một dòng (Req 7.2)."""
    explanation = EXPLANATIONS.get(code, "Env_Guard từ chối")
    line = f"ENV_REFUSED {code} {explanation}"
    if detail:
        line += f" ({detail})"
    return " ".join(line.split())


def emit_guard(
    resolution: EnvResolution,
    guard: GuardResult | None = None,
    out: Callable[[str], Any] = print,
) -> int:
    """In kết quả Env_Guard qua ``out``; trả ``GUARD_EXIT_CODE`` (3) khi từ chối, 0 khi đạt.

    Từ chối (``resolution.error`` hoặc ``guard.refused``) → một dòng ``ENV_REFUSED``. Đạt →
    dòng ``ENVIRONMENT <Env_Label> (branch <Current_Branch>)`` (người gọi in nó đầu tiên).
    """
    if resolution.error is not None or resolution.environment is None:
        out(refused_line(resolution.error or ENV_HEAD_INVALID, resolution.detail))
        return GUARD_EXIT_CODE
    if guard is not None and guard.refused:
        out(refused_line(guard.code or ENV_MARKER_INVALID, guard.detail))
        return GUARD_EXIT_CODE
    out(environment_line(resolution))
    return 0
