"""Property 2: Thiếu biến chỉ báo tên; Reserved_Variables không bắt buộc.

**Validates: Requirements 1.5, 1.6, 2.1**

Mọi giá trị biến được sinh lúc chạy (không có Secret hay host thật trong mã nguồn).
Env_File luôn nằm trong thư mục tạm; test không bao giờ đọc ``.env`` thật và luôn
truyền ``environ`` tường minh (không đọc ``os.environ``).
"""

# Feature: dwh-phase1-database-discovery, Property 2: Thiếu biến chỉ báo tên; Reserved_Variables không bắt buộc

from __future__ import annotations

import string
from pathlib import Path

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from dwh_discovery.config import (
    REQUIRED_VARS,
    RESERVED_VARS,
    ConfigError,
    load_config,
)

_BODY_ALPHABET = string.ascii_letters + string.digits + "._-"
_SENTINEL = "\u00a7"  # '§' không xuất hiện trong thông báo lỗi của ConfigError

_UNSET_FORMS = ("absent", "empty", "blank", "placeholder")


def _unset_value(form: str, body: str) -> str | None:
    if form == "absent":
        return None
    if form == "empty":
        return ""
    if form == "blank":
        return "   "
    return f"<{body}>"


@st.composite
def _value(draw: st.DrawFn, tag: str) -> str:
    """Giá trị duy nhất theo ``tag``, có sentinel để kiểm tra không lọt vào thông báo lỗi."""
    body = draw(st.text(alphabet=_BODY_ALPHABET, min_size=1, max_size=16))
    return f"{_SENTINEL}{tag}{_SENTINEL}{body}"


@st.composite
def _port_value(draw: st.DrawFn) -> tuple[str, bool]:
    """``(giá trị, hợp lệ?)`` cho CCP_DB_PORT khi biến có mặt."""
    if draw(st.booleans()):
        return str(draw(st.integers(min_value=1, max_value=65535))), True
    return draw(_value("port")), False


@st.composite
def _unset_pair(draw: st.DrawFn) -> tuple[str | None, str | None]:
    """``(giá trị trong file, giá trị trong environ)`` cho một biến bị coi là chưa đặt."""
    body = draw(st.text(alphabet=_BODY_ALPHABET, min_size=1, max_size=8))
    return (
        _unset_value(draw(st.sampled_from(_UNSET_FORMS)), body),
        _unset_value(draw(st.sampled_from(_UNSET_FORMS)), body),
    )


@st.composite
def _set_pair(draw: st.DrawFn, value: str, tag: str) -> tuple[str | None, str | None]:
    """Đặt ``value`` vào file, environ, hoặc cả hai (file có giá trị khác, environ thắng)."""
    where = draw(st.sampled_from(("file", "environ", "both")))
    if where == "file":
        return value, None
    if where == "environ":
        return None, value
    return draw(_value(tag + "f")), value


def _write_env(tmp_path: Path, file_vars: dict[str, str]) -> Path:
    env_path = tmp_path / "test.env"
    lines = ["# env tạm cho property test"] + [f"{k}={v}" for k, v in file_vars.items()]
    env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return env_path


def _place(name: str, pair: tuple[str | None, str | None], file_vars: dict, environ: dict) -> None:
    file_value, env_value = pair
    if file_value is not None:
        file_vars[name] = file_value
    if env_value is not None:
        environ[name] = env_value


@st.composite
def _missing_scenario(draw: st.DrawFn):
    removed = draw(
        st.lists(st.sampled_from(REQUIRED_VARS), min_size=1, unique=True).map(
            lambda xs: sorted(xs, key=REQUIRED_VARS.index)
        )
    )
    file_vars: dict[str, str] = {}
    environ: dict[str, str] = {}
    all_values: list[str] = []
    port_valid = True
    for i, name in enumerate(REQUIRED_VARS):
        if name in removed:
            pair = draw(_unset_pair())
        else:
            if name == "CCP_DB_PORT":
                value, port_valid = draw(_port_value())
            else:
                value = draw(_value(f"r{i}"))
            pair = draw(_set_pair(value, f"r{i}"))
        _place(name, pair, file_vars, environ)
        all_values.extend(v for v in pair if v)
    # Các biến còn lại (Reserved_Variables và ENV_LABEL) mang giá trị ngẫu nhiên.
    for i, name in enumerate((*RESERVED_VARS, "ENV_LABEL")):
        if draw(st.booleans()):
            pair = draw(_set_pair(draw(_value(f"o{i}")), f"o{i}"))
        else:
            pair = draw(_unset_pair())
        _place(name, pair, file_vars, environ)
        all_values.extend(v for v in pair if v)
    port_invalid = "CCP_DB_PORT" not in removed and not port_valid
    return removed, file_vars, environ, all_values, port_invalid


@settings(max_examples=100, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(scenario=_missing_scenario())
def test_missing_required_vars_report_names_only(tmp_path: Path, scenario) -> None:
    removed, file_vars, environ, all_values, port_invalid = scenario
    env_path = _write_env(tmp_path, file_vars)

    try:
        load_config(env_path, environ)
    except ConfigError as err:
        error = err
    else:  # pragma: no cover - thất bại property
        raise AssertionError("load_config phải raise ConfigError khi thiếu biến bắt buộc")

    assert error.missing == removed
    assert error.invalid == (["CCP_DB_PORT"] if port_invalid else [])
    assert error.env_file_missing is False

    rendered = [str(error), repr(error), *(str(a) for a in error.args)]
    for text in rendered:
        for name in removed:
            assert name in str(error)
        for value in all_values:
            assert value.strip() == "" or value not in text, "thông báo lỗi chứa giá trị biến"
        assert _SENTINEL not in text


@st.composite
def _reserved_scenario(draw: st.DrawFn):
    file_vars: dict[str, str] = {}
    environ: dict[str, str] = {}
    ccp: dict[str, str] = {}
    for i, name in enumerate(REQUIRED_VARS):
        if name == "CCP_DB_PORT":
            value = str(draw(st.integers(min_value=1, max_value=65535)))
        else:
            value = draw(_value(f"c{i}"))
        ccp[name] = value
        _place(name, draw(_set_pair(value, f"c{i}")), file_vars, environ)

    exchange: dict[str, str | None] = {}
    for i, name in enumerate(RESERVED_VARS):
        state = draw(st.sampled_from(("value", *_UNSET_FORMS)))
        if state == "value":
            value = draw(_value(f"x{i}"))
            exchange[name] = value
            pair = draw(_set_pair(value, f"x{i}"))
        else:
            exchange[name] = None
            body = draw(st.text(alphabet=_BODY_ALPHABET, min_size=1, max_size=8))
            unset = _unset_value(state, body)
            pair = (unset, None) if draw(st.booleans()) else (None, unset)
        _place(name, pair, file_vars, environ)
    return ccp, exchange, file_vars, environ


@settings(max_examples=100, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(scenario=_reserved_scenario())
def test_reserved_vars_optional_and_never_a_target(tmp_path: Path, scenario) -> None:
    ccp, exchange, file_vars, environ = scenario
    env_path = _write_env(tmp_path, file_vars)

    cfg = load_config(env_path, environ)

    # Chỉ một target kết nối duy nhất là CCP_DB, dựng từ đúng các biến CCP_DB_*.
    assert cfg.targets == (cfg.ccp,)
    assert cfg.ccp.host == ccp["CCP_DB_HOST"]
    assert cfg.ccp.port == int(ccp["CCP_DB_PORT"])
    assert cfg.ccp.dbname == ccp["CCP_DB_NAME"]
    assert cfg.ccp.user == ccp["CCP_DB_USER"]
    assert cfg.ccp.password == ccp["CCP_DB_PASSWORD"]
    assert cfg.source_schema == ccp["SOURCE_SCHEMA"]

    # EXCHANGE_DB_* không bao giờ được dùng làm target hay trường kết nối.
    target_fields = {
        str(getattr(t, f)) for t in cfg.targets for f in ("host", "port", "dbname", "user", "password")
    }
    for value in exchange.values():
        if value is not None:
            assert value not in target_fields

    # EXCHANGE_DB_PASSWORD có giá trị chỉ đi vào tập Secret.
    expected_secrets = [ccp["CCP_DB_PASSWORD"]]
    if exchange["EXCHANGE_DB_PASSWORD"] is not None:
        expected_secrets.append(exchange["EXCHANGE_DB_PASSWORD"])
    assert cfg.secrets == expected_secrets
    for name in ("EXCHANGE_DB_HOST", "EXCHANGE_DB_PORT", "EXCHANGE_DB_NAME", "EXCHANGE_DB_USER"):
        if exchange[name] is not None:
            assert exchange[name] not in cfg.secrets

    # repr không làm lộ password.
    for secret in cfg.secrets:
        assert secret not in repr(cfg)
        assert secret not in repr(cfg.ccp)
