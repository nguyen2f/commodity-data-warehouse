"""Cấu hình pytest dùng chung và các fake cho ETL_Tool (Phase 3).

- Thêm thư mục ``etl/`` vào ``sys.path`` để import ``etl_pipeline``; đặt
  ``sys.dont_write_bytecode = True`` để không sinh ``__pycache__`` (cả trong ``discovery/`` và
  ``warehouse/`` khi import module Phase 1/Phase 2).
- Marker ``embedded_pg`` (khởi chạy Embedded_PG thật; không khởi chạy được thì test fail, không
  skip) và ``git`` (gọi git thật, chỉ trên repo tạm trong ``tmp_path``).
- ``FakeConnection`` / ``FakeCursor``: thay connection psycopg2; ghi lại mọi câu lệnh, commit,
  rollback, close theo thứ tự; trả dòng theo kịch bản; raise lỗi theo kịch bản.
- ``FakeSourceReader``: thay ``SourceReader`` (không kết nối CCP_DB); trả batch dòng theo bảng.
- ``FakeTarget``: thay DWH_Target (``start``/``status``/``stop``/``connect``).
- ``FakeClock``: đồng hồ giả, mỗi lần gọi tiến một bước cố định.
- ``FakeGitRunner``: thay ``subprocess.run`` cho ``GitRunner`` của Phase 1.

Chỉ sửa file này ở task 1.1 (tránh xung đột giữa các task chạy song song); generator Hypothesis
dùng chung đặt ở ``tests/property/strategies_etl.py``. File không chứa host, IP nội bộ, user, mật
khẩu, tên schema nguồn hay connection string thật.
"""

from __future__ import annotations

import builtins
import codecs
import io
import ipaddress
import os
import subprocess
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

sys.dont_write_bytecode = True

ETL_DIR = Path(__file__).resolve().parent.parent
if str(ETL_DIR) not in sys.path:
    sys.path.insert(0, str(ETL_DIR))

REPO_ROOT = ETL_DIR.parent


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


def _matches(matcher: Any, sql: str, params: Any) -> bool:
    if isinstance(matcher, str):
        return matcher in sql
    return bool(matcher(sql, params))


# ---------------------------------------------------------------------------
# FakeConnection / FakeCursor
# ---------------------------------------------------------------------------


class FakeCursor:
    """Cursor giả: chuyển ``execute`` cho connection, trả dòng do connection cấu hình.

    ``name`` khác ``None`` mô phỏng named server-side cursor (``itersize`` dùng khi lặp).
    """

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
        rows, description = self.connection._on_execute(render_sql(query), vars, self)
        self._rows = list(rows)
        self._pos = 0
        self.description = description
        self.rowcount = len(self._rows)

    def executemany(self, query: Any, vars_list: Sequence[Any]) -> None:
        total = 0
        for params in vars_list:
            self.execute(query, params)
            total += 1
        self.rowcount = total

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

    ``events`` ghi theo thứ tự: ``("autocommit", v)``, ``("execute", sql, params)``, ``("commit",)``,
    ``("rollback",)``, ``("close",)``. Câu lệnh lỗi vẫn được ghi trước khi raise.

    ``results``: mapping ``chuỗi con -> rows`` (khớp mục đầu tiên theo thứ tự khai báo), hoặc callable
    ``(sql, params) -> rows | None``. ``rows`` là list (tuple, dict hoặc giá trị bất kỳ); giá trị
    callable trong mapping được gọi ``(sql, params)`` để trả dòng động.
    ``errors``: dãy ``(matcher, exception)``; ``matcher`` là chuỗi con hoặc callable
    ``(sql, params) -> bool``; mục khớp đầu tiên được raise.
    ``commit_error``: exception raise khi ``commit()``.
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
        self.default_description = description
        self.events: list[tuple[Any, ...]] = []
        self.cursors: list[FakeCursor] = []
        self.closed = False
        self._autocommit = False

    # -- psycopg2 API ------------------------------------------------------

    @property
    def autocommit(self) -> bool:
        return self._autocommit

    @autocommit.setter
    def autocommit(self, value: bool) -> None:
        self._autocommit = bool(value)
        self.events.append(("autocommit", self._autocommit))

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

    def _on_execute(self, sql: str, params: Any, cursor: FakeCursor | None = None) -> tuple[list[Any], Any]:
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
        return (list(rows) if rows is not None else []), self.default_description

    # -- tiện ích cho test -------------------------------------------------

    @property
    def executed(self) -> list[str]:
        return [e[1] for e in self.events if e[0] == "execute"]

    @property
    def executed_with_params(self) -> list[tuple[str, Any]]:
        return [(e[1], e[2]) for e in self.events if e[0] == "execute"]

    @property
    def commit_count(self) -> int:
        return sum(1 for e in self.events if e[0] == "commit")

    @property
    def rollback_count(self) -> int:
        return sum(1 for e in self.events if e[0] == "rollback")

    def transactions(self) -> list[tuple[list[str], str | None]]:
        """Tách câu lệnh thành các nhóm kết thúc bằng ``commit``/``rollback``.

        Nhóm cuối chưa kết thúc (nếu có câu lệnh) có outcome ``None``.
        """
        groups: list[tuple[list[str], str | None]] = []
        current: list[str] = []
        for event in self.events:
            if event[0] == "execute":
                current.append(event[1])
            elif event[0] in ("commit", "rollback"):
                groups.append((current, event[0]))
                current = []
        if current:
            groups.append((current, None))
        return groups


# ---------------------------------------------------------------------------
# FakeSourceReader (thay SourceReader; không kết nối CCP_DB)
# ---------------------------------------------------------------------------


def _table_key(tp: Any) -> str:
    """Khóa tra dòng giả: ``tp.logical`` nếu có, ngược lại chính ``tp`` dạng chuỗi."""
    return str(getattr(tp, "logical", tp))


@dataclass
class FetchCall:
    table: str
    watermark: Any
    date_range: Any
    batch_size: int
    # Chế độ CAPTURE (dwh-etl-update-capture): Extractor chỉ truyền ở CAPTURE.
    policy: Any = None
    lookback: Any = None
    change_watermark: Any = None


class FakeSourceReader:
    """Source_Reader giả: ``rows_by_table[<logical>]`` là list dict trả theo batch.

    ``errors_by_table[<logical>]`` là exception raise khi bắt đầu đọc bảng đó. Ghi lại ``open``,
    ``close`` và mọi lời gọi ``fetch_batches``. Không lọc theo watermark/khoảng ngày: lọc là trách
    nhiệm của câu lệnh SQL, test logic lọc dùng hàm thuần của Extractor.
    """

    def __init__(
        self,
        rows_by_table: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
        *,
        errors_by_table: Mapping[str, Any] | None = None,
        open_error: Any = None,
    ) -> None:
        self.rows_by_table = {k: [dict(r) for r in v] for k, v in (rows_by_table or {}).items()}
        self.errors_by_table = dict(errors_by_table or {})
        self.open_error = open_error
        self.opened = False
        self.closed = False
        self.open_calls = 0
        self.close_calls = 0
        self.fetch_calls: list[FetchCall] = []

    def open(self) -> None:
        self.open_calls += 1
        if self.open_error is not None:
            _raise(self.open_error)
        self.opened = True
        self.closed = False

    def fetch_batches(
        self,
        tp: Any,
        *,
        watermark: Any = None,
        date_range: Any = None,
        batch_size: int = 1000,
        policy: Any = None,
        lookback: Any = None,
        change_watermark: Any = None,
    ) -> Iterator[list[dict[str, Any]]]:
        key = _table_key(tp)
        self.fetch_calls.append(FetchCall(key, watermark, date_range, batch_size, policy, lookback, change_watermark))
        if not self.opened or self.closed:
            raise RuntimeError("FakeSourceReader: phiên chưa mở hoặc đã đóng")
        if key in self.errors_by_table:
            _raise(self.errors_by_table[key])
        rows = self.rows_by_table.get(key, [])
        size = max(1, int(batch_size))
        for i in range(0, len(rows), size):
            yield [dict(r) for r in rows[i:i + size]]

    def close(self) -> None:
        self.close_calls += 1
        self.closed = True

    @property
    def fetched_tables(self) -> list[str]:
        return [c.table for c in self.fetch_calls]


# ---------------------------------------------------------------------------
# FakeTarget (thay DWH_Target)
# ---------------------------------------------------------------------------


@dataclass
class FakeTargetStatus:
    running: bool
    server_version: str | None = None


class FakeTarget:
    """DWH_Target giả: ``connect`` trả ``FakeConnection`` từ ``connection_factory``.

    ``start_error``/``connect_error`` raise theo kịch bản. ``server_version`` mặc định major 16.
    """

    def __init__(
        self,
        connection_factory: Callable[[], FakeConnection] | None = None,
        *,
        kind: str = "EMBEDDED",
        server_version: str = "16.2",
        start_error: Any = None,
        connect_error: Any = None,
    ) -> None:
        self.connection_factory = connection_factory or FakeConnection
        self.kind = kind
        self.server_version = server_version
        self.start_error = start_error
        self.connect_error = connect_error
        self.running = False
        self.start_calls = 0
        self.stop_calls = 0
        self.connections: list[FakeConnection] = []

    def start(self) -> FakeTargetStatus:
        self.start_calls += 1
        if self.start_error is not None:
            _raise(self.start_error)
        self.running = True
        return self.status()

    def status(self) -> FakeTargetStatus:
        return FakeTargetStatus(self.running, self.server_version if self.running else None)

    def stop(self) -> None:
        self.stop_calls += 1
        self.running = False

    def connect(self) -> FakeConnection:
        if self.connect_error is not None:
            _raise(self.connect_error)
        conn = self.connection_factory()
        self.connections.append(conn)
        return conn

    @property
    def all_closed(self) -> bool:
        return all(c.closed for c in self.connections)


# ---------------------------------------------------------------------------
# FakeClock
# ---------------------------------------------------------------------------


class FakeClock:
    """Đồng hồ giả: mỗi lần gọi trả thời điểm hiện tại rồi tiến ``step``."""

    def __init__(
        self,
        start: datetime = datetime(2026, 1, 1, tzinfo=timezone.utc),
        step: timedelta = timedelta(seconds=1),
    ) -> None:
        self.current = start
        self.step = step
        self.calls = 0

    def __call__(self) -> datetime:
        now = self.current
        self.current = now + self.step
        self.calls += 1
        return now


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
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_connection() -> FakeConnection:
    return FakeConnection()


@pytest.fixture
def fake_source_reader() -> FakeSourceReader:
    return FakeSourceReader()


@pytest.fixture
def fake_target() -> FakeTarget:
    return FakeTarget()


@pytest.fixture
def fake_clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def fake_git_runner() -> FakeGitRunner:
    return FakeGitRunner()


@pytest.fixture(scope="session")
def reused():
    """Namespace module Phase 1/Phase 2 (import không sinh bytecode)."""
    from etl_pipeline.reuse import load_reused_modules

    return load_reused_modules()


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
#   định cục bộ của libpq). ``localhost``, tên miền, IP khác, ``service`` đều bị chặn. Chặn bằng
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
    """IP literal loopback (``127.0.0.0/8``, ``::1``, ``::ffff:127.x``); tên miền không được tính."""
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
    """Đường dẫn thư mục socket theo quy tắc libpq: bắt đầu ``/`` (hoặc ``@``), hoặc ``X:\\``/``X:/``."""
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
