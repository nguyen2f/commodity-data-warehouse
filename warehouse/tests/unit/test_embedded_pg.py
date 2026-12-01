"""Unit test cho ``embedded_pg.py`` với ``FakeServerFactory`` và ``tmp_path`` (không khởi chạy
Embedded_PG thật; vòng đời thật được kiểm ở ``tests/integration/test_embedded_lifecycle.py``).

Phạm vi (task 6.7, Req 17.11): ``PASSWORD_IN_URI``; định dạng tên run dir; file đánh dấu được ghi
trước data dir; ``stop`` gọi lần hai trả ``NOT_RUNNING``; ``cleanup_all`` giữ nguyên thư mục không
có file đánh dấu.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from dwh_warehouse import embedded_pg
from dwh_warehouse.embedded_pg import (
    MARKER_NAME,
    MARKER_TOOL,
    RUN_DIR_RE,
    RUN_ID_RE,
    EmbeddedPgManager,
    EmbeddedPgUnavailable,
    new_run_id,
    parse_server_uri,
)
from tests.conftest import FAKE_PORT, LOOPBACK_V4, FakeServerFactory

RUN_ID = "20250102T030405-0123abcd"
OTHER_RUN_ID = "20250102T030406-89abcdef"
# Mật khẩu giả chỉ dùng để kiểm tra URI có mật khẩu bị từ chối và không bị ghi ra file.
FAKE_PASSWORD = "pw-" + "x" * 12


class FakeClock:
    """Đồng hồ đơn điệu giả; ``sleep`` chỉ tiến đồng hồ (không chờ thật)."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class FakeProcesses:
    """``ProcessApi`` giả: mọi PID đều không còn chạy; ghi lại terminate/kill (không được gọi)."""

    def __init__(self, state: str = "NONE") -> None:
        self._state = state
        self.state_calls: list[int] = []
        self.terminated: list[int] = []
        self.killed: list[int] = []

    def state(self, pid: int) -> str:
        self.state_calls.append(pid)
        return self._state

    def terminate(self, pid: int) -> None:
        self.terminated.append(pid)

    def kill(self, pid: int) -> None:
        self.killed.append(pid)


class RecordingPgCtlStop:
    def __init__(self) -> None:
        self.calls: list[Path] = []

    def __call__(self, pgdata: Path) -> None:
        self.calls.append(Path(pgdata))


def make_manager(
    pg_root: Path,
    factory: Any,
    run_id: str = RUN_ID,
    processes: FakeProcesses | None = None,
    pg_ctl_stop: RecordingPgCtlStop | None = None,
) -> EmbeddedPgManager:
    clock = FakeClock()
    return EmbeddedPgManager(
        pg_root,
        run_id,
        factory,
        clock,
        sleep=clock.sleep,
        processes=processes if processes is not None else FakeProcesses(),
        pg_ctl_stop=pg_ctl_stop if pg_ctl_stop is not None else RecordingPgCtlStop(),
        stop_timeout_s=1.0,
        kill_wait_s=1.0,
    )


def write_marker(run_dir: Path, run_id: str, tool: str = MARKER_TOOL) -> None:
    run_dir.mkdir(parents=True)
    payload = {"tool": tool, "run_id": run_id, "created_at": "2025-01-02T03:04:05+00:00"}
    (run_dir / MARKER_NAME).write_text(json.dumps(payload), encoding="utf-8")


def all_file_bytes(root: Path) -> bytes:
    return b"".join(p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file())


# ---------------------------------------------------------------------------
# PASSWORD_IN_URI (Req 17.11)
# ---------------------------------------------------------------------------


def test_parse_server_uri_rejects_password() -> None:
    scheme = "postgresql"
    uri = f"{scheme}://postgres:{FAKE_PASSWORD}@{LOOPBACK_V4}:{FAKE_PORT}/postgres"
    with pytest.raises(EmbeddedPgUnavailable) as excinfo:
        parse_server_uri(uri)
    assert excinfo.value.cause == "PASSWORD_IN_URI"
    assert FAKE_PASSWORD not in str(excinfo.value)
    assert str(FAKE_PORT) not in str(excinfo.value)


def test_parse_server_uri_accepts_empty_password() -> None:
    scheme = "postgresql"
    uri = f"{scheme}://postgres:@{LOOPBACK_V4}:{FAKE_PORT}/postgres"
    assert parse_server_uri(uri) == (LOOPBACK_V4, FAKE_PORT, "postgres", "postgres")


def test_start_with_password_in_uri_fails_and_writes_no_password(tmp_path: Path) -> None:
    pg_root = tmp_path / "pg"
    factory = FakeServerFactory(password=FAKE_PASSWORD)
    manager = make_manager(pg_root, factory)

    with pytest.raises(EmbeddedPgUnavailable) as excinfo:
        manager.start()

    assert excinfo.value.cause == "PASSWORD_IN_URI"
    assert FAKE_PASSWORD not in str(excinfo.value)
    assert manager.token is None
    # Server đã chạy được giữ lại để ``stop`` trong ``finally`` dừng nó.
    assert manager.is_running
    stop = manager.stop()
    assert stop.stopped and stop.method == "PG_CTL"
    assert factory.servers[0].cleanup_calls == 1
    # Không file nào dưới pg_root chứa mật khẩu.
    assert FAKE_PASSWORD.encode("utf-8") not in all_file_bytes(pg_root)
    assert manager.delete().deleted
    assert not manager.run_dir.exists()


# ---------------------------------------------------------------------------
# Định dạng tên run dir
# ---------------------------------------------------------------------------


def test_new_run_id_format() -> None:
    moment = datetime(2025, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    assert new_run_id(moment, token_hex=lambda n: "0123abcd"[: 2 * n]) == RUN_ID
    generated = new_run_id()
    assert RUN_ID_RE.match(generated)
    assert RUN_DIR_RE.match(f"run-{generated}")


def test_run_dir_is_direct_child_named_run_id(tmp_path: Path) -> None:
    pg_root = tmp_path / "pg"
    manager = make_manager(pg_root, FakeServerFactory())
    assert manager.run_dir == pg_root / f"run-{RUN_ID}"
    assert RUN_DIR_RE.match(manager.run_dir.name)
    assert manager.data_dir == manager.run_dir / "data"

    target = manager.start()
    assert [p.name for p in pg_root.iterdir()] == [f"run-{RUN_ID}"]
    assert target.host == LOOPBACK_V4 and target.port == FAKE_PORT
    assert target.token == manager.token and len(target.token) == 32
    manager.stop()


@pytest.mark.parametrize(
    "bad_run_id",
    ["", "20250102T030405", "20250102T030405-0123ABCD", "20250102T030405-0123abc", "../x-0123abcd"],
)
def test_manager_rejects_bad_run_id(tmp_path: Path, bad_run_id: str) -> None:
    with pytest.raises(ValueError):
        make_manager(tmp_path / "pg", FakeServerFactory(), run_id=bad_run_id)
    assert not (tmp_path / "pg").exists()


# ---------------------------------------------------------------------------
# File đánh dấu được ghi trước data dir (Req 17.10)
# ---------------------------------------------------------------------------


class ObservingFactory(FakeServerFactory):
    """Ghi lại trạng thái đĩa ngay lúc ``get_server`` được gọi (trước khi initdb tạo data dir)."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.observed: list[dict[str, Any]] = []

    def __call__(self, pgdata: Path | str, cleanup_mode: str | None = "stop") -> Any:
        data = Path(pgdata)
        marker = data.parent / MARKER_NAME
        self.observed.append(
            {
                "marker_is_file": marker.is_file(),
                "marker": json.loads(marker.read_text(encoding="utf-8")) if marker.is_file() else None,
                "data_exists": data.exists(),
                "cleanup_mode": cleanup_mode,
            }
        )
        return super().__call__(pgdata, cleanup_mode)


def test_marker_written_before_data_dir(tmp_path: Path) -> None:
    factory = ObservingFactory()
    manager = make_manager(tmp_path / "pg", factory)
    manager.start()

    assert factory.calls == [(manager.data_dir, "stop")]
    [seen] = factory.observed
    assert seen["marker_is_file"] is True
    assert seen["data_exists"] is False
    assert seen["cleanup_mode"] == "stop"
    assert seen["marker"]["tool"] == MARKER_TOOL
    assert seen["marker"]["run_id"] == RUN_ID
    manager.stop()


def test_marker_present_when_start_fails(tmp_path: Path) -> None:
    factory = ObservingFactory(error=RuntimeError("initdb failed"))
    manager = make_manager(tmp_path / "pg", factory)

    with pytest.raises(EmbeddedPgUnavailable) as excinfo:
        manager.start()

    assert excinfo.value.cause == "START_FAILED"
    assert factory.observed[0]["marker_is_file"] and not factory.observed[0]["data_exists"]
    assert (manager.run_dir / MARKER_NAME).is_file()
    assert manager.stop().method == "NOT_RUNNING"
    assert manager.delete().deleted
    assert not manager.run_dir.exists()


# ---------------------------------------------------------------------------
# stop idempotent
# ---------------------------------------------------------------------------


def test_stop_twice_returns_not_running(tmp_path: Path) -> None:
    factory = FakeServerFactory()
    processes = FakeProcesses()
    manager = make_manager(tmp_path / "pg", factory, processes=processes)
    manager.start()

    first = manager.stop()
    assert first.stopped and first.method == "PG_CTL" and first.error is None
    assert manager.token is None and not manager.is_running
    assert not (manager.data_dir / "postmaster.pid").exists()

    second = manager.stop()
    assert second.stopped and second.method == "NOT_RUNNING"
    # ``last_stop`` giữ kết quả của lần dừng thật; lần gọi no-op không ghi đè.
    assert manager.last_stop == first
    assert factory.servers[0].cleanup_calls == 1
    assert processes.terminated == [] and processes.killed == []


def test_stop_before_start_returns_not_running(tmp_path: Path) -> None:
    factory = FakeServerFactory()
    manager = make_manager(tmp_path / "pg", factory)
    result = manager.stop()
    assert result.stopped and result.method == "NOT_RUNNING"
    assert manager.stop().method == "NOT_RUNNING"
    assert factory.call_count == 0
    assert manager.delete().reason == "NOT_CREATED"
    assert not (tmp_path / "pg").exists()


# ---------------------------------------------------------------------------
# cleanup_all giữ nguyên thư mục không có file đánh dấu hợp lệ
# ---------------------------------------------------------------------------


def test_cleanup_all_keeps_directories_without_valid_marker(tmp_path: Path) -> None:
    pg_root = tmp_path / "pg"
    pg_root.mkdir()

    no_marker = pg_root / f"run-{OTHER_RUN_ID}"
    (no_marker / "data").mkdir(parents=True)
    (no_marker / "data" / "keep.txt").write_text("giữ nguyên", encoding="utf-8")

    wrong_tool = pg_root / "run-20250102T030407-fedcba98"
    write_marker(wrong_tool, "20250102T030407-fedcba98", tool="other_tool")

    not_run_dir = pg_root / "keep-me"
    not_run_dir.mkdir()
    (not_run_dir / MARKER_NAME).write_text(json.dumps({"tool": MARKER_TOOL}), encoding="utf-8")

    valid = pg_root / "run-20250102T030408-00112233"
    write_marker(valid, "20250102T030408-00112233")
    (valid / "data").mkdir()

    before_no_marker = all_file_bytes(no_marker)
    before_wrong_tool = all_file_bytes(wrong_tool)
    processes = FakeProcesses()
    pg_ctl_stop = RecordingPgCtlStop()
    manager = make_manager(pg_root, FakeServerFactory(), processes=processes, pg_ctl_stop=pg_ctl_stop)

    results = {Path(r.path).name: r for r in manager.cleanup_all()}

    assert set(results) == {no_marker.name, wrong_tool.name, valid.name}
    assert results[no_marker.name].deleted is False
    assert results[no_marker.name].reason == "MARKER_MISSING"
    assert results[wrong_tool.name].deleted is False
    assert results[wrong_tool.name].reason == "MARKER_WRONG_TOOL"
    assert results[valid.name].deleted is True
    assert results[valid.name].stop is not None and results[valid.name].stop.method == "NOT_RUNNING"

    assert all_file_bytes(no_marker) == before_no_marker
    assert all_file_bytes(wrong_tool) == before_wrong_tool
    assert (no_marker / "data" / "keep.txt").is_file()
    assert (not_run_dir / MARKER_NAME).is_file()
    assert not valid.exists()
    # Không server nào cần dừng: không gọi pg_ctl, không terminate/kill.
    assert pg_ctl_stop.calls == []
    assert processes.terminated == [] and processes.killed == []


def test_cleanup_all_missing_root_returns_empty(tmp_path: Path) -> None:
    manager = make_manager(tmp_path / "absent", FakeServerFactory())
    assert manager.cleanup_all() == []
    assert not (tmp_path / "absent").exists()


def test_module_constants() -> None:
    assert embedded_pg.MARKER_NAME == ".dwh_embedded_pg"
    assert embedded_pg.STOP_TIMEOUT_S == 30
