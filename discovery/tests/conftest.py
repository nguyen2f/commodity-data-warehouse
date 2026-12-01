"""Cấu hình pytest dùng chung và các fake cho Discovery_Tool.

- Thêm thư mục ``discovery/`` vào ``sys.path`` để import ``dwh_discovery``.
- Marker ``integration`` (chỉ chạy khi ``DWH_RUN_INTEGRATION=1``) và ``git`` (cần ``git`` trong PATH).
- ``FakeSession``: thay ``ReadOnlySession``, trả dòng theo qid và ghi lại mọi lời gọi.
- ``FakeDriverCursor``: driver cursor giả để kiểm tra guard không cho câu lệnh tới driver.
- ``FakeGitRunner``: thay ``subprocess.run`` cho ``GitRunner``, ghi lại argv/kwargs.
- ``FailingConnectFactory``: raise ngay khi được gọi (xác nhận ``--docs-only`` không kết nối DB).

Không chứa host, IP, user, password hay connection string.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

import pytest

DISCOVERY_DIR = Path(__file__).resolve().parent.parent
if str(DISCOVERY_DIR) not in sys.path:
    sys.path.insert(0, str(DISCOVERY_DIR))


# ---------------------------------------------------------------------------
# Markers
# ---------------------------------------------------------------------------


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "integration: test read-only trên CCP DEV; chỉ chạy khi có .env và DWH_RUN_INTEGRATION=1",
    )
    config.addinivalue_line(
        "markers",
        "git: test dùng git thật trên repo tạm; cần git trong PATH",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    run_integration = os.environ.get("DWH_RUN_INTEGRATION") == "1"
    has_git = shutil.which("git") is not None
    skip_integration = pytest.mark.skip(reason="cần DWH_RUN_INTEGRATION=1")
    skip_git = pytest.mark.skip(reason="không tìm thấy git trong PATH")
    # Dùng get_closest_marker thay cho ``in item.keywords``: keywords chứa cả tên package
    # (``tests/integration/``) nên sẽ skip nhầm mọi test trong thư mục đó.
    for item in items:
        if item.get_closest_marker("integration") is not None and not run_integration:
            item.add_marker(skip_integration)
        if item.get_closest_marker("git") is not None and not has_git:
            item.add_marker(skip_git)


# ---------------------------------------------------------------------------
# FakeSession
# ---------------------------------------------------------------------------

Rows = list[dict[str, Any]]
Responder = Callable[[str, dict, dict, dict], Rows]


@dataclass
class QueryCall:
    qid: str
    params: dict[str, Any]
    idents: dict[str, Any]
    fragments: dict[str, Any]


class FakeSession:
    """Session giả có cùng API ``query(qid, params, idents, fragments)`` với ``ReadOnlySession``.

    ``responses[qid]`` có thể là:
    - list các dict: trả bản sao mỗi lần gọi;
    - callable ``(qid, params, idents, fragments) -> rows``;
    - một exception (instance hoặc class): raise khi được gọi.

    ``strict=True`` (mặc định): qid không có response thì raise ``KeyError``;
    ``strict=False``: trả list rỗng.
    """

    def __init__(
        self,
        responses: Mapping[str, Any] | None = None,
        *,
        strict: bool = True,
    ) -> None:
        self.responses: dict[str, Any] = dict(responses or {})
        self.strict = strict
        self.calls: list[QueryCall] = []
        self.closed = False

    def query(
        self,
        qid: str,
        params: Mapping[str, Any] | None = None,
        idents: Mapping[str, Any] | None = None,
        fragments: Mapping[str, Any] | None = None,
    ) -> Rows:
        call = QueryCall(qid, dict(params or {}), dict(idents or {}), dict(fragments or {}))
        self.calls.append(call)
        if qid not in self.responses:
            if self.strict:
                raise KeyError(f"FakeSession: chưa cấu hình response cho {qid}")
            return []
        resp = self.responses[qid]
        if isinstance(resp, BaseException):
            raise resp
        if isinstance(resp, type) and issubclass(resp, BaseException):
            raise resp()
        if callable(resp):
            resp = resp(call.qid, call.params, call.idents, call.fragments)
        return [dict(row) for row in resp]

    @property
    def qids(self) -> list[str]:
        return [c.qid for c in self.calls]

    def calls_for(self, qid: str) -> list[QueryCall]:
        return [c for c in self.calls if c.qid == qid]

    def close(self) -> None:
        self.closed = True


# ---------------------------------------------------------------------------
# FakeDriverCursor
# ---------------------------------------------------------------------------


def _quote_param(value: Any) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, (list, tuple)):
        return "ARRAY[" + ", ".join(_quote_param(v) for v in value) + "]"
    text = str(value)
    return "'" + text.replace("'", "''") + "'"


class FakeDriverCursor:
    """Cursor driver giả: ``mogrify`` ghép tham số đơn giản, ``execute`` chỉ ghi lại câu lệnh."""

    def __init__(self, rows: Rows | None = None, description: Any = None) -> None:
        self.rows: Rows = list(rows or [])
        self.description = description
        self.executed: list[str] = []
        self.mogrified: list[str] = []
        self.closed = False

    def mogrify(self, query: str | bytes, vars: Any = None) -> bytes:
        text = query.decode("utf-8") if isinstance(query, bytes) else str(query)
        if vars is not None:
            if isinstance(vars, Mapping):
                text = text % {k: _quote_param(v) for k, v in vars.items()}
            else:
                text = text % tuple(_quote_param(v) for v in vars)
        self.mogrified.append(text)
        return text.encode("utf-8")

    def execute(self, query: str | bytes, vars: Any = None) -> None:
        text = query.decode("utf-8") if isinstance(query, bytes) else str(query)
        self.executed.append(text)

    @property
    def execute_count(self) -> int:
        return len(self.executed)

    def fetchall(self) -> Rows:
        return list(self.rows)

    def fetchone(self) -> dict[str, Any] | None:
        return self.rows[0] if self.rows else None

    def close(self) -> None:
        self.closed = True


# ---------------------------------------------------------------------------
# FakeGitRunner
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


# ---------------------------------------------------------------------------
# FailingConnectFactory
# ---------------------------------------------------------------------------


class FailingConnectFactory:
    """Factory kết nối raise ngay khi được gọi; ``calls`` đếm số lần bị gọi."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls += 1
        raise AssertionError("connect_factory không được gọi trong chế độ --docs-only")


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_session_factory() -> Callable[..., FakeSession]:
    return FakeSession


@pytest.fixture
def fake_driver_cursor() -> FakeDriverCursor:
    return FakeDriverCursor()


@pytest.fixture
def fake_git_runner() -> FakeGitRunner:
    return FakeGitRunner()


@pytest.fixture
def failing_connect_factory() -> FailingConnectFactory:
    return FailingConnectFactory()
