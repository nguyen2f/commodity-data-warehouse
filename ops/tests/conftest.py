"""Cấu hình pytest dùng chung, fixture Throwaway_PG và các fake cho Ops_Tool (Phase 5).

- Thêm thư mục ``ops/`` vào đầu ``sys.path`` để import ``dwh_ops``; đặt
  ``sys.dont_write_bytecode = True`` để không sinh ``__pycache__`` (kể cả trong ``discovery/``,
  ``warehouse/``, ``etl/``, ``analytics/`` khi import module Phase 1–4).
- Marker ``embedded_pg`` (khởi chạy Embedded_PG thật; không khởi chạy được thì test fail, không
  skip) và ``git`` (gọi git thật, chỉ trên repo tạm trong ``tmp_path``).
- ``throwaway_pg`` (scope module): ``PersistentEmbeddedTarget`` của Phase 3 trên thư mục tạm
  ``<tmp>/p5pg*/pg``; xử lý ``START_TIMEOUT`` bằng cách hỏi ``status()`` tới 60 giây, bỏ handle
  pgserver dở dang khỏi ``PostgresServer._instances`` (``evict_stale_server`` của Phase 4) rồi
  ``start()`` lại; dừng server khi teardown. Không bao giờ trỏ tới Persistent_DWH.
- ``FakeRunner``: AttemptRunner giả ``(step, attempt_no) -> AttemptResult`` theo kịch bản mã thoát
  hoặc timeout của từng Step.
- ``FakeClock`` / ``FakeSleep``: đồng hồ giả (đơn điệu và ``datetime`` UTC) và ``sleep`` giả ghi giá
  trị, không chờ thật.
- ``FakeConnection`` / ``FakeCursor``: thay connection psycopg2; ghi lại câu lệnh, ``set_session``,
  commit, rollback, close theo thứ tự; trả dòng và raise lỗi theo kịch bản.
- ``FakeTarget``: thay ``PersistentEmbeddedTarget`` (``start``/``status``/``stop``/``connect``).
- ``FakeGitRunner``: thay ``subprocess.run`` cho ``GitRunner`` của Phase 1.
- ``FakeProcesses`` / ``FakeProcess``: thay module ``psutil`` (``Process``, ``wait_procs``,
  ``pid_exists``, ``NoSuchProcess``) cho ``terminate_tree`` và kiểm tra Run_Lock.

Chỉ sửa file này ở task 1.1; generator Hypothesis dùng chung đặt ở
``tests/property/strategies_p5.py``. File không chứa host, IP, user, mật khẩu, tên schema nguồn hay
connection string thật.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

sys.dont_write_bytecode = True

OPS_DIR = Path(__file__).resolve().parent.parent
if str(OPS_DIR) not in sys.path:
    sys.path.insert(0, str(OPS_DIR))

from dwh_ops.models import AttemptResult  # noqa: E402 - cần ops/ trên sys.path trước

REPO_ROOT = OPS_DIR.parent

START_RETRY_TIMEOUT_S = 60.0
START_POLL_INTERVAL_S = 2.0

# Kết quả Attempt "bị timeout" trong kịch bản của FakeRunner (``None`` cũng có nghĩa này).
TIMEOUT = "TIMEOUT"


# ---------------------------------------------------------------------------
# Markers
# ---------------------------------------------------------------------------


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "embedded_pg: khởi chạy Embedded_PG thật (pgserver); không khởi chạy được thì test fail, không skip",
    )
    config.addinivalue_line(
        "markers",
        "git: gọi git thật trên repo tạm trong tmp_path; không chạm Git_Repo thật",
    )


# ---------------------------------------------------------------------------
# Tiện ích
# ---------------------------------------------------------------------------


def _raise(exc: Any) -> None:
    if isinstance(exc, BaseException):
        raise exc
    if isinstance(exc, type) and issubclass(exc, BaseException):
        raise exc()
    if callable(exc):
        raise exc()
    raise TypeError(f"không phải exception: {exc!r}")


def _quote_param(value: Any) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    return "'" + str(value).replace("'", "''") + "'"


def render_sql(query: Any) -> str:
    """Chuyển ``str``/``bytes``/``psycopg2.sql.Composable`` thành văn bản (không cần connection thật).

    ``Identifier`` được trích dẫn bằng ``"..."`` như PostgreSQL; ``Literal`` được trích dẫn đơn giản.
    """
    if isinstance(query, str):
        return query
    if isinstance(query, (bytes, bytearray)):
        return bytes(query).decode("utf-8")
    try:
        from psycopg2 import sql as pgsql
    except ImportError:  # pragma: no cover - lệnh test luôn có psycopg2-binary
        return str(query)
    if isinstance(query, pgsql.Composed):
        return "".join(render_sql(part) for part in query.seq)
    if isinstance(query, pgsql.Identifier):
        return ".".join('"' + s.replace('"', '""') + '"' for s in query.strings)
    if isinstance(query, pgsql.SQL):
        return query.string
    if isinstance(query, pgsql.Literal):
        return _quote_param(query.wrapped)
    if isinstance(query, pgsql.Placeholder):
        return "%s" if query.name is None else f"%({query.name})s"
    return str(query)


def first_keyword(sql: str) -> str:
    """Từ khóa đầu tiên (chữ thường) của câu lệnh, bỏ khoảng trắng, ``(`` và comment ``--`` đầu dòng."""
    for line in sql.splitlines():
        stripped = line.strip().lstrip("(").strip()
        if not stripped or stripped.startswith("--"):
            continue
        return stripped.split(None, 1)[0].rstrip(";").lower()
    return ""


def _matches(matcher: Any, sql: str, params: Any) -> bool:
    if isinstance(matcher, str):
        return matcher in sql
    return bool(matcher(sql, params))


# ---------------------------------------------------------------------------
# FakeConnection / FakeCursor
# ---------------------------------------------------------------------------


class FakeCursor:
    """Cursor giả: chuyển ``execute`` cho connection, trả dòng do connection cấu hình."""

    def __init__(self, connection: FakeConnection, name: str | None = None, **kwargs: Any) -> None:
        self.connection = connection
        self.name = name
        self.kwargs = dict(kwargs)
        self.itersize = 2000
        self.closed = False
        self.description: Any = None
        self.rowcount = -1
        self._rows: list[Any] = []
        self._pos = 0

    def execute(self, query: Any, vars: Any = None) -> None:
        if self.closed:
            raise RuntimeError("FakeCursor: cursor đã đóng")
        rows, description = self.connection._on_execute(render_sql(query), vars)
        self._rows = list(rows)
        self._pos = 0
        self.description = description
        self.rowcount = len(self._rows)

    def fetchone(self) -> Any:
        if self._pos >= len(self._rows):
            return None
        row = self._rows[self._pos]
        self._pos += 1
        return row

    def fetchmany(self, size: int | None = None) -> list[Any]:
        n = self.itersize if size is None else size
        out = self._rows[self._pos:self._pos + n]
        self._pos += len(out)
        return out

    def fetchall(self) -> list[Any]:
        out = self._rows[self._pos:]
        self._pos = len(self._rows)
        return out

    def __iter__(self) -> Iterator[Any]:
        while self._pos < len(self._rows):
            row = self._rows[self._pos]
            self._pos += 1
            yield row

    def close(self) -> None:
        self.closed = True

    def __enter__(self) -> FakeCursor:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


class FakeConnection:
    """Connection giả có API dùng tới của connection ``psycopg2``.

    ``events`` ghi theo thứ tự: ``("autocommit", v)``, ``("set_session", kwargs)``,
    ``("execute", sql, params)``, ``("commit",)``, ``("rollback",)``, ``("close",)``. Câu lệnh lỗi vẫn
    được ghi trước khi raise.

    ``results``: mapping ``chuỗi con -> rows`` (khớp mục đầu tiên theo thứ tự khai báo), hoặc callable
    ``(sql, params) -> rows | None``. Giá trị callable trong mapping được gọi ``(sql, params)``.
    ``errors``: dãy ``(matcher, exception)``; ``matcher`` là chuỗi con hoặc callable
    ``(sql, params) -> bool``; mục khớp đầu tiên được raise.
    ``description``: giá trị ``cursor.description`` (mặc định ``None``), hoặc mapping
    ``chuỗi con -> description``.
    """

    def __init__(
        self,
        results: Mapping[str, Any] | Callable[[str, Any], Any] | None = None,
        errors: Sequence[tuple[Any, Any]] = (),
        *,
        commit_error: Any = None,
        description: Any = None,
    ) -> None:
        self.results = results if results is not None else {}
        self.errors = list(errors)
        self.commit_error = commit_error
        self.description = description
        self.events: list[tuple[Any, ...]] = []
        self.cursors: list[FakeCursor] = []
        self.closed = False
        self.readonly: bool | None = None
        self._autocommit = False

    # -- psycopg2 API ------------------------------------------------------

    @property
    def autocommit(self) -> bool:
        return self._autocommit

    @autocommit.setter
    def autocommit(self, value: bool) -> None:
        self._autocommit = bool(value)
        self.events.append(("autocommit", self._autocommit))

    def set_session(self, **kwargs: Any) -> None:
        self.events.append(("set_session", dict(kwargs)))
        if "readonly" in kwargs:
            self.readonly = kwargs["readonly"]
        if "autocommit" in kwargs:
            self._autocommit = bool(kwargs["autocommit"])

    def cursor(self, name: str | None = None, **kwargs: Any) -> FakeCursor:
        if self.closed:
            raise RuntimeError("FakeConnection: connection đã đóng")
        cur = FakeCursor(self, name=name, **kwargs)
        self.cursors.append(cur)
        return cur

    def commit(self) -> None:
        self.events.append(("commit",))
        if self.commit_error is not None:
            _raise(self.commit_error)

    def rollback(self) -> None:
        self.events.append(("rollback",))

    def close(self) -> None:
        self.closed = True
        self.events.append(("close",))

    def __enter__(self) -> FakeConnection:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        # Giống psycopg2: thoát khối with commit hoặc rollback, không đóng connection.
        if exc_type is None:
            self.commit()
        else:
            self.rollback()

    # -- nội bộ ------------------------------------------------------------

    def _description_for(self, sql: str) -> Any:
        if isinstance(self.description, Mapping):
            for key, value in self.description.items():
                if key in sql:
                    return value
            return None
        return self.description

    def _on_execute(self, sql: str, params: Any) -> tuple[list[Any], Any]:
        if self.closed:
            raise RuntimeError("FakeConnection: connection đã đóng")
        self.events.append(("execute", sql, params))
        for matcher, exc in self.errors:
            if _matches(matcher, sql, params):
                _raise(exc)
        rows: Any = None
        if callable(self.results):
            rows = self.results(sql, params)
        else:
            for key, value in self.results.items():
                if key in sql:
                    rows = value(sql, params) if callable(value) else value
                    break
        return (list(rows) if rows is not None else []), self._description_for(sql)

    # -- tiện ích cho test -------------------------------------------------

    @property
    def executed(self) -> list[str]:
        return [e[1] for e in self.events if e[0] == "execute"]

    @property
    def executed_with_params(self) -> list[tuple[str, Any]]:
        return [(e[1], e[2]) for e in self.events if e[0] == "execute"]

    @property
    def statement_kinds(self) -> list[str]:
        """Từ khóa đầu (chữ thường) của mọi câu lệnh đã chạy, ví dụ ``select``, ``show``, ``with``."""
        return [first_keyword(sql) for sql in self.executed]

    @property
    def commit_count(self) -> int:
        return sum(1 for e in self.events if e[0] == "commit")

    @property
    def rollback_count(self) -> int:
        return sum(1 for e in self.events if e[0] == "rollback")


# ---------------------------------------------------------------------------
# FakeTarget (thay PersistentEmbeddedTarget)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FakeTargetStatus:
    """Cùng thuộc tính dùng tới của ``etl_pipeline.dwh_target.TargetStatus``."""

    state: str
    server_version: str | None = None
    reused: bool = False
    kind: str = "EMBEDDED"

    @property
    def running(self) -> bool:
        return self.state == "RUNNING"


@dataclass(frozen=True)
class FakeStopResult:
    stopped: bool
    method: str
    elapsed_s: float = 0.0
    error: str | None = None


class FakeTarget:
    """DWH_Target giả.

    ``start_outcomes``: dãy kết quả cho các lần ``start`` lần lượt; mỗi phần tử là ``None`` (thành
    công) hoặc exception (raise). Hết dãy thì ``start`` thành công. ``status_states``: dãy trạng thái
    trả cho các lần ``status`` lần lượt (``RUNNING``, ``STOPPED``...); hết dãy thì trả theo
    ``running``. ``status_error`` raise ở mọi lần ``status``. ``connect`` trả ``FakeConnection`` từ
    ``connection_factory``; ``connect_error`` raise.
    """

    kind = "EMBEDDED"

    def __init__(
        self,
        connection_factory: Callable[[], FakeConnection] | None = None,
        *,
        server_version: str = "16.2",
        start_outcomes: Sequence[Any] = (),
        status_states: Sequence[str] = (),
        status_error: Any = None,
        connect_error: Any = None,
        data_dir: Path | None = None,
    ) -> None:
        self.connection_factory = connection_factory or FakeConnection
        self.server_version = server_version
        self.start_outcomes = list(start_outcomes)
        self.status_states = list(status_states)
        self.status_error = status_error
        self.connect_error = connect_error
        self.data_dir = data_dir
        self.running = False
        self.start_calls = 0
        self.status_calls = 0
        self.stop_calls = 0
        self.connect_names: list[str] = []
        self.connections: list[FakeConnection] = []

    def start(self) -> FakeTargetStatus:
        self.start_calls += 1
        outcome = self.start_outcomes.pop(0) if self.start_outcomes else None
        if outcome is not None:
            _raise(outcome)
        reused = self.running
        self.running = True
        return FakeTargetStatus("RUNNING", self.server_version, reused=reused)

    def status(self) -> FakeTargetStatus:
        self.status_calls += 1
        if self.status_error is not None:
            _raise(self.status_error)
        if self.status_states:
            state = self.status_states.pop(0)
        else:
            state = "RUNNING" if self.running else "STOPPED"
        return FakeTargetStatus(state, self.server_version if state == "RUNNING" else None)

    def stop(self) -> FakeStopResult:
        self.stop_calls += 1
        self.running = False
        return FakeStopResult(stopped=True, method="FAKE")

    def connect(self, application_name: str = "fake") -> FakeConnection:
        self.connect_names.append(application_name)
        if self.connect_error is not None:
            _raise(self.connect_error)
        conn = self.connection_factory()
        self.connections.append(conn)
        return conn

    @property
    def all_closed(self) -> bool:
        return all(c.closed for c in self.connections)


# ---------------------------------------------------------------------------
# FakeClock / FakeSleep
# ---------------------------------------------------------------------------

FAKE_EPOCH = datetime(2027, 1, 1, 6, 0, 0, tzinfo=timezone.utc)


class FakeClock:
    """Đồng hồ giả: ``clock()``/``monotonic()`` trả số giây đã trôi; ``utcnow()`` trả ``datetime`` UTC.

    ``sleep(s)`` và ``advance(s)`` tiến đồng hồ ``s`` giây, không chờ thật; ``sleeps`` ghi các lần
    ``sleep``. ``tick_s``: số giây tự tiến sau mỗi lần ``utcnow()`` (mặc định 0).
    """

    def __init__(self, start: datetime = FAKE_EPOCH, *, tick_s: float = 0.0) -> None:
        if start.tzinfo is None:
            start = start.replace(tzinfo=timezone.utc)
        self.start = start
        self.elapsed = 0.0
        self.tick_s = float(tick_s)
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.elapsed

    def monotonic(self) -> float:
        return self.elapsed

    def utcnow(self) -> datetime:
        moment = self.start + timedelta(seconds=self.elapsed)
        self.elapsed += self.tick_s
        return moment

    def advance(self, seconds: float) -> None:
        self.elapsed += float(seconds)

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(float(seconds))
        self.elapsed += float(seconds)


class FakeSleep:
    """``sleep`` giả: ghi giá trị vào ``calls``; tiến ``clock`` (nếu có) đúng số giây đó."""

    def __init__(self, clock: FakeClock | None = None) -> None:
        self.clock = clock
        self.calls: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.calls.append(float(seconds))
        if self.clock is not None:
            self.clock.advance(seconds)

    @property
    def total(self) -> float:
        return sum(self.calls)


# ---------------------------------------------------------------------------
# FakeRunner (AttemptRunner giả cho execute_chain)
# ---------------------------------------------------------------------------


class FakeRunner:
    """AttemptRunner giả ``(step, attempt_no) -> AttemptResult`` theo kịch bản của từng Step.

    ``scripts[step_id]``: dãy kết quả cho các Attempt lần lượt; mỗi phần tử là mã thoát ``int``,
    hoặc ``TIMEOUT``/``None`` (Attempt bị timeout: ``exit_code=None``, ``timed_out=True``). Hết dãy
    (hoặc Step không có trong ``scripts``) thì trả ``default``. ``errors[step_id]``: exception raise
    ở Attempt đầu tiên của Step đó (mô phỏng lỗi không mong đợi của runner). ``calls`` ghi
    ``(step_id, attempt_no)`` theo thứ tự. ``waited_s`` của kết quả luôn 0 (executor tự điền).
    """

    def __init__(
        self,
        scripts: Mapping[str, Sequence[int | str | None]] | None = None,
        *,
        default: int | str | None = 0,
        errors: Mapping[str, Any] | None = None,
        duration_s: float = 1.0,
        clock: FakeClock | None = None,
        run_id: str = "fake-run",
    ) -> None:
        self.scripts: dict[str, list[int | str | None]] = {k: list(v) for k, v in (scripts or {}).items()}
        self.default = default
        self.errors: dict[str, Any] = dict(errors or {})
        self.duration_s = float(duration_s)
        self.clock = clock
        self.run_id = run_id
        self.calls: list[tuple[str, int]] = []
        self._used: dict[str, int] = {}

    def __call__(self, step: Any, attempt_no: int) -> AttemptResult:
        step_id = step.id
        self.calls.append((step_id, attempt_no))
        if step_id in self.errors:
            _raise(self.errors.pop(step_id))
        index = self._used.get(step_id, 0)
        self._used[step_id] = index + 1
        script = self.scripts.get(step_id, [])
        outcome = script[index] if index < len(script) else self.default
        timed_out = outcome is None or outcome == TIMEOUT
        started = (self.clock.utcnow() if self.clock is not None else FAKE_EPOCH).isoformat(timespec="seconds")
        if self.clock is not None:
            self.clock.advance(self.duration_s)
        return AttemptResult(
            exit_code=None if timed_out else int(outcome),  # type: ignore[arg-type]
            timed_out=timed_out,
            started_at=started,
            duration_s=self.duration_s,
            log_relpath=f"ops/local/runs/{self.run_id}/{step_id}.attempt{attempt_no}.log",
            waited_s=0,
        )

    def attempts_of(self, step_id: str) -> int:
        return sum(1 for sid, _ in self.calls if sid == step_id)

    @property
    def step_order(self) -> list[str]:
        """Step theo thứ tự lần gọi đầu tiên."""
        seen: list[str] = []
        for sid, _ in self.calls:
            if sid not in seen:
                seen.append(sid)
        return seen


# ---------------------------------------------------------------------------
# FakeGitRunner (thay subprocess.run cho GitRunner của Phase 1)
# ---------------------------------------------------------------------------


@dataclass
class GitCall:
    argv: list[str]
    kwargs: dict[str, Any] = field(default_factory=dict)

    @property
    def args(self) -> tuple[str, ...]:
        """Phần argv sau ``-C <repo>`` (hoặc sau ``git`` nếu không có ``-C``)."""
        if "-C" in self.argv:
            i = self.argv.index("-C")
            return tuple(self.argv[i + 2:])
        return tuple(self.argv[1:])


class FakeGitRunner:
    """Thay ``subprocess.run``: ghi lại argv/kwargs, trả ``CompletedProcess`` theo cấu hình.

    ``responses[args]`` (args là tuple sau ``-C <repo>``) có thể là ``bytes`` (stdout, exit 0),
    tuple ``(returncode, stdout)`` hoặc ``(returncode, stdout, stderr)``, hoặc một exception.
    Lệnh không có trong ``responses`` trả exit 0, stdout rỗng.
    """

    def __init__(self, responses: Mapping[tuple[str, ...], Any] | None = None) -> None:
        self.responses: dict[tuple[str, ...], Any] = dict(responses or {})
        self.calls: list[GitCall] = []

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        call = GitCall(list(argv), dict(kwargs))
        self.calls.append(call)
        resp = self.responses.get(call.args, (0, b""))
        if isinstance(resp, BaseException):
            raise resp
        if isinstance(resp, bytes):
            rc, out, err = 0, resp, b""
        elif len(resp) == 2:
            rc, out = resp
            err = b""
        else:
            rc, out, err = resp
        return subprocess.CompletedProcess(list(argv), rc, out, err)

    @property
    def called_args(self) -> list[tuple[str, ...]]:
        return [c.args for c in self.calls]


# ---------------------------------------------------------------------------
# FakeProcesses / FakeProcess (thay module psutil)
# ---------------------------------------------------------------------------


class FakeNoSuchProcess(Exception):
    """Tương đương ``psutil.NoSuchProcess``."""

    def __init__(self, pid: int) -> None:
        self.pid = pid
        super().__init__(f"no such process: {pid}")


class FakeAccessDenied(Exception):
    """Tương đương ``psutil.AccessDenied``."""


class FakeProcess:
    """Tiến trình giả có API dùng tới của ``psutil.Process``.

    ``survives_terminate``: ``terminate()`` không làm tiến trình chết (cần ``kill()``).
    """

    def __init__(
        self,
        registry: FakeProcesses,
        pid: int,
        name: str,
        create_time: float,
        parent: int | None,
        *,
        survives_terminate: bool = False,
    ) -> None:
        self._registry = registry
        self.pid = pid
        self._name = name
        self._create_time = float(create_time)
        self.parent_pid = parent
        self.survives_terminate = survives_terminate
        self.alive = True

    def _check(self) -> None:
        if not self.alive:
            raise FakeNoSuchProcess(self.pid)

    def name(self) -> str:
        self._check()
        return self._name

    def create_time(self) -> float:
        self._check()
        return self._create_time

    def is_running(self) -> bool:
        return self.alive

    def status(self) -> str:
        self._check()
        return "running"

    def children(self, recursive: bool = False) -> list[FakeProcess]:
        self._check()
        direct = [p for p in self._registry.procs.values() if p.parent_pid == self.pid and p.alive]
        if not recursive:
            return direct
        out: list[FakeProcess] = []
        for child in direct:
            out.append(child)
            out.extend(child.children(recursive=True))
        return out

    def terminate(self) -> None:
        self._check()
        self._registry.events.append(("terminate", self.pid))
        if not self.survives_terminate:
            self.alive = False

    def kill(self) -> None:
        self._check()
        self._registry.events.append(("kill", self.pid))
        self.alive = False

    def wait(self, timeout: float | None = None) -> int | None:
        return None


class FakeProcesses:
    """Thay module ``psutil``: ``Process(pid)``, ``wait_procs``, ``pid_exists`` và lớp lỗi.

    ``add(pid, name, parent=..., create_time=...)`` khai báo cây tiến trình. ``events`` ghi
    ``("terminate", pid)``/``("kill", pid)`` theo thứ tự. ``access_denied``: tập PID mà
    ``Process(pid)`` raise ``AccessDenied``.
    """

    NoSuchProcess = FakeNoSuchProcess
    AccessDenied = FakeAccessDenied
    STATUS_ZOMBIE = "zombie"

    def __init__(self) -> None:
        self.procs: dict[int, FakeProcess] = {}
        self.events: list[tuple[str, int]] = []
        self.access_denied: set[int] = set()

    def add(
        self,
        pid: int,
        name: str = "python.exe",
        *,
        parent: int | None = None,
        create_time: float = 1000.0,
        survives_terminate: bool = False,
    ) -> FakeProcess:
        proc = FakeProcess(self, pid, name, create_time, parent, survives_terminate=survives_terminate)
        self.procs[pid] = proc
        return proc

    def Process(self, pid: int) -> FakeProcess:  # noqa: N802 - cùng tên với psutil.Process
        if pid in self.access_denied:
            raise FakeAccessDenied(pid)
        proc = self.procs.get(pid)
        if proc is None or not proc.alive:
            raise FakeNoSuchProcess(pid)
        return proc

    def pid_exists(self, pid: int) -> bool:
        proc = self.procs.get(pid)
        return proc is not None and proc.alive

    def wait_procs(
        self,
        procs: Sequence[FakeProcess],
        timeout: float | None = None,
        callback: Callable[[FakeProcess], Any] | None = None,
    ) -> tuple[list[FakeProcess], list[FakeProcess]]:
        gone = [p for p in procs if not p.alive]
        alive = [p for p in procs if p.alive]
        if callback is not None:
            for p in gone:
                callback(p)
        return gone, alive

    def killed(self) -> list[int]:
        """PID đã nhận ``terminate`` hoặc ``kill`` (không trùng, theo thứ tự)."""
        out: list[int] = []
        for _action, pid in self.events:
            if pid not in out:
                out.append(pid)
        return out


# ---------------------------------------------------------------------------
# Fixtures dùng chung
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_connection() -> FakeConnection:
    return FakeConnection()


@pytest.fixture
def fake_target() -> FakeTarget:
    return FakeTarget()


@pytest.fixture
def fake_clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def fake_sleep(fake_clock: FakeClock) -> FakeSleep:
    return FakeSleep(fake_clock)


@pytest.fixture
def fake_runner() -> FakeRunner:
    return FakeRunner()


@pytest.fixture
def fake_git_runner() -> FakeGitRunner:
    return FakeGitRunner()


@pytest.fixture
def fake_processes() -> FakeProcesses:
    return FakeProcesses()


@pytest.fixture(scope="session")
def reused() -> Any:
    """Namespace module Phase 1–4 (import không sinh bytecode)."""
    from dwh_ops.reuse import reused as load

    return load()


# ---------------------------------------------------------------------------
# Throwaway_PG (Embedded_PG tạm, scope module)
# ---------------------------------------------------------------------------


def _norm(path: Path) -> str:
    return os.path.normcase(os.path.abspath(path))


def _is_start_timeout(exc: Any) -> bool:
    return getattr(exc, "cause", None) == "START_FAILED" and str(getattr(exc, "detail", "") or "").startswith(
        "START_TIMEOUT"
    )


def _fail_start(exc: Any, prefix: str = "Throwaway_PG không khởi chạy được") -> None:
    tail = "\n".join(tuple(getattr(exc, "log_tail", ()) or ())[-20:])
    pytest.fail(
        f"{prefix}: cause={getattr(exc, 'cause', type(exc).__name__)} detail={getattr(exc, 'detail', None)}"
        + (f"\n--- postgres log (cuối) ---\n{tail}" if tail else ""),
        pytrace=False,
    )


def _ensure_marker(data_dir: Path, dwh_target: Any) -> None:
    """Ghi file đánh dấu của Phase 3 vào data dir **tạm** khi lần start đầu hết giờ trước khi ghi.

    ``PersistentEmbeddedTarget`` chỉ ghi file đánh dấu sau khi factory trả về; khi lần đầu báo
    ``START_TIMEOUT``, data dir đã có cluster nhưng thiếu file đánh dấu nên lần ``start`` sau sẽ bị
    từ chối ``DATA_DIR_NOT_ETL``. Chỉ áp dụng cho thư mục do fixture này tạo trong ``tmp_path``.
    """
    marker = data_dir / dwh_target.MARKER_NAME
    if marker.exists() or not (data_dir / "PG_VERSION").is_file():
        return
    content = {"tool": dwh_target.MARKER_TOOL, "purpose": "phase 5 throwaway test cluster"}
    with contextlib.suppress(FileExistsError):
        with open(marker, "x", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(content, sort_keys=True) + "\n")


def _pgserver_class() -> Any:
    """``pgserver.PostgresServer`` nếu gói đã được nạp trong tiến trình (lần ``start`` đầu nạp nó)."""
    module = sys.modules.get("pgserver")
    return getattr(module, "PostgresServer", None) if module is not None else None


def start_throwaway(
    target: Any,
    reused_ns: Any,
    *,
    timeout_s: float = START_RETRY_TIMEOUT_S,
    interval_s: float = START_POLL_INTERVAL_S,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    server_class: Callable[[], Any] = _pgserver_class,
) -> Any:
    """``target.start()``; ``START_TIMEOUT`` → hỏi ``status()`` tới ``timeout_s``, bỏ handle pgserver
    dở dang khỏi ``PostgresServer._instances`` (``evict_stale_server`` của Phase 4) rồi ``start()`` lại.

    Lỗi khác hoặc vẫn không chạy sau ``timeout_s`` → ``pytest.fail`` kèm nguyên nhân (không skip).
    """
    dwh_target = reused_ns.dwh_target
    error_cls = dwh_target.DwhTargetError
    try:
        return target.start()
    except error_cls as exc:
        if not _is_start_timeout(exc):
            _fail_start(exc)
        first = exc
    deadline = clock() + timeout_s
    while True:
        try:
            running = bool(target.status().running)
        except Exception:  # noqa: BLE001 - postmaster.pid đang ghi dở
            running = False
        if running:
            break
        if clock() >= deadline:
            _fail_start(first, "Throwaway_PG vẫn chưa chạy sau START_TIMEOUT")
        sleep(interval_s)
    data_dir = getattr(target, "data_dir", None)
    reused_ns.evict_stale_server(server_class(), data_dir)
    if data_dir is not None:
        _ensure_marker(Path(data_dir), dwh_target)
    try:
        return target.start()
    except error_cls as exc:
        _fail_start(exc, "Throwaway_PG không dùng lại được sau START_TIMEOUT")
    return None  # pragma: no cover - pytest.fail luôn raise


@pytest.fixture(scope="module")
def throwaway_pg(tmp_path_factory: pytest.TempPathFactory, reused: Any) -> Iterator[Any]:
    """``PersistentEmbeddedTarget`` đã ``start`` trên data dir tạm; dừng khi hết module.

    Fixture không áp dụng Migration_Set; test tự gọi ``apply_migrations(conn, MIGRATIONS_DIR)``.
    """
    from dwh_ops.paths import PERSISTENT_DWH_DIR

    data_dir = tmp_path_factory.mktemp("p5pg") / "pg"
    assert _norm(data_dir) != _norm(PERSISTENT_DWH_DIR), "Throwaway_PG không được trỏ tới Persistent_DWH"
    target_cls = reused.PersistentEmbeddedTarget
    created: list[Any] = []
    with pytest.MonkeyPatch.context() as mp:
        for name in list(os.environ):
            if name.upper().startswith("PG"):
                mp.delenv(name, raising=False)
        try:
            target = target_cls(data_dir)
            created.append(target)
            start_throwaway(target, reused)
            yield target
        finally:
            problems: list[str] = []
            # Mọi đối tượng đã tạo, rồi một đối tượng mới (đọc postmaster.pid) để chắc chắn dừng.
            for t in [*created, target_cls(data_dir)]:
                try:
                    res = t.stop()
                except Exception as exc:  # noqa: BLE001
                    problems.append(f"stop raise {type(exc).__name__}")
                    continue
                if not getattr(res, "stopped", False):
                    problems.append(
                        f"stop không xác nhận: method={getattr(res, 'method', None)} error={getattr(res, 'error', None)}"
                    )
            if problems:
                pytest.fail("Teardown Throwaway_PG: " + "; ".join(problems), pytrace=False)


# Imports cho Test_Connect_Guard (thêm theo quyết định orchestrator, sau task 1.1). Nội dung bên dưới
# sao chép nguyên phần Test_Connect_Guard của etl/tests/conftest.py (Phase 3), như Phase 4 đã làm:
# không import được conftest Phase 3 một cách sạch vì nó chèn etl/ vào đầu sys.path và trùng tên
# package tests.
import builtins  # noqa: E402
import codecs  # noqa: E402
import io  # noqa: E402
import ipaddress  # noqa: E402


# ---------------------------------------------------------------------------
# Test_Connect_Guard (giữ lại sau khi spec dwh-supabase-target bị hủy; dwh-cleanup-start-fix PA-CL-06)
# ---------------------------------------------------------------------------
#
# Cài một lần cho cả phiên test (fixture ``_test_connect_guard_session`` autouse, scope session, nên
# chạy trước mọi fixture scope module như Throwaway_PG):
#
# - ``psycopg2.connect`` được thay bằng ``ConnectGuard``: tham số kết nối (``dsn`` dạng key=value hoặc
#   URI, keyword args, ``PGHOST``/``PGHOSTADDR``/``PGSERVICE`` khi thiếu) được kiểm trước khi gọi bản
#   gốc. Chỉ cho phép host là IP literal loopback, đường dẫn socket cục bộ, hoặc không có host (mặc
#   định cục bộ của libpq). Tên host loopback dạng chữ, tên miền, IP khác, ``service`` đều bị chặn. Chặn bằng
#   ``pytest.fail`` (``BaseException``) để ``except Exception`` của mã sản phẩm không nuốt được; lần
#   chặn còn được đếm và hook teardown làm test lỗi nếu lần chặn bị nuốt.
# - Mọi biến ``DWH_DB_*`` và ``DWH_READER_*`` bị xóa khỏi ``os.environ`` (đầu phiên và trước mỗi test).
# - Env_File thật của Git_Repo (``REPO_ROOT/.env``): ``Path.read_text``/``read_bytes`` trên đúng file đó
#   trả nội dung đã bỏ mọi dòng gán ``DWH_DB_*``/``DWH_READER_*`` (mọi bộ đọc Env_File của Phase 1–4
#   đọc qua ``Path.read_text``), nên không test nào chuyển sang đích ngoài vì ``.env`` thật. Ghi, đổi
#   tên, xóa ``REPO_ROOT/.env`` hay file ``REPO_ROOT/.env*`` khác (Env_Backup, file tạm) bị chặn.
#
# Thông báo chặn không chứa host, cổng, user hay mật khẩu.

GUARDED_ENV_PREFIXES: tuple[str, ...] = ("DWH_DB_", "DWH_READER_")
REAL_ENV_PATH: Path = REPO_ROOT / ".env"
CONNECT_BLOCKED_MESSAGE = (
    "Test_Connect_Guard: chặn psycopg2.connect tới host không phải IP loopback hay socket cục bộ"
)
ENV_WRITE_BLOCKED_MESSAGE = "Test_Connect_Guard: chặn ghi, đổi tên hoặc xóa Env_File thật của Git_Repo"
UNSWALLOWED_MESSAGE = "Test_Connect_Guard: test đã thử kết nối ngoài loopback hoặc ghi Env_File thật"

_WRITE_MODE_CHARS = frozenset("wax+")
_OS_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC


def is_loopback_literal(value: str) -> bool:
    """IP literal loopback (dải loopback IPv4, loopback IPv6, IPv4 loopback ánh xạ vào IPv6); tên miền không được tính."""
    text = value.strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    text = text.split("%", 1)[0]
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        return False
    if addr.is_loopback:
        return True
    mapped = getattr(addr, "ipv4_mapped", None)
    return mapped is not None and mapped.is_loopback


def is_local_socket_path(value: str) -> bool:
    """Đường dẫn thư mục socket theo quy tắc libpq.

    Bắt đầu bằng ``/`` (hoặc ``@``), hoặc bằng ký tự ổ đĩa, dấu hai chấm rồi gạch chéo hay gạch chéo ngược.
    """
    text = value.strip()
    if text.startswith(("/", "@")):
        return True
    return len(text) >= 3 and text[0].isalpha() and text[1] == ":" and text[2] in "\\/"


def _entries(value: Any) -> list[str]:
    return [part.strip() for part in str(value).split(",")]


def connect_params(dsn: Any, kwargs: Mapping[str, Any]) -> dict[str, Any] | None:
    """Tham số hiệu lực của ``psycopg2.connect`` (keyword ghi đè ``dsn``); ``None`` khi không phân tích được."""
    params: dict[str, Any] = {}
    if dsn is not None:
        if not isinstance(dsn, str):
            return None
        try:
            from psycopg2.extensions import parse_dsn  # noqa: PLC0415
        except ImportError:  # pragma: no cover - lệnh test luôn có psycopg2-binary
            return None
        try:
            params.update(parse_dsn(dsn))
        except Exception:  # noqa: BLE001 - dsn lạ: không kiểm được thì chặn
            return None
    params.update({k: v for k, v in kwargs.items() if v is not None})
    return params


def connect_target_allowed(params: Mapping[str, Any], environ: Mapping[str, str]) -> bool:
    """``True`` khi mọi đích của kết nối là IP loopback hoặc socket cục bộ (hoặc mặc định của libpq)."""
    if str(params.get("service") or "").strip() or str(environ.get("PGSERVICE") or "").strip():
        return False
    host = params.get("host")
    if host is None or not str(host).strip():
        host = environ.get("PGHOST") or None
    hostaddr = params.get("hostaddr")
    if hostaddr is None or not str(hostaddr).strip():
        hostaddr = environ.get("PGHOSTADDR") or None
    if host is not None:
        for entry in _entries(host):
            if entry and not (is_loopback_literal(entry) or is_local_socket_path(entry)):
                return False
    if hostaddr is not None:
        for entry in _entries(hostaddr):
            if entry and not is_loopback_literal(entry):
                return False
    return True


class ConnectGuard:
    """Thay ``psycopg2.connect``; chặn đích không loopback. ``blocked`` đếm mọi lần chặn (cả ghi Env_File)."""

    def __init__(self, original: Callable[..., Any] | None = None, environ: Mapping[str, str] | None = None) -> None:
        self.original = original
        self.environ = os.environ if environ is None else environ
        self.blocked = 0
        self.reported = 0

    def block(self, message: str) -> None:
        self.blocked += 1
        pytest.fail(message, pytrace=False)

    def acknowledge(self) -> None:
        """Test cố ý kích hoạt guard gọi hàm này để teardown không báo lỗi."""
        self.reported = self.blocked

    @property
    def unreported(self) -> int:
        return self.blocked - self.reported

    def __call__(self, dsn: Any = None, connection_factory: Any = None, cursor_factory: Any = None, **kwargs: Any) -> Any:
        params = connect_params(dsn, kwargs)
        if params is None or not connect_target_allowed(params, self.environ):
            self.block(CONNECT_BLOCKED_MESSAGE)
        if self.original is None:  # pragma: no cover - chỉ khi psycopg2 không có
            raise RuntimeError("Test_Connect_Guard: không có psycopg2.connect gốc")
        return self.original(dsn, connection_factory=connection_factory, cursor_factory=cursor_factory, **kwargs)


def _env_key(line: str) -> str | None:
    probe = line.lstrip("\ufeff").strip()
    if not probe or probe.startswith("#") or "=" not in probe:
        return None
    if probe.startswith("export ") or probe.startswith("export\t"):
        probe = probe[len("export"):].lstrip()
    return probe.split("=", 1)[0].strip()


def strip_guarded_env_lines(text: str) -> str:
    """Bỏ mọi dòng gán ``DWH_DB_*``/``DWH_READER_*``; dòng khác giữ nguyên (gồm ký tự xuống dòng)."""
    kept = []
    for line in text.splitlines(keepends=True):
        key = _env_key(line)
        if key is not None and key.upper().startswith(GUARDED_ENV_PREFIXES):
            continue
        kept.append(line)
    return "".join(kept)


def _strip_guarded_env_bytes(data: bytes) -> bytes:
    bom = codecs.BOM_UTF8 if data.startswith(codecs.BOM_UTF8) else b""
    body = data[len(bom):].decode("utf-8", errors="surrogateescape")
    return bom + strip_guarded_env_lines(body).encode("utf-8", errors="surrogateescape")


def _norm_path(path: Any) -> str | None:
    try:
        raw = os.fspath(path)
    except TypeError:
        return None
    if isinstance(raw, bytes):
        raw = os.fsdecode(raw)
    return os.path.normcase(os.path.abspath(raw))


class EnvFileGuard:
    """Lọc đọc và chặn ghi Env_File ``env_path`` (cùng mọi file ``.env*`` trong thư mục của nó)."""

    def __init__(self, env_path: Path, guard: ConnectGuard) -> None:
        self.env_norm = _norm_path(env_path)
        self.dir_norm = os.path.normcase(os.path.abspath(os.path.dirname(os.fspath(env_path))))
        self.guard = guard

    def is_env_file(self, path: Any) -> bool:
        if isinstance(path, int):
            return False
        try:
            name = os.path.basename(os.fsdecode(os.fspath(path)))
        except TypeError:
            return False
        return name.lower() == ".env" and _norm_path(path) == self.env_norm

    def is_protected_write(self, path: Any) -> bool:
        if isinstance(path, int):
            return False
        try:
            name = os.path.basename(os.fsdecode(os.fspath(path)))
        except TypeError:
            return False
        if not name.lower().startswith(".env"):
            return False
        norm = _norm_path(path)
        return norm is not None and os.path.dirname(norm) == self.dir_norm

    def install(self, mp: pytest.MonkeyPatch) -> None:
        guard = self
        orig_read_text = Path.read_text
        orig_read_bytes = Path.read_bytes
        orig_open = builtins.open
        orig_io_open = io.open
        orig_os_open = os.open

        def read_text(self: Path, *args: Any, **kwargs: Any) -> str:
            text = orig_read_text(self, *args, **kwargs)
            return strip_guarded_env_lines(text) if guard.is_env_file(self) else text

        def read_bytes(self: Path) -> bytes:
            data = orig_read_bytes(self)
            return _strip_guarded_env_bytes(data) if guard.is_env_file(self) else data

        def _check_open(file: Any, args: tuple[Any, ...], kwargs: Mapping[str, Any]) -> None:
            mode = args[0] if args else kwargs.get("mode", "r")
            if isinstance(mode, str) and _WRITE_MODE_CHARS.intersection(mode) and guard.is_protected_write(file):
                guard.guard.block(ENV_WRITE_BLOCKED_MESSAGE)

        def open_(file: Any, *args: Any, **kwargs: Any) -> Any:
            _check_open(file, args, kwargs)
            return orig_open(file, *args, **kwargs)

        def io_open(file: Any, *args: Any, **kwargs: Any) -> Any:
            _check_open(file, args, kwargs)
            return orig_io_open(file, *args, **kwargs)

        def os_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
            if flags & _OS_WRITE_FLAGS and guard.is_protected_write(path):
                guard.guard.block(ENV_WRITE_BLOCKED_MESSAGE)
            return orig_os_open(path, flags, *args, **kwargs)

        def _wrap_two(orig: Callable[..., Any]) -> Callable[..., Any]:
            def wrapped(src: Any, dst: Any, *args: Any, **kwargs: Any) -> Any:
                if guard.is_protected_write(src) or guard.is_protected_write(dst):
                    guard.guard.block(ENV_WRITE_BLOCKED_MESSAGE)
                return orig(src, dst, *args, **kwargs)

            return wrapped

        def _wrap_one(orig: Callable[..., Any]) -> Callable[..., Any]:
            def wrapped(path: Any, *args: Any, **kwargs: Any) -> Any:
                if guard.is_protected_write(path):
                    guard.guard.block(ENV_WRITE_BLOCKED_MESSAGE)
                return orig(path, *args, **kwargs)

            return wrapped

        mp.setattr(Path, "read_text", read_text)
        mp.setattr(Path, "read_bytes", read_bytes)
        mp.setattr(builtins, "open", open_)
        mp.setattr(io, "open", io_open)
        mp.setattr(os, "open", os_open)
        for name in ("replace", "rename"):
            mp.setattr(os, name, _wrap_two(getattr(os, name)))
        for name in ("remove", "unlink"):
            mp.setattr(os, name, _wrap_one(getattr(os, name)))


def clear_guarded_env(environ: Any, mp: pytest.MonkeyPatch | None = None) -> None:
    """Xóa mọi biến ``DWH_DB_*``/``DWH_READER_*`` khỏi ``environ`` (qua ``mp`` khi có, để hoàn tác)."""
    for name in list(environ):
        if str(name).upper().startswith(GUARDED_ENV_PREFIXES):
            if mp is not None:
                mp.delitem(environ, name, raising=False)
            else:
                environ.pop(name, None)


def install_test_connect_guard(mp: pytest.MonkeyPatch, *, env_path: Path = REAL_ENV_PATH) -> ConnectGuard:
    """Cài Test_Connect_Guard qua ``mp``: xóa biến môi trường, thay ``psycopg2.connect``, bảo vệ ``env_path``."""
    clear_guarded_env(os.environ, mp)
    guard = ConnectGuard()
    try:
        import psycopg2  # noqa: PLC0415
    except ImportError:  # pragma: no cover - lệnh test luôn có psycopg2-binary
        psycopg2 = None
    if psycopg2 is not None:
        guard.original = psycopg2.connect
        mp.setattr(psycopg2, "connect", guard)
    EnvFileGuard(env_path, guard).install(mp)
    return guard


_ACTIVE_CONNECT_GUARD: ConnectGuard | None = None


@pytest.fixture(scope="session", autouse=True)
def _test_connect_guard_session() -> Iterator[ConnectGuard]:
    global _ACTIVE_CONNECT_GUARD
    mp = pytest.MonkeyPatch()
    try:
        guard = install_test_connect_guard(mp)
        _ACTIVE_CONNECT_GUARD = guard
        yield guard
    finally:
        _ACTIVE_CONNECT_GUARD = None
        mp.undo()


@pytest.fixture
def connect_guard(_test_connect_guard_session: ConnectGuard) -> ConnectGuard:
    """Guard đang hoạt động (cho test tự kiểm Test_Connect_Guard)."""
    return _test_connect_guard_session


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> None:
    clear_guarded_env(os.environ)


@pytest.hookimpl(trylast=True)
def pytest_runtest_teardown(item: pytest.Item) -> None:
    guard = _ACTIVE_CONNECT_GUARD
    if guard is not None and guard.unreported:
        guard.acknowledge()
        pytest.fail(UNSWALLOWED_MESSAGE, pytrace=False)
