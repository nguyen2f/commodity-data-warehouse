"""Integration test cho ``process_runner`` và Run_Lock (task 3.6; Req 3.2, 3.6, 3.7, 5.1, 5.3, 5.4).

- ``run_attempt`` chạy ``sys.executable -B -c ...`` thật: output, mã thoát, môi trường con có
  ``PYTHONIOENCODING=utf-8``, Secret giả (ghép lúc chạy) bị che trong Step_Log.
- Timeout: tiến trình con sinh tiến trình cháu rồi ngủ quá ``timeout_s`` → cả hai bị kết thúc,
  ``timed_out=True``, ``exit_code=None``.
- ``terminate_tree`` với ``FakeProcesses`` bỏ qua tiến trình tên ``postgres*``.
- Run_Lock thật trong ``tmp_path``: tạo độc quyền, khóa của tiến trình hiện tại → ``BUSY``, PID không
  tồn tại → ``STALE`` rồi được thay, ``release`` sai ``run_id`` không xóa.

Mọi đường dẫn nằm trong ``tmp_path``; không dùng ``ops/local`` thật, không kết nối database.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import psutil
import pytest

from dwh_ops import lock
from dwh_ops.models import LockInfo
from dwh_ops.process_runner import run_attempt, terminate_tree


# ---------------------------------------------------------------------------
# Tiện ích
# ---------------------------------------------------------------------------


def _layout(tmp_path: Path) -> tuple[Path, Path]:
    repo_root = tmp_path / "repo"
    runs_dir = repo_root / "ops" / "local" / "runs"
    runs_dir.mkdir(parents=True)
    return repo_root, runs_dir


def _fake_secret() -> str:
    # Ghép lúc chạy để file test không chứa chuỗi giống Secret.
    return "".join(["Zq", "9x", "Secr", "etVal", "ue", str(os.getpid())])


def _python(code: str) -> list[str]:
    return [sys.executable, "-B", "-c", code]


def _gone(pid: int, create_time: float | None) -> bool:
    """Tiến trình ``pid`` (với ``create_time`` đã ghi) không còn chạy."""
    try:
        proc = psutil.Process(pid)
        if create_time is not None and abs(proc.create_time() - create_time) > 1.0:
            return True  # PID đã được tái sử dụng cho tiến trình khác
        return proc.status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


def _cleanup(pids: list[tuple[int, float | None]]) -> None:
    """Dọn tiến trình còn sót khi test thất bại (chỉ tiến trình do test tạo, qua psutil)."""
    for pid, ctime in pids:
        if _gone(pid, ctime):
            continue
        try:
            proc = psutil.Process(pid)
            if not proc.name().lower().startswith("postgres"):
                proc.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass


def _missing_pid() -> int:
    existing = set(psutil.pids())
    candidate = 4_000_000
    while candidate in existing or psutil.pid_exists(candidate):
        candidate += 4
    return candidate


# ---------------------------------------------------------------------------
# run_attempt
# ---------------------------------------------------------------------------


def test_run_attempt_captures_output_exit_code_env_and_masks_secret(tmp_path: Path) -> None:
    repo_root, runs_dir = _layout(tmp_path)
    secret = _fake_secret()
    log_path = runs_dir / "run-1" / "etl.attempt1.log"
    code = (
        "import os, sys\n"
        "print('ENC=' + os.environ.get('PYTHONIOENCODING', '<none>'))\n"
        "print('NOBC=' + os.environ.get('PYTHONDONTWRITEBYTECODE', '<none>'))\n"
        "print('Ti\\u1ebfng Vi\\u1ec7t')\n"
        "print('pw=' + os.environ['P5_TEST_VALUE'])\n"
        "sys.exit(3)\n"
    )
    env = dict(os.environ)
    env.pop("PYTHONIOENCODING", None)
    env["P5_TEST_VALUE"] = secret

    result = run_attempt(
        _python(code), tmp_path, 30, log_path, [secret],
        env=env, runs_dir=runs_dir, repo_root=repo_root, grace_s=2.0, drain_s=5.0,
    )

    assert result.exit_code == 3
    assert result.timed_out is False
    assert result.waited_s == 0
    assert result.duration_s >= 0
    assert result.log_relpath == "ops/local/runs/run-1/etl.attempt1.log"
    text = log_path.read_text(encoding="utf-8")
    assert "ENC=utf-8" in text
    assert "NOBC=1" in text
    assert "Tiếng Việt" in text
    assert "pw=" in text
    assert secret not in text


def test_run_attempt_success_exit_zero(tmp_path: Path) -> None:
    repo_root, runs_dir = _layout(tmp_path)
    log_path = runs_dir / "run-2" / "health.attempt1.log"
    result = run_attempt(
        _python("print('ok')"), tmp_path, 30, log_path, [],
        runs_dir=runs_dir, repo_root=repo_root, grace_s=2.0, drain_s=5.0,
    )
    assert result.exit_code == 0
    assert result.timed_out is False
    assert "ok" in log_path.read_text(encoding="utf-8")


def test_run_attempt_rejects_log_outside_runs_dir(tmp_path: Path) -> None:
    repo_root, runs_dir = _layout(tmp_path)
    outside = tmp_path / "elsewhere.log"
    with pytest.raises(ValueError, match="LOG_PATH_OUTSIDE_RUNS_DIR"):
        run_attempt(_python("print(1)"), tmp_path, 30, outside, [], runs_dir=runs_dir, repo_root=repo_root)
    assert not outside.exists()


def test_run_attempt_launch_failure_gives_exit_1(tmp_path: Path) -> None:
    repo_root, runs_dir = _layout(tmp_path)
    log_path = runs_dir / "run-3" / "etl.attempt1.log"
    missing = str(tmp_path / "no_such_dir" / "no_such_program.exe")
    result = run_attempt(
        [missing], tmp_path, 30, log_path, [], runs_dir=runs_dir, repo_root=repo_root,
    )
    assert result.exit_code == 1
    assert result.timed_out is False
    assert "LAUNCH_FAILED" in log_path.read_text(encoding="utf-8")


def test_run_attempt_timeout_terminates_child_and_grandchild(tmp_path: Path) -> None:
    repo_root, runs_dir = _layout(tmp_path)
    log_path = runs_dir / "run-4" / "etl.attempt1.log"
    pid_file = tmp_path / "pids.txt"
    grandchild_code = "import time; time.sleep(120)"
    code = (
        "import os, subprocess, sys, time\n"
        f"g = subprocess.Popen([sys.executable, '-B', '-c', {grandchild_code!r}])\n"
        f"with open({str(pid_file)!r}, 'w') as fh:\n"
        "    fh.write(f'{os.getpid()} {g.pid}')\n"
        "print('started', flush=True)\n"
        "time.sleep(120)\n"
    )
    spawned: list[tuple[int, float | None]] = []
    try:
        t0 = time.monotonic()
        result = run_attempt(
            _python(code), tmp_path, 4, log_path, [],
            runs_dir=runs_dir, repo_root=repo_root, grace_s=5.0, drain_s=5.0,
        )
        elapsed = time.monotonic() - t0

        assert pid_file.is_file(), "tiến trình con chưa kịp sinh tiến trình cháu trước timeout"
        child_pid, grandchild_pid = (int(x) for x in pid_file.read_text().split())
        spawned = [(grandchild_pid, None), (child_pid, None)]

        assert result.timed_out is True
        assert result.exit_code is None
        assert elapsed < 60
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not (_gone(child_pid, None) and _gone(grandchild_pid, None)):
            time.sleep(0.2)
        assert _gone(child_pid, None)
        assert _gone(grandchild_pid, None)
        text = log_path.read_text(encoding="utf-8")
        assert "started" in text
        assert "TIMEOUT after 4 s" in text
    finally:
        _cleanup(spawned)


# ---------------------------------------------------------------------------
# terminate_tree với psutil giả
# ---------------------------------------------------------------------------


def test_terminate_tree_skips_postgres(fake_processes) -> None:
    ps = fake_processes
    ps.add(100, "python.exe")
    ps.add(101, "postgres.exe", parent=100)
    ps.add(102, "uv.exe", parent=100)
    ps.add(103, "python.exe", parent=102, survives_terminate=True)
    ps.add(104, "Postgres", parent=102)

    terminated, skipped = terminate_tree(100, processes=ps, grace_s=0.0)

    assert (terminated, skipped) == (3, 2)
    assert ps.procs[101].alive and ps.procs[104].alive
    assert not ps.procs[100].alive and not ps.procs[102].alive and not ps.procs[103].alive
    touched = {pid for _action, pid in ps.events}
    assert 101 not in touched and 104 not in touched
    assert ("kill", 103) in ps.events
    # Con cháu được terminate trước tiến trình gốc.
    terminate_order = [pid for action, pid in ps.events if action == "terminate"]
    assert terminate_order[-1] == 100


def test_terminate_tree_missing_root_is_noop(fake_processes) -> None:
    assert terminate_tree(999, processes=fake_processes, grace_s=0.0) == (0, 0)
    assert fake_processes.events == []


# ---------------------------------------------------------------------------
# Run_Lock thật trong tmp_path
# ---------------------------------------------------------------------------


def test_lock_exclusive_create_and_busy_for_current_process(tmp_path: Path) -> None:
    path = tmp_path / "local" / "chain.lock"
    mine = lock.current_lock_info("run-a", "2027-01-01T06:00:00+00:00")
    assert mine.pid == os.getpid()

    assert lock.acquire(path, mine) == (True, None)
    assert path.is_file()
    assert lock.read_lock(path) == mine

    # Tạo độc quyền: file đã tồn tại thì O_EXCL thất bại.
    with pytest.raises(FileExistsError):
        os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)

    other = LockInfo(pid=mine.pid, create_time=mine.create_time, run_id="run-b",
                     started_at="2027-01-01T06:05:00+00:00")
    assert lock.acquire(path, other) == (False, None)
    assert lock.read_lock(path) == mine
    assert not lock.stale_lock_path(path, "run-b").exists()


def test_lock_stale_pid_is_replaced(tmp_path: Path) -> None:
    path = tmp_path / "chain.lock"
    dead = LockInfo(pid=_missing_pid(), create_time=1000.0, run_id="run-old",
                    started_at="2027-01-01T05:00:00+00:00")
    path.write_bytes(lock.encode_lock(dead))

    new = lock.current_lock_info("run-new", "2027-01-01T06:00:00+00:00")
    acquired, reason = lock.acquire(path, new)

    assert acquired is True
    assert reason is not None and reason.startswith("STALE_LOCK")
    assert lock.read_lock(path) == new
    stale = lock.stale_lock_path(path, "run-new")
    assert stale.is_file()
    assert lock.read_lock(stale) == dead


def test_lock_unreadable_is_stale(tmp_path: Path) -> None:
    path = tmp_path / "chain.lock"
    path.write_bytes(b"not json")
    new = lock.current_lock_info("run-x", "2027-01-01T06:00:00+00:00")
    acquired, reason = lock.acquire(path, new)
    assert acquired is True
    assert reason == "STALE_LOCK: unreadable"
    assert lock.read_lock(path) == new


def test_lock_release_only_matching_run_id(tmp_path: Path) -> None:
    path = tmp_path / "chain.lock"
    mine = lock.current_lock_info("run-a", "2027-01-01T06:00:00+00:00")
    assert lock.acquire(path, mine)[0] is True

    assert lock.release(path, "run-other") is False
    assert path.is_file()
    assert lock.read_lock(path) == mine

    assert lock.release(path, "run-a") is True
    assert not path.exists()
    assert lock.release(path, "run-a") is False
