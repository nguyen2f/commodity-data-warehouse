"""Git guard: chỉ cho phép các lệnh git chỉ đọc dùng cho Publication_Check (D11, D12).

Quy tắc (Req 20.5, 21.9, 21.10):

1. ``repo`` sau khi resolve phải bằng Git_Repo được phép (``allowed_repo``).
2. ``args`` khớp nguyên vẹn (từng phần tử, phân biệt hoa thường) một template trong
   ``ALLOWED_GIT``. Mọi subcommand/option khác bị từ chối. Không có ``git log`` và không có
   vai trò ``REPO_DDL``.
3. ``stdin`` chỉ dùng cho ``check-ignore -z --stdin``: danh sách đường dẫn tương đối ngăn cách
   bằng NUL, không rỗng, không bắt đầu bằng ``-``, không chứa ``..``, xuống dòng, và nằm trong
   repo. Các lệnh khác phải có ``stdin = None``.

``GitRunner.run`` gọi ``["git", *FIXED_PREFIX, "-C", repo, *args]`` với ``shell=False`` và
môi trường đã bỏ các biến có thể chuyển hướng git sang repo/index/config khác. Bị từ chối thì
raise ``GitGuardViolation`` và runner (subprocess) không được gọi.

Module không chạy bất kỳ lệnh git ghi nào và không đổi cấu hình git.
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Callable, Mapping, Sequence

ALLOWED_GIT: list[tuple[str, ...]] = [
    ("status", "--porcelain=v1", "-z", "--untracked-files=all"),
    ("ls-files", "-z"),
    ("ls-files", "-z", "--cached", "--others", "--exclude-standard"),
    ("check-ignore", "-z", "--stdin"),
]

CHECK_IGNORE: tuple[str, ...] = ("check-ignore", "-z", "--stdin")

FIXED_PREFIX: tuple[str, ...] = ("--no-pager", "--no-optional-locks", "-c", "core.fsmonitor=false")

GIT_TIMEOUT_SECONDS = 30

# Biến môi trường bị bỏ trước khi gọi git. Bốn biến đầu theo design; phần còn lại cũng có thể
# chuyển hướng git sang repo/object store/config khác nên bị bỏ luôn.
STRIPPED_ENV_VARS: frozenset[str] = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_CONFIG_PARAMETERS",
        "GIT_COMMON_DIR",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_NAMESPACE",
        "GIT_CONFIG_COUNT",
    }
)
STRIPPED_ENV_PREFIXES: tuple[str, ...] = ("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")

FORCED_ENV: Mapping[str, str] = {"GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"}

# Exit code git coi là bình thường (check-ignore trả 1 khi không path nào bị ignore).
OK_RETURNCODES: frozenset[int] = frozenset({0, 1})


@dataclass(frozen=True)
class GuardDecision:
    allowed: bool
    reason: str | None = None


@dataclass(frozen=True)
class GitResult:
    ok: bool
    returncode: int | None
    stdout: bytes = b""
    stderr: bytes = b""
    reason: str | None = None  # ví dụ "GIT_NOT_FOUND", "EXIT_128", "TIMEOUT"


class GitGuardViolation(Exception):
    """Lệnh git bị Git guard từ chối (exit 3). Không chứa Secret: chỉ argv và lý do."""

    def __init__(self, reason: str, args: Sequence[Any] = ()) -> None:
        self.reason = reason
        self.git_args = tuple(str(a) for a in args)
        super().__init__(f"Git guard từ chối lệnh git {list(self.git_args)}: {reason}")


# ---------------------------------------------------------------------------
# check
# ---------------------------------------------------------------------------


def _same_path(a: Path, b: Path) -> bool:
    return os.path.normcase(str(a)) == os.path.normcase(str(b))


def _resolve(p: Any) -> Path | None:
    try:
        return Path(p).resolve()
    except (OSError, RuntimeError, TypeError, ValueError):
        return None


def _check_stdin_paths(stdin: Any, repo: Path) -> str | None:
    """Trả lý do từ chối, hoặc ``None`` khi stdin hợp lệ cho ``check-ignore -z --stdin``."""
    if not isinstance(stdin, (bytes, bytearray)):
        return "STDIN_NOT_BYTES"
    data = bytes(stdin)
    if not data:
        return "STDIN_EMPTY"
    if data.endswith(b"\x00"):
        data = data[:-1]
    entries = data.split(b"\x00")
    for raw in entries:
        if not raw:
            return "STDIN_EMPTY_PATH"
        try:
            path = raw.decode("utf-8")
        except UnicodeDecodeError:
            return "STDIN_NOT_UTF8"
        if path.startswith("-"):
            return "STDIN_PATH_STARTS_WITH_DASH"
        if "\n" in path or "\r" in path:
            return "STDIN_PATH_HAS_NEWLINE"
        if ".." in path:
            return "STDIN_PATH_HAS_DOTDOT"
        if ":" in path:
            return "STDIN_PATH_HAS_COLON"
        if (
            path.startswith(("/", "\\"))
            or PurePosixPath(path).is_absolute()
            or PureWindowsPath(path).is_absolute()
            or PureWindowsPath(path).drive
        ):
            return "STDIN_PATH_NOT_RELATIVE"
        target = _resolve(repo / path)
        if target is None:
            return "STDIN_PATH_INVALID"
        try:
            target.relative_to(repo)
        except ValueError:
            return "STDIN_PATH_OUTSIDE_REPO"
    return None


def check(repo: Any, args: Sequence[Any], stdin: Any, allowed_repo: Any) -> GuardDecision:
    """Quyết định một lệnh git có được phép chạy hay không (hàm thuần, không gọi git)."""
    repo_path = _resolve(repo)
    allowed_path = _resolve(allowed_repo)
    if repo_path is None or allowed_path is None or not _same_path(repo_path, allowed_path):
        return GuardDecision(False, "REPO_NOT_ALLOWED")

    if isinstance(args, (str, bytes)) or not isinstance(args, (list, tuple)):
        return GuardDecision(False, "ARGS_NOT_SEQUENCE")
    if not all(isinstance(a, str) for a in args):
        return GuardDecision(False, "ARGS_NOT_STR")
    argv = tuple(args)
    if argv not in ALLOWED_GIT:
        return GuardDecision(False, "ARGS_NOT_IN_ALLOWLIST")

    if argv == CHECK_IGNORE:
        reason = _check_stdin_paths(stdin, allowed_path)
        if reason is not None:
            return GuardDecision(False, reason)
    elif stdin is not None:
        return GuardDecision(False, "STDIN_NOT_ALLOWED")

    return GuardDecision(True, None)


# ---------------------------------------------------------------------------
# GitRunner
# ---------------------------------------------------------------------------


def build_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Môi trường cho subprocess git: bỏ biến chuyển hướng, ép tắt lock tùy chọn và prompt."""
    source = os.environ if base is None else base
    env: dict[str, str] = {}
    for key, value in source.items():
        upper = key.upper()
        if upper in STRIPPED_ENV_VARS or upper.startswith(STRIPPED_ENV_PREFIXES):
            continue
        env[key] = value
    env.update(FORCED_ENV)
    return env


class GitRunner:
    """Chạy lệnh git chỉ đọc trên Git_Repo được phép, sau khi qua ``check``."""

    def __init__(
        self,
        allowed_repo: Any,
        runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
        base_env: Mapping[str, str] | None = None,
    ) -> None:
        self.allowed_repo = Path(allowed_repo)
        self.runner = runner
        self.base_env = base_env

    def run(self, args: Sequence[str], stdin: bytes | None = None, repo: Any = None) -> GitResult:
        target = self.allowed_repo if repo is None else repo
        decision = check(target, args, stdin, self.allowed_repo)
        if not decision.allowed:
            raise GitGuardViolation(decision.reason or "DENIED", args if isinstance(args, (list, tuple)) else (args,))

        repo_str = str(Path(target).resolve())
        argv = ["git", *FIXED_PREFIX, "-C", repo_str, *args]
        try:
            proc = self.runner(
                argv,
                shell=False,
                input=stdin,
                capture_output=True,
                timeout=GIT_TIMEOUT_SECONDS,
                env=build_env(self.base_env),
                check=False,
            )
        except FileNotFoundError:
            return GitResult(ok=False, returncode=None, reason="GIT_NOT_FOUND")
        except subprocess.TimeoutExpired:
            return GitResult(ok=False, returncode=None, reason="TIMEOUT")
        except OSError as exc:
            return GitResult(ok=False, returncode=None, reason=f"OS_ERROR:{type(exc).__name__}")

        rc = proc.returncode
        stdout = proc.stdout or b""
        stderr = proc.stderr or b""
        if rc in OK_RETURNCODES:
            return GitResult(ok=True, returncode=rc, stdout=stdout, stderr=stderr)
        return GitResult(ok=False, returncode=rc, stdout=stdout, stderr=stderr, reason=f"EXIT_{rc}")
