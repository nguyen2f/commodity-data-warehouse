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

Bảng có Fact_Grain_Date ở ``INCREMENTAL``/``FULL`` thêm điều kiện L1 (Req 7.1); dòng có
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

from .extract_plan import TablePlan
from .models import WATERMARK_TYPES, Watermark
from .source_reader import (
    TEMPLATE_FULL,
    TEMPLATE_INCREMENTAL,
    TEMPLATE_RANGE,
    DateRange,
    bind_text,
    watermark_text,
)

__all__ = [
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
    "read_watermark",
    "resolve_mode",
    "watermark_sort_key",
]

ExtractMode = Literal["INCREMENTAL", "FULL", "RANGE"]
EXTRACT_MODES: tuple[str, ...] = ("INCREMENTAL", "FULL", "RANGE")

WATERMARK_TABLE = "etl.etl_watermark"

_READ_WATERMARK_SQL = (
    "SELECT table_name, watermark_column, last_watermark_value, last_watermark_type "
    "FROM etl.etl_watermark WHERE table_name = %(table_name)s"
)
_WATERMARK_FIELDS = ("table_name", "watermark_column", "last_watermark_value", "last_watermark_type")

_TEMPLATE_OF_MODE: dict[str, str] = {
    "INCREMENTAL": TEMPLATE_INCREMENTAL,
    "FULL": TEMPLATE_FULL,
    "RANGE": TEMPLATE_RANGE,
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


def resolve_mode(mode: str, watermark: Watermark | None) -> ExtractMode:
    """Chế độ đọc thực tế: ``INCREMENTAL`` không có watermark → ``FULL`` (Req 5.2)."""
    if mode not in EXTRACT_MODES:
        raise ValueError(f"chế độ trích xuất không hợp lệ: {mode}")
    if mode == "INCREMENTAL" and watermark_text(watermark) is None:
        return "FULL"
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
) -> WhereSpec:
    """Điều kiện trích xuất (thuần) cho ``tp``.

    - ``date_range`` khác ``None`` → ``RANGE`` (backfill; watermark đã lưu bị bỏ qua, Req 6.2).
    - Ngược lại có watermark → ``INCREMENTAL`` (``> watermark``, Req 5.3); không có → ``FULL``
      (Req 5.2). ``mode="FULL"`` ép bỏ qua watermark.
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
        effective = resolve_mode(mode or "INCREMENTAL", watermark)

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
    if effective == "INCREMENTAL":
        text = watermark_text(watermark)
        params["wm"] = text
        wm_value = watermark_sort_key(text, tp.watermark_type)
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
    _reader: Any = field(default=None, repr=False)
    _batch_size: int | None = field(default=None, repr=False)
    _date_range: DateRange | None = field(default=None, repr=False)
    _started: bool = field(default=False, repr=False)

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
            "watermark": self.previous if self.mode == "INCREMENTAL" else None,
            "date_range": self._date_range if self.mode == "RANGE" else None,
        }
        if self._batch_size is not None:
            kwargs["batch_size"] = self._batch_size
        grain = self.tp.fact_grain_date
        lsd = self.where.load_start_date
        wm_col, wm_type = self.tp.watermark_column, self.tp.watermark_type
        best_key: Any = None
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


def extract_table(
    reader: Any,
    conn: Any,
    tp: TablePlan,
    mode: str = "INCREMENTAL",
    *,
    date_range: Any = None,
    load_start_date: date | None = None,
    batch_size: int | None = None,
) -> TableExtraction:
    """Chuẩn bị trích xuất ``tp``: đọc watermark (``conn`` của DWH_Target) và dựng điều kiện.

    ``reader`` là ``SourceReader`` đã ``open`` (hoặc bản giả cùng giao diện ``fetch_batches``).
    ``conn`` ``None`` → không đọc watermark (coi như chưa có). ``mode``: ``INCREMENTAL`` (mặc định),
    ``FULL`` hoặc ``RANGE`` (cần ``date_range``). ``load_start_date`` mặc định lấy từ
    ``reader.load_start_date`` nếu có. Việc đọc nguồn chỉ bắt đầu khi lặp ``TableExtraction``.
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
    where = build_where(
        tp,
        usable if mode == "INCREMENTAL" else None,
        dr,
        load_start_date=load_start_date,
        mode=mode if mode != "INCREMENTAL" else None,
    )
    return TableExtraction(
        tp=tp,
        mode=where.mode,
        requested_mode=mode,
        previous=usable,
        where=where,
        stale_watermark=stale,
        _reader=reader,
        _batch_size=batch_size,
        _date_range=dr,
    )
