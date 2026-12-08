"""Chạy một Attempt của Step bằng subprocess, áp timeout và kết thúc cây tiến trình (Req 3.2, 3.6, 3.7).

- ``run_attempt``: ``Popen`` với danh sách đối số (``shell=False``, không qua shell), ``stdin`` là
  ``DEVNULL``, ``stdout=PIPE``, ``stderr=STDOUT``. Output được một luồng đọc riêng gom lại trong khi
  tiến trình gốc được chờ với ``timeout_s``; hết giờ thì ``terminate_tree`` rồi lấy phần output còn
  lại. Output giải mã UTF-8 (``errors="replace"``), đi qua ``mask_output`` rồi ghi Step_Log; Step_Log
  chỉ được nằm trong thư mục Step_Log (mặc định ``ops/local/runs/``).
- ``terminate_tree``: dùng ``psutil`` (hoặc module giả có cùng API) kết thúc tiến trình gốc và mọi
  tiến trình con cháu, bỏ qua tiến trình có tên bắt đầu bằng ``postgres`` để không bao giờ dừng
  Persistent_DWH; ``terminate`` → chờ ``grace_s`` → ``kill`` phần còn sống. Không dùng ``os.kill``.
- ``child_env``: môi trường con có ``PYTHONIOENCODING=utf-8``, ``PYTHONDONTWRITEBYTECODE=1`` và (khi
  được truyền Active_Environment) ``DWH_ENV_EXPECTED=<env>``.
- ``resolve_uv``: đường dẫn ``uv`` đã phân giải, ``InputError("UV_NOT_FOUND")`` khi không tìm thấy.

Vì sao không dùng ``Popen.communicate(timeout)`` trực tiếp: ``communicate`` chỉ trả về khi pipe output
đóng (EOF). Một tiến trình cháu sống lâu hơn Step và kế thừa handle pipe (ví dụ tiến trình
``postgres`` do Step ``dwh-ensure`` khởi chạy) giữ pipe mở, làm ``communicate`` treo tới hết
``timeout_s`` dù Step đã kết thúc. Ở đây timeout áp lên tiến trình gốc; pipe được đọc tới EOF hoặc tới
hết ``drain_s`` sau khi tiến trình gốc kết thúc.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .exit_codes import EXIT_OTHER
from .masking_ops import mask_output
from .models import AttemptResult
from .paths import REPO_ROOT, RUNS_DIR
from .paths import environment as _env_mod

__all__ = [
    "DEFAULT_DRAIN_S",
    "DEFAULT_GRACE_S",
    "EXPECTED_ENV_VAR",
    "InputError",
    "child_env",
    "resolve_uv",
    "run_attempt",
    "terminate_tree",
]

DEFAULT_GRACE_S = 10.0
DEFAULT_DRAIN_S = 10.0
_READ_CHUNK = 65536
_POSTGRES_PREFIX = "postgres"
_NOTE_PREFIX = "[dwh_ops]"
# Expected_Env_Variable (cùng tên với ``environment.EXPECTED_ENV_VAR``).
EXPECTED_ENV_VAR: str = getattr(_env_mod, "EXPECTED_ENV_VAR", "DWH_ENV_EXPECTED")


class InputError(ValueError):
    """Đầu vào của Orchestrator không dùng được (mã thoát 2). ``code`` là mã lỗi ngắn, không có Secret."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


# ---------------------------------------------------------------------------
# Môi trường và uv
# ---------------------------------------------------------------------------


def child_env(base: Mapping[str, str], expected_env: str | None = None) -> dict[str, str]:
    """Bản sao ``base`` cộng ``PYTHONIOENCODING=utf-8`` và ``PYTHONDONTWRITEBYTECODE=1`` (thuần).

    ``expected_env`` (Active_Environment của Chain_Run) được đặt vào ``DWH_ENV_EXPECTED``
    (Expected_Env_Variable, dwh-env-config Req 7.4, D-EC-6): Env_Resolver của tiến trình con từ chối
    ``ENV_EXPECTED_MISMATCH`` khi nhánh đã đổi giữa chừng. ``None`` → giữ nguyên giá trị của ``base``.
    """
    env = {str(k): str(v) for k, v in base.items()}
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if expected_env is not None:
        name = str(expected_env).strip()
        if not name:
            raise ValueError("EXPECTED_ENV_EMPTY")
        env[EXPECTED_ENV_VAR] = name
    return env


def resolve_uv(explicit: str | None, which: Callable[[str], str | None] = shutil.which) -> str:
    """Đường dẫn tuyệt đối tới ``uv``.

    ``explicit`` (giá trị ``--uv``) được tra bằng ``which`` (chấp nhận tên lệnh hoặc đường dẫn); không
    tra được nhưng là file tồn tại thì dùng file đó. Không có ``explicit`` thì tra ``uv`` trên ``PATH``.
    Không tìm thấy → ``InputError("UV_NOT_FOUND")``.
    """
    if explicit is not None and str(explicit).strip():
        candidate = str(explicit).strip()
        found = which(candidate)
        if found:
            return str(Path(found).resolve())
        path = Path(candidate)
        if path.is_file():
            return str(path.resolve())
        raise InputError("UV_NOT_FOUND")
    found = which("uv")
    if not found:
        raise InputError("UV_NOT_FOUND")
    return str(Path(found).resolve())


# ---------------------------------------------------------------------------
# Kết thúc cây tiến trình
# ---------------------------------------------------------------------------


def _psutil() -> Any:
    import psutil  # noqa: PLC0415 - cài kèm pgserver; chỉ cần khi phải kết thúc tiến trình

    return psutil


def _is_postgres(proc: Any, processes: Any) -> bool | None:
    """``True`` khi tên tiến trình bắt đầu bằng ``postgres``; ``None`` khi tiến trình đã mất."""
    try:
        return str(proc.name()).lower().startswith(_POSTGRES_PREFIX)
    except processes.NoSuchProcess:
        return None
    except processes.AccessDenied:
        # Không đọc được tên thì không chắc đó không phải postgres: không đụng tới.
        return True


def terminate_tree(pid: int, *, processes: Any = None, grace_s: float = DEFAULT_GRACE_S) -> tuple[int, int]:
    """Kết thúc tiến trình ``pid`` và mọi con cháu, trừ tiến trình tên ``postgres*``.

    Trả ``(số tiến trình đã gửi terminate, số tiến trình bỏ qua)``; tiến trình bị bỏ qua là tiến trình
    tên ``postgres*`` hoặc tiến trình không đọc được tên (``AccessDenied``). Danh sách con cháu
    được lấy trước khi gửi tín hiệu; con cháu được terminate trước tiến trình gốc. Tiến trình còn sống
    sau ``grace_s`` giây bị ``kill``. Tiến trình đã mất giữa chừng được bỏ qua.
    """
    ps = processes if processes is not None else _psutil()
    try:
        root = ps.Process(pid)
    except (ps.NoSuchProcess, ps.AccessDenied):
        return 0, 0
    try:
        descendants = list(root.children(recursive=True))
    except (ps.NoSuchProcess, ps.AccessDenied):
        descendants = []

    targets: list[Any] = []
    skipped = 0
    seen: set[int] = set()
    for proc in [*reversed(descendants), root]:
        if proc.pid in seen:
            continue
        seen.add(proc.pid)
        verdict = _is_postgres(proc, ps)
        if verdict is None:
            continue
        if verdict:
            skipped += 1
            continue
        targets.append(proc)

    terminated: list[Any] = []
    for proc in targets:
        try:
            proc.terminate()
        except ps.NoSuchProcess:
            continue
        except ps.AccessDenied:
            continue
        terminated.append(proc)

    if terminated:
        _gone, alive = ps.wait_procs(terminated, timeout=grace_s)
        killed: list[Any] = []
        for proc in alive:
            try:
                proc.kill()
            except (ps.NoSuchProcess, ps.AccessDenied):
                continue
            killed.append(proc)
        if killed:
            ps.wait_procs(killed, timeout=grace_s)
    return len(terminated), skipped


# ---------------------------------------------------------------------------
# Một Attempt
# ---------------------------------------------------------------------------


class _PipeReader:
    """Đọc pipe output trong luồng nền tới EOF; chunk được gom vào danh sách."""

    def __init__(self, stream: Any) -> None:
        self._stream = stream
        self._chunks: list[bytes] = []
        self._thread = threading.Thread(target=self._run, name="dwh_ops-step-output", daemon=True)

    def start(self) -> None:
        if self._stream is not None:
            self._thread.start()

    def _run(self) -> None:
        stream = self._stream
        read = getattr(stream, "read1", None) or stream.read
        try:
            while True:
                chunk = read(_READ_CHUNK)
                if not chunk:
                    break
                self._chunks.append(bytes(chunk))
        except (OSError, ValueError):
            return
        finally:
            # Chỉ đóng sau EOF/lỗi trong chính luồng đọc (đóng từ luồng khác khi đang đọc có thể chặn).
            try:
                stream.close()
            except (OSError, ValueError):
                pass

    def join(self, timeout: float) -> bool:
        """``True`` khi đã đọc tới EOF trong ``timeout`` giây."""
        if self._stream is None:
            return True
        self._thread.join(timeout)
        return not self._thread.is_alive()

    def data(self) -> bytes:
        return b"".join(list(self._chunks))


def _check_log_path(log_path: Path, runs_dir: Path) -> Path:
    resolved = Path(os.path.abspath(log_path))
    root = Path(os.path.abspath(runs_dir))
    try:
        rel = resolved.relative_to(root)
    except ValueError:
        raise ValueError("LOG_PATH_OUTSIDE_RUNS_DIR") from None
    if not rel.parts or ".." in rel.parts:
        raise ValueError("LOG_PATH_OUTSIDE_RUNS_DIR")
    return resolved


def _log_relpath(log_path: Path, runs_dir: Path, repo_root: Path) -> str:
    """Đường dẫn Step_Log dạng POSIX tương đối Git_Repo; ngoài Git_Repo thì ``ops/local/runs/<...>``."""
    try:
        return log_path.relative_to(Path(os.path.abspath(repo_root))).as_posix()
    except ValueError:
        return "ops/local/runs/" + log_path.relative_to(Path(os.path.abspath(runs_dir))).as_posix()


def _write_log(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write(text)
        fh.flush()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def run_attempt(
    argv: Sequence[str],
    cwd: Path,
    timeout_s: int,
    log_path: Path,
    secrets: Sequence[str],
    *,
    processes: Any = None,
    popen: Callable[..., Any] = subprocess.Popen,
    now: Callable[[], datetime] = _utc_now,
    clock: Callable[[], float] = time.monotonic,
    env: Mapping[str, str] | None = None,
    runs_dir: Path = RUNS_DIR,
    repo_root: Path = REPO_ROOT,
    grace_s: float = DEFAULT_GRACE_S,
    drain_s: float = DEFAULT_DRAIN_S,
    expected_env: str | None = None,
) -> AttemptResult:
    """Chạy ``argv`` một lần trong ``cwd`` với giới hạn ``timeout_s`` giây và ghi Step_Log đã che.

    ``expected_env``: Active_Environment của Chain_Run, đặt vào ``DWH_ENV_EXPECTED`` của tiến trình
    con qua ``child_env`` (Req 7.4); ``dwh_ops run`` luôn truyền giá trị này cho mọi Step.

    ``log_path`` phải nằm trong ``runs_dir`` (mặc định ``ops/local/runs/``), ngược lại ``ValueError``
    trước khi chạy. Hết giờ: kết thúc cây tiến trình (bỏ qua ``postgres``), ``timed_out=True``,
    ``exit_code=None``. Không khởi chạy được (ví dụ không tìm thấy tệp thực thi): Step_Log ghi tên lớp
    lỗi, ``exit_code = 1``. ``waited_s`` luôn 0 (executor điền khoảng backoff).
    """
    args = [str(a) for a in argv]
    if not args:
        raise ValueError("ARGV_EMPTY")
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, int) or timeout_s < 1:
        raise ValueError("TIMEOUT_INVALID")
    target_log = _check_log_path(Path(log_path), runs_dir)
    relpath = _log_relpath(target_log, runs_dir, repo_root)
    secret_list = [s for s in secrets if s]
    child = child_env(os.environ if env is None else env, expected_env)

    started_at = now().isoformat(timespec="seconds")
    t0 = clock()
    notes: list[str] = []
    try:
        proc = popen(
            args,
            cwd=str(cwd),
            env=child,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            shell=False,
        )
    except OSError as exc:
        duration = round(max(clock() - t0, 0.0), 3)
        _write_log(target_log, mask_output(f"{_NOTE_PREFIX} LAUNCH_FAILED {type(exc).__name__}\n", secret_list))
        return AttemptResult(
            exit_code=EXIT_OTHER,
            timed_out=False,
            started_at=started_at,
            duration_s=duration,
            log_relpath=relpath,
            waited_s=0,
        )

    reader = _PipeReader(proc.stdout)
    reader.start()
    timed_out = False
    exit_code: int | None
    try:
        exit_code = int(proc.wait(timeout=timeout_s))
    except subprocess.TimeoutExpired:
        timed_out = True
        exit_code = None
        terminated, skipped = terminate_tree(proc.pid, processes=processes, grace_s=grace_s)
        notes.append(f"{_NOTE_PREFIX} TIMEOUT after {timeout_s} s; terminated {terminated}, skipped postgres {skipped}")
        try:
            proc.wait(timeout=grace_s)
        except subprocess.TimeoutExpired:
            notes.append(f"{_NOTE_PREFIX} root process still running after terminate")
    duration = round(max(clock() - t0, 0.0), 3)

    if not reader.join(drain_s):
        notes.append(f"{_NOTE_PREFIX} output pipe still open after process exit; output may be incomplete")

    text = reader.data().decode("utf-8", errors="replace")
    if notes:
        if text and not text.endswith("\n"):
            text += "\n"
        text += "\n".join(notes) + "\n"
    _write_log(target_log, mask_output(text, secret_list))
    return AttemptResult(
        exit_code=exit_code,
        timed_out=timed_out,
        started_at=started_at,
        duration_s=duration,
        log_relpath=relpath,
        waited_s=0,
    )
