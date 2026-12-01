"""Unit test cho ``schema_warning``, ``DbTarget.__repr__`` và lỗi ``PK_BASELINE``.

**Validates: Requirements 1.5, 1.7, 1.8**

Mọi cấu hình được dựng từ ``tmp_path`` và dict ``environ`` tường minh; không đọc ``.env`` thật.
Password sinh lúc chạy, không có literal trong mã nguồn.
"""

from __future__ import annotations

import secrets
from pathlib import Path

import pytest

from dwh_discovery.config import (
    AppConfig,
    ConfigError,
    EXPECTED_SCHEMA,
    load_config,
    schema_warning,
)
from dwh_discovery.models import Baseline, DbTarget


def _password() -> str:
    return "pw-" + secrets.token_urlsafe(16)


def _base_vars(password: str, schema: str = EXPECTED_SCHEMA) -> dict[str, str]:
    return {
        "CCP_DB_HOST": "db.example.test",
        "CCP_DB_PORT": "5432",
        "CCP_DB_NAME": "ccpdb",
        "CCP_DB_USER": "reader",
        "CCP_DB_PASSWORD": password,
        "SOURCE_SCHEMA": schema,
    }


def _write_env(tmp_path: Path, values: dict[str, str]) -> Path:
    path = tmp_path / ".env"
    path.write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")
    return path


def _make_cfg(schema: str) -> AppConfig:
    return AppConfig(
        ccp=DbTarget("db.example.test", 5432, "ccpdb", "reader", _password()),
        source_schema=schema,
        env_label="TEST",
        baseline=Baseline(table_count=None, pg_version=None, pk=None),
    )


# ---------------------------------------------------------------------------
# schema_warning (Req 1.8)
# ---------------------------------------------------------------------------


def test_schema_warning_none_for_fcom() -> None:
    assert schema_warning(_make_cfg("fcom")) is None


@pytest.mark.parametrize("schema", ["public", "FCOM", "fcom_v2", "other_schema"])
def test_schema_warning_names_value_when_not_fcom(schema: str) -> None:
    warning = schema_warning(_make_cfg(schema))
    assert warning is not None
    assert f"'{schema}'" in warning
    assert EXPECTED_SCHEMA in warning


def test_schema_warning_from_loaded_config(tmp_path: Path) -> None:
    env_path = _write_env(tmp_path, _base_vars(_password(), schema="public"))
    cfg = load_config(env_path, environ={})
    warning = schema_warning(cfg)
    assert warning is not None and "'public'" in warning

    env_path = _write_env(tmp_path, _base_vars(_password(), schema="fcom"))
    assert schema_warning(load_config(env_path, environ={})) is None


# ---------------------------------------------------------------------------
# DbTarget.__repr__ / __str__ (Req 1.7)
# ---------------------------------------------------------------------------


def test_dbtarget_repr_and_str_mask_password() -> None:
    password = _password()
    target = DbTarget("db.example.test", 5432, "ccpdb", "reader", password)
    for text in (repr(target), str(target), f"{target}", f"{target!r}"):
        assert password not in text
        assert "password=***" in text
        assert "db.example.test" in text


def test_loaded_config_repr_has_no_password(tmp_path: Path) -> None:
    password = _password()
    env_path = _write_env(tmp_path, _base_vars(password))
    cfg = load_config(env_path, environ={})
    assert cfg.ccp.password == password
    assert password not in repr(cfg)
    assert password not in str(cfg)
    assert password not in repr(cfg.targets)


# ---------------------------------------------------------------------------
# PK_BASELINE sai cú pháp -> invalid (Req 1.5)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "pk_text",
    [
        "orders",  # thiếu ':'
        ":orderid",  # tên bảng rỗng
        "orders:orderid,,txdate",  # tên cột rỗng
        "orders:a;orders:b",  # bảng trùng
        "orders:a,a",  # cột trùng
    ],
)
def test_invalid_pk_baseline_reported_as_invalid(tmp_path: Path, pk_text: str) -> None:
    password = _password()
    values = _base_vars(password) | {"PK_BASELINE": pk_text}
    env_path = _write_env(tmp_path, values)

    with pytest.raises(ConfigError) as exc_info:
        load_config(env_path, environ={})

    err = exc_info.value
    assert err.invalid == ["PK_BASELINE"]
    assert err.missing == []
    message = str(err)
    assert "PK_BASELINE" in message
    assert pk_text not in message
    assert password not in message


def test_invalid_pk_baseline_from_environ(tmp_path: Path) -> None:
    password = _password()
    env_path = _write_env(tmp_path, _base_vars(password))
    with pytest.raises(ConfigError) as exc_info:
        load_config(env_path, environ={"PK_BASELINE": "orders"})
    assert exc_info.value.invalid == ["PK_BASELINE"]
    assert password not in str(exc_info.value)


def test_valid_pk_baseline_parsed(tmp_path: Path) -> None:
    values = _base_vars(_password()) | {"PK_BASELINE": "orders:orderid;commodity:"}
    cfg = load_config(_write_env(tmp_path, values), environ={})
    assert cfg.baseline.pk == {"orders": ["orderid"], "commodity": []}


def test_missing_variable_named_without_values(tmp_path: Path) -> None:
    password = _password()
    values = _base_vars(password)
    del values["SOURCE_SCHEMA"]
    with pytest.raises(ConfigError) as exc_info:
        load_config(_write_env(tmp_path, values), environ={})
    err = exc_info.value
    assert err.missing == ["SOURCE_SCHEMA"]
    assert password not in str(err)
    assert "db.example.test" not in str(err)
