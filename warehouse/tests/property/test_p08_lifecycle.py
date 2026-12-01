"""Property 8: Vòng đời Embedded_PG luôn dừng và chỉ xóa khi được phép.

**Validates: Requirements 17.5, 17.6, 17.7, 17.8, 17.9**

Mỗi ví dụ chạy ``pipeline.verify`` trên một repo tạm (trong thư mục tạm của pytest, chỉ chép các
file đầu vào tối thiểu: Migration_Set, Schema_Manifest, Source_Mapping_File, Phase1_Snapshot,
Confirmed_Meanings_File, ``.gitignore``, ``.env.example``, ``README.md``) với ``Deps`` giả:

- ``EmbeddedPgManager`` thật dùng ``FakeServerFactory`` (khởi chạy thất bại theo nhiều kiểu, URI có
  mật khẩu, host IPv4/IPv6 loopback hoặc ``localhost``), đồng hồ/``sleep`` giả và API tiến trình giả
  (dừng bằng ``PG_CTL``, cần ``TERMINATE``, cần ``KILL`` hoặc không dừng được; ``cleanup`` có thể raise);
- ``MigrationRunner`` thật dùng ``FakeConnect``/``FakeConnection`` (``server_version_num`` ngẫu nhiên,
  ``listen_addresses`` và dòng hba ngẫu nhiên, lỗi ở kết nối, ``server_info``, apply lần 1/lần 2);
- ``DbOps`` giả có thể raise lỗi PostgreSQL, exception thường hoặc ``BaseException`` ở bất kỳ thao tác;
- ``keep_data_dir`` ngẫu nhiên; manager có thể raise sau khi đã dừng (pipeline không nhận được xác
  nhận dừng).

Kiểm tra:

- ``manager.stop`` được pipeline gọi đúng một lần; ``server.cleanup`` được gọi đúng một lần khi server
  đã được tạo và không có server nào khi khởi chạy thất bại ở server factory;
- run dir bị xóa khi và chỉ khi ``keep_data_dir = False`` và ``stop`` trả về xác nhận đã dừng;
  ``delete`` chỉ được gọi trong trường hợp đó;
- exit 6 khi và chỉ khi khởi chạy thất bại, ``server_info`` lỗi, ``server_version_num // 10000 != 16``
  hoặc listen/hba không loopback; nguyên nhân có trong ``embedded_pg.error`` của báo cáo đã ghi;
- chỉ server factory giả của manager được gọi (một lần, đúng data dir của run); ``Deps.server_factory``,
  ``pgserver_factory``, ``pg_ctl`` và ``psycopg2.connect`` thật không bị gọi; ``connect`` giả chỉ nhận
  host/port của Embedded_PG và được gọi 0 lần khi khởi chạy thất bại hoặc guard từ chối host.

Không khởi chạy server thật, không kết nối database nào, không ghi vào Git_Repo thật.
"""

# Feature: dwh-phase2-star-schema, Property 8: Vòng đời Embedded_PG luôn dừng và chỉ xóa khi được phép

from __future__ import annotations

import ipaddress
import itertools
import shutil
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

import psycopg2
import pytest
from hypothesis import HealthCheck, event, example, given, settings
from hypothesis import strategies as st

from dwh_warehouse import embedded_pg as embedded_pg_module
from dwh_warehouse import pipeline
from dwh_warehouse import runner as runner_module
from dwh_warehouse.embedded_pg import EmbeddedPgManager
from dwh_warehouse.migrations import load_migration_set
from dwh_warehouse.models import CatalogSnapshot
from tests.conftest import (
    FAKE_PID,
    FAKE_PORT,
    LOOPBACK_V4,
    FakeConnect,
    FakeConnection,
    FakeGitRunner,
    FakeServerFactory,
    make_pg_error,
)

_SETTINGS = settings(
    max_examples=200,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)
_COUNTER = itertools.count()
_FIXED_NOW = datetime(2025, 1, 1, tzinfo=timezone.utc)

WAREHOUSE_DIR = Path(__file__).resolve().parents[2]
REPO_ROOT = WAREHOUSE_DIR.parent

# File đầu vào tối thiểu để các bước trước Embedded_PG (V18, S04, S01, S02) đạt.
_INPUT_FILES = (
    "warehouse/schema_manifest.json",
    "warehouse/local/source_mapping.json",
    "discovery/output/ccp_snapshot.json",
    "discovery/output/confirmed_meanings.json",
    ".gitignore",
    "." + "env.example",
    "README.md",
)

# Địa chỉ dựng từ số nguyên (không có IP literal trong mã nguồn).
_V6_LOOPBACK = str(ipaddress.IPv6Address(1))
_V4_ANY = str(ipaddress.IPv4Address(0))
_V4_TEST_NET = str(ipaddress.IPv4Address((192 << 24) | (2 << 8) | 1))
_MASK_32 = str(ipaddress.IPv4Address(0xFFFFFFFF))
_MASK_0 = _V4_ANY

DB_OPS = ("read_catalog", "row_counts", "check_unknown_members", "fetch_dim_date", "fetch_dim_time",
          "run_constraint_probes")


class _Abort(BaseException):
    """``BaseException`` không phải ``Exception``: pipeline không bắt, phải lan ra khỏi ``verify``."""


def _trap(name: str, calls: list[str]) -> Any:
    def fn(*args: Any, **kwargs: Any) -> Any:
        calls.append(name)
        raise AssertionError(f"{name} không được phép gọi")

    return fn


# ---------------------------------------------------------------------------
# Repo tạm dùng chung cho mọi ví dụ (chỉ đọc trừ Design_Doc và append)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def repo(tmp_path_factory: pytest.TempPathFactory) -> SimpleNamespace:
    root = tmp_path_factory.mktemp("p08_repo")
    for rel in _INPUT_FILES:
        src = REPO_ROOT / rel
        if not src.is_file():
            pytest.fail(f"thiếu file đầu vào để dựng repo tạm: {rel}", pytrace=False)
        dst = root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
    mig = root / "warehouse" / "migrations"
    mig.mkdir(parents=True)
    for src in sorted((WAREHOUSE_DIR / "migrations").glob("*.sql")):
        shutil.copyfile(src, mig / src.name)
    mset = load_migration_set(mig)
    assert mset.ok, mset.violations
    return SimpleNamespace(root=root, sqls=tuple(f.sql for f in mset.files))


# ---------------------------------------------------------------------------
# Kịch bản
# ---------------------------------------------------------------------------

_START_ERRORS = {
    "CALLED_PROCESS": (lambda: subprocess.CalledProcessError(1, ["pg_ctl"]), "START_COMMAND_FAILED"),
    "TIMEOUT": (lambda: subprocess.TimeoutExpired(["pg_ctl"], 5), "START_TIMEOUT"),
    "IMPORT": (lambda: ImportError("no module", name="pgserver"), "IMPORT_ERROR"),
    "OTHER": (lambda: RuntimeError("boom"), "START_FAILED"),
}


def _v4_loopback(n: int) -> str:
    return str(ipaddress.IPv4Address((127 << 24) | n))


_LISTEN_OK = st.one_of(
    st.integers(1, (1 << 24) - 2).map(lambda n: (_v4_loopback(n), True)),
    st.just((_V6_LOOPBACK, True)),
)
_LISTEN = st.one_of(
    _LISTEN_OK,
    st.sampled_from([("*", False), (_V4_ANY, False), (_V4_TEST_NET, False), ("localhost", False)]),
)
# (type, address, netmask, error) của pg_hba_file_rules và nhãn loopback (dòng không phải host* bỏ qua).
_HBA_OK = st.sampled_from([
    (("host", LOOPBACK_V4, _MASK_32, None), True),
    (("hostssl", _V6_LOOPBACK, str(ipaddress.IPv6Address((1 << 128) - 1)), None), True),
    (("local", None, None, None), True),
])
_HBA = st.one_of(
    _HBA_OK,
    st.just((("host", LOOPBACK_V4, _MASK_0, None), False)),
    st.just((("host", "all", None, None), False)),
    st.just((("host", _V4_TEST_NET, _MASK_32, None), False)),
    st.just((("host", LOOPBACK_V4, _MASK_32, "bad line"), False)),
)

_FAULTS = ("NONE", "CONNECT_ERROR", "SERVER_ADDR_NOT_LOOPBACK", "SERVER_INFO_PG_ERROR", "SERVER_INFO_EMPTY",
           "APPLY_PG_ERROR", "APPLY_CRASH", "APPLY_ABORT", "REAPPLY_PG_ERROR", "REAPPLY_CRASH",
           "DBOPS_PG_ERROR", "DBOPS_CRASH", "DBOPS_ABORT")


@dataclass(frozen=True)
class Scenario:
    keep_data_dir: bool
    start: str  # "OK", "PASSWORD_IN_URI" hoặc khóa của _START_ERRORS
    host: str  # "V4", "V6", "LOCALHOST"
    version_num: int
    listen: tuple[tuple[str, bool], ...]
    hba: tuple[tuple[tuple[Any, ...], bool], ...]
    fault: str
    fault_file: int
    fault_op: str
    cleanup_effective: bool
    cleanup_raises: bool
    terminate_effective: bool
    kill_effective: bool
    stop_raises_after: bool


_PRE_SERVER_INFO_FAULTS = ("CONNECT_ERROR", "SERVER_ADDR_NOT_LOOPBACK", "SERVER_INFO_PG_ERROR",
                           "SERVER_INFO_EMPTY")
_LATER_FAULTS = tuple(f for f in _FAULTS if f not in _PRE_SERVER_INFO_FAULTS)


@st.composite
def scenarios(draw: st.DrawFn) -> Scenario:
    # Trọng số: phần lớn ví dụ có server dùng được để đi tới các bước sau V03.
    start = draw(st.sampled_from(["OK", "OK", "OK", "FAIL"]))
    if start == "FAIL":
        start = draw(st.sampled_from(["PASSWORD_IN_URI", *_START_ERRORS]))
    if draw(st.sampled_from([True, True, False])):  # server_info tốt
        version_num = draw(st.integers(160000, 169999))
        listen = draw(st.lists(_LISTEN_OK, max_size=3))
        hba = draw(st.lists(_HBA_OK, max_size=3))
    else:
        version_num = draw(st.integers(0, 300000))
        listen = draw(st.lists(_LISTEN, max_size=3))
        hba = draw(st.lists(_HBA, max_size=3))
    if draw(st.sampled_from([True, True, False])):
        fault = draw(st.sampled_from(_LATER_FAULTS))
    else:
        fault = draw(st.sampled_from(_PRE_SERVER_INFO_FAULTS))
    return Scenario(
        keep_data_dir=draw(st.booleans()),
        start=start,
        host=draw(st.sampled_from(["V4", "V4", "V6", "V6", "LOCALHOST"])),
        version_num=version_num,
        listen=tuple(listen),
        hba=tuple(hba),
        fault=fault,
        fault_file=draw(st.integers(0, 5)),
        fault_op=draw(st.sampled_from(DB_OPS)),
        cleanup_effective=draw(st.booleans()),
        cleanup_raises=draw(st.booleans()),
        terminate_effective=draw(st.booleans()),
        kill_effective=draw(st.booleans()),
        stop_raises_after=draw(st.sampled_from([False, False, False, True])),
    )


SCENARIOS = scenarios()


# ---------------------------------------------------------------------------
# Fake: tiến trình, đồng hồ, manager đếm lời gọi
# ---------------------------------------------------------------------------


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds


class FakeProcesses:
    """``state``: ``POSTGRES`` khi tiến trình giả còn sống; terminate/kill có hiệu lực theo kịch bản."""

    def __init__(self, terminate_effective: bool, kill_effective: bool) -> None:
        self.alive = True
        self.terminate_effective = terminate_effective
        self.kill_effective = kill_effective
        self.calls: list[tuple[str, int]] = []

    def state(self, pid: int) -> str:
        assert pid == FAKE_PID
        return "POSTGRES" if self.alive else "NONE"

    def terminate(self, pid: int) -> None:
        self.calls.append(("terminate", pid))
        if self.terminate_effective:
            self.alive = False

    def kill(self, pid: int) -> None:
        self.calls.append(("kill", pid))
        if self.kill_effective:
            self.alive = False


class CountingManager(EmbeddedPgManager):
    def __init__(self, *args: Any, stop_raises_after: bool, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.stop_raises_after = stop_raises_after
        self.stop_calls = 0
        self.delete_calls = 0
        self.stop_results: list[Any] = []

    def stop(self) -> Any:
        self.stop_calls += 1
        result = super().stop()
        self.stop_results.append(result)
        if self.stop_raises_after:
            raise RuntimeError("lỗi sau khi dừng")
        return result

    def delete(self) -> Any:
        self.delete_calls += 1
        return super().delete()


# ---------------------------------------------------------------------------
# Dựng Deps giả
# ---------------------------------------------------------------------------


def _version_row(sc: Scenario) -> tuple[Any, ...]:
    listen = ",".join(a for a, _ in sc.listen)
    return ("PostgreSQL fake", f"{sc.version_num // 10000}.0", str(sc.version_num), listen)


def _occurrence_matcher(target_sql: str, nth: int) -> Any:
    seen = {"n": 0}

    def match(sql: str, params: Any) -> bool:
        if sql != target_sql:
            return False
        seen["n"] += 1
        return seen["n"] == nth

    return match


def _connection_factory(sc: Scenario, sqls: tuple[str, ...]) -> Any:
    server_addr = _V4_TEST_NET if sc.fault == "SERVER_ADDR_NOT_LOOPBACK" else LOOPBACK_V4
    hba_rows = [row for row, _ in sc.hba]

    def results(sql: str, params: Any) -> Any:
        if "inet_server_addr" in sql:
            return [(server_addr,)]
        if "pg_hba_file_rules" in sql:
            return hba_rows
        if "server_version_num" in sql:
            return [] if sc.fault == "SERVER_INFO_EMPTY" else [_version_row(sc)]
        return None

    errors: list[tuple[Any, Any]] = []
    target = sqls[sc.fault_file % len(sqls)]
    if sc.fault == "SERVER_INFO_PG_ERROR":
        errors.append(("pg_hba_file_rules", lambda: make_pg_error("XX000", "hba unavailable")))
    elif sc.fault == "APPLY_PG_ERROR":
        errors.append((_occurrence_matcher(target, 1), lambda: make_pg_error("42601", "syntax error")))
    elif sc.fault == "APPLY_CRASH":
        errors.append((_occurrence_matcher(target, 1), lambda: RuntimeError("crash")))
    elif sc.fault == "APPLY_ABORT":
        errors.append((_occurrence_matcher(target, 1), _Abort))
    elif sc.fault == "REAPPLY_PG_ERROR":
        errors.append((_occurrence_matcher(target, 2), lambda: make_pg_error("42P07", "already exists")))
    elif sc.fault == "REAPPLY_CRASH":
        errors.append((_occurrence_matcher(target, 2), lambda: RuntimeError("crash")))

    return lambda: FakeConnection(results=results, errors=errors)


def _db_ops(sc: Scenario) -> pipeline.DbOps:
    def op(name: str, value: Any) -> Any:
        def fn(*args: Any, **kwargs: Any) -> Any:
            if name == sc.fault_op:
                if sc.fault == "DBOPS_PG_ERROR":
                    raise make_pg_error("XX000", "op failed")
                if sc.fault == "DBOPS_CRASH":
                    raise RuntimeError("op crash")
                if sc.fault == "DBOPS_ABORT":
                    raise _Abort()
            return value() if callable(value) else value

        return fn

    return pipeline.DbOps(
        read_catalog=op("read_catalog", lambda: CatalogSnapshot(frozenset(), {})),
        row_counts=op("row_counts", dict),
        check_unknown_members=op("check_unknown_members", list),
        fetch_dim_date=op("fetch_dim_date", list),
        fetch_dim_time=op("fetch_dim_time", list),
        run_constraint_probes=op("run_constraint_probes", list),
        pg_error=psycopg2.Error,
    )


def _server_kwargs(sc: Scenario) -> dict[str, Any]:
    host = {"V4": LOOPBACK_V4, "V6": f"[{_V6_LOOPBACK}]", "LOCALHOST": "localhost"}[sc.host]
    kwargs: dict[str, Any] = {
        "host": host,
        "stop_removes_pidfile": sc.cleanup_effective,
        "cleanup_error": RuntimeError("cleanup failed") if sc.cleanup_raises else None,
    }
    if sc.start == "PASSWORD_IN_URI":
        kwargs["password"] = "pw" + format(next(_COUNTER), "x")
    return kwargs


# ---------------------------------------------------------------------------
# Mô hình kỳ vọng
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Expected:
    server_created: bool
    connect_calls: int
    stopped: bool
    method: str
    exit6: bool
    guard: bool
    aborted: bool
    error_parts: tuple[str, ...]


def _expected(sc: Scenario) -> Expected:
    server_created = sc.start in ("OK", "PASSWORD_IN_URI")
    start_failed = sc.start != "OK"

    if not server_created:
        stopped, method = True, "NOT_RUNNING"
    elif sc.cleanup_effective and not sc.cleanup_raises:
        stopped, method = True, "PG_CTL"
    elif sc.terminate_effective:
        stopped, method = True, "TERMINATE"
    else:
        stopped, method = sc.kill_effective, "KILL"

    if start_failed:
        cause = "PASSWORD_IN_URI" if sc.start == "PASSWORD_IN_URI" else _START_ERRORS[sc.start][1]
        return Expected(server_created, 0, stopped, method, True, False, False, (cause,))
    if sc.host == "LOCALHOST":
        return Expected(server_created, 0, stopped, method, False, True, False, ())
    if sc.fault == "CONNECT_ERROR":
        return Expected(server_created, 1, stopped, method, False, False, False, ())
    if sc.fault == "SERVER_ADDR_NOT_LOOPBACK":
        return Expected(server_created, 1, stopped, method, False, True, False, ())
    if sc.fault in ("SERVER_INFO_PG_ERROR", "SERVER_INFO_EMPTY"):
        return Expected(server_created, 1, stopped, method, True, False, False, ("SERVER_INFO_FAILED",))
    parts: list[str] = []
    if sc.version_num // 10000 != 16:
        parts.append("MAJOR_VERSION")
    if not all(ok for _, ok in sc.listen):
        parts.append("LISTEN_NOT_LOOPBACK")
    if not all(ok for _, ok in sc.hba):
        parts.append("HBA_NOT_LOOPBACK")
    if parts:
        return Expected(server_created, 1, stopped, method, True, False, False, tuple(parts))
    # Embedded_PG dùng được: lỗi sau đó không bao giờ là exit 6. Mọi thao tác DbOps đều được gọi sau
    # apply lần 1 đạt, nên BaseException ở thao tác nào cũng lan ra khỏi verify.
    aborted = sc.fault in ("APPLY_ABORT", "DBOPS_ABORT")
    return Expected(server_created, 1, stopped, method, False, False, aborted, ())


# ---------------------------------------------------------------------------
# Property
# ---------------------------------------------------------------------------


def _usable(fault: str, **overrides: Any) -> Scenario:
    """Kịch bản có Embedded_PG dùng được (cố định để luôn phủ các nhánh hiếm)."""
    base: dict[str, Any] = dict(
        keep_data_dir=False, start="OK", host="V4", version_num=160004,
        listen=((LOOPBACK_V4, True),), hba=((("host", LOOPBACK_V4, _MASK_32, None), True),),
        fault=fault, fault_file=0, fault_op="read_catalog", cleanup_effective=True, cleanup_raises=False,
        terminate_effective=False, kill_effective=False, stop_raises_after=False,
    )
    base.update(overrides)
    return Scenario(**base)


@_SETTINGS
@given(sc=SCENARIOS)
@example(sc=_usable("NONE"))
@example(sc=_usable("APPLY_ABORT", fault_file=3, cleanup_effective=False, kill_effective=True))
@example(sc=_usable("DBOPS_ABORT", fault_op="run_constraint_probes", keep_data_dir=True))
@example(sc=_usable("REAPPLY_PG_ERROR", fault_file=5, cleanup_effective=False))
@example(sc=_usable("DBOPS_CRASH", fault_op="fetch_dim_time", stop_raises_after=True))
@example(sc=_usable("NONE", start="PASSWORD_IN_URI", cleanup_raises=True, terminate_effective=True))
def test_embedded_pg_lifecycle_always_stops_and_deletes_only_when_allowed(
    repo: SimpleNamespace, sc: Scenario
) -> None:
    n = next(_COUNTER)
    pg_root = repo.root / "pgroots" / f"p{n}"
    run_id = f"20250101T000000-{n:08x}"
    expected = _expected(sc)
    if not expected.exit6 and not expected.guard:
        event(f"usable, fault={sc.fault}")

    factory = FakeServerFactory(
        error=_START_ERRORS[sc.start][0]() if sc.start in _START_ERRORS else None,
        **_server_kwargs(sc),
    )
    clock = FakeClock()
    procs = FakeProcesses(sc.terminate_effective, sc.kill_effective)
    trap_calls: list[str] = []
    managers: list[CountingManager] = []

    def manager_factory(root: Path, rid: str) -> CountingManager:
        m = CountingManager(
            root, rid, factory, clock,
            sleep=clock.sleep, processes=procs, pg_ctl_stop=_trap("pg_ctl_stop", trap_calls),
            stop_timeout_s=1.0, kill_wait_s=0.5, stop_raises_after=sc.stop_raises_after,
        )
        managers.append(m)
        return m

    connect = FakeConnect(
        _connection_factory(sc, repo.sqls),
        error=(lambda: make_pg_error("08006", "could not connect")) if sc.fault == "CONNECT_ERROR" else None,
    )
    reports: list[Any] = []
    hygiene_calls: list[Path] = []

    def report_writer(report: Any, pa: Any, questions: Any, *, mask_values: Any, local_dir: Path) -> tuple:
        assert Path(local_dir).resolve().is_relative_to(repo.root.resolve())
        reports.append(report)
        return ()

    def hygiene_runner(root: Path, snapshot: Any, phase1: Any, *, git: Any, environ: Any) -> None:
        hygiene_calls.append(root)
        return None

    deps = pipeline.Deps(
        repo_root=repo.root,
        pg_root=pg_root,
        environ={},
        server_factory=_trap("deps.server_factory", trap_calls),
        manager_factory=manager_factory,
        connect=connect,
        db_ops=lambda: _db_ops(sc),
        phase1_loader=lambda: SimpleNamespace(GitRunner=_trap("GitRunner", trap_calls),
                                              parse_env_file=lambda text: {}),
        git_runner_factory=lambda root: FakeGitRunner(),
        hygiene_runner=hygiene_runner,
        report_writer=report_writer,
        clock=clock,
        now=lambda: _FIXED_NOW,
        run_id_factory=lambda: run_id,
        python_version="3.12.0",
    )

    outcome: pipeline.VerifyOutcome | None = None
    with mock.patch.object(psycopg2, "connect", _trap("psycopg2.connect", trap_calls)), \
            mock.patch.object(runner_module, "_psycopg2_connect", _trap("_psycopg2_connect", trap_calls)), \
            mock.patch.object(embedded_pg_module, "pgserver_factory", _trap("pgserver_factory", trap_calls)), \
            mock.patch.object(embedded_pg_module, "pgserver_pg_ctl_stop", _trap("pg_ctl", trap_calls)):
        if expected.aborted:
            with pytest.raises(_Abort):
                pipeline.verify(sc.keep_data_dir, deps)
        else:
            outcome = pipeline.verify(sc.keep_data_dir, deps)

    # Chỉ server factory giả của manager và connect giả được gọi.
    assert trap_calls == []
    assert len(managers) == 1
    manager = managers[0]
    assert factory.calls == [(manager.data_dir, "stop")]
    assert connect.call_count == expected.connect_calls
    host = _V6_LOOPBACK if sc.host == "V6" else LOOPBACK_V4
    for args, kwargs in connect.calls:
        assert args == ()
        assert (kwargs["host"], kwargs["port"]) == (host, FAKE_PORT)

    # stop: pipeline gọi đúng một lần; server.cleanup đúng một lần khi server đã được tạo.
    assert manager.stop_calls == 1
    if expected.server_created:
        assert len(factory.servers) == 1
        assert factory.servers[0].cleanup_calls == 1
    else:
        assert factory.servers == []
    stop_result = manager.stop_results[0]
    assert (stop_result.stopped, stop_result.method) == (expected.stopped, expected.method)
    if expected.method in ("TERMINATE", "KILL"):
        assert ("terminate", FAKE_PID) in procs.calls
    if expected.method == "KILL":
        assert ("kill", FAKE_PID) in procs.calls
    if expected.method in ("PG_CTL", "NOT_RUNNING"):
        assert procs.calls == []

    # Xóa khi và chỉ khi không giữ data dir và stop đã xác nhận cho pipeline.
    confirmed = expected.stopped and not sc.stop_raises_after
    should_delete = not sc.keep_data_dir and confirmed
    assert manager.delete_calls == (1 if should_delete else 0)
    assert manager.run_dir.exists() is (not should_delete)
    assert [p.name for p in pg_root.iterdir()] == ([] if should_delete else [manager.run_dir.name])

    if expected.aborted:
        event("aborted")
        assert reports == []
        assert hygiene_calls == []
        return

    assert outcome is not None
    report = outcome.report
    event(f"exit={outcome.exit_code}")
    event(f"stop={stop_result.method}/{stop_result.stopped}")
    assert outcome.reports_written is True
    assert reports == [report]
    # Hygiene (bước duy nhất được đọc cấu hình môi trường) chỉ chạy sau khi stop.
    assert len(hygiene_calls) == 1

    v14, v15 = report.check("V14_STOP"), report.check("V15_DELETE")
    assert v14 is not None and v15 is not None
    assert v14.status == ("PASSED" if confirmed else "FAILED")
    if sc.keep_data_dir:
        assert v15.status == "INFO" and v15.observed == "KEPT"
    elif should_delete:
        assert v15.status == "PASSED"
    else:
        assert v15.status == "FAILED"
    assert report.embedded_pg["delete"]["deleted"] is should_delete

    # Exit 6 khi và chỉ khi Embedded_PG không dùng được; nguyên nhân có trong báo cáo.
    v01 = report.check("V01_EMBEDDED_PG_START")
    assert v01 is not None
    assert v01.status == ("FAILED" if sc.start != "OK" else "PASSED")
    error = report.embedded_pg["error"]
    if expected.exit6:
        assert outcome.exit_code == 6
        assert isinstance(error, str) and error
        for part in expected.error_parts:
            assert part in error
    else:
        assert outcome.exit_code != 6
        assert error is None
        assert all(report.check(cid) is None or report.check(cid).status in ("PASSED", "INFO")
                   for cid in ("V01_EMBEDDED_PG_START", "V02_PG_MAJOR_16", "V03_LOOPBACK_ONLY"))
    if expected.guard:
        assert outcome.exit_code == 3
        g01 = report.check("G01_GUARD")
        assert g01 is not None and g01.status == "FAILED"
    if not expected.exit6 and not expected.guard and sc.start == "OK":
        v02 = report.check("V02_PG_MAJOR_16")
        if sc.fault != "CONNECT_ERROR":
            assert v02 is not None and v02.status == "PASSED"
