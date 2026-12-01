"""Run_Lock chống chạy chồng Chain_Run (design mục 7, Req 5).

- Tạo khóa bằng ``os.open(O_CREAT | O_EXCL | O_WRONLY)``: nguyên tử trên NTFS (Req 5.1).
- Khóa còn sống khi PID trong khóa đang chạy và ``create_time`` của tiến trình đó lệch không quá
  1 giây so với giá trị đã lưu (Req 5.2). Kiểm tra chỉ qua ``psutil``; module không gửi tín hiệu
  nào tới tiến trình khác và không dùng ``os.kill`` (Req 5.5).
- Khóa cũ (PID không chạy, ``create_time`` khác, nội dung không đọc được) được ``os.replace`` sang
  ``chain.lock.stale-<run_id>`` rồi tạo lại đúng một lần (Req 5.3).
- ``release`` chỉ xóa khi nội dung khóa còn khớp ``run_id`` của Chain_Run gọi nó (Req 5.4).

Đường dẫn khóa và module ``psutil`` (tham số ``processes``) được truyền vào để test dùng
``tmp_path`` và ``FakeProcesses``.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from .models import LockInfo

__all__ = [
    "LockInfo",
    "UNREADABLE",
    "acquire",
    "current_lock_info",
    "decide_lock",
    "psutil_alive",
    "read_lock",
    "release",
    "stale_lock_path",
]

UNREADABLE: Literal["UNREADABLE"] = "UNREADABLE"
CREATE_TIME_TOLERANCE_S = 1.0
_MAX_LOCK_BYTES = 4096
_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9_.:+-]")
_RUN_ID_FILE_RE = re.compile(r"[^A-Za-z0-9_-]")

Decision = Literal["ACQUIRE", "BUSY", "STALE"]
AliveFn = Callable[[int, float], bool]


# ---------------------------------------------------------------------------
# Hàm thuần
# ---------------------------------------------------------------------------


def decide_lock(existing: LockInfo | None | Literal["UNREADABLE"], alive: AliveFn) -> Decision:
    """Quyết định với file khóa hiện có (thuần, Property 4).

    Không có file → ``ACQUIRE``; không đọc được → ``STALE``; chủ khóa còn sống → ``BUSY``;
    còn lại → ``STALE``.
    """
    if existing is None:
        return "ACQUIRE"
    if not isinstance(existing, LockInfo):
        return "STALE"
    if alive(existing.pid, existing.create_time):
        return "BUSY"
    return "STALE"


def encode_lock(info: LockInfo) -> bytes:
    """Nội dung Run_Lock: một dòng JSON UTF-8."""
    payload = {
        "pid": info.pid,
        "create_time": info.create_time,
        "run_id": info.run_id,
        "started_at": info.started_at,
    }
    return (json.dumps(payload, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")


def decode_lock(data: bytes) -> LockInfo | Literal["UNREADABLE"]:
    """Phân tích nội dung Run_Lock; sai định dạng hay sai kiểu trường → ``UNREADABLE``."""
    try:
        obj = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return UNREADABLE
    if not isinstance(obj, dict):
        return UNREADABLE
    pid = obj.get("pid")
    create_time = obj.get("create_time")
    run_id = obj.get("run_id")
    started_at = obj.get("started_at")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return UNREADABLE
    if isinstance(create_time, bool) or not isinstance(create_time, (int, float)):
        return UNREADABLE
    if create_time != create_time or create_time in (float("inf"), float("-inf")):  # NaN / vô cực
        return UNREADABLE
    if not isinstance(run_id, str) or not run_id or not isinstance(started_at, str):
        return UNREADABLE
    return LockInfo(pid=pid, create_time=float(create_time), run_id=run_id, started_at=started_at)


def stale_lock_path(path: Path, run_id: str) -> Path:
    """``chain.lock.stale-<run_id>`` cạnh file khóa; ký tự ngoài ``[A-Za-z0-9_-]`` thành ``_``."""
    safe = _RUN_ID_FILE_RE.sub("_", run_id)[:80] or "unknown"
    return path.with_name(f"{path.name}.stale-{safe}")


def _token(value: object) -> str:
    """Giá trị đọc từ file khóa, rút gọn về ký tự an toàn để ghi vào ``run.log``."""
    return _SAFE_TOKEN_RE.sub("_", str(value))[:64]


def _stale_reason(existing: LockInfo | Literal["UNREADABLE"]) -> str:
    if not isinstance(existing, LockInfo):
        return "STALE_LOCK: unreadable"
    return f"STALE_LOCK: owner_not_running pid={existing.pid} run_id={_token(existing.run_id)}"


# ---------------------------------------------------------------------------
# psutil
# ---------------------------------------------------------------------------


def _psutil(processes: Any | None) -> Any:
    if processes is not None:
        return processes
    import psutil  # cài kèm pgserver==0.1.4

    return psutil


def psutil_alive(pid: int, create_time: float, *, processes: Any | None = None) -> bool:
    """Tiến trình ``pid`` đang chạy và ``create_time()`` lệch không quá 1 giây (Req 5.2, 5.5).

    Chỉ đọc thông tin qua ``psutil``. ``AccessDenied`` được coi là còn sống (thận trọng: không
    giành khóa của tiến trình đang tồn tại nhưng không đọc được).
    """
    ps = _psutil(processes)
    try:
        proc = ps.Process(int(pid))
        actual = float(proc.create_time())
    except ps.NoSuchProcess:
        return False
    except ps.AccessDenied:
        return True
    except (ValueError, OverflowError):
        return False
    zombie = getattr(ps, "STATUS_ZOMBIE", None)
    if zombie is not None:
        try:
            if proc.status() == zombie:
                return False
        except ps.NoSuchProcess:
            return False
        except ps.AccessDenied:
            pass
    return abs(actual - float(create_time)) <= CREATE_TIME_TOLERANCE_S


def current_lock_info(run_id: str, started_at: str, *, processes: Any | None = None) -> LockInfo:
    """``LockInfo`` của tiến trình hiện tại (PID và ``create_time`` lấy qua ``psutil``)."""
    ps = _psutil(processes)
    pid = os.getpid()
    return LockInfo(pid=pid, create_time=float(ps.Process(pid).create_time()), run_id=run_id,
                    started_at=started_at)


# ---------------------------------------------------------------------------
# I/O file khóa
# ---------------------------------------------------------------------------


def read_lock(path: Path) -> LockInfo | None | Literal["UNREADABLE"]:
    """Đọc file khóa: ``None`` khi không có file, ``UNREADABLE`` khi không đọc/phân tích được."""
    try:
        with open(path, "rb") as fh:
            data = fh.read(_MAX_LOCK_BYTES + 1)
    except FileNotFoundError:
        return None
    except OSError:
        return UNREADABLE
    if len(data) > _MAX_LOCK_BYTES:
        return UNREADABLE
    return decode_lock(data)


def _create_exclusive(path: Path, info: LockInfo) -> bool:
    """Tạo file khóa độc quyền; ``False`` khi file đã tồn tại."""
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags, 0o644)
    except FileExistsError:
        return False
    try:
        try:
            os.write(fd, encode_lock(info))
            os.fsync(fd)
        finally:
            os.close(fd)
    except BaseException:
        try:
            os.remove(path)
        except OSError:
            pass
        raise
    return True


def acquire(path: Path, info: LockInfo, *, alive: AliveFn | None = None,
            processes: Any | None = None) -> tuple[bool, str | None]:
    """Lấy Run_Lock (Req 5.1–5.3). Trả ``(đã lấy, lý do khóa cũ)``.

    ``alive`` mặc định là ``psutil_alive`` với ``processes`` (module ``psutil`` thật khi ``None``).
    Khóa cũ được đổi tên thành ``chain.lock.stale-<run_id>`` (``run_id`` của Chain_Run hiện tại)
    rồi tạo lại đúng một lần; lần tạo lại thất bại → không lấy được (``BUSY``).
    """
    if alive is None:
        def alive(pid: int, create_time: float) -> bool:
            return psutil_alive(pid, create_time, processes=processes)

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if _create_exclusive(path, info):
        return True, None

    existing = read_lock(path)
    decision = decide_lock(existing, alive)
    if decision == "BUSY":
        return False, None
    if decision == "ACQUIRE":
        # File biến mất giữa lần tạo và lần đọc: thử tạo lại đúng một lần.
        return (_create_exclusive(path, info), None)

    assert existing is not None
    reason = _stale_reason(existing)
    try:
        os.replace(path, stale_lock_path(path, info.run_id))
    except FileNotFoundError:
        pass
    except OSError:
        # Không đổi tên được (ví dụ file đang bị giữ trên Windows): không giành khóa.
        return False, None
    if _create_exclusive(path, info):
        return True, reason
    return False, None


def release(path: Path, run_id: str) -> bool:
    """Xóa Run_Lock khi nội dung còn khớp ``run_id`` (Req 5.4). Trả ``True`` khi đã xóa."""
    existing = read_lock(Path(path))
    if not isinstance(existing, LockInfo) or existing.run_id != run_id:
        return False
    try:
        os.remove(path)
    except FileNotFoundError:
        return False
    return True
