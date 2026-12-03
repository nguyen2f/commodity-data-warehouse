"""Extractor: watermark, lọc Load_Start_Date, đọc batch (Design Phase 3, mục 5; D6, D10, D16).

Vai trò
-------
- ``read_watermark(conn, table_name)``: đọc dòng ``etl.etl_watermark`` của bảng (khóa
  ``table_name`` = ``TablePlan.logical``) trên DWH_Target (Req 5.1). Chỉ ``SELECT``, không commit.
- ``build_where(tp, watermark, date_range)``: hàm thuần dựng điều kiện trích xuất cùng ngữ nghĩa với
  khung SQL ``extract_*.sql`` mà ``SourceReader`` ghép: chế độ, bind param (dạng text, như
  ``source_reader.bind_text``) và vị từ Python ``WhereSpec.matches(row)``. Vị từ này là mô hình
  tham chiếu của câu ``WHERE`` để kiểm tra bằng property test; câu lệnh thật vẫn do
  ``SourceReader`` dựng bằng ``psycopg2.sql`` và lọc phía server.
- ``passes_load_start``: L1 (Fact_Grain_Date null hoặc ``>=`` Load_Start_Date).
- ``max_watermark``: giá trị watermark lớn nhất trên các dòng đã trích xuất (Req 14.4).
- ``extract_table(reader, conn, tp, mode)``: đọc watermark, gọi ``reader.fetch_batches`` và trả
  ``TableExtraction`` (lặp ra batch dòng; sau khi lặp hết có ``rows_extracted``, ``new_watermark``).

Chế độ
------
- ``INCREMENTAL`` (``run`` theo watermark): có watermark đã lưu → chỉ dòng có cột watermark lớn hơn
  giá trị đã lưu (Req 5.3; dòng có watermark null không được chọn vì ``NULL > x`` không đúng); chưa
  có watermark → như ``FULL`` (Req 5.2, 5.7).
- ``FULL``: bỏ qua watermark đã lưu, đọc mọi dòng (gồm dòng có watermark null).
- ``RANGE`` (backfill ``[start, end]``): bỏ qua watermark đã lưu (Req 6.2); Fact lọc theo
  Fact_Grain_Date (``start`` được nâng lên Load_Start_Date), Dimension lọc theo cột watermark
  (Req 6.1). Backfill **không** đề xuất watermark mới, nên watermark không bao giờ bị lùi (Req 6.3).

- ``CAPTURE`` (dwh-etl-update-capture): ``INCREMENTAL`` khi bảng đã có watermark và Capture_Policy
  (``extract_table(..., policy=...)``) bật. Dòng được chọn khi thỏa L1 và ít nhất một trong:
  watermark > giá trị đã lưu; Fact_Grain_Date >= Lookback_Bound; Change_Column > Change_Watermark
  (``capture.capture_matches``, Req 4.3). Change_Watermark đọc từ ``etl.etl_change_watermark``
  (``read_change_watermark``); ``TableExtraction.new_change_watermark`` là mốc mới (chỉ tiến). Watermark
  chính ở ``CAPTURE`` giữ quy tắc max như dưới đây (PA-UC-06).

Bảng có Fact_Grain_Date ở ``INCREMENTAL``/``FULL``/``CAPTURE`` thêm điều kiện L1 (Req 7.1); dòng có
Fact_Grain_Date khác null và nhỏ hơn Load_Start_Date bị loại, không ghi ``data_quality_log`` (L2,
Req 7.2). Câu SQL đã lọc L1 phía server; ``TableExtraction`` áp dụng lại L1 cho từng dòng (phòng thủ)
và đếm dòng bị loại vào ``rows_excluded``. ``rows_extracted`` chỉ đếm dòng thỏa L1 (Req 7.4).

Thứ tự trong batch là ``ORDER BY <watermark> ASC NULLS FIRST, <khóa nghiệp vụ>`` do khung SQL bảo
đảm (Req 5.6). Một batch có thể dài hơn ``batch_size`` đúng bằng nhóm dòng trùng khóa sắp xếp ở biên
trang (xem ``source_reader``).

Watermark mới
-------------
Sau khi lặp hết các batch (bảng đọc xong), ``TableExtraction.new_watermark`` là ``Watermark`` với giá
trị lớn nhất của cột watermark trên các dòng đã trích xuất (dạng text như bind param, D16) và
``wm_type`` của Extract_Plan. Không có dòng nào có watermark khác null → giữ watermark cũ. Giá trị mới
không bao giờ nhỏ hơn watermark cũ. Ở ``RANGE`` thì ``new_watermark`` luôn là ``None``. Extractor
không ghi ``etl.etl_watermark``: Loader (``bookkeeping.update_watermark``) ghi khi bảng nạp xong và
Job_Run chưa ``FAILED`` (Req 14.4, 14.5).

Watermark đã lưu cho cột khác (hoặc loại khác) với Extract_Plan hiện tại không dùng được để lọc:
Extractor coi như bảng chưa có watermark (đọc lại toàn bộ, Loader upsert nên không sinh trùng) và
đánh dấu ``TableExtraction.stale_watermark``.

So sánh trong ``WhereSpec.matches``/``max_watermark``: ``TIMESTAMP`` so như ``datetime`` (giá trị có
múi giờ quy về UTC rồi bỏ múi giờ; giá trị không múi giờ coi là UTC), ``DATE`` như ``date``,
``NUMERIC`` như ``Decimal``. Giá trị text được phân tích theo ISO 8601 / số thập phân.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from . import capture
from .capture import CapturePolicy
from .extract_plan import TablePlan
from .models import WATERMARK_TYPES, ChangeWatermark, Watermark
from .source_reader import (
    TEMPLATE_CAPTURE,
    TEMPLATE_FULL,
    TEMPLATE_INCREMENTAL,
    TEMPLATE_RANGE,
    DateRange,
    bind_text,
    watermark_text,
)

__all__ = [
    "CHANGE_WATERMARK_TABLE",
    "EXTRACT_MODES",
    "WATERMARK_TABLE",
    "ExtractMode",
    "TableExtraction",
    "WhereSpec",
    "build_where",
    "extract_table",
    "filter_rows",
    "max_watermark",
    "next_watermark",
    "passes_load_start",
    "read_change_watermark",
    "read_watermark",
    "resolve_mode",
    "watermark_sort_key",
]

# Chế độ đọc thực tế (``TableExtraction.mode``); ``CAPTURE`` chỉ sinh từ ``INCREMENTAL`` khi bảng đã có
# Watermark và Capture_Policy bật (dwh-etl-update-capture, Req 4.1).
ExtractMode = Literal["INCREMENTAL", "FULL", "RANGE", "CAPTURE"]
# Chế độ Pipeline yêu cầu (tham số ``mode`` của ``extract_table``/``resolve_mode``).
EXTRACT_MODES: tuple[str, ...] = ("INCREMENTAL", "FULL", "RANGE")

WATERMARK_TABLE = "etl.etl_watermark"
CHANGE_WATERMARK_TABLE = "etl.etl_change_watermark"

_READ_WATERMARK_SQL = (
    "SELECT table_name, watermark_column, last_watermark_value, last_watermark_type "
    "FROM etl.etl_watermark WHERE table_name = %(table_name)s"
)
_WATERMARK_FIELDS = ("table_name", "watermark_column", "last_watermark_value", "last_watermark_type")

_READ_CHANGE_WATERMARK_SQL = (
    "SELECT table_name, change_column, last_change_value, last_change_type "
    "FROM etl.etl_change_watermark WHERE table_name = %(table_name)s"
)
_CHANGE_WATERMARK_FIELDS = ("table_name", "change_column", "last_change_value", "last_change_type")

_TEMPLATE_OF_MODE: dict[str, str] = {
    "INCREMENTAL": TEMPLATE_INCREMENTAL,
    "FULL": TEMPLATE_FULL,
    "RANGE": TEMPLATE_RANGE,
    "CAPTURE": TEMPLATE_CAPTURE,
}


# ---------------------------------------------------------------------------
# Chuẩn hóa giá trị để so sánh (thuần)
# ---------------------------------------------------------------------------


def _naive_utc(value: datetime) -> datetime:
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _as_day(value: Any) -> date:
    """Ngày của một giá trị Fact_Grain_Date (``date``, ``datetime`` hoặc text ISO)."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        text = value.strip()
        try:
            return date.fromisoformat(text)
        except ValueError:
            return datetime.fromisoformat(text).date()
    raise TypeError(f"không phải giá trị ngày: {type(value).__name__}")


def watermark_sort_key(value: Any, wm_type: str) -> Any:
    """Giá trị so sánh được của một giá trị watermark (cột nguồn hoặc text đã lưu) theo ``wm_type``.

    ``None`` → ``None``. Kiểu không hợp lệ raise ``TypeError``/``ValueError``.
    """
    if value is None:
        return None
    if wm_type == "TIMESTAMP":
        if isinstance(value, datetime):
            return _naive_utc(value)
        if isinstance(value, date):
            return datetime(value.year, value.month, value.day)
        if isinstance(value, str):
            return _naive_utc(datetime.fromisoformat(value.strip()))
        raise TypeError(f"giá trị watermark TIMESTAMP không hợp lệ: {type(value).__name__}")
    if wm_type == "DATE":
        return _as_day(value)
    if wm_type == "NUMERIC":
        if isinstance(value, bool):
            raise TypeError("giá trị watermark NUMERIC không được là boolean")
        if isinstance(value, Decimal):
            return value
        if isinstance(value, (int, float, str)):
            try:
                return Decimal(str(value).strip())
            except InvalidOperation:
                raise ValueError("giá trị watermark NUMERIC không phải số") from None
        raise TypeError(f"giá trị watermark NUMERIC không hợp lệ: {type(value).__name__}")
    raise ValueError(f"loại watermark không hợp lệ: {wm_type}")


# ---------------------------------------------------------------------------
# Hàm thuần: L1, điều kiện trích xuất, watermark lớn nhất
# ---------------------------------------------------------------------------


def passes_load_start(fact_grain_value: Any, load_start_date: date | None) -> bool:
    """L1: dòng Fact được nạp khi Fact_Grain_Date null hoặc ``>=`` Load_Start_Date (Req 7.1, 7.2).

    ``datetime`` so theo ngày (như ``timestamp >= CAST(lsd AS date)`` của PostgreSQL). Không có
    Load_Start_Date thì không lọc.
    """
    if fact_grain_value is None or load_start_date is None:
        return True
    return _as_day(fact_grain_value) >= load_start_date


def resolve_mode(mode: str, watermark: Watermark | None, policy: CapturePolicy | None = None) -> ExtractMode:
    """Chế độ đọc thực tế: ``INCREMENTAL`` không có watermark → ``FULL`` (Req 5.2); ``INCREMENTAL``
    có watermark và ``policy`` bật → ``CAPTURE`` (Req 4.1); ``policy`` tắt hoặc ``None`` → như Phase 3
    (Req 4.2)."""
    if mode not in EXTRACT_MODES:
        raise ValueError(f"chế độ trích xuất không hợp lệ: {mode}")
    if mode == "INCREMENTAL":
        if watermark_text(watermark) is None:
            return "FULL"
        if policy is not None and policy.enabled:
            return "CAPTURE"
    return mode  # type: ignore[return-value]


@dataclass(frozen=True)
class WhereSpec:
    """Điều kiện trích xuất của một bảng, cùng ngữ nghĩa với khung SQL ``template``.

    ``params`` là bind param dạng text như ``SourceReader`` truyền (``wm``, ``lsd``, ``start``,
    ``end``; không gồm ``limit`` và khóa trang). ``matches(row)`` đánh giá điều kiện trên một dòng
    nguồn (dict tên cột → giá trị).
    """

    mode: ExtractMode
    template: str
    params: dict[str, Any]
    watermark_column: str
    watermark_type: str
    watermark_value: Any  # giá trị so sánh được của watermark đã lưu (INCREMENTAL), ngược lại None
    grain_column: str | None  # cột lọc L1 (INCREMENTAL/FULL) hoặc cột lọc khoảng ngày (RANGE)
    load_start_date: date | None  # chỉ khác None khi bảng có Fact_Grain_Date
    range_start: date | None = None
    range_end: date | None = None
    # CAPTURE: TablePlan, Lookback_Bound hiệu lực (None khi không áp dụng) và Change_Watermark dạng
    # text hiệu lực (None khi không có); các chế độ khác để None.
    plan: TablePlan | None = None
    lookback: date | None = None
    change_watermark: str | None = None

    @property
    def empty_range(self) -> bool:
        """``RANGE`` mà ``start`` (đã nâng lên Load_Start_Date) lớn hơn ``end``: không dòng nào."""
        return self.mode == "RANGE" and self.range_start is not None and self.range_end is not None and (
            self.range_start > self.range_end
        )

    def matches(self, row: Mapping[str, Any]) -> bool:
        if self.mode == "RANGE":
            value = row.get(self.grain_column) if self.grain_column else None
            if value is None or self.empty_range:
                return False
            day = _as_day(value)
            return self.range_start <= day <= self.range_end  # type: ignore[operator]
        if self.mode == "CAPTURE":
            return capture.capture_matches(
                row,
                self.plan,  # type: ignore[arg-type]
                watermark=self.params["wm"],
                lookback=self.lookback,
                change_watermark=self.change_watermark,
                load_start_date=self.load_start_date,
            )
        if self.mode == "INCREMENTAL":
            value = watermark_sort_key(row.get(self.watermark_column), self.watermark_type)
            if value is None or not value > self.watermark_value:
                return False
        if self.grain_column is not None and self.load_start_date is not None:
            return passes_load_start(row.get(self.grain_column), self.load_start_date)
        return True


def build_where(
    tp: TablePlan,
    watermark: Watermark | None,
    date_range: Any = None,
    *,
    load_start_date: date | None = None,
    mode: str | None = None,
    policy: CapturePolicy | None = None,
    lookback: date | None = None,
    change_watermark: ChangeWatermark | str | None = None,
) -> WhereSpec:
    """Điều kiện trích xuất (thuần) cho ``tp``.

    - ``date_range`` khác ``None`` → ``RANGE`` (backfill; watermark đã lưu bị bỏ qua, Req 6.2).
    - Ngược lại có watermark → ``INCREMENTAL`` (``> watermark``, Req 5.3); không có → ``FULL``
      (Req 5.2). ``mode="FULL"`` ép bỏ qua watermark.
    - Có watermark và ``policy`` (Capture_Policy) bật → ``CAPTURE`` (Req 4.1, 4.3): ``lookback`` chỉ
      có hiệu lực khi ``policy.lookback_applies``; ``change_watermark`` chỉ khi policy có Change_Column
      (``ChangeWatermark`` ghi cho cột/loại khác bị bỏ qua, Req 5.6).
    - ``load_start_date`` chỉ áp dụng cho bảng có Fact_Grain_Date (L1); ở ``RANGE`` nó nâng ``start``.

    ``date_range`` có ``start > end`` raise ``ValueError`` (Req 6.4).
    """
    if date_range is not None:
        if mode is not None and mode != "RANGE":
            raise ValueError(f"chế độ {mode} không nhận khoảng ngày")
        effective: ExtractMode = "RANGE"
    else:
        if mode == "RANGE":
            raise ValueError("chế độ RANGE cần date_range")
        effective = resolve_mode(mode or "INCREMENTAL", watermark, policy)

    if tp.watermark_type not in WATERMARK_TYPES:
        raise ValueError(f"{tp.logical}: loại watermark không hợp lệ: {tp.watermark_type}")
    lsd = load_start_date if tp.fact_grain_date else None
    params: dict[str, Any] = {}

    if effective == "RANGE":
        dr = DateRange.of(date_range)
        start = max(dr.start, lsd) if lsd is not None else dr.start
        params["start"] = bind_text(start)
        params["end"] = bind_text(dr.end)
        return WhereSpec(
            mode="RANGE",
            template=_TEMPLATE_OF_MODE["RANGE"],
            params=params,
            watermark_column=tp.watermark_column,
            watermark_type=tp.watermark_type,
            watermark_value=None,
            grain_column=tp.fact_grain_date or tp.watermark_column,
            load_start_date=lsd,
            range_start=start,
            range_end=dr.end,
        )

    wm_value = None
    if effective in ("INCREMENTAL", "CAPTURE"):
        text = watermark_text(watermark)
        params["wm"] = text
        wm_value = watermark_sort_key(text, tp.watermark_type)
    if effective == "CAPTURE":
        assert policy is not None  # resolve_mode chỉ trả CAPTURE khi policy bật
        lb = lookback if (policy.lookback_applies and tp.fact_grain_date is not None) else None
        if lb is not None and (isinstance(lb, datetime) or not isinstance(lb, date)):
            raise ValueError("Lookback_Bound phải là date")
        cw_text = _change_watermark_value(tp, policy, change_watermark)
        params["lb"] = bind_text(lb)
        params["chg_wm"] = cw_text
        params["lsd"] = bind_text(lsd)
        return WhereSpec(
            mode="CAPTURE",
            template=_TEMPLATE_OF_MODE["CAPTURE"],
            params=params,
            watermark_column=tp.watermark_column,
            watermark_type=tp.watermark_type,
            watermark_value=wm_value,
            grain_column=tp.fact_grain_date,
            load_start_date=lsd,
            plan=tp,
            lookback=lb,
            change_watermark=cw_text,
        )
    params["lsd"] = bind_text(lsd)
    return WhereSpec(
        mode=effective,
        template=_TEMPLATE_OF_MODE[effective],
        params=params,
        watermark_column=tp.watermark_column,
        watermark_type=tp.watermark_type,
        watermark_value=wm_value,
        grain_column=tp.fact_grain_date,
        load_start_date=lsd,
    )


def filter_rows(rows: Iterable[Mapping[str, Any]], spec: WhereSpec) -> list[Mapping[str, Any]]:
    """Các dòng thỏa ``spec`` theo thứ tự đầu vào (mô hình tham chiếu của câu ``WHERE``)."""
    return [row for row in rows if spec.matches(row)]


def max_watermark(
    rows: Iterable[Mapping[str, Any]],
    wm_column: str,
    wm_type: str | None = None,
    *,
    current: Any = None,
) -> Any:
    """Giá trị lớn nhất (khác null) của ``wm_column`` trên ``rows``; không có → ``current``.

    Trả nguyên giá trị nguồn (không đổi kiểu). ``wm_type`` cho phép so sánh giá trị khác kiểu Python
    (ví dụ ``datetime`` có/không múi giờ, ``int``/``Decimal``); bỏ trống thì so trực tiếp.
    """
    best: Any = None
    best_key: Any = None
    for row in rows:
        value = row.get(wm_column)
        if value is None:
            continue
        key = watermark_sort_key(value, wm_type) if wm_type is not None else value
        if best_key is None or key > best_key:
            best, best_key = value, key
    return current if best_key is None else best


def next_watermark(tp: TablePlan, previous: Watermark | None, max_value: Any) -> Watermark | None:
    """Watermark sẽ lưu sau khi bảng nạp xong ở ``INCREMENTAL``/``FULL`` (Req 14.4).

    ``max_value`` là ``max_watermark`` của các dòng đã trích xuất. Không có giá trị mới → giữ
    ``previous`` (đổi sang cột/loại của plan chỉ khi khớp). Không bao giờ nhỏ hơn ``previous``.
    """
    usable_prev = previous if _watermark_matches_plan(tp, previous) else None
    if max_value is None:
        return usable_prev
    if usable_prev is not None and usable_prev.value is not None:
        prev_key = watermark_sort_key(usable_prev.value, tp.watermark_type)
        if not watermark_sort_key(max_value, tp.watermark_type) > prev_key:
            return usable_prev
    return Watermark(
        table_name=tp.logical,
        column=tp.watermark_column,
        value=bind_text(max_value),
        wm_type=tp.watermark_type,
    )


def _watermark_matches_plan(tp: TablePlan, watermark: Watermark | None) -> bool:
    return (
        watermark is not None
        and watermark.value is not None
        and watermark.column == tp.watermark_column
        and watermark.wm_type == tp.watermark_type
    )


def _change_watermark_matches_plan(tp: TablePlan, cw: ChangeWatermark | None) -> bool:
    """``cw`` có giá trị và ghi cho đúng Change_Column và loại của plan (Req 5.6)."""
    return (
        cw is not None
        and cw.value is not None
        and tp.change_column is not None
        and cw.column == tp.change_column
        and cw.change_type == capture.change_column_type(tp)
    )


def _change_watermark_value(
    tp: TablePlan, policy: CapturePolicy, change_watermark: ChangeWatermark | str | None
) -> str | None:
    """Change_Watermark dạng text cho ``%(chg_wm)s`` ở ``CAPTURE``; ``None`` khi không áp dụng."""
    if change_watermark is None or policy.change_column is None or tp.change_column is None:
        return None
    if isinstance(change_watermark, ChangeWatermark):
        return change_watermark.value if _change_watermark_matches_plan(tp, change_watermark) else None
    return bind_text(change_watermark)


# ---------------------------------------------------------------------------
# I/O: đọc etl.etl_watermark
# ---------------------------------------------------------------------------


def _row_fields(row: Any) -> dict[str, Any]:
    if isinstance(row, Mapping):
        return {k: row.get(k) for k in _WATERMARK_FIELDS}
    values = tuple(row)
    if len(values) != len(_WATERMARK_FIELDS):
        raise ValueError(f"dòng {WATERMARK_TABLE} không đúng số cột")
    return dict(zip(_WATERMARK_FIELDS, values))


def read_watermark(conn: Any, table_name: str) -> Watermark | None:
    """Dòng ``etl.etl_watermark`` của ``table_name`` trên DWH_Target; ``None`` khi chưa có (Req 5.1).

    Chỉ chạy một câu ``SELECT`` có bind param; không commit/rollback (caller quản lý transaction).
    """
    if not isinstance(table_name, str) or not table_name:
        raise ValueError("table_name rỗng")
    with conn.cursor() as cur:
        cur.execute(_READ_WATERMARK_SQL, {"table_name": table_name})
        row = cur.fetchone()
    if row is None:
        return None
    f = _row_fields(row)
    value = f["last_watermark_value"]
    return Watermark(
        table_name=str(f["table_name"]),
        column=str(f["watermark_column"]),
        value=None if value is None else str(value),
        wm_type=str(f["last_watermark_type"]),
    )


def read_change_watermark(conn: Any, table_name: str) -> ChangeWatermark | None:
    """Dòng ``etl.etl_change_watermark`` của ``table_name``; ``None`` khi chưa có (Req 5.5).

    Chỉ chạy một câu ``SELECT`` có bind param ``table_name``; không commit/rollback.
    """
    if not isinstance(table_name, str) or not table_name:
        raise ValueError("table_name rỗng")
    with conn.cursor() as cur:
        cur.execute(_READ_CHANGE_WATERMARK_SQL, {"table_name": table_name})
        row = cur.fetchone()
    if row is None:
        return None
    if isinstance(row, Mapping):
        f = {k: row.get(k) for k in _CHANGE_WATERMARK_FIELDS}
    else:
        values = tuple(row)
        if len(values) != len(_CHANGE_WATERMARK_FIELDS):
            raise ValueError(f"dòng {CHANGE_WATERMARK_TABLE} không đúng số cột")
        f = dict(zip(_CHANGE_WATERMARK_FIELDS, values))
    value = f["last_change_value"]
    return ChangeWatermark(
        table_name=str(f["table_name"]),
        column=str(f["change_column"]),
        value=None if value is None else str(value),
        change_type=str(f["last_change_type"]),
    )


# ---------------------------------------------------------------------------
# extract_table
# ---------------------------------------------------------------------------


@dataclass
class TableExtraction:
    """Một lần trích xuất bảng: lặp ra batch dòng (chỉ một lần), rồi cho số liệu và watermark mới.

    - ``rows_extracted``: số dòng đã trả, thỏa L1 (Req 7.4).
    - ``rows_excluded``: số dòng bị loại bởi L1 khi áp dụng lại phía Python (L2; không ghi
      ``data_quality_log``).
    - ``max_value``: giá trị watermark lớn nhất (khác null) trên các dòng đã trả.
    - ``completed``: đã lặp hết batch không lỗi.
    - ``new_watermark``: watermark Loader nên lưu khi bảng nạp xong; ``None`` ở ``RANGE`` hoặc khi
      chưa đọc xong.
    - ``policy``: Capture_Policy của bảng (``None`` khi caller không truyền: hành vi Phase 3).
    - ``previous_change``: Change_Watermark đã lưu dùng được (``None`` khi chưa có, ghi cho cột khác
      hoặc không đọc); ``stale_change_watermark`` đánh dấu giá trị lưu cho cột/loại khác (Req 5.6).
    - ``max_change_value``: Change_Column lớn nhất (khác null) trên các dòng đã trả.
    - ``new_change_watermark``: Change_Watermark Loader nên lưu (``FULL``/``CAPTURE``, có policy và
      Change_Column, đã đọc xong); ngược lại ``None`` (Req 6.1, 6.2, 6.6).
    """

    tp: TablePlan
    mode: ExtractMode
    requested_mode: str
    previous: Watermark | None
    where: WhereSpec
    stale_watermark: bool = False
    rows_extracted: int = 0
    rows_excluded: int = 0
    batches: int = 0
    max_value: Any = None
    completed: bool = False
    policy: CapturePolicy | None = None
    previous_change: ChangeWatermark | None = None
    stale_change_watermark: bool = False
    max_change_value: Any = None
    _reader: Any = field(default=None, repr=False)
    _batch_size: int | None = field(default=None, repr=False)
    _date_range: DateRange | None = field(default=None, repr=False)
    _started: bool = field(default=False, repr=False)

    @property
    def capture_mode(self) -> bool:
        """``True`` khi bảng được đọc bằng chế độ ``CAPTURE``."""
        return self.mode == "CAPTURE"

    def __iter__(self) -> Iterator[list[dict[str, Any]]]:
        if self._started:
            raise RuntimeError(f"{self.tp.logical}: TableExtraction chỉ lặp được một lần")
        self._started = True
        return self._iterate()

    def _iterate(self) -> Iterator[list[dict[str, Any]]]:
        if self.where.empty_range:
            self.completed = True
            return
        kwargs: dict[str, Any] = {
            "watermark": self.previous if self.mode in ("INCREMENTAL", "CAPTURE") else None,
            "date_range": self._date_range if self.mode == "RANGE" else None,
        }
        if self.mode == "CAPTURE":
            # Chỉ truyền ở CAPTURE để reader cũ (giao diện Phase 3) vẫn dùng được cho các chế độ khác.
            kwargs["policy"] = self.policy
            kwargs["lookback"] = self.where.lookback
            kwargs["change_watermark"] = self.previous_change if self.where.change_watermark is not None else None
        if self._batch_size is not None:
            kwargs["batch_size"] = self._batch_size
        grain = self.tp.fact_grain_date
        lsd = self.where.load_start_date
        wm_col, wm_type = self.tp.watermark_column, self.tp.watermark_type
        chg_col = self.tp.change_column if self.policy is not None else None
        chg_type = capture.change_column_type(self.tp) if chg_col is not None else None
        best_key: Any = None
        best_chg_key: Any = None
        for batch in self._reader.fetch_batches(self.tp, **kwargs):
            kept: list[dict[str, Any]] = []
            for row in batch:
                if grain is not None and lsd is not None and not passes_load_start(row.get(grain), lsd):
                    self.rows_excluded += 1
                    continue
                kept.append(row)
                value = row.get(wm_col)
                if value is not None:
                    key = watermark_sort_key(value, wm_type)
                    if best_key is None or key > best_key:
                        best_key, self.max_value = key, value
                if chg_col is not None:
                    chg_value = row.get(chg_col)
                    if chg_value is not None:
                        chg_key = watermark_sort_key(chg_value, chg_type)  # type: ignore[arg-type]
                        if best_chg_key is None or chg_key > best_chg_key:
                            best_chg_key, self.max_change_value = chg_key, chg_value
            if not kept:
                continue
            self.rows_extracted += len(kept)
            self.batches += 1
            yield kept
        self.completed = True

    @property
    def new_watermark(self) -> Watermark | None:
        if not self.completed or self.mode == "RANGE":
            return None
        return next_watermark(self.tp, None if self.stale_watermark else self.previous, self.max_value)

    @property
    def watermark_changed(self) -> bool:
        """``True`` khi ``new_watermark`` khác watermark đã lưu (Loader cần ghi)."""
        new = self.new_watermark
        return new is not None and new != self.previous

    @property
    def new_change_watermark(self) -> ChangeWatermark | None:
        """Change_Watermark sẽ lưu khi bảng nạp xong; ``None`` khi không áp dụng hoặc chưa đọc xong.

        Chỉ tính khi caller truyền Capture_Policy (Change_Watermark đã lưu đã được đọc, nên mốc không
        lùi). ``RANGE``/``INCREMENTAL`` → ``None`` (``capture.next_change_watermark``).
        """
        if not self.completed or self.policy is None or self.tp.change_column is None:
            return None
        rows = [] if self.max_change_value is None else [{self.tp.change_column: self.max_change_value}]
        return capture.next_change_watermark(self.previous_change, rows, self.tp, self.mode)

    @property
    def change_watermark_changed(self) -> bool:
        """``True`` khi ``new_change_watermark`` khác Change_Watermark đã lưu (Loader cần ghi)."""
        new = self.new_change_watermark
        return new is not None and new != self.previous_change


def extract_table(
    reader: Any,
    conn: Any,
    tp: TablePlan,
    mode: str = "INCREMENTAL",
    *,
    date_range: Any = None,
    load_start_date: date | None = None,
    batch_size: int | None = None,
    policy: CapturePolicy | None = None,
    lookback: date | None = None,
) -> TableExtraction:
    """Chuẩn bị trích xuất ``tp``: đọc watermark (``conn`` của DWH_Target) và dựng điều kiện.

    ``reader`` là ``SourceReader`` đã ``open`` (hoặc bản giả cùng giao diện ``fetch_batches``).
    ``conn`` ``None`` → không đọc watermark (coi như chưa có). ``mode``: ``INCREMENTAL`` (mặc định),
    ``FULL`` hoặc ``RANGE`` (cần ``date_range``). ``load_start_date`` mặc định lấy từ
    ``reader.load_start_date`` nếu có. Việc đọc nguồn chỉ bắt đầu khi lặp ``TableExtraction``.

    ``policy`` (Capture_Policy) và ``lookback`` (Lookback_Bound) của dwh-etl-update-capture:
    ``INCREMENTAL`` + có watermark + policy bật → ``CAPTURE`` (Req 4.1). Ngoài ``RANGE``, khi policy
    có Change_Column, Change_Watermark được đọc từ ``etl.etl_change_watermark`` (Req 5.5); giá trị
    ghi cho cột/loại khác bị coi như chưa có và đánh dấu ``stale_change_watermark`` (Req 5.6).
    ``policy=None`` cho hành vi Phase 3.
    """
    if mode not in EXTRACT_MODES:
        raise ValueError(f"chế độ trích xuất không hợp lệ: {mode}")
    if mode == "RANGE" and date_range is None:
        raise ValueError("chế độ RANGE cần date_range")
    if mode != "RANGE" and date_range is not None:
        raise ValueError(f"chế độ {mode} không nhận khoảng ngày")
    if batch_size is not None and (not isinstance(batch_size, int) or isinstance(batch_size, bool) or batch_size < 1):
        raise ValueError("batch_size phải là số nguyên dương")
    dr = DateRange.of(date_range) if date_range is not None else None
    if load_start_date is None:
        load_start_date = getattr(reader, "load_start_date", None)

    stored = read_watermark(conn, tp.logical) if conn is not None else None
    stale = stored is not None and stored.value is not None and not _watermark_matches_plan(tp, stored)
    usable = None if (stored is None or stale or stored.value is None) else stored

    if policy is not None and policy.change_column is not None and policy.change_column != tp.change_column:
        raise ValueError(f"{tp.logical}: Capture_Policy có Change_Column khác Extract_Plan")
    stored_change: ChangeWatermark | None = None
    if policy is not None and policy.change_column is not None and mode != "RANGE" and conn is not None:
        stored_change = read_change_watermark(conn, tp.logical)
    stale_change = (
        stored_change is not None
        and stored_change.value is not None
        and not _change_watermark_matches_plan(tp, stored_change)
    )
    usable_change = stored_change if _change_watermark_matches_plan(tp, stored_change) else None

    where = build_where(
        tp,
        usable if mode == "INCREMENTAL" else None,
        dr,
        load_start_date=load_start_date,
        mode=mode if mode != "INCREMENTAL" else None,
        policy=policy if mode == "INCREMENTAL" else None,
        lookback=lookback,
        change_watermark=usable_change,
    )
    return TableExtraction(
        tp=tp,
        mode=where.mode,
        requested_mode=mode,
        previous=usable,
        where=where,
        stale_watermark=stale,
        policy=policy if mode != "RANGE" else None,
        previous_change=usable_change,
        stale_change_watermark=stale_change,
        _reader=reader,
        _batch_size=batch_size,
        _date_range=dr,
    )
