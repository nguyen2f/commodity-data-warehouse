"""Hỗ trợ chung cho integration test cần Embedded_PG thật (``@pytest.mark.embedded_pg``).

``embedded_session(pg_root)`` khởi chạy một Embedded_PG mới dưới ``pg_root`` (thư mục tạm của
pytest, không phải ``warehouse/local/``), kết nối Migration_Runner và trả ``EmbeddedSession``.
Khi thoát (luôn trong ``finally``): đóng connection, dừng server, xóa run dir rồi xác nhận
không còn tiến trình ``postgres`` nào của lần chạy này. Embedded_PG không khởi chạy được thì
test fail kèm nguyên nhân (không skip).

Module không có tên ``test_*`` nên pytest không thu thập nó như file test.
"""

from __future__ import annotations

import contextlib
import os
import shutil
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from dwh_warehouse.embedded_pg import (
    EmbeddedPgManager,
    EmbeddedPgUnavailable,
    check_server_info,
    new_run_id,
)
from dwh_warehouse.runner import MigrationRunner

__all__ = ["EmbeddedSession", "embedded_session", "postgres_processes_of"]

_POSTGRES_NAMES = frozenset({"postgres", "postgres.exe"})


@dataclass
class EmbeddedSession:
    manager: EmbeddedPgManager
    runner: MigrationRunner
    # (pid, create_time) của postmaster và tiến trình con, ghi lại trong lúc server chạy.
    tracked: set[tuple[int, float]] = field(default_factory=set)

    @property
    def conn(self) -> Any:
        return self.runner.connection

    def track_processes(self) -> None:
        """Ghi lại postmaster (theo ``postmaster.pid``) và mọi tiến trình con hiện có."""
        import psutil  # noqa: PLC0415 - phụ thuộc có sẵn của pgserver

        pidfile = self.manager.data_dir / "postmaster.pid"
        try:
            pid = int(pidfile.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip())
        except (OSError, ValueError, IndexError):
            return
        try:
            proc = psutil.Process(pid)
            procs = [proc, *proc.children(recursive=True)]
        except psutil.Error:
            return
        for p in procs:
            with contextlib.suppress(psutil.Error):
                self.tracked.add((p.pid, p.create_time()))


def _norm(path: str | Path) -> str:
    return os.path.normcase(os.path.normpath(str(path)))


def postgres_processes_of(data_dir: Path, tracked: set[tuple[int, float]]) -> list[int]:
    """PID tiến trình ``postgres`` còn chạy thuộc lần chạy này.

    Một tiến trình thuộc lần chạy khi nó là tiến trình đã ghi lại (cùng PID và thời điểm tạo,
    tránh nhầm PID được cấp lại) hoặc dòng lệnh của nó chứa data dir của lần chạy.
    """
    import psutil  # noqa: PLC0415

    target = _norm(data_dir)
    alive: list[int] = []
    for proc in psutil.process_iter(["name"]):
        try:
            name = (proc.info.get("name") or "").lower()
            if name not in _POSTGRES_NAMES:
                continue
            if (proc.pid, proc.create_time()) in tracked:
                alive.append(proc.pid)
                continue
            cmdline = proc.cmdline()
        except psutil.Error:
            continue
        if any(target in _norm(arg) for arg in cmdline if arg):
            alive.append(proc.pid)
    return sorted(set(alive))


@contextlib.contextmanager
def embedded_session(pg_root: Path) -> Iterator[EmbeddedSession]:
    """Embedded_PG mới dưới ``pg_root`` + Migration_Runner đã kết nối (xem docstring module)."""
    manager = EmbeddedPgManager(Path(pg_root), new_run_id())
    runner: MigrationRunner | None = None
    session: EmbeddedSession | None = None
    try:
        try:
            target = manager.start()
        except EmbeddedPgUnavailable as exc:
            tail = "\n".join(exc.log_tail)
            pytest.fail(
                f"Embedded_PG không khởi chạy được: cause={exc.cause} detail={exc.detail}\n{tail}",
                pytrace=False,
            )
        runner = MigrationRunner(target, manager)
        runner.connect()
        session = EmbeddedSession(manager, runner)
        session.track_processes()
        info = manager.server_info(runner.connection)
        check = check_server_info(info)
        assert check.ok, f"Embedded_PG không đạt kiểm tra server: {check.problems} ({info.server_version})"
        yield session
    finally:
        if session is not None:
            session.track_processes()  # thêm tiến trình con sinh ra trong lúc chạy test
        tracked = session.tracked if session is not None else set()
        if runner is not None:
            runner.close()
        stop = manager.stop()
        delete = manager.delete()
        leftover = postgres_processes_of(manager.data_dir, tracked)
        run_dir_left = manager.run_dir.exists()
        if run_dir_left and not leftover:
            # Không để lại rác trong thư mục tạm khi manager từ chối xóa (đã báo lỗi bên dưới).
            shutil.rmtree(manager.run_dir, ignore_errors=True)
        problems = []
        if not stop.stopped:
            problems.append(f"stop không xác nhận: method={stop.method} error={stop.error}")
        if not delete.deleted:
            problems.append(f"run dir không bị xóa: reason={delete.reason}")
        if leftover:
            problems.append(f"còn tiến trình postgres của lần chạy: {leftover}")
        if problems:
            raise AssertionError("; ".join(problems))
