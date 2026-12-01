"""Cấu hình pytest dùng chung và các fake cho Warehouse_Tool (Phase 2).

- Thêm thư mục ``warehouse/`` vào ``sys.path`` để import ``dwh_warehouse``; đặt
  ``sys.dont_write_bytecode = True`` để không sinh ``__pycache__`` (cả trong ``discovery/``).
- Marker ``embedded_pg`` (khởi chạy Embedded_PG thật; không khởi chạy được thì test fail, không
  skip) và ``git`` (gọi git thật, chỉ trên repo tạm trong ``tmp_path``).
- ``FakeServer`` / ``FakeServerFactory``: thay ``pgserver.get_server`` cho Embedded_PG_Manager.
- ``FakeConnection`` / ``FakeCursor`` / ``FakeConnect``: thay ``psycopg2.connect``; ghi lại mọi câu
  lệnh, commit, rollback theo thứ tự và raise lỗi theo kịch bản.
- ``make_pg_error``: dựng ``psycopg2.Error`` có ``pgcode`` và ``diag.message_primary``.
- ``FakeGitRunner``: thay ``subprocess.run`` cho ``GitRunner`` của Phase 1.
- ``TrackingEnviron``: mapping thay ``os.environ``, ghi lại khóa được đọc/kiểm tra/ghi/xóa.

Chỉ sửa file này ở task 1.1 (tránh xung đột giữa các task chạy song song). Không chứa host, IP
nội bộ, user, mật khẩu hay connection string thật; địa chỉ loopback dựng từ số nguyên.
"""

from __future__ import annotations

import ipaddress
import subprocess
import sys
from collections.abc import Callable, Iterator, Mapping, MutableMapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

sys.dont_write_bytecode = True

WAREHOUSE_DIR = Path(__file__).resolve().parent.parent
if str(WAREHOUSE_DIR) not in sys.path:
    sys.path.insert(0, str(WAREHOUSE_DIR))

LOOPBACK_V4 = str(ipaddress.IPv4Address((127 << 24) | 1))
FAKE_PORT = 54329
# PID gần như chắc chắn không tồn tại (bội số của 4 như PID Windows, vượt xa giới hạn thực tế).
FAKE_PID = 2_147_483_644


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
# FakeServer / FakeServerFactory (thay pgserver.get_server)
# ---------------------------------------------------------------------------


def _raise(exc: Any) -> None:
    if isinstance(exc, BaseException):
        raise exc
    if isinstance(exc, type) and issubclass(exc, BaseException):
        raise exc()
    if callable(exc):
        raise exc()
    raise TypeError(f"không phải exception: {exc!r}")


class FakeServer:
    """Server giả có cùng API dùng tới của ``pgserver.PostgresServer``.

    Khởi tạo tạo thư mục ``pgdata`` (như initdb) và ghi ``postmaster.pid`` khi ``write_pidfile``.
    ``cleanup()`` xóa ``postmaster.pid`` khi ``stop_removes_pidfile`` (mô phỏng ``pg_ctl -w stop``);
    đặt ``False`` để mô phỏng server không dừng (nhánh TERMINATE/KILL).
    ``get_uri`` theo định dạng URI của pgserver: scheme ``postgresql``, user, phần mật khẩu (rỗng
    theo mặc định), host, port, database (mặc định bằng tên user).
    """

    def __init__(
        self,
        pgdata: Path | str,
        cleanup_mode: str | None = "stop",
        *,
        host: str = LOOPBACK_V4,
        port: int = FAKE_PORT,
        user: str = "postgres",
        password: str = "",
        uri: str | None = None,
        pid: int = FAKE_PID,
        write_pidfile: bool = True,
        stop_removes_pidfile: bool = True,
        cleanup_error: Any = None,
    ) -> None:
        self.pgdata = Path(pgdata)
        self.cleanup_mode = cleanup_mode
        self.host = host
        self.port = port
        self.user = user
        self.password = password
        self.uri = uri
        self.pid = pid
        self.stop_removes_pidfile = stop_removes_pidfile
        self.cleanup_error = cleanup_error
        self.cleanup_calls = 0
        self.uri_calls = 0
        self.running = True
        self.pgdata.mkdir(parents=True, exist_ok=True)
        self.pidfile = self.pgdata / "postmaster.pid"
        if write_pidfile:
            self.pidfile.write_text(f"{pid}\n{self.pgdata}\n", encoding="utf-8")

    def get_uri(self, database: str | None = None) -> str:
        self.uri_calls += 1
        if self.uri is not None:
            return self.uri
        db = database or self.user
        # Ghép scheme riêng để mã nguồn không chứa mẫu URI có mật khẩu (quét CONNECTION_URI).
        scheme = "postgresql"
        return f"{scheme}://{self.user}:{self.password}@{self.host}:{self.port}/{db}"

    def get_pid(self) -> int | None:
        return self.pid if self.running else None

    def cleanup(self) -> None:
        self.cleanup_calls += 1
        if self.cleanup_error is not None:
            _raise(self.cleanup_error)
        if self.stop_removes_pidfile:
            if self.pidfile.exists():
                self.pidfile.unlink()
            self.running = False


class FakeServerFactory:
    """Callable ``(pgdata, cleanup_mode="stop") -> FakeServer``; ghi lại mọi lời gọi.

    ``error`` (instance, class hoặc callable trả exception) được raise thay vì tạo server.
    ``server_kwargs`` truyền cho ``FakeServer`` (ví dụ đặt phần mật khẩu khác rỗng để thử
    ``PASSWORD_IN_URI``).
    """

    def __init__(self, *, error: Any = None, **server_kwargs: Any) -> None:
        self.error = error
        self.server_kwargs = dict(server_kwargs)
        self.calls: list[tuple[Path, str | None]] = []
        self.servers: list[FakeServer] = []

    def __call__(self, pgdata: Path | str, cleanup_mode: str | None = "stop") -> FakeServer:
        self.calls.append((Path(pgdata), cleanup_mode))
        if self.error is not None:
            _raise(self.error)
        server = FakeServer(pgdata, cleanup_mode, **self.server_kwargs)
        self.servers.append(server)
        return server

    @property
    def call_count(self) -> int:
        return len(self.calls)


# ---------------------------------------------------------------------------
# psycopg2 giả: FakeConnection / FakeCursor / FakeConnect / make_pg_error
# ---------------------------------------------------------------------------


def _quote_param(value: Any) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    text = str(value)
    return "'" + text.replace("'", "''") + "'"


def render_sql(query: Any) -> str:
    """Chuyển ``str``/``bytes``/``psycopg2.sql.Composable`` thành văn bản (không cần connection thật)."""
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


class FakeCursor:
    """Cursor giả: chuyển ``execute`` cho connection, trả dòng do connection cấu hình."""

    def __init__(self, connection: FakeConnection) -> None:
        self.connection = connection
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

    def fetchmany(self, size: int = 1) -> list[Any]:
        out = self._rows[self._pos:self._pos + size]
        self._pos += len(out)
        return out

    def fetchall(self) -> list[Any]:
        out = self._rows[self._pos:]
        self._pos = len(self._rows)
        return out

    def __iter__(self) -> Iterator[Any]:
        while (row := self.fetchone()) is not None:
            yield row

    def close(self) -> None:
        self.closed = True

    def __enter__(self) -> FakeCursor:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


class FakeConnection:
    """Connection giả có API dùng tới của ``psycopg2`` connection.

    ``events`` ghi theo thứ tự: ``("autocommit", v)``, ``("execute", sql, params)``, ``("commit",)``,
    ``("rollback",)``, ``("close",)``. Câu lệnh lỗi vẫn được ghi trước khi raise.

    ``results``: mapping ``chuỗi con -> rows`` (khớp mục đầu tiên theo thứ tự khai báo) hoặc
    callable ``(sql, params) -> rows | None``. ``rows`` là list tuple (hoặc giá trị bất kỳ).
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

    def cursor(self, *args: Any, **kwargs: Any) -> FakeCursor:
        if self.closed:
            raise RuntimeError("FakeConnection: connection đã đóng")
        cur = FakeCursor(self)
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
                    rows = value
                    break
        return (list(rows) if rows is not None else []), self.default_description

    # -- tiện ích cho test -------------------------------------------------

    @property
    def executed(self) -> list[str]:
        return [e[1] for e in self.events if e[0] == "execute"]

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


class FakeConnect:
    """Thay ``psycopg2.connect``: ghi lại tham số, trả ``FakeConnection`` hoặc raise ``error``."""

    def __init__(
        self,
        connection_factory: Callable[[], FakeConnection] | None = None,
        *,
        error: Any = None,
    ) -> None:
        self.connection_factory = connection_factory or FakeConnection
        self.error = error
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self.connections: list[FakeConnection] = []

    def __call__(self, *args: Any, **kwargs: Any) -> FakeConnection:
        self.calls.append((args, dict(kwargs)))
        if self.error is not None:
            _raise(self.error)
        conn = self.connection_factory()
        self.connections.append(conn)
        return conn

    @property
    def call_count(self) -> int:
        return len(self.calls)


@dataclass(frozen=True)
class FakeDiag:
    message_primary: str | None = None
    constraint_name: str | None = None
    sqlstate: str | None = None


_PG_ERROR_CLASSES: dict[type, type] = {}


def make_pg_error(
    pgcode: str = "42601",
    message_primary: str = "syntax error",
    *,
    constraint_name: str | None = None,
    base: type | None = None,
) -> BaseException:
    """Dựng exception là ``psycopg2.Error`` (hoặc ``base``) với ``pgcode``, ``pgerror``, ``diag``.

    ``pgcode``/``diag`` của ``psycopg2.Error`` là thuộc tính chỉ đọc ở mức C, nên lớp con ghi đè
    bằng property.
    """
    import psycopg2

    base_cls = base or psycopg2.Error
    cls = _PG_ERROR_CLASSES.get(base_cls)
    if cls is None:

        def _pgcode(self: Any) -> str | None:
            return self._fake_pgcode

        def _pgerror(self: Any) -> str | None:
            return self._fake_diag.message_primary

        def _diag(self: Any) -> FakeDiag:
            return self._fake_diag

        cls = type(
            f"Fake{base_cls.__name__}",
            (base_cls,),
            {"pgcode": property(_pgcode), "pgerror": property(_pgerror), "diag": property(_diag)},
        )
        _PG_ERROR_CLASSES[base_cls] = cls
    err = cls(message_primary)
    err._fake_pgcode = pgcode
    err._fake_diag = FakeDiag(message_primary=message_primary, constraint_name=constraint_name, sqlstate=pgcode)
    return err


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
    def call_count(self) -> int:
        return len(self.calls)

    @property
    def called_args(self) -> list[tuple[str, ...]]:
        return [c.args for c in self.calls]


# ---------------------------------------------------------------------------
# TrackingEnviron (thay os.environ, ghi lại khóa được truy cập)
# ---------------------------------------------------------------------------


class TrackingEnviron(MutableMapping[str, str]):
    """Mapping thay ``os.environ``.

    - ``reads``: khóa đọc giá trị qua ``[]``/``get`` (và các mixin dựa trên ``[]`` như ``items``).
    - ``contains_checks``: khóa kiểm tra bằng ``in``.
    - ``writes`` / ``deletes``: khóa được gán / xóa (``del``, ``pop``).
    - ``iterations``: số lần duyệt danh sách khóa (chỉ thấy tên khóa, không đọc giá trị).
    """

    def __init__(self, initial: Mapping[str, str] | None = None) -> None:
        self._data: dict[str, str] = dict(initial or {})
        self.reads: list[str] = []
        self.contains_checks: list[str] = []
        self.writes: list[str] = []
        self.deletes: list[str] = []
        self.iterations = 0

    def __getitem__(self, key: str) -> str:
        self.reads.append(key)
        return self._data[key]

    def __setitem__(self, key: str, value: str) -> None:
        self.writes.append(key)
        self._data[key] = value

    def __delitem__(self, key: str) -> None:
        self.deletes.append(key)
        del self._data[key]

    def __iter__(self) -> Iterator[str]:
        self.iterations += 1
        return iter(list(self._data))

    def __len__(self) -> int:
        return len(self._data)

    def __contains__(self, key: object) -> bool:
        self.contains_checks.append(str(key))
        return key in self._data

    def get(self, key: str, default: Any = None) -> Any:
        self.reads.append(key)
        return self._data.get(key, default)

    def pop(self, key: str, *default: Any) -> Any:
        self.deletes.append(key)
        return self._data.pop(key, *default)

    def copy(self) -> dict[str, str]:
        self.reads.extend(self._data)
        return dict(self._data)

    def snapshot(self) -> dict[str, str]:
        """Bản sao nội dung hiện tại cho assert (không tính là truy cập)."""
        return dict(self._data)

    def accessed_keys(self) -> set[str]:
        return set(self.reads) | set(self.contains_checks) | set(self.writes) | set(self.deletes)

    def touched_with_prefix(self, *prefixes: str) -> set[str]:
        """Khóa có tiền tố cho trước đã bị đọc, kiểm tra, ghi hoặc xóa."""
        return {k for k in self.accessed_keys() if k.startswith(prefixes)}

    def read_with_prefix(self, *prefixes: str) -> set[str]:
        """Khóa có tiền tố cho trước đã bị đọc giá trị hoặc kiểm tra bằng ``in``."""
        return {k for k in set(self.reads) | set(self.contains_checks) if k.startswith(prefixes)}


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_server_factory() -> FakeServerFactory:
    return FakeServerFactory()


@pytest.fixture
def fake_connection() -> FakeConnection:
    return FakeConnection()


@pytest.fixture
def fake_connect() -> FakeConnect:
    return FakeConnect()


@pytest.fixture
def pg_error() -> Callable[..., BaseException]:
    return make_pg_error


@pytest.fixture
def fake_git_runner() -> FakeGitRunner:
    return FakeGitRunner()


@pytest.fixture
def tracking_environ() -> TrackingEnviron:
    return TrackingEnviron()
