"""Hàm thuần của chế độ trích xuất ``CAPTURE`` (dwh-etl-update-capture, D-UC-1).

Module không làm I/O: không mở kết nối, không đọc file, không đọc đồng hồ (thời điểm ``now`` do
caller truyền vào).

- ``validate_lookback_days``: Lookback_Window N phải là số nguyên (không bool) trong 0..90
  (PA-UC-03).
- ``capture_policy(tp, N)``: Capture_Policy của một bảng: Change_Column (nếu có) và Lookback_Window
  có áp dụng hay không (chỉ bảng có Fact_Grain_Date và N > 0). Policy bật khi có một trong hai;
  bảng Dimension không Change_Column và không Fact_Grain_Date luôn tắt (PA-UC-07).
- ``lookback_bound(now, N)``: Lookback_Bound = ngày UTC của ``now`` trừ N ngày; N = 0 → ``None``.
  ``now`` không múi giờ được coi là UTC.
- ``capture_matches``: mô hình tham chiếu của câu ``WHERE`` trong ``extract_capture.sql``: dòng thỏa
  L1 và thỏa ít nhất một điều kiện (Watermark_Column > Watermark; Fact_Grain_Date >= Lookback_Bound;
  Change_Column > Change_Watermark). Quy tắc so sánh dùng lại ``extractor.watermark_sort_key`` và
  ``extractor.passes_load_start``.
- ``next_change_watermark``: Change_Watermark sẽ lưu sau khi bảng đọc xong ở ``FULL``/``CAPTURE``:
  max(giá trị cũ, Change_Column lớn nhất khác null trên các dòng đã trích xuất); không bao giờ lùi
  (PA-UC-05). ``RANGE``/``INCREMENTAL`` → ``None`` (backfill không ghi Change_Watermark).

``extractor`` và ``source_reader`` được import trong thân hàm để tránh vòng import (hai module đó
dùng ``capture`` cho chế độ ``CAPTURE``).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any

from .extract_plan import TablePlan, watermark_type_of
from .models import WATERMARK_TYPES, ChangeWatermark, Watermark

__all__ = [
    "CAPTURE_MODE",
    "DEFAULT_LOOKBACK_DAYS",
    "MAX_LOOKBACK_DAYS",
    "CapturePolicy",
    "capture_matches",
    "capture_policy",
    "change_column_type",
    "lookback_bound",
    "next_change_watermark",
    "validate_lookback_days",
]

DEFAULT_LOOKBACK_DAYS = 7
MAX_LOOKBACK_DAYS = 90
CAPTURE_MODE = "CAPTURE"

_CHANGE_WATERMARK_MODES = ("FULL", CAPTURE_MODE)


@dataclass(frozen=True)
class CapturePolicy:
    """Capture_Policy của một bảng nguồn."""

    change_column: str | None
    lookback_applies: bool

    @property
    def enabled(self) -> bool:
        return self.change_column is not None or self.lookback_applies


def validate_lookback_days(value: object) -> int:
    """N hợp lệ (số nguyên 0..90, không bool); ngược lại ``ValueError``."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"lookback_days phải là số nguyên trong 0..{MAX_LOOKBACK_DAYS}")
    if value < 0 or value > MAX_LOOKBACK_DAYS:
        raise ValueError(f"lookback_days phải nằm trong 0..{MAX_LOOKBACK_DAYS}: {value}")
    return value


def capture_policy(tp: TablePlan, lookback_days: int) -> CapturePolicy:
    """Capture_Policy của ``tp`` với Lookback_Window ``lookback_days`` (Req 3.5, 8.1)."""
    days = validate_lookback_days(lookback_days)
    return CapturePolicy(
        change_column=tp.change_column,
        lookback_applies=tp.fact_grain_date is not None and days > 0,
    )


def lookback_bound(now: datetime, lookback_days: int) -> date | None:
    """Lookback_Bound: ngày UTC của ``now`` trừ N ngày; N = 0 → ``None`` (Req 3.3, 3.4)."""
    days = validate_lookback_days(lookback_days)
    if not isinstance(now, datetime):
        raise TypeError(f"now phải là datetime: {type(now).__name__}")
    if days == 0:
        return None
    now_utc = now.astimezone(timezone.utc) if now.tzinfo is not None else now
    return now_utc.date() - timedelta(days=days)


def change_column_type(tp: TablePlan) -> str | None:
    """Loại watermark (``TIMESTAMP``/``DATE``/``NUMERIC``) của Change_Column; ``None`` khi không có.

    Change_Column có trong plan mà không có trong cột đọc, hoặc kiểu không hỗ trợ → ``ValueError``.
    """
    if tp.change_column is None:
        return None
    for col in tp.columns:
        if col.name == tp.change_column:
            kind = watermark_type_of(col.type_sql) if col.type_sql else None
            if kind is None:
                raise ValueError(f"{tp.logical}: kiểu Change_Column không hỗ trợ: {col.type_sql}")
            return kind
    raise ValueError(f"{tp.logical}: Change_Column không có trong cột đọc của plan")


def _usable_change_watermark(tp: TablePlan, cw: ChangeWatermark | None) -> ChangeWatermark | None:
    """``cw`` dùng được khi có giá trị và ghi cho đúng Change_Column/loại của plan (Req 5.6)."""
    if cw is None or cw.value is None or tp.change_column is None:
        return None
    if cw.column != tp.change_column or cw.change_type != change_column_type(tp):
        return None
    return cw


def _text_of(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, (Watermark, ChangeWatermark)):
        return value.value
    from .source_reader import bind_text

    return bind_text(value)


def capture_matches(
    row: Mapping[str, Any],
    tp: TablePlan,
    *,
    watermark: Watermark | str | Any,
    lookback: date | None,
    change_watermark: ChangeWatermark | str | Any | None,
    load_start_date: date | None,
) -> bool:
    """Dòng ``row`` có được ``CAPTURE`` chọn không (mô hình của ``extract_capture.sql``, Req 4.3).

    ``watermark`` bắt buộc (``CAPTURE`` chỉ dùng khi bảng đã có Watermark). ``lookback`` chỉ có hiệu
    lực khi bảng có Fact_Grain_Date; ``change_watermark`` chỉ có hiệu lực khi bảng có Change_Column
    (``ChangeWatermark`` ghi cho cột khác bị bỏ qua). L1 chỉ áp cho bảng có Fact_Grain_Date.
    """
    from .extractor import _as_day, passes_load_start, watermark_sort_key

    if tp.watermark_type not in WATERMARK_TYPES:
        raise ValueError(f"{tp.logical}: loại watermark không hợp lệ: {tp.watermark_type}")
    wm_text = _text_of(watermark)
    if wm_text is None:
        raise ValueError(f"{tp.logical}: CAPTURE cần Watermark")

    grain = tp.fact_grain_date
    if grain is not None and load_start_date is not None:
        if not passes_load_start(row.get(grain), load_start_date):
            return False

    wm_value = watermark_sort_key(row.get(tp.watermark_column), tp.watermark_type)
    if wm_value is not None and wm_value > watermark_sort_key(wm_text, tp.watermark_type):
        return True

    if lookback is not None and grain is not None:
        grain_value = row.get(grain)
        if grain_value is not None and _as_day(grain_value) >= lookback:
            return True

    if tp.change_column is not None and change_watermark is not None:
        if isinstance(change_watermark, ChangeWatermark):
            cw = _usable_change_watermark(tp, change_watermark)
            cw_text = cw.value if cw is not None else None
        else:
            cw_text = _text_of(change_watermark)
        if cw_text is not None:
            kind = change_column_type(tp)
            value = watermark_sort_key(row.get(tp.change_column), kind)  # type: ignore[arg-type]
            if value is not None and value > watermark_sort_key(cw_text, kind):  # type: ignore[arg-type]
                return True
    return False


def next_change_watermark(
    old: ChangeWatermark | None,
    rows: Iterable[Mapping[str, Any]],
    tp: TablePlan,
    mode: str,
) -> ChangeWatermark | None:
    """Change_Watermark sau khi bảng đọc xong (Req 6.1, 6.2, 6.6).

    ``RANGE``/``INCREMENTAL`` hoặc bảng không Change_Column → ``None``. ``FULL``/``CAPTURE``:
    max(``old``, Change_Column lớn nhất khác null trên ``rows``); không dòng nào khác null → ``old``
    (``old`` ghi cho cột/loại khác bị bỏ qua). Không bao giờ nhỏ hơn ``old``.
    """
    from .extractor import EXTRACT_MODES, watermark_sort_key
    from .source_reader import bind_text

    if mode not in EXTRACT_MODES and mode != CAPTURE_MODE:
        raise ValueError(f"chế độ trích xuất không hợp lệ: {mode}")
    if mode not in _CHANGE_WATERMARK_MODES or tp.change_column is None:
        return None
    kind = change_column_type(tp)
    usable = _usable_change_watermark(tp, old)

    best: Any = None
    best_key: Any = None
    for row in rows:
        value = row.get(tp.change_column)
        if value is None:
            continue
        key = watermark_sort_key(value, kind)  # type: ignore[arg-type]
        if best_key is None or key > best_key:
            best, best_key = value, key
    if best_key is None:
        return usable
    if usable is not None and not best_key > watermark_sort_key(usable.value, kind):  # type: ignore[arg-type]
        return usable
    return ChangeWatermark(
        table_name=tp.logical,
        column=tp.change_column,
        value=bind_text(best),
        change_type=kind,  # type: ignore[arg-type]
    )
