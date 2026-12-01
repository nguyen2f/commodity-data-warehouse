"""Ép kiểu giá trị nguồn sang kiểu cột DWH và tính Date_Key/Time_Key (Req 7.3, 8.2–8.6).

Hàm thuần, không I/O. Quy ước chung:

- ``None`` luôn cho ``None`` (Req 8.3): giữ null ở cột DWH khi Source_Column cho phép null. Chuỗi
  chỉ gồm khoảng trắng cũng được coi là null với các kiểu không phải chuỗi (numeric, integer,
  boolean, date, timestamp), vì PostgreSQL không ép được chuỗi rỗng sang các kiểu này.
- Giá trị không ép được raise ``ValueError``/``TypeError``; Transformer không tự đoán giá trị.
- Date_Key = ``year*10000 + month*100 + day``, Time_Key = ``hour*10000 + minute*100 + second``
  (trùng ``date_key_of``/``time_key_of`` của Phase 2 ``calendar_model``). Date_Range là
  ``DATE_RANGE_START``..``DATE_RANGE_END`` (2026-01-01..2035-12-31, đầu Date_Range = Load_Start_Date),
  Unknown_Member là khóa ``-1``.
- ``datetime`` có ``tzinfo`` được tính Date_Key/Time_Key theo trường ngày giờ của chính nó (không đổi
  múi giờ); giây lẻ (microsecond) bị bỏ vì ``dim_time`` có độ phân giải giây.
- Giá đặt của ``fact_order_events`` (cột giá của bảng lịch sử lệnh nguồn) giữ nguyên kiểu chuỗi như nguồn bằng
  ``cast_text`` (Req 8.6), không đi qua ``cast_numeric``.
"""

from __future__ import annotations

import re
from datetime import date, datetime, time
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from ..models import DqEvent

__all__ = [
    "DATE_OUT_OF_RANGE",
    "DATE_RANGE_END",
    "DATE_RANGE_START",
    "UNKNOWN_KEY",
    "cast_bool",
    "cast_date",
    "cast_integer",
    "cast_numeric",
    "cast_text",
    "cast_time",
    "cast_timestamp",
    "cast_value",
    "date_key_or_unknown",
    "parse_numeric_scale",
    "to_date_key",
    "to_time_key",
]

DATE_RANGE_START = date(2026, 1, 1)  # = Load_Start_Date (Req 25.6 Phase 2)
DATE_RANGE_END = date(2035, 12, 31)
UNKNOWN_KEY = -1
DATE_OUT_OF_RANGE = "DATE_OUT_OF_RANGE"

_TRUE_TEXT = frozenset({"t", "true", "y", "yes", "1", "on"})
_FALSE_TEXT = frozenset({"f", "false", "n", "no", "0", "off"})
_NUMERIC_TYPE = re.compile(r"^(?:numeric|decimal)\s*(?:\(\s*(\d+)\s*(?:,\s*(\d+)\s*)?\))?$")


# ---------------------------------------------------------------------------
# Date_Key / Time_Key
# ---------------------------------------------------------------------------


def _as_date(value: date | datetime) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raise TypeError(f"cần date hoặc datetime, nhận {type(value).__name__}")


def to_date_key(value: date | datetime | None) -> int | None:
    """Date_Key của ngày ``value``; ``None`` khi ``value`` null (nơi gọi quyết định ``-1``)."""
    if value is None:
        return None
    d = _as_date(value)
    return d.year * 10000 + d.month * 100 + d.day


def to_time_key(value: time | datetime | None) -> int | None:
    """Time_Key của thời điểm ``value`` (bỏ phần dưới giây); ``None`` khi ``value`` null."""
    if value is None:
        return None
    if not isinstance(value, (time, datetime)):
        raise TypeError(f"cần time hoặc datetime, nhận {type(value).__name__}")
    return value.hour * 10000 + value.minute * 100 + value.second


def date_key_or_unknown(
    value: date | datetime | None,
    load_start_date: date = DATE_RANGE_START,
    date_range_end: date = DATE_RANGE_END,
    *,
    table_name: str = "",
    record_key: str | None = None,
    column: str | None = None,
) -> tuple[int, DqEvent | None]:
    """Date_Key cho một cột tạo Date_Key, kèm sự kiện chất lượng nếu có (L2a, L5).

    - ``value`` null → ``(-1, None)``: không ghi ``data_quality_log`` (L2a, Req 7.3).
    - ``load_start_date <= ngày <= date_range_end`` → ``(Date_Key, None)``.
    - Ngoài Date_Range → ``(-1, DqEvent('DATE_OUT_OF_RANGE'))`` (L5, Req 8.5). Fact_Grain_Date nhỏ hơn
      Load_Start_Date đã bị Extractor loại ở câu ``WHERE`` (L2) nên không tới đây.

    ``table_name``, ``record_key`` (khóa nghiệp vụ của dòng, L9) và ``column`` chỉ dùng để dựng
    sự kiện; ``message`` không chứa nội dung dòng.
    """
    if value is None:
        return UNKNOWN_KEY, None
    d = _as_date(value)
    if load_start_date <= d <= date_range_end:
        return to_date_key(d), None
    where = f"cột {column}: " if column else ""
    event = DqEvent(
        rule_code=DATE_OUT_OF_RANGE,
        table_name=table_name,
        record_key=record_key,
        message=(
            f"{where}ngày {d.isoformat()} ngoài Date_Range "
            f"{load_start_date.isoformat()}..{date_range_end.isoformat()}; gán Date_Key {UNKNOWN_KEY}"
        ),
    )
    return UNKNOWN_KEY, event


# ---------------------------------------------------------------------------
# Ép kiểu theo kiểu cột DWH
# ---------------------------------------------------------------------------


def _blank_to_none(value: Any) -> Any:
    if isinstance(value, str) and not value.strip():
        return None
    return value


def cast_text(value: Any) -> str | None:
    """Cột ``character varying``/``text``: chuỗi giữ nguyên (gồm giá đặt của ``fact_order_events``, Req 8.6).

    Không cắt khoảng trắng, không cắt độ dài; giá trị không phải chuỗi được chuyển bằng ``str``
    (``Decimal`` giữ nguyên biểu diễn). ``bytes`` bị từ chối để tránh ghi ``b'...'``.
    """
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        raise TypeError("không ép bytes sang chuỗi")
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (datetime, date, time)):
        return value.isoformat(sep=" ") if isinstance(value, datetime) else value.isoformat()
    return str(value)


def cast_numeric(value: Any, scale: int | None = None) -> Decimal | None:
    """Cột ``numeric(p,s)``: trả ``Decimal``, làm tròn về ``scale`` chữ số thập phân nếu có.

    Làm tròn half-up (xa số 0 khi đúng nửa), như PostgreSQL làm với ``numeric``. ``float`` đi qua
    ``repr`` để không mang sai số nhị phân. ``bool``, NaN và vô cực bị từ chối.
    """
    value = _blank_to_none(value)
    if value is None:
        return None
    if isinstance(value, bool):
        raise TypeError("không ép bool sang numeric")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int):
        result = Decimal(value)
    elif isinstance(value, float):
        result = Decimal(repr(value))
    elif isinstance(value, str):
        try:
            result = Decimal(value.strip())
        except InvalidOperation as exc:
            raise ValueError(f"không ép được chuỗi sang numeric: {value!r}") from exc
    else:
        raise TypeError(f"không ép {type(value).__name__} sang numeric")
    if not result.is_finite():
        raise ValueError(f"numeric không hữu hạn: {result}")
    if scale is not None:
        if scale < 0:
            raise ValueError(f"scale phải >= 0: {scale}")
        result = result.quantize(Decimal(1).scaleb(-scale), rounding=ROUND_HALF_UP)
    return result


def cast_integer(value: Any) -> int | None:
    """Cột ``smallint``/``integer``/``bigint``: chỉ nhận giá trị nguyên chính xác."""
    value = _blank_to_none(value)
    if value is None:
        return None
    if isinstance(value, bool):
        raise TypeError("không ép bool sang integer")
    if isinstance(value, int):
        return value
    number = cast_numeric(value)
    if number != number.to_integral_value():
        raise ValueError(f"giá trị không nguyên: {value!r}")
    return int(number)


def cast_bool(value: Any) -> bool | None:
    """Cột ``boolean``: nhận ``bool``, số 0/1 và chuỗi ``t/f``, ``true/false``, ``y/n``, ``1/0``..."""
    value = _blank_to_none(value)
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, Decimal)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in _TRUE_TEXT:
            return True
        if text in _FALSE_TEXT:
            return False
    raise ValueError(f"không ép được sang boolean: {value!r}")


def cast_timestamp(value: Any) -> datetime | None:
    """Cột ``timestamp``: ``datetime`` giữ nguyên; ``date`` → nửa đêm; chuỗi ISO 8601 được phân tích."""
    value = _blank_to_none(value)
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.strip())
        except ValueError as exc:
            raise ValueError(f"không ép được chuỗi sang timestamp: {value!r}") from exc
    raise TypeError(f"không ép {type(value).__name__} sang timestamp")


def cast_date(value: Any) -> date | None:
    """Cột ``date``: ``datetime`` lấy phần ngày; chuỗi ISO 8601 (ngày hoặc ngày giờ) được phân tích."""
    value = _blank_to_none(value)
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        return cast_timestamp(value).date()
    raise TypeError(f"không ép {type(value).__name__} sang date")


def cast_time(value: Any) -> time | None:
    """Cột ``time``: ``datetime`` lấy phần giờ (giữ ``tzinfo``); chuỗi ISO 8601 được phân tích."""
    value = _blank_to_none(value)
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.timetz()
    if isinstance(value, time):
        return value
    if isinstance(value, str):
        try:
            return time.fromisoformat(value.strip())
        except ValueError as exc:
            raise ValueError(f"không ép được chuỗi sang time: {value!r}") from exc
    raise TypeError(f"không ép {type(value).__name__} sang time")


def parse_numeric_scale(dwh_type: str) -> int | None:
    """``scale`` của kiểu ``numeric(p,s)``/``numeric(p)``/``numeric``; ``None`` nếu không có giới hạn.

    Raise ``ValueError`` khi ``dwh_type`` không phải kiểu numeric/decimal.
    """
    m = _NUMERIC_TYPE.match(dwh_type.strip().lower())
    if not m:
        raise ValueError(f"không phải kiểu numeric: {dwh_type!r}")
    precision, scale = m.group(1), m.group(2)
    if precision is None:
        return None
    return int(scale) if scale is not None else 0


def cast_value(value: Any, dwh_type: str) -> Any:
    """Ép ``value`` theo kiểu cột DWH ghi trong Schema_Manifest (``columns[].type``).

    Hỗ trợ: ``smallint``/``integer``/``bigint``, ``numeric(p,s)``, ``boolean``, ``date``,
    ``time...``, ``timestamp...`` (có/không múi giờ), ``character varying(n)``/``character(n)``/
    ``text``. Kiểu khác raise ``ValueError``.
    """
    t = dwh_type.strip().lower()
    if t in ("smallint", "integer", "bigint", "int", "int2", "int4", "int8"):
        return cast_integer(value)
    if t.startswith(("numeric", "decimal")):
        return cast_numeric(value, parse_numeric_scale(t))
    if t in ("boolean", "bool"):
        return cast_bool(value)
    if t == "date":
        return cast_date(value)
    if t.startswith("timestamp"):
        return cast_timestamp(value)
    if t.startswith("time"):
        return cast_time(value)
    if t == "text" or t.startswith(("character varying", "varchar", "character", "char")):
        return cast_text(value)
    raise ValueError(f"kiểu cột DWH chưa hỗ trợ: {dwh_type!r}")
