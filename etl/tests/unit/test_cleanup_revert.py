"""Unit test hoàn nguyên Phase 3 sau khi spec ``dwh-supabase-target`` bị hủy (dwh-cleanup-start-fix,
task 2.6; Req 2.1–2.8).

Mọi host, IP, cổng, mật khẩu giả đều sinh lúc chạy (IP dựng từ số nguyên, tên miền ghép từ mảnh);
test chỉ dùng dict môi trường tường minh và hàm ``connect`` giả, không đọc Env_File hay
``os.environ``, không mở kết nối nào.
"""

from __future__ import annotations

import ast
import dataclasses
import ipaddress
import secrets
from pathlib import Path
from typing import Any

import pytest

from etl_pipeline import dwh_target
from etl_pipeline.config_etl import dwh_mask_values, read_dwh_config
from etl_pipeline.dwh_target import (
    APPLICATION_NAME,
    CONNECT_TIMEOUT_S,
    DwhTargetError,
    ExternalTarget,
    make_target,
)
from etl_pipeline.models import DwhDbConfig
from tests.conftest import FakeConnection

ETL_DIR = Path(__file__).resolve().parents[2]
REPO_ROOT = ETL_DIR.parent
SCANNED_PACKAGES = ("etl", "analytics", "ops")
SKIPPED_DIRS = frozenset({"local", "__pycache__", ".pytest_cache", ".venv", ".hypothesis"})
REMOVED_MODULES = ("supabase_endpoint", "env_edit", "net_probe")
SSL_VARS = ("DWH_DB_SSLMODE", "DWH_DB_SSLROOTCERT")


# ---------------------------------------------------------------------------
# Sinh giá trị lúc chạy
# ---------------------------------------------------------------------------


def _token() -> str:
    return secrets.token_hex(8)


def _port() -> int:
    return 1024 + secrets.randbelow(60000)


def _private_ip() -> str:
    return str(ipaddress.IPv4Address((10 << 24) | (1 + secrets.randbelow((1 << 24) - 2))))


def _hostname() -> str:
    return ".".join(("dwh-" + _token(), "example", "internal"))


def _pooler_like_host() -> str:
    return ".".join(("aws-0-" + _token(), "pooler", "supa" + "base", "com"))


def _password() -> str:
    return "pw-" + secrets.token_urlsafe(12)


def _env(host: str, port: int, password: str) -> dict[str, str]:
    return {
        "DWH_DB_HOST": host,
        "DWH_DB_PORT": str(port),
        "DWH_DB_NAME": "db_" + _token(),
        "DWH_DB_USER": "u_" + _token(),
        "DWH_DB_PASSWORD": password,
    }


def _cfg(host: str | None = None, port: int | None = None, password: str | None = None) -> DwhDbConfig:
    return DwhDbConfig(
        host=host or _private_ip(),
        port=port or _port(),
        dbname="db_" + _token(),
        user="u_" + _token(),
        password=password or _password(),
    )


def _ccp_endpoint() -> tuple[str, int]:
    """Endpoint CCP giả luôn khác đích (host riêng)."""
    return _hostname(), _port()


class RecordingConnect:
    """``connect`` giả: ghi kwargs, trả ``FakeConnection`` báo phiên bản cho trước."""

    def __init__(self, version: str = "16.4", num: int = 160004) -> None:
        self.version = version
        self.num = num
        self.calls: list[dict[str, Any]] = []
        self.connections: list[FakeConnection] = []

    def __call__(self, **kwargs: Any) -> FakeConnection:
        self.calls.append(dict(kwargs))
        conn = FakeConnection({"current_setting": [(self.version, self.num)]})
        self.connections.append(conn)
        return conn


# ---------------------------------------------------------------------------
# Req 2.1, 2.2: module Supabase không còn và không bị import
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", REMOVED_MODULES)
def test_removed_module_files_absent(name: str) -> None:
    assert not (ETL_DIR / "etl_pipeline" / f"{name}.py").exists()


@pytest.mark.parametrize(
    "rel", ["tests/unit/test_config_etl_ssl.py", "tests/property/test_sb_p05_probe.py"]
)
def test_removed_test_files_absent(rel: str) -> None:
    assert not (ETL_DIR / rel).exists()


def _python_files() -> list[Path]:
    files: list[Path] = []
    for pkg in SCANNED_PACKAGES:
        root = REPO_ROOT / pkg
        for path in root.rglob("*.py"):
            rel_parts = path.relative_to(root).parts[:-1]
            if SKIPPED_DIRS.intersection(rel_parts):
                continue
            files.append(path)
    return files


def _imported_names(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.update(alias.name.split("."))
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                names.update(node.module.split("."))
            for alias in node.names:
                names.add(alias.name)
    return names


def test_no_import_of_removed_modules() -> None:
    files = _python_files()
    assert files, "không tìm thấy file .py nào để quét"
    offenders: list[str] = []
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
        hit = _imported_names(tree).intersection(REMOVED_MODULES)
        if hit:
            offenders.append(f"{path.relative_to(REPO_ROOT).as_posix()}: {sorted(hit)}")
    assert offenders == []


# ---------------------------------------------------------------------------
# Req 2.3: DwhDbConfig
# ---------------------------------------------------------------------------


def test_dwh_db_config_has_exactly_five_fields() -> None:
    names = [f.name for f in dataclasses.fields(DwhDbConfig)]
    assert names == ["host", "port", "dbname", "user", "password"]


def test_dwh_db_config_repr_and_str_mask_host_and_password() -> None:
    host, password = _hostname(), _password()
    cfg = _cfg(host=host, password=password)
    for text in (repr(cfg), str(cfg), f"{cfg}", repr([cfg])):
        assert host not in text
        assert password not in text
        assert cfg.dbname in text


# ---------------------------------------------------------------------------
# Req 2.4, 2.5: read_dwh_config bỏ qua biến SSL; dwh_mask_values
# ---------------------------------------------------------------------------


def test_read_dwh_config_ignores_ssl_vars() -> None:
    env = _env(_hostname(), _port(), _password())
    with_ssl = dict(env)
    with_ssl[SSL_VARS[0]] = "verify-" + "full"
    with_ssl[SSL_VARS[1]] = str(Path("certs") / (_token() + ".crt"))
    assert read_dwh_config(with_ssl) == read_dwh_config(env)


def test_read_dwh_config_ssl_vars_alone_do_not_select_external() -> None:
    assert read_dwh_config({SSL_VARS[0]: "require", SSL_VARS[1]: _token()}) is None


def test_dwh_mask_values_is_password_then_host() -> None:
    host, password = _private_ip(), _password()
    assert dwh_mask_values(_cfg(host=host, password=password)) == (password, host)
    assert dwh_mask_values(None) == ()


# ---------------------------------------------------------------------------
# Req 2.6–2.8: ExternalTarget
# ---------------------------------------------------------------------------


def test_external_connect_passes_exactly_seven_kwargs() -> None:
    cfg = _cfg()
    rec = RecordingConnect()
    target = ExternalTarget(cfg, ccp_endpoint=_ccp_endpoint(), connect=rec)
    target.connect()
    assert rec.calls == [
        {
            "host": cfg.host,
            "port": cfg.port,
            "dbname": cfg.dbname,
            "user": cfg.user,
            "password": cfg.password,
            "connect_timeout": CONNECT_TIMEOUT_S,
            "application_name": APPLICATION_NAME,
        }
    ]


@pytest.mark.parametrize(("version", "num"), [("15.8", 150008), ("17.2", 170002)])
def test_external_start_rejects_other_major(version: str, num: int) -> None:
    rec = RecordingConnect(version, num)
    target = ExternalTarget(_cfg(), ccp_endpoint=_ccp_endpoint(), connect=rec)
    with pytest.raises(DwhTargetError) as info:
        target.start()
    assert info.value.cause == "MAJOR_VERSION"
    assert all(c.closed for c in rec.connections)


def test_external_start_accepts_major_16() -> None:
    rec = RecordingConnect("16.4", 160004)
    status = ExternalTarget(_cfg(), ccp_endpoint=_ccp_endpoint(), connect=rec).start()
    assert status.state == "RUNNING"
    assert status.kind == "EXTERNAL"
    assert status.major == 16


class _ConnectBoom(Exception):
    pass


def test_external_connect_failure_detail_is_class_name_only() -> None:
    host, port, password = _hostname(), _port(), _password()
    cfg = _cfg(host=host, port=port, password=password)

    def failing_connect(**kwargs: Any) -> Any:
        raise _ConnectBoom(f"could not connect to {kwargs['host']}:{kwargs['port']} with {kwargs['password']}")

    target = ExternalTarget(cfg, ccp_endpoint=_ccp_endpoint(), connect=failing_connect)
    with pytest.raises(DwhTargetError) as info:
        target.connect()
    err = info.value
    assert err.cause == "CONNECT_FAILED"
    assert err.detail == "_ConnectBoom"
    assert err.__cause__ is None
    for text in (str(err), repr(err)):
        assert host not in text
        assert str(port) not in text
        assert password not in text


def test_make_target_accepts_port_6543_as_external() -> None:
    cfg = _cfg(host=_pooler_like_host(), port=6543)
    target = make_target(_ccp_endpoint(), cfg, connect=RecordingConnect())
    assert isinstance(target, ExternalTarget)


def test_removed_supabase_symbols_absent_from_dwh_target() -> None:
    for name in (
        "SESSION_TIMEOUT",
        "CONNECT_ERROR_CODES",
        "classify_connect_error",
        "_require_major_in",
        "_client_ssl_in_use",
        "_set_session_timeouts",
    ):
        assert not hasattr(dwh_target, name), name
        assert name not in dwh_target.__all__
