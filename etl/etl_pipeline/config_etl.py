"""Chọn DWH_Target từ cấu hình (Design Phase 3, mục 2; Req 1.4, 3.1, 3.3, 3.4).

Mọi hàm ở đây là hàm thuần: nhận ``Mapping`` biến môi trường đã đọc sẵn (Env_File + ``os.environ``),
không đọc file, không mở kết nối.

Quy tắc chọn đích:

- ``DWH_DB_HOST`` chưa đặt → ``read_dwh_config`` trả ``None`` → Embedded_PG bền (Req 3.1). Các biến
  ``DWH_DB_NAME``/``DWH_DB_USER``/``DWH_DB_PASSWORD`` mà Compose_File của Phase 2 dùng có thể đã có
  trong Env_File; riêng chúng không đủ để chọn đích ngoài.
- ``DWH_DB_HOST`` đã đặt → phải đủ cả 5 biến ``DWH_VARS`` và cổng hợp lệ, nếu không raise
  ``DwhConfigError`` (chỉ mang tên biến, không mang giá trị).
- Giá trị rỗng, chỉ khoảng trắng hoặc placeholder ``<...>`` được coi là chưa đặt (cùng quy tắc
  ``config.is_unset`` của Phase 1).
- ``dwh_mask_values(cfg)``: mật khẩu và host cần che (Req 5.7).

``env_lookback_days(lookback_by_env, env)`` (dwh-env-config, Req 8.1): Lookback_Window mặc định của
``run`` lấy từ ``EnvironmentMap.lookback_days`` của Active_Environment (map do Env_Resolver nạp),
kiểm lại bằng ``capture.validate_lookback_days``.

``same_endpoint`` dùng để chặn ghi nhầm vào CCP_DB (Req 1.4): so cổng và host đã chuẩn hóa (IP literal,
IPv6 trong ngoặc vuông, IPv4-mapped IPv6, chữ hoa/thường, dấu chấm cuối; mọi tên/địa chỉ loopback
coi là cùng một host).
"""

from __future__ import annotations

import ipaddress
from collections.abc import Mapping
from typing import Literal

from .capture import validate_lookback_days
from .models import DwhDbConfig

__all__ = [
    "DWH_VARS",
    "DWH_HOST_VAR",
    "DwhConfigError",
    "EnvLookbackError",
    "env_lookback_days",
    "TargetKind",
    "choose_target_kind",
    "dwh_mask_values",
    "is_unset",
    "normalize_host",
    "read_dwh_config",
    "same_endpoint",
]

DWH_HOST_VAR = "DWH_DB_HOST"
DWH_VARS: tuple[str, ...] = (
    DWH_HOST_VAR,
    "DWH_DB_PORT",
    "DWH_DB_NAME",
    "DWH_DB_USER",
    "DWH_DB_PASSWORD",
)

TargetKind = Literal["EMBEDDED", "EXTERNAL"]

_LOOPBACK_TOKEN = "<loopback>"
_LOOPBACK_NAMES = frozenset({"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"})


class DwhConfigError(Exception):
    """Cấu hình ``DWH_DB_*`` thiếu hoặc sai. Chỉ chứa tên biến, không bao giờ chứa giá trị."""

    def __init__(self, missing: list[str] | None = None, invalid: list[str] | None = None) -> None:
        self.missing: list[str] = list(missing or [])
        self.invalid: list[str] = list(invalid or [])
        parts: list[str] = []
        if self.missing:
            parts.append("thiếu biến DWH_DB_*: " + ", ".join(self.missing))
        if self.invalid:
            parts.append("biến DWH_DB_* không hợp lệ: " + ", ".join(self.invalid))
        super().__init__("; ".join(parts) or "lỗi cấu hình DWH_DB_*")


def is_unset(value: str | None) -> bool:
    """``None``, rỗng/chỉ khoảng trắng hoặc placeholder ``<...>`` là chưa đặt."""
    if value is None:
        return True
    stripped = value.strip()
    if not stripped:
        return True
    return len(stripped) >= 2 and stripped.startswith("<") and stripped.endswith(">")


def _parse_port(value: str) -> int | None:
    text = value.strip()
    if not text or not (text.isascii() and text.isdigit()):
        return None
    port = int(text)
    return port if 1 <= port <= 65535 else None


def read_dwh_config(env: Mapping[str, str]) -> DwhDbConfig | None:
    """Đọc ``DWH_DB_*`` từ ``env``. ``None`` khi ``DWH_DB_HOST`` chưa đặt (dùng Embedded_PG bền).

    Raise ``DwhConfigError`` khi ``DWH_DB_HOST`` đã đặt nhưng thiếu biến khác hoặc ``DWH_DB_PORT`` không
    phải số nguyên trong ``1..65535``. Mật khẩu giữ nguyên (không strip); các giá trị khác được strip.
    """
    if is_unset(env.get(DWH_HOST_VAR)):
        return None
    host = env[DWH_HOST_VAR].strip()
    missing = [name for name in DWH_VARS if is_unset(env.get(name))]
    invalid: list[str] = []
    port: int | None = None
    port_raw = env.get("DWH_DB_PORT")
    if not is_unset(port_raw):
        port = _parse_port(port_raw)  # type: ignore[arg-type]
        if port is None:
            invalid.append("DWH_DB_PORT")
    if missing or invalid:
        raise DwhConfigError(missing, invalid)
    return DwhDbConfig(
        host=host,
        port=port,  # type: ignore[arg-type]
        dbname=env["DWH_DB_NAME"].strip(),
        user=env["DWH_DB_USER"].strip(),
        password=env["DWH_DB_PASSWORD"],
    )


def dwh_mask_values(cfg: DwhDbConfig | None) -> tuple[str, ...]:
    """Giá trị cần che của DWH_Target: mật khẩu và host (Req 5.7). Thuần."""
    if cfg is None:
        return ()
    return tuple(dict.fromkeys(v for v in (cfg.password, cfg.host) if v))


def normalize_host(host: str) -> str:
    """Dạng chuẩn của host để so sánh.

    - strip, bỏ ngoặc vuông IPv6 và zone ``%...``, chữ thường, bỏ dấu chấm cuối;
    - IP literal → dạng chuẩn của ``ipaddress`` (IPv4-mapped IPv6 → IPv4);
    - mọi địa chỉ loopback và tên ``localhost`` → cùng một token.
    """
    h = host.strip()
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    h = h.lower().rstrip(".")
    candidate = h.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(candidate)
    except ValueError:
        return _LOOPBACK_TOKEN if h in _LOOPBACK_NAMES else h
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.is_loopback:
        return _LOOPBACK_TOKEN
    return ip.compressed


def same_endpoint(ccp_host: str, ccp_port: int, dwh_host: str, dwh_port: int) -> bool:
    """``True`` khi DWH_Target trỏ cùng host (đã chuẩn hóa) và cùng cổng với CCP_DB (Req 1.4)."""
    try:
        if int(ccp_port) != int(dwh_port):
            return False
    except (TypeError, ValueError):
        return False
    return normalize_host(ccp_host) == normalize_host(dwh_host)


class EnvLookbackError(ValueError):
    """Không lấy được ``lookback_days`` của Active_Environment từ Environment_Map_File."""


def env_lookback_days(lookback_by_env: Mapping[str, int], environment: str | None) -> int:
    """``lookback_days`` của ``environment`` trong Environment_Map_File (Req 8.1). Thuần.

    ``environment`` ``None`` hoặc không có trong map, hoặc giá trị ngoài 0..90 → ``EnvLookbackError``
    (chỉ mang tên môi trường, không mang giá trị nào khác).
    """
    if not isinstance(environment, str) or environment not in lookback_by_env:
        raise EnvLookbackError(f"Environment_Map_File không có lookback_days cho môi trường {environment!r}")
    try:
        return validate_lookback_days(lookback_by_env[environment])
    except ValueError:
        raise EnvLookbackError(f"lookback_days của môi trường {environment!r} không hợp lệ") from None


def choose_target_kind(dwh_cfg: DwhDbConfig | None) -> TargetKind:
    """``EXTERNAL`` khi có cấu hình ``DWH_DB_*``, ngược lại ``EMBEDDED`` (Req 3.1, 3.4)."""
    return "EMBEDDED" if dwh_cfg is None else "EXTERNAL"
