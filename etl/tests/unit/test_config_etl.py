"""Unit test cho chọn DWH_Target và chặn trùng nguồn (``etl_pipeline.config_etl``; Req 1.4, 3.1, 3.3, 3.4).

Mọi giá trị host, IP, cổng, mật khẩu đều sinh lúc chạy (IP dựng từ số nguyên); test chỉ dùng dict
môi trường tường minh, không đọc Env_File hay ``os.environ``.
"""

from __future__ import annotations

import ipaddress
import secrets

import pytest

from etl_pipeline.config_etl import (
    DWH_HOST_VAR,
    DWH_VARS,
    DwhConfigError,
    choose_target_kind,
    is_unset,
    normalize_host,
    read_dwh_config,
    same_endpoint,
)
from etl_pipeline.models import MASKED, DwhDbConfig

# ---------------------------------------------------------------------------
# Sinh giá trị lúc chạy
# ---------------------------------------------------------------------------


def _token() -> str:
    return secrets.token_hex(8)


def _port() -> int:
    return 1024 + secrets.randbelow(65535 - 1024)


def _ipv4(first_octet: int) -> ipaddress.IPv4Address:
    """IPv4 có octet đầu cho trước, ba octet sau ngẫu nhiên (dựng từ số nguyên)."""
    return ipaddress.IPv4Address((first_octet << 24) | (1 + secrets.randbelow((1 << 24) - 2)))


def _private_ipv4() -> ipaddress.IPv4Address:
    return _ipv4(10)


def _ipv6() -> ipaddress.IPv6Address:
    # Tiền tố ULA fd00::/16, nhóm thứ hai bằng 0 (dạng rút gọn luôn khác dạng đầy đủ),
    # tránh rơi vào loopback/IPv4-mapped.
    return ipaddress.IPv6Address((0xFD00 << 112) | secrets.randbits(96) | (1 << 16))


def _loopback_name() -> str:
    return "local" + "host"


def _hostname() -> str:
    return f"dwh-{_token()}.internal"


def _full_env() -> dict[str, str]:
    return {
        "DWH_DB_HOST": _hostname(),
        "DWH_DB_PORT": str(_port()),
        "DWH_DB_NAME": f"db_{_token()}",
        "DWH_DB_USER": f"user_{_token()}",
        "DWH_DB_PASSWORD": f"pw-{secrets.token_urlsafe(16)}",
    }


# ---------------------------------------------------------------------------
# is_unset
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", [None, "", "   ", "\t\n", "<set-me>", "  <x>  "])
def test_is_unset_true(value):
    assert is_unset(value) is True


@pytest.mark.parametrize("value", ["a", " a ", "<", ">", "<a", "a>"])
def test_is_unset_false(value):
    assert is_unset(value) is False


# ---------------------------------------------------------------------------
# read_dwh_config: không có DWH_DB_HOST → Embedded_PG (Req 3.1)
# ---------------------------------------------------------------------------


def test_read_dwh_config_empty_env_returns_none():
    assert read_dwh_config({}) is None


@pytest.mark.parametrize("host_value", [None, "", "  ", "<dwh-host>"])
def test_read_dwh_config_host_unset_returns_none_even_with_other_vars(host_value):
    env = _full_env()
    if host_value is None:
        del env[DWH_HOST_VAR]
    else:
        env[DWH_HOST_VAR] = host_value
    assert read_dwh_config(env) is None


def test_read_dwh_config_ignores_unrelated_vars():
    env = {"CCP_DB_HOST": _hostname(), "CCP_DB_PORT": str(_port()), "OTHER": _token()}
    assert read_dwh_config(env) is None


# ---------------------------------------------------------------------------
# read_dwh_config: có DWH_DB_HOST → đích ngoài (Req 3.4)
# ---------------------------------------------------------------------------


def test_read_dwh_config_full_env_builds_config():
    env = _full_env()
    cfg = read_dwh_config(env)
    assert isinstance(cfg, DwhDbConfig)
    assert cfg.host == env["DWH_DB_HOST"]
    assert cfg.port == int(env["DWH_DB_PORT"])
    assert cfg.dbname == env["DWH_DB_NAME"]
    assert cfg.user == env["DWH_DB_USER"]
    assert cfg.password == env["DWH_DB_PASSWORD"]


def test_read_dwh_config_strips_values_but_keeps_password_verbatim():
    env = _full_env()
    raw = {k: v for k, v in env.items()}
    padded = {k: f"  {v}  " for k, v in raw.items()}
    cfg = read_dwh_config(padded)
    assert cfg is not None
    assert cfg.host == raw["DWH_DB_HOST"]
    assert cfg.port == int(raw["DWH_DB_PORT"])
    assert cfg.dbname == raw["DWH_DB_NAME"]
    assert cfg.user == raw["DWH_DB_USER"]
    assert cfg.password == padded["DWH_DB_PASSWORD"]


@pytest.mark.parametrize("port", [1, 65535])
def test_read_dwh_config_port_boundaries_valid(port):
    env = _full_env()
    env["DWH_DB_PORT"] = str(port)
    cfg = read_dwh_config(env)
    assert cfg is not None and cfg.port == port


@pytest.mark.parametrize("name", [n for n in DWH_VARS if n != DWH_HOST_VAR])
@pytest.mark.parametrize("mode", ["absent", "empty", "placeholder"])
def test_read_dwh_config_missing_var_raises_with_name(name, mode):
    env = _full_env()
    if mode == "absent":
        del env[name]
    elif mode == "empty":
        env[name] = "  "
    else:
        env[name] = f"<{_token()}>"
    with pytest.raises(DwhConfigError) as exc_info:
        read_dwh_config(env)
    err = exc_info.value
    assert err.missing == [name]
    assert err.invalid == []
    assert name in str(err)
    for key, value in env.items():
        if key != name:
            assert value not in str(err)


def test_read_dwh_config_reports_all_missing_vars_in_order():
    env = {DWH_HOST_VAR: _hostname()}
    with pytest.raises(DwhConfigError) as exc_info:
        read_dwh_config(env)
    assert exc_info.value.missing == [n for n in DWH_VARS if n != DWH_HOST_VAR]
    assert env[DWH_HOST_VAR] not in str(exc_info.value)


@pytest.mark.parametrize(
    "port_text",
    [
        "0",
        "65536",
        "-1",
        "+5432",
        "54x2",
        "5432.0",
        "1e3",
        "\u0665\u0664\u0663\u0662",  # chữ số không phải ASCII
        str(65536 + secrets.randbelow(10**6)),
    ],
)
def test_read_dwh_config_invalid_port_raises_without_value(port_text):
    env = _full_env()
    env["DWH_DB_PORT"] = port_text
    with pytest.raises(DwhConfigError) as exc_info:
        read_dwh_config(env)
    err = exc_info.value
    assert err.invalid == ["DWH_DB_PORT"]
    assert err.missing == []
    message = str(err)
    assert "DWH_DB_PORT" in message
    assert port_text not in message
    assert env["DWH_DB_PASSWORD"] not in message
    assert env["DWH_DB_HOST"] not in message


def test_read_dwh_config_missing_and_invalid_reported_together():
    env = _full_env()
    env["DWH_DB_PORT"] = "0"
    del env["DWH_DB_PASSWORD"]
    with pytest.raises(DwhConfigError) as exc_info:
        read_dwh_config(env)
    err = exc_info.value
    assert err.missing == ["DWH_DB_PASSWORD"]
    assert err.invalid == ["DWH_DB_PORT"]
    assert "DWH_DB_PASSWORD" in str(err) and "DWH_DB_PORT" in str(err)


def test_dwh_config_error_message_contains_only_names():
    err = DwhConfigError(missing=["DWH_DB_USER"], invalid=["DWH_DB_PORT"])
    assert "DWH_DB_USER" in str(err)
    assert "DWH_DB_PORT" in str(err)
    assert str(DwhConfigError())  # vẫn có thông báo mặc định


# ---------------------------------------------------------------------------
# choose_target_kind (Req 3.1, 3.4)
# ---------------------------------------------------------------------------


def test_choose_target_kind_embedded_when_no_config():
    assert choose_target_kind(None) == "EMBEDDED"
    assert choose_target_kind(read_dwh_config({})) == "EMBEDDED"


def test_choose_target_kind_external_when_configured():
    cfg = read_dwh_config(_full_env())
    assert choose_target_kind(cfg) == "EXTERNAL"


# ---------------------------------------------------------------------------
# same_endpoint / normalize_host (Req 1.4)
# ---------------------------------------------------------------------------


def test_same_endpoint_identical_host_and_port():
    host, port = _hostname(), _port()
    assert same_endpoint(host, port, host, port) is True


def test_same_endpoint_different_port_is_false():
    host, port = _hostname(), _port()
    other = port + 1 if port < 65535 else port - 1
    assert same_endpoint(host, port, host, other) is False


def test_same_endpoint_different_hosts_is_false():
    port = _port()
    assert same_endpoint(_hostname(), port, _hostname(), port) is False
    a = _private_ipv4()
    b = ipaddress.IPv4Address(int(a) ^ 1)
    assert same_endpoint(str(a), port, str(b), port) is False


def test_same_endpoint_port_accepts_numeric_text_and_rejects_garbage():
    host, port = _hostname(), _port()
    assert same_endpoint(host, port, host, str(port)) is True  # type: ignore[arg-type]
    assert same_endpoint(host, port, host, "x") is False  # type: ignore[arg-type]
    assert same_endpoint(host, port, host, None) is False  # type: ignore[arg-type]


def test_same_endpoint_case_and_trailing_dot_and_whitespace():
    host, port = _hostname(), _port()
    assert same_endpoint(host, port, host.upper(), port) is True
    assert same_endpoint(host, port, host + ".", port) is True
    assert same_endpoint(host, port, f"  {host.title()}.  ", port) is True


def test_same_endpoint_ipv4_literal_variants():
    ip, port = _private_ipv4(), _port()
    text = str(ip)
    assert same_endpoint(text, port, f" {text} ", port) is True
    assert same_endpoint(text, port, f"::ffff:{text}", port) is True
    assert same_endpoint(text, port, f"[::ffff:{text}]", port) is True
    mapped = ipaddress.IPv6Address((0xFFFF << 32) | int(ip))
    assert same_endpoint(mapped.exploded, port, text, port) is True


def test_same_endpoint_ipv6_literal_variants():
    ip, port = _ipv6(), _port()
    compressed, exploded = ip.compressed, ip.exploded
    assert compressed != exploded
    assert same_endpoint(compressed, port, exploded, port) is True
    assert same_endpoint(compressed, port, f"[{exploded.upper()}]", port) is True
    assert same_endpoint(compressed, port, f"{compressed}%eth0", port) is True
    other = ipaddress.IPv6Address(int(ip) ^ 1)
    assert same_endpoint(compressed, port, other.compressed, port) is False


def test_same_endpoint_loopback_equivalence():
    port = _port()
    loopbacks = [
        _loopback_name(),
        _loopback_name().upper() + ".",
        str(ipaddress.IPv4Address((127 << 24) | 1)),
        str(_ipv4(127)),
        str(ipaddress.IPv6Address(1)),
        f"[{ipaddress.IPv6Address(1).exploded}]",
        f"::ffff:{ipaddress.IPv4Address((127 << 24) | 1)}",
    ]
    for a in loopbacks:
        for b in loopbacks:
            assert same_endpoint(a, port, b, port) is True, (a, b)
    assert same_endpoint(loopbacks[0], port, str(_private_ipv4()), port) is False
    assert same_endpoint(loopbacks[0], port, loopbacks[2], port + 1 if port < 65535 else 1) is False


def test_normalize_host_non_loopback_ip_is_canonical():
    ip = _private_ipv4()
    assert normalize_host(f"[::ffff:{ip}]") == str(ip)
    ip6 = _ipv6()
    assert normalize_host(ip6.exploded.upper()) == ip6.compressed


def test_same_endpoint_with_config_from_env():
    """Ghép read_dwh_config + same_endpoint như DWH_Target_Manager sẽ làm."""
    ccp_ip, port = _private_ipv4(), _port()
    env = _full_env()
    env["DWH_DB_HOST"] = f"[::ffff:{ccp_ip}]"
    env["DWH_DB_PORT"] = str(port)
    cfg = read_dwh_config(env)
    assert cfg is not None
    assert same_endpoint(str(ccp_ip), port, cfg.host, cfg.port) is True


# ---------------------------------------------------------------------------
# DwhDbConfig.__repr__ che host/password (Req 3.9)
# ---------------------------------------------------------------------------


def test_dwh_db_config_repr_masks_host_and_password():
    env = _full_env()
    cfg = read_dwh_config(env)
    assert cfg is not None
    for text in (repr(cfg), str(cfg), f"{cfg}", f"{cfg!r}", repr([cfg]), repr({"c": cfg})):
        assert env["DWH_DB_PASSWORD"] not in text
        assert env["DWH_DB_HOST"] not in text
        assert MASKED in text
        assert env["DWH_DB_PORT"] in text
        assert env["DWH_DB_NAME"] in text
        assert env["DWH_DB_USER"] in text


def test_dwh_db_config_repr_masks_ip_host():
    ip = _private_ipv4()
    password = secrets.token_urlsafe(12)
    cfg = DwhDbConfig(host=str(ip), port=_port(), dbname="d", user="u", password=password)
    text = repr(cfg)
    assert str(ip) not in text
    assert password not in text
