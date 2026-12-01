"""Config loader của Discovery_Tool (Req 1.1, 1.2, 1.5, 1.6, 1.8, 2.1).

- Nguồn: biến môi trường của tiến trình (ưu tiên) và Env_File (``KEY=VALUE``).
- Chỉ ``REQUIRED_VARS`` là bắt buộc; chỉ dựng một target kết nối duy nhất là CCP_DB (CD-1).
- ``EXCHANGE_DB_*`` là Reserved_Variables: không bắt buộc, không dùng để kết nối.
  ``EXCHANGE_DB_PASSWORD`` có giá trị thì chỉ được thêm vào tập Secret (masking, quét Secret).
- Giá trị rỗng, chỉ khoảng trắng hoặc placeholder ``<...>`` được coi là **chưa đặt**.
- ``ConfigError`` chỉ mang tên biến, không bao giờ mang giá trị.
- Mốc baseline (D14) đọc từ biến tùy chọn; mã nguồn không chứa giá trị mốc nào.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

from .models import Baseline, DbTarget

REQUIRED_VARS: tuple[str, ...] = (
    "CCP_DB_HOST",
    "CCP_DB_PORT",
    "CCP_DB_NAME",
    "CCP_DB_USER",
    "CCP_DB_PASSWORD",
    "SOURCE_SCHEMA",
)

RESERVED_VARS: tuple[str, ...] = (
    "EXCHANGE_DB_HOST",
    "EXCHANGE_DB_PORT",
    "EXCHANGE_DB_NAME",
    "EXCHANGE_DB_USER",
    "EXCHANGE_DB_PASSWORD",
)

# Biến tùy chọn -> placeholder được append vào .env.example (Req 1.4). Không phải Secret.
OPTIONAL_VARS: dict[str, str] = {
    "ENV_LABEL": "DEV",
    "CCP_BASELINE_TABLE_COUNT": "<so_bang_trong_schema>",
    "BASELINE_PG_VERSION": "<major.minor>",
    "PK_BASELINE": "<bang:cot1,cot2;bang2:cot>",
}

# EXCHANGE_DB_PASSWORD chỉ dùng để mask/quét khi có giá trị.
PASSWORD_VARS: tuple[str, ...] = ("CCP_DB_PASSWORD", "EXCHANGE_DB_PASSWORD")

EXPECTED_SCHEMA = "fcom"
DEFAULT_ENV_LABEL = "UNSPECIFIED"

_INT_VARS = ("CCP_DB_PORT", "CCP_BASELINE_TABLE_COUNT")
_QUOTES = ("'", '"')


class ConfigError(Exception):
    """Lỗi cấu hình. Chỉ chứa tên biến (Req 1.5), không bao giờ chứa giá trị."""

    def __init__(
        self,
        missing: list[str] | None = None,
        invalid: list[str] | None = None,
        *,
        env_file_missing: bool = False,
    ) -> None:
        self.missing: list[str] = list(missing or [])
        self.invalid: list[str] = list(invalid or [])
        self.env_file_missing = env_file_missing
        parts: list[str] = []
        if env_file_missing:
            parts.append("Env_File không tồn tại")
        if self.missing:
            parts.append("thiếu Config_Variable: " + ", ".join(self.missing))
        if self.invalid:
            parts.append("Config_Variable không hợp lệ: " + ", ".join(self.invalid))
        super().__init__("; ".join(parts) or "lỗi cấu hình")


@dataclass
class AppConfig:
    """Cấu hình đã nạp. Chỉ có một target kết nối là CCP_DB (CD-1, Req 2.1)."""

    ccp: DbTarget
    source_schema: str
    env_label: str
    baseline: Baseline
    secrets: list[str] = field(default_factory=list, repr=False)  # giá trị password, không in

    @property
    def targets(self) -> tuple[DbTarget, ...]:
        """Mọi target kết nối mà tool được phép mở (chỉ CCP_DB)."""
        return (self.ccp,)


# ---------------------------------------------------------------------------
# Env_File parser
# ---------------------------------------------------------------------------


def parse_env_file(text: str) -> dict[str, str]:
    """Parse văn bản ``.env`` thành dict.

    - Bỏ BOM, dòng trống và dòng bắt đầu bằng ``#``; dòng không có ``=`` bị bỏ qua.
    - Tách theo dấu ``=`` đầu tiên; key và value được strip khoảng trắng hai đầu.
    - Bỏ đúng một cặp nháy bao ngoài (``'...'`` hoặc ``"..."``); không xử lý escape,
      không nội suy ``$VAR``, không cắt inline comment.
    - Key trùng: giá trị sau cùng thắng. Placeholder được giữ nguyên (xử lý ở ``load_config``).
    """
    if text.startswith("\ufeff"):
        text = text[1:]
    result: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if not sep:
            continue
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        if not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] in _QUOTES and value[-1] == value[0]:
            value = value[1:-1]
        result[key] = value
    return result


def is_unset(value: str | None) -> bool:
    """Giá trị ``None``, rỗng/chỉ khoảng trắng hoặc placeholder ``<...>`` là chưa đặt."""
    if value is None:
        return True
    stripped = value.strip()
    if not stripped:
        return True
    return len(stripped) >= 2 and stripped.startswith("<") and stripped.endswith(">")


# ---------------------------------------------------------------------------
# PK_BASELINE
# ---------------------------------------------------------------------------


def parse_pk_baseline(text: str) -> dict[str, list[str]]:
    """Parse ``bảng:cột1,cột2;bảng2:`` -> ``{"bảng": ["cột1", "cột2"], "bảng2": []}``.

    Thứ tự cột được giữ nguyên. Mục rỗng giữa các ``;`` được bỏ qua.
    Raise ``ValueError`` (không kèm giá trị) khi: mục thiếu ``:``, tên bảng rỗng,
    tên cột rỗng, bảng trùng, hoặc cột trùng trong cùng bảng.
    """
    result: dict[str, list[str]] = {}
    for entry in text.split(";"):
        entry = entry.strip()
        if not entry:
            continue
        table, sep, cols_text = entry.partition(":")
        table = table.strip()
        if not sep or not table:
            raise ValueError("PK_BASELINE sai cú pháp")
        if table in result:
            raise ValueError("PK_BASELINE có bảng trùng")
        cols_text = cols_text.strip()
        cols: list[str] = []
        if cols_text:
            for col in cols_text.split(","):
                col = col.strip()
                if not col or ":" in col:
                    raise ValueError("PK_BASELINE sai cú pháp")
                if col in cols:
                    raise ValueError("PK_BASELINE có cột trùng")
                cols.append(col)
        result[table] = cols
    return result


def render_pk_baseline(pk: Mapping[str, list[str]]) -> str:
    """Hàm ngược của ``parse_pk_baseline`` (dùng cho test round-trip)."""
    return ";".join(f"{table}:{','.join(cols)}" for table, cols in pk.items())


# ---------------------------------------------------------------------------
# load_config
# ---------------------------------------------------------------------------


def _resolve(name: str, file_vars: Mapping[str, str], environ: Mapping[str, str]) -> str | None:
    """Biến môi trường (đã đặt) ưu tiên hơn Env_File; trả ``None`` khi chưa đặt ở cả hai."""
    env_value = environ.get(name)
    if not is_unset(env_value):
        return env_value
    file_value = file_vars.get(name)
    if not is_unset(file_value):
        return file_value
    return None


def _parse_int(value: str) -> int | None:
    text = value.strip()
    if not text or not (text.isascii() and text.lstrip("+-").isdigit()):
        return None
    try:
        return int(text)
    except ValueError:
        return None


def load_config(env_path: Path, environ: Mapping[str, str] | None = None) -> AppConfig:
    """Nạp cấu hình từ ``env_path`` và ``environ`` (mặc định ``os.environ``).

    Raise ``ConfigError`` khi Env_File không tồn tại, thiếu biến bắt buộc hoặc biến
    không hợp lệ. Thông báo lỗi chỉ chứa tên biến.
    """
    if environ is None:
        environ = os.environ
    env_path = Path(env_path)

    env_file_missing = not env_path.is_file()
    file_vars: dict[str, str] = {}
    if not env_file_missing:
        file_vars = parse_env_file(env_path.read_text(encoding="utf-8-sig"))

    values = {
        name: _resolve(name, file_vars, environ)
        for name in (*REQUIRED_VARS, *RESERVED_VARS, *OPTIONAL_VARS)
    }

    missing = [name for name in REQUIRED_VARS if values[name] is None]
    invalid: list[str] = []

    port: int | None = None
    if values["CCP_DB_PORT"] is not None:
        port = _parse_int(values["CCP_DB_PORT"])
        if port is None or not 1 <= port <= 65535:
            invalid.append("CCP_DB_PORT")

    table_count: int | None = None
    if values["CCP_BASELINE_TABLE_COUNT"] is not None:
        table_count = _parse_int(values["CCP_BASELINE_TABLE_COUNT"])
        if table_count is None or table_count < 0:
            invalid.append("CCP_BASELINE_TABLE_COUNT")
            table_count = None

    pk: dict[str, list[str]] | None = None
    if values["PK_BASELINE"] is not None:
        try:
            pk = parse_pk_baseline(values["PK_BASELINE"])
        except ValueError:
            invalid.append("PK_BASELINE")

    if env_file_missing or missing or invalid:
        raise ConfigError(missing, invalid, env_file_missing=env_file_missing)

    pg_version = values["BASELINE_PG_VERSION"]
    env_label = values["ENV_LABEL"]

    secrets: list[str] = []
    for name in PASSWORD_VARS:
        value = values[name]
        if value is not None and value not in secrets:
            secrets.append(value)

    ccp = DbTarget(
        host=values["CCP_DB_HOST"].strip(),  # type: ignore[union-attr]
        port=port,  # type: ignore[arg-type]
        dbname=values["CCP_DB_NAME"].strip(),  # type: ignore[union-attr]
        user=values["CCP_DB_USER"].strip(),  # type: ignore[union-attr]
        password=values["CCP_DB_PASSWORD"],  # type: ignore[arg-type]
    )
    return AppConfig(
        ccp=ccp,
        source_schema=values["SOURCE_SCHEMA"].strip(),  # type: ignore[union-attr]
        env_label=env_label.strip() if env_label is not None else DEFAULT_ENV_LABEL,
        baseline=Baseline(
            table_count=table_count,
            pg_version=pg_version.strip() if pg_version is not None else None,
            pk=pk,
        ),
        secrets=secrets,
    )


def schema_warning(cfg: AppConfig) -> str | None:
    """Cảnh báo khi ``SOURCE_SCHEMA`` khác ``fcom`` (Req 1.8); ``None`` khi đúng ``fcom``."""
    if cfg.source_schema == EXPECTED_SCHEMA:
        return None
    return (
        f"SOURCE_SCHEMA đang dùng là '{cfg.source_schema}', khác schema dự kiến "
        f"'{EXPECTED_SCHEMA}'."
    )
