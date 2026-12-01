"""Unit test cho ``connection.open_readonly`` với ``psycopg2.connect`` giả (task 3.5).

Không có kết nối DB thật: ``connect`` và ``sql_source`` được inject. Password sinh lúc chạy.

**Validates: Requirements 2.1, 2.2, 2.3, 2.4, 2.5, 2.6, 2.7, 2.8**
"""

from __future__ import annotations

import secrets as pysecrets
from datetime import datetime, timezone
from typing import Any

import psycopg2
import pytest

from dwh_discovery import connection as conn_mod
from dwh_discovery.connection import (
    APPLICATION_NAME,
    CONNECT_TIMEOUT_SECONDS,
    GuardedCursor,
    QID_SESSION_CHECKS,
    QID_VERSION,
    SourceUnavailable,
    open_readonly,
)
from dwh_discovery.models import DbTarget

VERSION_SQL = "SELECT version() AS version, current_database() AS db_name, now() AS discovered_at;"
DISCOVERED_AT = datetime(2026, 1, 15, 8, 0, tzinfo=timezone.utc)

# Thứ tự câu SHOW trong catalog theo design (Q00_session_checks.sql) + standard_conforming_strings.
DEFAULT_SHOW_PARAMS = (
    "transaction_read_only",
    "default_transaction_read_only",
    "statement_timeout",
    "lock_timeout",
    "application_name",
    "is_superuser",
    "server_version",
    "standard_conforming_strings",
)


def _password() -> str:
    return "pw-" + pysecrets.token_urlsafe(16)


def _target(password: str) -> DbTarget:
    return DbTarget(host="ccp-db.example.test", port=5432, dbname="ccp", user="reader", password=password)


def _sql_source(show_params: tuple[str, ...] = DEFAULT_SHOW_PARAMS) -> Any:
    catalog = {
        QID_SESSION_CHECKS: [f"SHOW {p};" for p in show_params],
        QID_VERSION: [VERSION_SQL],
    }

    def source(qid: str) -> list[str]:
        return list(catalog[qid])

    return source


# ---------------------------------------------------------------------------
# Fake driver
# ---------------------------------------------------------------------------


class FakeCursor:
    """Cursor giả: ``mogrify`` trả bytes, ``execute`` ghi sự kiện và chuẩn bị kết quả."""

    def __init__(self, conn: "FakeConnection") -> None:
        self._conn = conn
        self.description: Any = None
        self._rows: list[tuple] = []

    def mogrify(self, query: Any, vars: Any = None) -> bytes:
        assert vars is None
        text = query.decode("utf-8") if isinstance(query, bytes) else str(query)
        return text.encode("utf-8")

    def execute(self, query: Any, vars: Any = None) -> None:
        text = query.decode("utf-8") if isinstance(query, bytes) else str(query)
        stmt = text.strip().rstrip(";").strip()
        self._conn.events.append(("execute", stmt))
        lowered = stmt.lower()
        if lowered.startswith("show "):
            param = lowered.split()[1]
            value = self._conn.settings.get(param, "")
            self.description = [(param,)]
            self._rows = [(value,)]
        elif lowered.startswith("select version()"):
            self.description = [("version",), ("db_name",), ("discovered_at",)]
            self._rows = [(f"PostgreSQL {self._conn.settings['server_version']}", "ccp", DISCOVERED_AT)]
        else:  # pragma: no cover - không có câu lệnh nào khác trong luồng mở kết nối
            raise AssertionError(f"câu lệnh không mong đợi: {stmt}")

    def fetchall(self) -> list[tuple]:
        return list(self._rows)

    def close(self) -> None:
        pass


class FakeConnection:
    def __init__(self, settings: dict[str, str]) -> None:
        self.settings = settings
        self.events: list[tuple] = []
        self.closed = 0

    def set_session(self, **kwargs: Any) -> None:
        self.events.append(("set_session", kwargs))

    def cursor(self) -> FakeCursor:
        return FakeCursor(self)

    def close(self) -> None:
        self.closed = 1
        self.events.append(("close",))


class FakeConnect:
    """Thay ``psycopg2.connect``: ghi lại kwargs, trả ``FakeConnection`` hoặc raise ``error``."""

    def __init__(self, *, error: BaseException | None = None, **overrides: str) -> None:
        self.error = error
        self.settings = {
            "transaction_read_only": "on",
            "default_transaction_read_only": "on",
            "statement_timeout": "30s",
            "lock_timeout": "5s",
            "application_name": APPLICATION_NAME,
            "is_superuser": "on",
            "server_version": "16.6 (Ubuntu 16.6-1)",
            "standard_conforming_strings": "on",
        }
        self.settings.update(overrides)
        self.calls: list[dict[str, Any]] = []
        self.connections: list[FakeConnection] = []

    def __call__(self, **kwargs: Any) -> FakeConnection:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        conn = FakeConnection(dict(self.settings))
        self.connections.append(conn)
        return conn


def _executed(conn: FakeConnection) -> list[str]:
    return [e[1] for e in conn.events if e[0] == "execute"]


# ---------------------------------------------------------------------------
# Tham số kết nối và thứ tự (Req 2.1, 2.2, 2.3, 2.5, 2.8)
# ---------------------------------------------------------------------------


def test_connect_parameters() -> None:
    pw = _password()
    fake = FakeConnect()
    session = open_readonly(_target(pw), sql_source=_sql_source(), connect=fake)

    assert len(fake.calls) == 1
    kw = fake.calls[0]
    assert kw["host"] == "ccp-db.example.test"
    assert kw["port"] == 5432
    assert kw["dbname"] == "ccp"
    assert kw["user"] == "reader"
    assert kw["password"] == pw
    assert kw["connect_timeout"] == CONNECT_TIMEOUT_SECONDS == 15
    assert kw["application_name"] == "dwh_phase1_discovery"
    assert kw["cursor_factory"] is GuardedCursor
    opts = kw["options"]
    assert "-c default_transaction_read_only=on" in opts
    assert "-c statement_timeout=30s" in opts
    assert "-c lock_timeout=5s" in opts
    session.close()


def test_order_set_session_then_show_then_version() -> None:
    fake = FakeConnect()
    session = open_readonly(_target(_password()), sql_source=_sql_source(), connect=fake)
    conn = fake.connections[0]

    assert conn.events[0] == ("set_session", {"readonly": True, "autocommit": True})
    executed = _executed(conn)
    assert executed[0] == "SHOW transaction_read_only"
    assert executed[-1].startswith("SELECT version()")
    shows = executed[:-1]
    assert all(s.startswith("SHOW ") for s in shows)
    assert "SHOW is_superuser" in shows
    assert "SHOW server_version" in shows
    assert "SHOW standard_conforming_strings" in shows
    # Thông tin môi trường ghi nhận (Req 2.5, 2.8)
    info = session.info
    assert info is not None
    assert info.dbname == "ccp"
    assert info.version is not None and "16.6" in info.version
    assert info.discovered_at == DISCOVERED_AT
    assert info.server_version == "16.6 (Ubuntu 16.6-1)"
    assert info.is_superuser is True
    assert info.session_settings["transaction_read_only"] == "on"
    assert conn.closed == 0
    session.close()
    assert conn.closed == 1


def test_transaction_read_only_checked_first_even_if_catalog_lists_it_later() -> None:
    params = ("is_superuser", "server_version", "standard_conforming_strings", "transaction_read_only")
    fake = FakeConnect()
    session = open_readonly(_target(_password()), sql_source=_sql_source(params), connect=fake)
    executed = _executed(fake.connections[0])
    assert executed[0] == "SHOW transaction_read_only"
    assert executed[1:4] == ["SHOW is_superuser", "SHOW server_version", "SHOW standard_conforming_strings"]
    session.close()


def test_only_one_ccp_target_connected() -> None:
    pw = _password()
    extra = _password()  # ví dụ EXCHANGE_DB_PASSWORD: chỉ để mask, không kết nối
    fake = FakeConnect()
    session = open_readonly(_target(pw), secrets=[extra], sql_source=_sql_source(), connect=fake)
    assert len(fake.calls) == 1
    assert fake.calls[0]["dbname"] == "ccp"
    assert fake.calls[0]["host"] == "ccp-db.example.test"
    assert pw in session.secrets and extra in session.secrets
    session.close()


# ---------------------------------------------------------------------------
# Không xác nhận được read-only (Req 2.4)
# ---------------------------------------------------------------------------


def test_transaction_read_only_off_closes_and_raises() -> None:
    fake = FakeConnect(transaction_read_only="off")
    with pytest.raises(SourceUnavailable) as ei:
        open_readonly(_target(_password()), sql_source=_sql_source(), connect=fake)
    assert ei.value.status == "READONLY_NOT_CONFIRMED"
    conn = fake.connections[0]
    assert conn.closed == 1
    # Không có câu lệnh nào sau SHOW transaction_read_only
    assert _executed(conn) == ["SHOW transaction_read_only"]


def test_standard_conforming_strings_off_closes_and_raises() -> None:
    fake = FakeConnect(standard_conforming_strings="off")
    with pytest.raises(SourceUnavailable) as ei:
        open_readonly(_target(_password()), sql_source=_sql_source(), connect=fake)
    assert ei.value.status == "READONLY_NOT_CONFIRMED"
    conn = fake.connections[0]
    assert conn.closed == 1
    assert not any(s.startswith("SELECT") for s in _executed(conn))


def test_missing_standard_conforming_strings_check_fails_before_connect() -> None:
    params = tuple(p for p in DEFAULT_SHOW_PARAMS if p != "standard_conforming_strings")
    fake = FakeConnect()
    with pytest.raises(SourceUnavailable) as ei:
        open_readonly(_target(_password()), sql_source=_sql_source(params), connect=fake)
    assert ei.value.status == "READONLY_NOT_CONFIRMED"
    assert fake.calls == []


# ---------------------------------------------------------------------------
# Lỗi kết nối (Req 2.6, 1.7)
# ---------------------------------------------------------------------------


def test_timeout_is_unreachable_and_message_masked() -> None:
    pw = _password()
    err = psycopg2.OperationalError(f"connection to server failed (password={pw}): timeout expired")
    fake = FakeConnect(error=err)
    with pytest.raises(SourceUnavailable) as ei:
        open_readonly(_target(pw), sql_source=_sql_source(), connect=fake)
    exc = ei.value
    assert exc.status == "UNREACHABLE"
    assert pw not in str(exc)
    assert pw not in (exc.detail_masked or "")
    assert "***" in (exc.detail_masked or "")
    assert exc.__cause__ is None  # không giữ exception gốc chứa password
    assert len(fake.calls) == 1


def test_slow_connect_failure_is_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    ticks = iter([0.0, float(CONNECT_TIMEOUT_SECONDS)])
    monkeypatch.setattr(conn_mod.time, "monotonic", lambda: next(ticks))
    fake = FakeConnect(error=psycopg2.OperationalError("server closed the connection"))
    with pytest.raises(SourceUnavailable) as ei:
        open_readonly(_target(_password()), sql_source=_sql_source(), connect=fake)
    assert ei.value.status == "UNREACHABLE"


def test_auth_failure_is_connect_failed_and_masked() -> None:
    pw = _password()
    err = psycopg2.OperationalError(f'FATAL:  password authentication failed for user "reader" ({pw})')
    fake = FakeConnect(error=err)
    with pytest.raises(SourceUnavailable) as ei:
        open_readonly(_target(pw), sql_source=_sql_source(), connect=fake)
    assert ei.value.status == "CONNECT_FAILED"
    assert pw not in str(ei.value)


# ---------------------------------------------------------------------------
# is_superuser chỉ được ghi nhận (Req 2.7, 2.8)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("flag", ["on", "off"])
def test_is_superuser_same_flow(flag: str) -> None:
    fake = FakeConnect(is_superuser=flag)
    session = open_readonly(_target(_password()), sql_source=_sql_source(), connect=fake)
    conn = fake.connections[0]
    assert session.info is not None
    assert session.info.is_superuser is (flag == "on")
    assert conn.events[0] == ("set_session", {"readonly": True, "autocommit": True})
    assert _executed(conn) == [f"SHOW {p}" for p in DEFAULT_SHOW_PARAMS] + [VERSION_SQL.rstrip(";")]
    session.close()


def test_is_superuser_does_not_change_call_sequence() -> None:
    sequences = []
    for flag in ("on", "off"):
        fake = FakeConnect(is_superuser=flag)
        session = open_readonly(_target(_password()), sql_source=_sql_source(), connect=fake)
        conn = fake.connections[0]
        sequences.append(list(conn.events))
        session.close()
    assert sequences[0] == sequences[1]
