"""Tiện ích cho integration test khởi chạy Embedded_PG thật (task 6.8).

- ``start_or_fail``: Embedded_PG không khởi chạy được thì test fail kèm mã nguyên nhân, không skip.
- ``embedded_run``: context manager khởi chạy một Embedded_PG dưới ``pg_root`` (luôn là thư mục
  tạm của pytest) và trong ``finally`` luôn dừng server, xóa run dir, rồi xác nhận không còn tiến
  trình ``postgres`` nào của run (theo PID + thời điểm tạo, và theo data dir trong dòng lệnh).
- ``clear_libpq_env``: xóa biến môi trường ``PG*`` qua ``monkeypatch`` để chúng được khôi phục sau
  test (runner tự dọn biến libpq khỏi môi trường của tiến trình).

Không xóa lockfile của pgserver trong thư mục tạm của người dùng.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from dwh_warehouse.embedded_pg import EmbeddedPgManager, EmbeddedPgUnavailable, new_run_id
from dwh_warehouse.models import EmbeddedTarget

POSTGRES_NAMES = frozenset({"postgres", "postgres.exe"})
LEFTOVER_WAIT_S = 15.0
_POLL_S = 0.2


def _norm(value: object) -> str:
    return os.path.normcase(os.path.normpath(str(value)))


def clear_libpq_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.upper().startswith("PG"):
            monkeypatch.delenv(name, raising=False)


def start_or_fail(manager: EmbeddedPgManager) -> EmbeddedTarget:
    """``manager.start()``; lỗi khởi chạy thành ``pytest.fail`` kèm nguyên nhân (không skip)."""
    try:
        return manager.start()
    except EmbeddedPgUnavailable as exc:
        tail = "\n".join(exc.log_tail[-20:])
        pytest.fail(
            f"Embedded_PG không khởi chạy được: cause={exc.cause} detail={exc.detail}"
            + (f"\n--- postgres log (cuối) ---\n{tail}" if tail else ""),
            pytrace=False,
        )


def _postmaster_pid(data_dir: Path) -> int | None:
    try:
        first = (data_dir / "postmaster.pid").read_text(encoding="utf-8", errors="replace").splitlines()[0]
        return int(first.strip())
    except (OSError, IndexError, ValueError):
        return None


def track_postgres(data_dir: Path) -> frozenset[tuple[int, float]]:
    """``(pid, create_time)`` của postmaster trong ``postmaster.pid`` và mọi tiến trình con."""
    import psutil

    pid = _postmaster_pid(data_dir)
    if pid is None:
        return frozenset()
    out: set[tuple[int, float]] = set()
    try:
        proc = psutil.Process(pid)
        out.add((proc.pid, proc.create_time()))
        for child in proc.children(recursive=True):
            with contextlib.suppress(psutil.Error):
                out.add((child.pid, child.create_time()))
    except psutil.Error:
        pass
    return frozenset(out)


def data_dir_forms(data_dir: Path) -> frozenset[str]:
    forms = {_norm(data_dir), _norm(Path(os.path.abspath(data_dir)))}
    with contextlib.suppress(OSError):
        forms.add(_norm(data_dir.resolve()))
    return frozenset(forms)


def leftover_postgres(tracked: frozenset[tuple[int, float]], forms: frozenset[str]) -> list[str]:
    """Tiến trình ``postgres`` của run còn sống: PID đã theo dõi (cùng thời điểm tạo) hoặc có
    data dir của run trong dòng lệnh."""
    import psutil

    left: list[str] = []
    for pid, created in sorted(tracked):
        try:
            proc = psutil.Process(pid)
            if proc.create_time() != created or proc.status() == psutil.STATUS_ZOMBIE:
                continue
            if proc.name().lower() in POSTGRES_NAMES:
                left.append(f"pid={pid}")
        except psutil.NoSuchProcess:
            continue
        except psutil.Error as exc:
            left.append(f"pid={pid} ({type(exc).__name__})")
    for proc in psutil.process_iter(["name", "cmdline"]):
        name = (proc.info.get("name") or "").lower()
        if name not in POSTGRES_NAMES:
            continue
        args = proc.info.get("cmdline") or []
        if any(form in _norm(arg) for arg in args for form in forms):
            tag = f"pid={proc.pid}"
            if not any(item.startswith(tag) for item in left):
                left.append(f"{tag} (cmdline)")
    return left


def wait_no_leftover(tracked: frozenset[tuple[int, float]], forms: frozenset[str],
                     timeout_s: float = LEFTOVER_WAIT_S) -> list[str]:
    deadline = time.monotonic() + timeout_s
    while True:
        left = leftover_postgres(tracked, forms)
        if not left or time.monotonic() >= deadline:
            return left
        time.sleep(_POLL_S)


@dataclass
class EmbeddedRun:
    manager: EmbeddedPgManager
    target: EmbeddedTarget
    tracked: frozenset[tuple[int, float]]
    forms: frozenset[str]

    def leftover(self) -> list[str]:
        return wait_no_leftover(self.tracked, self.forms)


def _teardown(manager: EmbeddedPgManager, tracked: frozenset[tuple[int, float]],
              forms: frozenset[str]) -> list[str]:
    problems: list[str] = []
    stop = manager.stop()
    if not stop.stopped:
        problems.append(f"stop không xác nhận được: method={stop.method} error={stop.error}")
    if manager.run_dir.exists():
        result = manager.delete()
        if not result.deleted:
            problems.append(f"delete không xóa được run dir: reason={result.reason}")
        if manager.run_dir.exists() and stop.stopped:
            shutil.rmtree(manager.run_dir, ignore_errors=True)
    if manager.run_dir.exists():
        problems.append("run dir còn tồn tại sau teardown")
    left = wait_no_leftover(tracked, forms | data_dir_forms(manager.data_dir))
    if left:
        problems.append(f"còn tiến trình postgres của run: {left}")
    return problems


@contextlib.contextmanager
def embedded_run(pg_root: Path) -> Iterator[EmbeddedRun]:
    """Khởi chạy Embedded_PG dưới ``pg_root``; teardown luôn dừng, xóa và kiểm tra tiến trình."""
    manager = EmbeddedPgManager(pg_root, new_run_id())
    forms = data_dir_forms(manager.data_dir)
    tracked: frozenset[tuple[int, float]] = frozenset()
    body_error: BaseException | None = None
    try:
        target = start_or_fail(manager)
        tracked = track_postgres(manager.data_dir)
        forms = forms | data_dir_forms(manager.data_dir)
        yield EmbeddedRun(manager, target, tracked, forms)
    except BaseException as exc:
        body_error = exc
        raise
    finally:
        problems = _teardown(manager, tracked, forms)
        if problems:
            message = "Teardown Embedded_PG: " + "; ".join(problems)
            if body_error is not None:
                body_error.add_note(message)
            else:
                pytest.fail(message, pytrace=False)
