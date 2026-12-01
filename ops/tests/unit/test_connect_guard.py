"""Self-test cho Test_Connect_Guard của ``ops/tests/conftest.py`` (Phase 5; cùng guard của Phase 3/4,
giữ lại sau khi spec dwh-supabase-target bị hủy; dwh-cleanup-start-fix PA-CL-06).

- Guard đang hoạt động thay ``psycopg2.connect``; lời gọi tới host không loopback bị chặn **trước** khi
  driver được gọi (driver gốc được thay bằng recorder trong test nên không bao giờ có kết nối mạng).
- Các dạng tham số: keyword, ``dsn`` key=value, URI, nhiều host, ``hostaddr``, ``service``,
  ``PGHOST``/``PGHOSTADDR``/``PGSERVICE`` khi thiếu host. Loopback (IPv4/IPv6/IPv4-mapped), socket cục
  bộ và host mặc định được cho qua.
- Thông báo chặn không chứa host, cổng, user hay mật khẩu.
- ``DWH_DB_*``/``DWH_READER_*`` không có trong ``os.environ``.
- Env_File được bảo vệ: đọc qua ``Path.read_text``/``read_bytes`` (đường mà mọi bộ đọc Env_File dùng,
  gồm ``local_dwh.read_env`` của Phase 4 mà ``dwh_session`` dùng) bỏ dòng ``DWH_DB_*``/``DWH_READER_*``;
  ghi, đổi tên, xóa bị chặn. Kiểm trên Env_File tạm trong ``tmp_path``; Env_File thật không bao giờ
  được đọc trong test này.

Host, IP, cổng, mật khẩu đều dựng lúc chạy.
"""

from __future__ import annotations

import os
import random
import secrets
from collections.abc import Callable
from pathlib import Path
from typing import Any

import psycopg2
import pytest

from dwh_ops.reuse import reused

from ..conftest import (
    CONNECT_BLOCKED_MESSAGE,
    ENV_WRITE_BLOCKED_MESSAGE,
    GUARDED_ENV_PREFIXES,
    REAL_ENV_PATH,
    ConnectGuard,
    EnvFileGuard,
    clear_guarded_env,
    strip_guarded_env_lines,
)

Failed = pytest.fail.Exception


def read_env(path: Path, environ: dict[str, str]) -> dict[str, str]:
    """``local_dwh.read_env`` của Phase 4 (bộ đọc Env_File mà Ops_Tool dùng qua ``dwh_session``)."""
    return reused().read_env(path, environ)


# ---------------------------------------------------------------------------
# Giá trị dựng lúc chạy
# ---------------------------------------------------------------------------


def _octet() -> str:
    return str(random.randint(1, 254))


def _private_ip() -> str:
    return ".".join(("10", _octet(), _octet(), _octet()))


def _public_like_ip() -> str:
    return ".".join(("203", "0", "113", _octet()))


def _loopback_v4() -> str:
    return ".".join(("127", "0", "0", "1"))


def _loopback_v6() -> str:
    return "::" + "1"


def _supabase_like_host() -> str:
    return ".".join(("db", secrets.token_hex(10), "supa" + "base", "co"))


def _port() -> int:
    return random.randint(20000, 65000)


def _password() -> str:
    return "pw-" + secrets.token_urlsafe(16)


class Recorder:
    """Thay driver gốc: ghi lại lời gọi, không mở kết nối."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, dict[str, Any]]] = []
        self.result = object()

    def __call__(self, dsn: Any = None, **kwargs: Any) -> Any:
        self.calls.append((dsn, dict(kwargs)))
        return self.result


def _assert_clean(message: str, *values: Any) -> None:
    for value in values:
        assert str(value) not in message


# ---------------------------------------------------------------------------
# Guard đã cài cho phiên
# ---------------------------------------------------------------------------


def test_session_guard_replaces_psycopg2_connect(connect_guard: ConnectGuard) -> None:
    assert psycopg2.connect is connect_guard
    assert connect_guard.original is not None and connect_guard.original is not connect_guard


def test_session_guard_blocks_non_loopback_before_driver(
    connect_guard: ConnectGuard, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = Recorder()
    monkeypatch.setattr(connect_guard, "original", recorder)
    host, port, user, password = _supabase_like_host(), _port(), "u" + secrets.token_hex(4), _password()
    before = connect_guard.blocked
    with pytest.raises(Failed) as info:
        psycopg2.connect(host=host, port=port, dbname="postgres", user=user, password=password)
    connect_guard.acknowledge()
    assert recorder.calls == []
    assert connect_guard.blocked == before + 1
    message = str(info.value)
    assert message == CONNECT_BLOCKED_MESSAGE
    _assert_clean(message, host, port, user, password)


def test_session_guard_blocks_writes_to_real_env_file(connect_guard: ConnectGuard, tmp_path: Path) -> None:
    # Nguồn không tồn tại: kể cả khi guard hỏng, os.replace chỉ raise FileNotFoundError, không đụng .env.
    missing = tmp_path / ("missing-" + secrets.token_hex(4))
    with pytest.raises(Failed) as info:
        os.replace(missing, REAL_ENV_PATH)
    connect_guard.acknowledge()
    assert str(info.value) == ENV_WRITE_BLOCKED_MESSAGE


def test_guarded_env_vars_absent_from_process_environment() -> None:
    present = sorted(k for k in os.environ if k.upper().startswith(GUARDED_ENV_PREFIXES))
    assert present == []


def test_clear_guarded_env_removes_only_guarded_names() -> None:
    env = {
        "DWH_DB_HOST": "x",
        "DWH_DB_SSLMODE": "x",
        "DWH_READER_PASSWORD": "x",
        "OTHER_DB_HOST": "keep",
        "DWH_OTHER": "keep",
    }
    clear_guarded_env(env)
    assert sorted(env) == ["DWH_OTHER", "OTHER_DB_HOST"]


# ---------------------------------------------------------------------------
# Quy tắc chặn/cho qua (guard riêng, driver là recorder)
# ---------------------------------------------------------------------------

Case = Callable[[], tuple[Any, dict[str, Any]]]

BLOCKED: dict[str, Case] = {
    "kw_private_ip": lambda: (None, {"host": _private_ip(), "port": _port(), "password": _password()}),
    "kw_supabase_like": lambda: (None, {"host": _supabase_like_host(), "port": _port(), "password": _password()}),
    "kw_localhost_name": lambda: (None, {"host": "local" + "host", "port": _port()}),
    "dsn_keyword": lambda: (f"host={_public_like_ip()} port={_port()} dbname=postgres password={_password()}", {}),
    "dsn_uri": lambda: ("postgresql" + "://" + f"u:{_password()}@{_supabase_like_host()}:{_port()}/postgres", {}),
    "kw_overrides_loopback_dsn": lambda: (f"host={_loopback_v4()} port={_port()}", {"host": _private_ip()}),
    "multi_host": lambda: (None, {"host": f"{_loopback_v4()},{_supabase_like_host()}", "port": _port()}),
    "hostaddr_external": lambda: (None, {"host": _loopback_v4(), "hostaddr": _private_ip(), "port": _port()}),
    "service": lambda: (None, {"service": "svc" + secrets.token_hex(3)}),
    "mapped_non_loopback": lambda: (None, {"host": "::ffff:" + _private_ip(), "port": _port()}),
    "unparseable_dsn": lambda: ("host=" + _loopback_v4() + " = =", {}),
}

ALLOWED: dict[str, Case] = {
    "kw_loopback_v4": lambda: (None, {"host": _loopback_v4(), "port": _port(), "user": "postgres"}),
    "kw_loopback_v6": lambda: (None, {"host": _loopback_v6(), "port": _port()}),
    "kw_loopback_mapped": lambda: (None, {"host": "::ffff:" + _loopback_v4(), "port": _port()}),
    "kw_loopback_range": lambda: (None, {"host": ".".join(("127", _octet(), _octet(), _octet())), "port": _port()}),
    "dsn_keyword_loopback": lambda: (f"host={_loopback_v4()} port={_port()} dbname=postgres", {}),
    "dsn_uri_loopback": lambda: ("postgresql" + "://" + f"postgres@{_loopback_v4()}:{_port()}/postgres", {}),
    "unix_socket_dir": lambda: (None, {"host": "/tmp/pg-" + secrets.token_hex(3), "port": _port()}),
    "windows_socket_dir": lambda: (None, {"host": "C" + ":\\pg-" + secrets.token_hex(3), "port": _port()}),
    "default_host": lambda: (None, {"dbname": "postgres"}),
    "hostaddr_loopback": lambda: (None, {"hostaddr": _loopback_v4(), "port": _port()}),
}


@pytest.mark.parametrize("case", sorted(BLOCKED))
def test_guard_blocks(case: str) -> None:
    dsn, kwargs = BLOCKED[case]()
    recorder = Recorder()
    guard = ConnectGuard(recorder, environ={})
    with pytest.raises(Failed) as info:
        guard(dsn, **kwargs)
    assert recorder.calls == []
    assert guard.blocked == 1
    message = str(info.value)
    assert message == CONNECT_BLOCKED_MESSAGE
    _assert_clean(message, *(v for v in kwargs.values() if v is not None))
    if dsn is not None:
        _assert_clean(message, dsn)


@pytest.mark.parametrize("case", sorted(ALLOWED))
def test_guard_allows_loopback_and_local_socket(case: str) -> None:
    dsn, kwargs = ALLOWED[case]()
    recorder = Recorder()
    guard = ConnectGuard(recorder, environ={})
    assert guard(dsn, **kwargs) is recorder.result
    assert guard.blocked == 0
    assert len(recorder.calls) == 1
    called_dsn, called_kwargs = recorder.calls[0]
    assert called_dsn == dsn
    for key, value in kwargs.items():
        assert called_kwargs[key] == value


@pytest.mark.parametrize(
    "environ",
    [
        pytest.param(lambda: {"PGHOST": _supabase_like_host()}, id="PGHOST"),
        pytest.param(lambda: {"PGHOSTADDR": _private_ip()}, id="PGHOSTADDR"),
        pytest.param(lambda: {"PGSERVICE": "svc" + secrets.token_hex(3)}, id="PGSERVICE"),
    ],
)
def test_guard_checks_libpq_env_when_host_omitted(environ: Callable[[], dict[str, str]]) -> None:
    env = environ()
    recorder = Recorder()
    guard = ConnectGuard(recorder, environ=env)
    with pytest.raises(Failed) as info:
        guard(dbname="postgres")
    assert recorder.calls == []
    _assert_clean(str(info.value), *env.values())


def test_guard_allows_loopback_pghost() -> None:
    recorder = Recorder()
    guard = ConnectGuard(recorder, environ={"PGHOST": _loopback_v4()})
    assert guard(dbname="postgres") is recorder.result


# ---------------------------------------------------------------------------
# Env_File được bảo vệ (Env_File tạm trong tmp_path)
# ---------------------------------------------------------------------------


def test_strip_guarded_env_lines_keeps_other_lines_byte_for_byte() -> None:
    value = secrets.token_hex(6)
    kept = [
        "# comment DWH_DB_HOST=" + value + "\n",
        "OTHER_HOST=" + value + "\r\n",
        "\n",
        "OTHER=DWH_DB_HOST\n",
        "DWH_OTHER=" + value + "\n",
    ]
    dropped = [
        "DWH_DB_HOST=" + value + "\n",
        "export DWH_READER_PASSWORD=" + value + "\r\n",
        "  DWH_DB_PASSWORD = " + value + "\n",
        "DWH_DB_SSLMODE=require",
    ]
    text = kept[0] + dropped[0] + kept[1] + dropped[1] + kept[2] + kept[3] + dropped[2] + kept[4] + dropped[3]
    assert strip_guarded_env_lines(text) == "".join(kept)


def _write_env(path: Path, *, bom: bool = False) -> dict[str, str]:
    values = {
        "DWH_DB_HOST": _supabase_like_host(),
        "DWH_DB_PORT": str(_port()),
        "DWH_DB_NAME": "postgres",
        "DWH_DB_USER": "postgres",
        "DWH_DB_PASSWORD": _password(),
        "DWH_READER_PASSWORD": _password(),
    }
    lines = ["# local\n", "OTHER_NAME=db" + secrets.token_hex(3) + "\n"]
    lines += [f"{k}={v}\n" for k, v in values.items()]
    data = "".join(lines).encode("utf-8")
    path.write_bytes((b"\xef\xbb\xbf" if bom else b"") + data)
    return values


def test_protected_env_file_reads_drop_dwh_keys(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    values = _write_env(env_file, bom=True)
    with pytest.MonkeyPatch.context() as mp:
        EnvFileGuard(env_file, ConnectGuard()).install(mp)
        text = env_file.read_text(encoding="utf-8-sig")
        data = env_file.read_bytes()
        merged = read_env(env_file, {})
    for value in values.values():
        if value != "postgres":
            assert value not in text
            assert value.encode() not in data
    assert "OTHER_NAME=" in text and text.startswith("# local\n")
    assert data.startswith(b"\xef\xbb\xbf# local\n")
    assert sorted(merged) == []


def test_unprotected_env_file_reads_unchanged(tmp_path: Path) -> None:
    protected = tmp_path / ".env"
    other_dir = tmp_path / "other"
    other_dir.mkdir()
    other = other_dir / ".env"
    _write_env(other)
    raw = other.read_bytes()
    with pytest.MonkeyPatch.context() as mp:
        EnvFileGuard(protected, ConnectGuard()).install(mp)
        assert other.read_bytes() == raw
        assert sorted(read_env(other, {})) == [
            "DWH_DB_HOST",
            "DWH_DB_NAME",
            "DWH_DB_PASSWORD",
            "DWH_DB_PORT",
            "DWH_DB_USER",
        ]


def test_protected_env_file_writes_blocked(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    _write_env(env_file)
    before = env_file.read_bytes()
    spare = tmp_path / "spare.txt"
    spare.write_text("x", encoding="utf-8")
    attempts: list[Callable[[], Any]] = [
        lambda: open(env_file, "w", encoding="utf-8"),
        lambda: open(env_file, "ab"),
        lambda: env_file.write_text("", encoding="utf-8"),
        lambda: env_file.open("r+b"),
        lambda: open(tmp_path / (".env.bak-" + secrets.token_hex(3)), "x", encoding="utf-8"),
        lambda: os.open(tmp_path / (".env.tmp-" + secrets.token_hex(3)), os.O_CREAT | os.O_WRONLY),
        lambda: os.replace(spare, env_file),
        lambda: os.rename(env_file, tmp_path / "moved"),
        lambda: os.remove(env_file),
        lambda: env_file.unlink(),
    ]
    guard = ConnectGuard()
    with pytest.MonkeyPatch.context() as mp:
        EnvFileGuard(env_file, guard).install(mp)
        for attempt in attempts:
            with pytest.raises(Failed) as info:
                attempt()
            assert str(info.value) == ENV_WRITE_BLOCKED_MESSAGE
        # File khác vẫn ghi được; đọc Env_File vẫn được.
        (tmp_path / "ok.txt").write_text("ok", encoding="utf-8")
        with open(env_file, "rb") as fh:
            fh.read(1)
    assert guard.blocked == len(attempts)
    assert env_file.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == [".env", "ok.txt", "spare.txt"]


def test_ops_env_readers_never_see_dwh_db_keys_from_real_env_file() -> None:
    """Bộ đọc Env_File của Ops_Tool (qua Phase 4) không thấy ``DWH_DB_*`` của Env_File thật.

    Không in hay so sánh giá trị: chỉ kiểm tập tên biến trả về là rỗng.
    """
    assert sorted(read_env(REAL_ENV_PATH, {})) == []
