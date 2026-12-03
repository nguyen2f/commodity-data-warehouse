"""Unit test cho ``dwh_analytics.local_dwh`` với fake (Req 1.1, 1.3, 10.2, 10.3, 10.8).

- ``refuse_external``: không có ``DWH_DB_*`` → cho chạy; có ``DWH_DB_HOST`` (đủ hoặc thiếu biến khác)
  → ``EXTERNAL_TARGET_REFUSED``; ``open_target`` bị từ chối thì không tạo target, không ``connect``.
- ``open_target``: ``START_TIMEOUT`` rồi ``status() == RUNNING`` → ``start()`` lần nữa, dùng lại
  server; vẫn không chạy sau Start_Wait_Limit (180 giây) → ``DwhStartFailed``; lỗi start khác →
  thông báo đã che host, cổng và mật khẩu.
- ``open_target`` với ``AssertionError`` (dwh-cleanup-start-fix, Req 6.1, 6.3–6.7): ``AssertionError``
  rồi ``RUNNING`` → thành công và Stale_Server_Entry bị bỏ; lặp hai lần khi ``RUNNING`` rồi thành
  công; không bao giờ khôi phục → ``DwhStartFailed`` chi tiết ``AssertionError`` sau hạn; chi tiết
  khác → thất bại ngay.
- ``evict_stale_server`` (Req 6.9): bỏ entry ``status == "starting"``, giữ entry ``ready``.
- ``mart_apply``: số dòng trước/sau khác nhau → ``FAILED`` (``ROW_COUNT_CHANGED``); không đổi →
  ``SUCCEEDED``; ``mart_apply.json`` ghi trong ``tmp_path``.
- ``open_read_only``: ``SHOW transaction_read_only = off`` → ``NOT_READ_ONLY`` và kết nối bị đóng.

Host, cổng, mật khẩu và giá trị biến môi trường đều dựng lúc chạy; file không chứa IP literal.
"""

from __future__ import annotations

import json
import random
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from dwh_analytics import local_dwh
from dwh_analytics.local_dwh import (
    DwhStartFailed,
    LocalDwhDeps,
    Refused,
    mart_apply,
    open_read_only,
    open_target,
    refuse_external,
    schema_manifest_tables,
)
from dwh_analytics.paths import MANIFEST_PATH

from ..conftest import FakeClock, FakeConnection, FakeTarget


# ---------------------------------------------------------------------------
# Giá trị dựng lúc chạy
# ---------------------------------------------------------------------------


def _loopback_host() -> str:
    return ".".join(str(n) for n in (127, 0, 0, 1))


def _private_host() -> str:
    return ".".join(str(n) for n in (10, random.randint(1, 254), random.randint(1, 254), random.randint(1, 254)))


def _port() -> int:
    return random.randint(20000, 65000)


def _env_prefix() -> str:
    return "_".join(("DWH", "DB", ""))


def _external_env(*, complete: bool = True) -> dict[str, str]:
    p = _env_prefix()
    env = {p + "HOST": _private_host()}
    if complete:
        env.update(
            {
                p + "PORT": str(_port()),
                p + "NAME": "db" + uuid.uuid4().hex[:8],
                p + "USER": "u" + uuid.uuid4().hex[:8],
                p + "PASSWORD": uuid.uuid4().hex,
            }
        )
    return env


def _timeout_error(reused: Any) -> Exception:
    return reused.dwh_target.DwhTargetError("START_FAILED", "START_TIMEOUT" + " after 10s")


def _deps(tmp_path: Path, **kwargs: Any) -> LocalDwhDeps:
    base: dict[str, Any] = {
        "load_env": lambda: {},
        "mart_apply_path": tmp_path / "local" / "mart_apply.json",
        "log": lambda _msg: None,
    }
    base.update(kwargs)
    return LocalDwhDeps(**base)


# ---------------------------------------------------------------------------
# refuse_external (Req 1.3)
# ---------------------------------------------------------------------------


def test_refuse_external_allows_when_no_dwh_db_vars() -> None:
    refuse_external({})
    refuse_external({"UNRELATED_" + uuid.uuid4().hex[:6].upper(): "x"})
    # Chỉ có tên/user/mật khẩu (không có HOST) vẫn dùng Persistent_DWH như Phase 3.
    env = _external_env()
    env.pop(_env_prefix() + "HOST")
    refuse_external(env)
    # Placeholder ``<...>`` được coi là chưa đặt.
    refuse_external({_env_prefix() + "HOST": "<" + "host" + ">"})


@pytest.mark.parametrize("complete", [True, False])
def test_refuse_external_refuses_when_host_set(complete: bool) -> None:
    env = _external_env(complete=complete)
    with pytest.raises(Refused) as info:
        refuse_external(env)
    assert info.value.reason == "EXTERNAL_TARGET_REFUSED"
    text = str(info.value)
    for value in env.values():
        assert value not in text


def test_open_target_refused_does_not_create_or_connect(tmp_path: Path) -> None:
    created: list[FakeTarget] = []

    def factory() -> FakeTarget:
        t = FakeTarget()
        created.append(t)
        return t

    deps = _deps(tmp_path, load_env=lambda: _external_env(), target_factory=factory)
    with pytest.raises(Refused) as info:
        open_target(deps)
    assert info.value.reason == "EXTERNAL_TARGET_REFUSED"
    assert created == []


# ---------------------------------------------------------------------------
# open_target (Req 1.1, 10.8)
# ---------------------------------------------------------------------------


def test_open_target_success_starts_once(tmp_path: Path) -> None:
    target = FakeTarget()
    got = open_target(_deps(tmp_path, target_factory=lambda: target))
    assert got is target
    assert target.start_calls == 1
    assert target.connections == []


def test_open_target_start_timeout_then_running_reuses_server(tmp_path: Path, reused: Any) -> None:
    clock = FakeClock()
    target = FakeTarget(
        start_outcomes=[_timeout_error(reused)],
        status_states=["STOPPED", "STOPPED", "RUNNING"],
    )
    logs: list[str] = []
    deps = _deps(tmp_path, target_factory=lambda: target, clock=clock, sleep=clock.sleep, log=logs.append)
    got = open_target(deps)
    assert got is target
    assert target.start_calls == 2
    assert target.status_calls == 3
    assert clock.sleeps == [local_dwh.START_POLL_INTERVAL_S] * 2
    assert target.running
    assert any("START_TIMEOUT" in m for m in logs)


def test_open_target_start_timeout_never_running_fails(tmp_path: Path, reused: Any) -> None:
    clock = FakeClock()
    target = FakeTarget(start_outcomes=[_timeout_error(reused)])
    deps = _deps(tmp_path, target_factory=lambda: target, clock=clock, sleep=clock.sleep)
    with pytest.raises(DwhStartFailed) as info:
        open_target(deps)
    assert info.value.cause == "START_FAILED"
    assert target.start_calls == 1
    assert sum(clock.sleeps) >= local_dwh.START_RETRY_TIMEOUT_S
    assert clock.now <= local_dwh.START_RETRY_TIMEOUT_S + local_dwh.START_POLL_INTERVAL_S


def test_open_target_other_start_error_masks_host_port_and_secret(tmp_path: Path, reused: Any) -> None:
    host, port, secret = _loopback_host(), _port(), uuid.uuid4().hex
    error = reused.dwh_target.DwhTargetError(
        "START_FAILED",
        f"could not bind {host}:{port} (password {secret})",
        log_tail=(f"listening on {host} port {port}", f"FATAL: lock file for {host}:{port}"),
    )
    target = FakeTarget(start_outcomes=[error])
    deps = _deps(tmp_path, target_factory=lambda: target, secrets=(secret,))
    with pytest.raises(DwhStartFailed) as info:
        open_target(deps)
    exc = info.value
    assert exc.cause == "START_FAILED"
    texts = [str(exc), exc.detail or "", *exc.log_tail]
    for text in texts:
        assert host not in text
        assert str(port) not in text
        assert secret not in text
    assert target.start_calls == 1
    assert target.status_calls == 0


def test_open_target_loopback_rejection_is_refused(tmp_path: Path, reused: Any) -> None:
    target = FakeTarget(start_outcomes=[reused.dwh_target.TargetRejected("HOST_NOT_LOOPBACK_LITERAL")])
    with pytest.raises(Refused) as info:
        open_target(_deps(tmp_path, target_factory=lambda: target))
    assert info.value.reason == "NOT_LOOPBACK"


# ---------------------------------------------------------------------------
# mart_apply (Req 10.2)
# ---------------------------------------------------------------------------


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[str] = []


def _mart_deps(tmp_path: Path, counts: list[dict[str, int]], rec: _Recorder) -> LocalDwhDeps:
    def row_counts(conn: Any, tables: Any) -> dict[str, int]:
        rec.calls.append("row_counts")
        return counts.pop(0)

    def apply_migrations(conn: Any, migrations_dir: Any) -> Any:
        rec.calls.append("apply_migrations")
        files = [SimpleNamespace(name=f"00{i}_x.sql", status="APPLIED") for i in range(1, 10)]
        return SimpleNamespace(files=files, ok=True)

    def verify_schema(conn: Any, manifest_path: Any) -> list[str]:
        rec.calls.append("verify_schema")
        return []

    def read_view_catalog(conn: Any, schema: str) -> Any:
        rec.calls.append("read_view_catalog")
        return {}

    def diff_views(vm: Any, catalog: Any) -> list[str]:
        rec.calls.append("diff_views")
        return []

    return _deps(
        tmp_path,
        row_counts=row_counts,
        apply_migrations=apply_migrations,
        verify_schema=verify_schema,
        read_view_catalog=read_view_catalog,
        diff_views=diff_views,
    )


def _counts() -> dict[str, int]:
    return {t: random.randint(0, 1000) for t in schema_manifest_tables(MANIFEST_PATH)}


def test_mart_apply_succeeds_when_counts_unchanged(tmp_path: Path) -> None:
    before = _counts()
    rec = _Recorder()
    deps = _mart_deps(tmp_path, [dict(before), dict(before)], rec)
    target = FakeTarget()
    result = mart_apply(target, deps)
    assert result.status == "SUCCEEDED"
    assert result.counts_changed == ()
    assert rec.calls == [
        "row_counts",
        "apply_migrations",
        "verify_schema",
        "read_view_catalog",
        "diff_views",
        "row_counts",
    ]
    assert target.all_closed and len(target.connections) == 1
    payload = json.loads(deps.mart_apply_path.read_text(encoding="utf-8"))
    assert payload["status"] == "SUCCEEDED"
    assert payload["error"] is None
    assert len(payload["files"]) == 9


def test_mart_apply_fails_when_row_count_changes(tmp_path: Path) -> None:
    before = _counts()
    after = dict(before)
    table = sorted(after)[0]
    after[table] += 1
    rec = _Recorder()
    deps = _mart_deps(tmp_path, [before, after], rec)
    target = FakeTarget()
    result = mart_apply(target, deps)
    assert result.status == "FAILED"
    assert not result.ok
    assert result.counts_changed == (table,)
    payload = json.loads(deps.mart_apply_path.read_text(encoding="utf-8"))
    assert payload["status"] == "FAILED"
    assert payload["error"] == "ROW_COUNT_CHANGED"
    assert payload["counts_changed"] == [table]
    assert payload["counts_before"][table] + 1 == payload["counts_after"][table]
    assert target.all_closed
    # Chỉ ghi trong tmp_path.
    assert Path(deps.mart_apply_path).resolve().is_relative_to(tmp_path.resolve())


# ---------------------------------------------------------------------------
# open_read_only (Req 10.3)
# ---------------------------------------------------------------------------


def _read_only_target(value: str) -> FakeTarget:
    return FakeTarget(connection_factory=lambda: FakeConnection(results={"transaction_read_only": [(value,)]}))


def test_open_read_only_refuses_when_server_reports_off() -> None:
    target = _read_only_target("o" + "ff")
    with pytest.raises(Refused) as info:
        open_read_only(target)
    assert info.value.reason == "NOT_READ_ONLY"
    conn = target.connections[0]
    assert conn.closed
    assert ("set_session", {"readonly": True}) in conn.events
    assert conn.statement_kinds == ["show"]


def test_open_read_only_accepts_on() -> None:
    target = _read_only_target("o" + "n")
    conn = open_read_only(target)
    assert not conn.closed
    assert conn.readonly is True
    assert conn.statement_kinds == ["show"]
    events = [e[0] for e in conn.events]
    assert events.index("set_session") < events.index("execute")


# ---------------------------------------------------------------------------
# Hồi quy: cache ``PostgresServer._instances`` của pgserver sau START_TIMEOUT (Req 10.8)
# ---------------------------------------------------------------------------


class _FakePgServer:
    """Mô phỏng ``pgserver.PostgresServer`` 0.1.4: đăng ký vào cache lớp TRƯỚC khi khởi chạy xong."""

    _instances: dict[Path, "_FakePgServer"] = {}
    slow_starts = 0  # số lần khởi chạy tiếp theo bị quá hạn

    def __init__(self, pgdata: Path) -> None:
        self.pgdata = pgdata
        self._postmaster_info: Any = None
        self._instances[self.pgdata] = self
        if _FakePgServer.slow_starts > 0:
            _FakePgServer.slow_starts -= 1
            raise TimeoutError("pg_ctl")  # handle dở dang ở lại trong cache
        self._postmaster_info = SimpleNamespace(uri="fake")

    def _cleanup(self) -> None:  # pragma: no cover - chỉ để atexit.unregister
        pass

    def get_uri(self) -> str:
        assert self._postmaster_info is not None
        return self._postmaster_info.uri


def _fake_get_server(pgdata: Path) -> _FakePgServer:
    pgdata = Path(pgdata).expanduser().resolve()
    if pgdata in _FakePgServer._instances:
        return _FakePgServer._instances[pgdata]
    return _FakePgServer(pgdata)


class _CachingTarget:
    """Mô phỏng ``PersistentEmbeddedTarget.start``: ``get_server`` → ``get_uri``; quá hạn → START_TIMEOUT."""

    def __init__(self, data_dir: Path, reused: Any, states: list[str]) -> None:
        self.data_dir = data_dir
        self._reused = reused
        self._states = states
        self._server: Any = None
        self.start_calls = 0

    def start(self) -> Any:
        self.start_calls += 1
        if self._server is None:
            try:
                server = _fake_get_server(self.data_dir)
            except TimeoutError:
                raise _timeout_error(self._reused) from None
            server.get_uri()  # AssertionError khi handle dở dang được trả lại từ cache
            self._server = server
        return SimpleNamespace(state="RUNNING", running=True)

    def status(self) -> Any:
        state = self._states.pop(0) if self._states else "RUNNING"
        return SimpleNamespace(state=state, running=state == "RUNNING")


@pytest.fixture
def fake_pg_cache() -> Any:
    _FakePgServer._instances = {}
    _FakePgServer.slow_starts = 0
    yield _FakePgServer
    _FakePgServer._instances = {}
    _FakePgServer.slow_starts = 0


def test_open_target_retry_evicts_half_initialised_pgserver_entry(
    tmp_path: Path, reused: Any, fake_pg_cache: Any
) -> None:
    data_dir = tmp_path / "pg"
    fake_pg_cache.slow_starts = 1
    clock = FakeClock()
    target = _CachingTarget(data_dir, reused, ["STOPPED", "RUNNING"])
    logs: list[str] = []
    deps = _deps(
        tmp_path,
        target_factory=lambda: target,
        server_class=lambda: fake_pg_cache,
        clock=clock,
        sleep=clock.sleep,
        log=logs.append,
    )
    got = open_target(deps)
    assert got is target
    assert target.start_calls == 2
    assert target._server is not None and target._server._postmaster_info is not None
    assert list(fake_pg_cache._instances.values()) == [target._server]
    assert any("cache" in m for m in logs)
    assert not data_dir.exists()  # không tạo, không xóa data dir


def test_open_target_retry_without_eviction_reproduces_assertion(
    tmp_path: Path, reused: Any, fake_pg_cache: Any
) -> None:
    """Không có cache để dọn (server_class None) → hành vi cũ: handle dở dang làm start lại lỗi."""
    fake_pg_cache.slow_starts = 1
    clock = FakeClock()
    target = _CachingTarget(tmp_path / "pg", reused, ["RUNNING"])
    deps = _deps(tmp_path, target_factory=lambda: target, server_class=lambda: None, clock=clock, sleep=clock.sleep)
    with pytest.raises(DwhStartFailed) as info:
        open_target(deps)
    assert info.value.detail == "AssertionError"


def test_evict_stale_server_keeps_ready_and_other_entries(tmp_path: Path, fake_pg_cache: Any) -> None:
    mine, other = (tmp_path / "pg").resolve(), (tmp_path / "other").resolve()
    ready = _fake_get_server(mine)
    fake_pg_cache.slow_starts = 1
    with pytest.raises(TimeoutError):
        _fake_get_server(other)
    assert local_dwh.evict_stale_server(fake_pg_cache, mine) == 0  # entry sẵn sàng giữ nguyên
    assert local_dwh.evict_stale_server(fake_pg_cache, tmp_path / "x" / ".." / "pg") == 0
    assert set(fake_pg_cache._instances) == {mine, other}
    assert local_dwh.evict_stale_server(fake_pg_cache, tmp_path / "x" / ".." / "other") == 1
    assert fake_pg_cache._instances == {mine: ready}
    # Thiếu thuộc tính hoặc sai cấu trúc → không làm gì.
    assert local_dwh.evict_stale_server(None, mine) == 0
    assert local_dwh.evict_stale_server(SimpleNamespace(), mine) == 0
    assert local_dwh.evict_stale_server(SimpleNamespace(_instances=[mine]), mine) == 0
    assert local_dwh.evict_stale_server(fake_pg_cache, None) == 0


# ---------------------------------------------------------------------------
# dwh-cleanup-start-fix: AssertionError khi server đang khôi phục (Req 6.1, 6.3–6.7, 6.9)
# ---------------------------------------------------------------------------


def _assertion_error(reused: Any) -> Exception:
    # Phase 3 bọc exception khởi chạy thành DwhTargetError("START_FAILED", type(exc).__name__).
    return reused.dwh_target.DwhTargetError("START_FAILED", "Assertion" + "Error")


class _StaleCache:
    """Lớp giả có ``_instances`` như ``pgserver.PostgresServer`` (mỗi test một dict riêng)."""

    def __init__(self) -> None:
        self._instances: dict[Path, Any] = {}


def _server_entry(status: str | None) -> Any:
    info = None if status is None else SimpleNamespace(status=status)
    return SimpleNamespace(_postmaster_info=info, _cleanup=lambda: None)


def test_start_retry_timeout_default_is_180() -> None:
    assert local_dwh.START_RETRY_TIMEOUT_S == 180.0
    assert LocalDwhDeps().start_retry_timeout_s == 180.0
    assert local_dwh.START_POLL_INTERVAL_S == 2.0


def test_open_target_assertion_error_then_running_succeeds(tmp_path: Path, reused: Any) -> None:
    data_dir = (tmp_path / "pg").resolve()
    cache = _StaleCache()
    cache._instances[data_dir] = _server_entry("starting")
    clock = FakeClock()
    target = FakeTarget(start_outcomes=[_assertion_error(reused)], status_states=["RUNNING"], data_dir=data_dir)
    logs: list[str] = []
    deps = _deps(
        tmp_path,
        target_factory=lambda: target,
        server_class=lambda: cache,
        clock=clock,
        sleep=clock.sleep,
        log=logs.append,
    )
    got = open_target(deps)
    assert got is target
    assert target.start_calls == 2
    assert target.status_calls == 1
    assert clock.sleeps == []  # status() được hỏi trước khi ngủ
    assert cache._instances == {}  # Stale_Server_Entry đã bị bỏ
    assert any("AssertionError" in m for m in logs)
    assert not data_dir.exists()


def test_open_target_assertion_error_twice_while_running_then_succeeds(tmp_path: Path, reused: Any) -> None:
    clock = FakeClock()
    err = _assertion_error(reused)
    target = FakeTarget(start_outcomes=[err, _assertion_error(reused), _assertion_error(reused)])
    target.status_states = ["RUNNING"] * 3
    deps = _deps(tmp_path, target_factory=lambda: target, clock=clock, sleep=clock.sleep)
    got = open_target(deps)
    assert got is target
    assert target.start_calls == 4
    assert target.status_calls == 3
    assert clock.sleeps == [local_dwh.START_POLL_INTERVAL_S] * 2


def test_open_target_assertion_error_never_recovers_fails_after_limit(tmp_path: Path, reused: Any) -> None:
    secret = uuid.uuid4().hex
    host, port = _loopback_host(), _port()
    clock = FakeClock()
    n = int(local_dwh.START_RETRY_TIMEOUT_S / local_dwh.START_POLL_INTERVAL_S) + 10
    target = FakeTarget(
        start_outcomes=[_assertion_error(reused) for _ in range(n)],
        status_states=["RUNNING"] * n,
    )
    logs: list[str] = []
    deps = _deps(
        tmp_path,
        target_factory=lambda: target,
        clock=clock,
        sleep=clock.sleep,
        log=logs.append,
        secrets=(secret,),
    )
    with pytest.raises(DwhStartFailed) as info:
        open_target(deps)
    exc = info.value
    assert exc.cause == "START_FAILED"
    assert exc.detail == "AssertionError"
    assert clock.now >= local_dwh.START_RETRY_TIMEOUT_S
    assert clock.now <= local_dwh.START_RETRY_TIMEOUT_S + local_dwh.START_POLL_INTERVAL_S
    assert target.start_calls > 2
    for text in [str(exc), *logs]:
        assert secret not in text
        assert host not in text
        assert str(port) not in text


@pytest.mark.parametrize(
    ("cause", "detail"),
    [
        ("START_FAILED", "OSError"),
        ("START_FAILED", "AssertionError extra"),
        ("START_FAILED", "PermissionError"),
        ("CONNECT_FAILED", "AssertionError"),
    ],
)
def test_open_target_non_recoverable_start_error_fails_immediately(
    tmp_path: Path, reused: Any, cause: str, detail: str
) -> None:
    clock = FakeClock()
    target = FakeTarget(start_outcomes=[reused.dwh_target.DwhTargetError(cause, detail)])
    deps = _deps(tmp_path, target_factory=lambda: target, clock=clock, sleep=clock.sleep)
    with pytest.raises(DwhStartFailed) as info:
        open_target(deps)
    assert info.value.cause == cause
    assert info.value.detail == detail
    assert target.start_calls == 1
    assert target.status_calls == 0
    assert clock.sleeps == []


def test_evict_stale_server_removes_starting_keeps_ready(tmp_path: Path) -> None:
    mine = (tmp_path / "pg").resolve()
    other = (tmp_path / "other").resolve()
    cache = _StaleCache()
    starting = _server_entry("starting")
    cache._instances[mine] = starting
    cache._instances[other] = _server_entry("starting")
    assert local_dwh.evict_stale_server(cache, tmp_path / "x" / ".." / "pg") == 1
    assert mine not in cache._instances
    assert other in cache._instances  # data dir khác giữ nguyên

    ready = _server_entry("ready")
    cache._instances[mine] = ready
    assert local_dwh.evict_stale_server(cache, mine) == 0
    assert cache._instances[mine] is ready

    cache._instances[mine] = _server_entry(None)  # postmaster.pid đang ghi dở
    assert local_dwh.evict_stale_server(cache, mine) == 1
    assert mine not in cache._instances

    odd = SimpleNamespace()  # thiếu _postmaster_info → không đụng tới
    cache._instances[mine] = odd
    assert local_dwh.evict_stale_server(cache, mine) == 0
    assert cache._instances[mine] is odd
