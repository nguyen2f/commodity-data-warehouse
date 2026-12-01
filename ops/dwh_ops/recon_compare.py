"""So Source_Aggregate với DWH_Aggregate và gán Recon_Status (Req 9.8–9.10, 9.13, 10.4; design mục 12).

Mô-đun thuần: không I/O, không kết nối database. Đầu vào nhận theo duck typing để ``recon_source``
(``SourceAggregate``) và ``recon_dwh`` (``DwhAggregate``) định nghĩa kiểu của mình:

- source: ``scope_rows``, ``before_lsd_rows``, ``empty_key_rows``, ``distinct_keys``, ``late_rows`` (int)
  và ``measures`` (Mapping ``dwh_column`` -> ``Decimal``).
- dwh: ``rows``, ``distinct_keys`` (int) và ``measures`` (Mapping ``dwh_column`` -> ``Decimal``).

Thứ tự quyết định (PA5-10, dung sai 0): không có watermark -> ``NOT_LOADED``; ``late_rows > 0`` ->
``DRIFT``; ``expected_rows == dwh.rows`` và (không so số đo hoặc mọi tổng bằng nhau tuyệt đối) ->
``PASS``; còn lại ``FAIL`` với ``reason`` nêu chiều lệch.

PA5-20 (dòng bị xóa cứng ở nguồn): khi phép so số dòng cho ``FAIL``/``DWH_GREATER`` và người gọi truyền
``key_check`` (kiểm mức khóa, ``compute_key_check``), bảng là ``SOURCE_DELETED`` khi và chỉ khi kiểm mức
khóa đã chạy, số khóa nguồn và số khóa DWH khớp số đếm tổng hợp, mọi khóa nguồn có trong DWH, số khóa
DWH không còn ở nguồn bằng ``dwh_rows − expected_rows`` và (khi so số đo) tổng số đo DWH trên các khóa
có ở cả hai phía bằng tổng số đo nguồn. Ngược lại bảng vẫn ``FAIL`` với lý do chi tiết.
``SOURCE_DELETED`` không chặn (``recon_exit_code`` coi như ``PASS``). Kết quả chỉ chứa số đếm, không
chứa giá trị khóa.
"""

from __future__ import annotations

from collections.abc import Callable, Hashable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Literal, Protocol

from dwh_ops.exit_codes import EXIT_OK, EXIT_RECON
from dwh_ops.models import InternalCheck
from dwh_ops.recon_manifest import ReconTable

__all__ = [
    "EXCL_BEFORE_LOAD_START",
    "EXCL_DUPLICATE_KEY",
    "EXCL_EMPTY_KEY",
    "MEASURE_COMPARED",
    "MEASURE_NOT_APPLICABLE",
    "MEASURE_SKIPPED_DUPLICATE_KEY",
    "REASON_DWH_GREATER",
    "REASON_LATE_ROWS",
    "REASON_MEASURE_MISMATCH",
    "REASON_NO_WATERMARK",
    "REASON_SOURCE_GREATER",
    "REASON_KEY_CHECK_SKIPPED",
    "REASON_KEY_CHECK_INCONSISTENT",
    "REASON_SOURCE_KEYS_MISSING_IN_DWH",
    "REASON_DELETED_COUNT_MISMATCH",
    "REASON_SOURCE_ROWS_DELETED",
    "NON_BLOCKING_STATUSES",
    "STATUS_DRIFT",
    "STATUS_FAIL",
    "STATUS_NOT_LOADED",
    "STATUS_PASS",
    "STATUS_SOURCE_DELETED",
    "DwhAggregateLike",
    "KeyCheck",
    "SourceAggregateLike",
    "TableRecon",
    "classify_deleted",
    "compute_key_check",
    "evaluate_table",
    "key_check_skipped",
    "key_normalizer",
    "recon_exit_code",
    "to_decimal",
]

STATUS_PASS = "PASS"
STATUS_FAIL = "FAIL"
STATUS_DRIFT = "DRIFT"
STATUS_NOT_LOADED = "NOT_LOADED"
STATUS_SOURCE_DELETED = "SOURCE_DELETED"
# Recon_Status không chặn mã thoát, Promotion_Check hay Checkpoint (PA5-20).
NON_BLOCKING_STATUSES: frozenset[str] = frozenset({STATUS_PASS, STATUS_SOURCE_DELETED})

MEASURE_COMPARED = "COMPARED"
MEASURE_SKIPPED_DUPLICATE_KEY = "SKIPPED_DUPLICATE_KEY"
MEASURE_NOT_APPLICABLE = "NOT_APPLICABLE"

EXCL_BEFORE_LOAD_START = "BEFORE_LOAD_START"
EXCL_EMPTY_KEY = "EMPTY_KEY"
EXCL_DUPLICATE_KEY = "DUPLICATE_KEY"

REASON_DWH_GREATER = "DWH_GREATER"
REASON_SOURCE_GREATER = "SOURCE_GREATER"
REASON_MEASURE_MISMATCH = "MEASURE_MISMATCH"
REASON_NO_WATERMARK = "NO_WATERMARK"
REASON_LATE_ROWS = "LATE_ROWS"
REASON_KEY_CHECK_SKIPPED = "KEY_CHECK_SKIPPED"
REASON_KEY_CHECK_INCONSISTENT = "KEY_CHECK_INCONSISTENT"
REASON_SOURCE_KEYS_MISSING_IN_DWH = "SOURCE_KEYS_MISSING_IN_DWH"
REASON_DELETED_COUNT_MISMATCH = "DELETED_COUNT_MISMATCH"
REASON_SOURCE_ROWS_DELETED = "SOURCE_ROWS_DELETED"

MeasureCheck = Literal["COMPARED", "SKIPPED_DUPLICATE_KEY", "NOT_APPLICABLE"]


# ---------------------------------------------------------------------------
# Kiểm mức khóa (PA5-20, thuần)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class KeyCheck:
    """Kết quả kiểm mức khóa của một bảng; chỉ có số đếm và tổng số đo, không có giá trị khóa.

    - ``ran``: ``False`` khi kiểm bị bỏ qua (``skip_reason``, ví dụ vượt trần số khóa).
    - ``source_keys``: số khóa nguồn phân biệt (khác rỗng, trong Recon_Window) sau chuẩn hóa.
    - ``dwh_keys``: số khóa DWH phân biệt (bỏ Unknown_Member).
    - ``missing_in_dwh``: số khóa nguồn không có trong DWH.
    - ``source_deleted_keys``: số khóa DWH không còn ở nguồn.
    - ``common_measures``: tổng mỗi cột số đo DWH trên các dòng DWH có khóa nằm trong tập khóa nguồn.
    """

    ran: bool
    source_keys: int = 0
    dwh_keys: int = 0
    missing_in_dwh: int = 0
    source_deleted_keys: int = 0
    common_measures: Mapping[str, Decimal] = field(default_factory=dict)
    skip_reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        if not self.ran:
            return {"status": "SKIPPED", "skip_reason": self.skip_reason}
        return {
            "status": "RAN",
            "source_keys": self.source_keys,
            "dwh_keys": self.dwh_keys,
            "missing_in_dwh": self.missing_in_dwh,
            "source_deleted_keys": self.source_deleted_keys,
            "common_measures": {k: str(v) for k, v in self.common_measures.items()},
        }


def key_normalizer(numeric: bool) -> Callable[[Any], Hashable]:
    """Hàm chuẩn hóa khóa hai phía (thuần).

    Phase 3 ánh xạ khóa nghiệp vụ bằng ``cast_text`` (``str`` của giá trị nguồn), nên khóa được so dưới
    dạng text. Khi cột khóa DWH là ``numeric`` thì so dưới dạng ``Decimal`` (``1.0`` bằng ``1``, cùng
    ngữ nghĩa ``count(DISTINCT)`` của PostgreSQL); text không đọc được thành số giữ dạng text (sẽ không
    khớp, nên kiểm báo FAIL thay vì kết luận sai).
    """
    def as_text(value: Any) -> Hashable:
        if isinstance(value, (bytes, bytearray)):
            return bytes(value).decode("utf-8")
        return value if isinstance(value, str) else str(value)

    if not numeric:
        return as_text

    def as_number(value: Any) -> Hashable:
        if isinstance(value, Decimal):
            return value
        if isinstance(value, int) and not isinstance(value, bool):
            return Decimal(value)
        text = as_text(value)
        try:
            number = Decimal(str(text).strip())
        except (InvalidOperation, ValueError):
            return ("TEXT", text)
        return number if number.is_finite() else ("TEXT", text)

    return as_number


def key_check_skipped(reason: str) -> KeyCheck:
    """``KeyCheck`` bị bỏ qua với ``reason`` (thuần)."""
    return KeyCheck(ran=False, skip_reason=reason)


def compute_key_check(
    source_keys: Iterable[Any],
    dwh_rows: Iterable[tuple[Any, Mapping[str, Any]]],
    measures: Sequence[str],
    *,
    normalize: Callable[[Any], Hashable] = lambda v: v,
) -> KeyCheck:
    """Tính ``KeyCheck`` từ khóa nguồn và dòng DWH ``(khóa, {cột số đo: giá trị})`` (thuần).

    ``normalize`` đưa khóa hai phía về cùng dạng so sánh (text, hoặc ``Decimal`` cho khóa DWH
    ``numeric``). Giá trị số đo ``None`` không cộng vào tổng (như ``sum`` của SQL).
    """
    src = {normalize(k) for k in source_keys}
    dwh_keys: set[Hashable] = set()
    common = {m: Decimal(0) for m in measures}
    for key, values in dwh_rows:
        nk = normalize(key)
        dwh_keys.add(nk)
        if nk in src:
            for m in measures:
                v = to_decimal(values.get(m)) if values else None
                if v is not None:
                    common[m] += v
    return KeyCheck(
        ran=True,
        source_keys=len(src),
        dwh_keys=len(dwh_keys),
        missing_in_dwh=len(src - dwh_keys),
        source_deleted_keys=len(dwh_keys - src),
        common_measures=common,
    )


def classify_deleted(
    key_check: KeyCheck,
    *,
    expected_rows: int,
    dwh_rows: int,
    measure_check: str,
    source_measures: Mapping[str, Any],
    measures: Sequence[str],
) -> tuple[str, str]:
    """``(Recon_Status, reason)`` cho bảng đã ``FAIL``/``DWH_GREATER`` theo số dòng (thuần, PA5-20)."""
    if not key_check.ran:
        return STATUS_FAIL, REASON_KEY_CHECK_SKIPPED
    if key_check.source_keys != expected_rows or key_check.dwh_keys != dwh_rows:
        return STATUS_FAIL, REASON_KEY_CHECK_INCONSISTENT
    if key_check.missing_in_dwh > 0:
        return STATUS_FAIL, REASON_SOURCE_KEYS_MISSING_IN_DWH
    if key_check.source_deleted_keys != dwh_rows - expected_rows:
        return STATUS_FAIL, REASON_DELETED_COUNT_MISMATCH
    if measure_check == MEASURE_COMPARED:
        for col in measures:
            s_val = to_decimal(source_measures.get(col))
            d_val = to_decimal(key_check.common_measures.get(col))
            if s_val is None or d_val is None or s_val != d_val:
                return STATUS_FAIL, REASON_MEASURE_MISMATCH
    return STATUS_SOURCE_DELETED, REASON_SOURCE_ROWS_DELETED


class SourceAggregateLike(Protocol):
    scope_rows: int
    before_lsd_rows: int
    empty_key_rows: int
    distinct_keys: int
    late_rows: int
    measures: Mapping[str, Any]


class DwhAggregateLike(Protocol):
    rows: int
    distinct_keys: int
    measures: Mapping[str, Any]


@dataclass(frozen=True)
class TableRecon:
    """Kết quả đối soát một bảng (một phần tử ``tables`` của Source_Reconciliation_File)."""

    dwh_table: str
    logical: str
    status: str
    expected_rows: int | None
    dwh_rows: int
    source: Any | None
    exclusions: Mapping[str, int]
    measures: Mapping[str, Mapping[str, str | None]]
    measure_check: MeasureCheck
    dq: Mapping[str, int] = field(default_factory=dict)
    reason: str = ""
    key_check: KeyCheck | None = None

    @property
    def source_deleted_keys(self) -> int | None:
        """Số khóa DWH không còn ở nguồn (PA5-20); ``None`` khi kiểm mức khóa không chạy."""
        kc = self.key_check
        return kc.source_deleted_keys if kc is not None and kc.ran else None

    @property
    def difference(self) -> int | None:
        """``dwh_rows − expected_rows`` (dương: DWH lớn hơn nguồn); ``None`` khi chưa có số nguồn."""
        return None if self.expected_rows is None else self.dwh_rows - self.expected_rows

    def as_dict(self) -> dict[str, Any]:
        """Dạng JSON của Source_Reconciliation_File (Decimal đã là chuỗi)."""
        src = self.source
        source_counts = (
            None
            if src is None
            else {
                "scope_rows": int(src.scope_rows),
                "before_lsd_rows": int(src.before_lsd_rows),
                "empty_key_rows": int(src.empty_key_rows),
                "distinct_keys": int(src.distinct_keys),
                "late_rows": int(src.late_rows),
            }
        )
        return {
            "dwh_table": self.dwh_table,
            "logical": self.logical,
            "status": self.status,
            "source": source_counts,
            "exclusions": dict(self.exclusions),
            "expected_rows": self.expected_rows,
            "dwh_rows": self.dwh_rows,
            "difference": self.difference,
            "measure_check": self.measure_check,
            "measures": {k: dict(v) for k, v in self.measures.items()},
            "dq": dict(self.dq),
            "reason": self.reason,
            "key_check": None if self.key_check is None else self.key_check.as_dict(),
            "source_deleted_keys": self.source_deleted_keys,
        }


def to_decimal(value: Any) -> Decimal | None:
    """Chuẩn hóa về ``Decimal`` (thuần); ``None`` giữ nguyên. ``float`` đi qua ``str`` để không lệch nhị phân."""
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool):
        raise TypeError("measure value must be numeric")
    if isinstance(value, (int, str)):
        return Decimal(value)
    if isinstance(value, float):
        return Decimal(str(value))
    raise TypeError("measure value must be numeric")


def _count(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"RECON_AGGREGATE_INVALID: {name}")
    return value


def _render(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def evaluate_table(
    spec_table: ReconTable,
    source: SourceAggregateLike | None,
    dwh: DwhAggregateLike,
    watermark_present: bool,
    dq: Mapping[str, int],
    *,
    logical: str = "",
    key_check: KeyCheck | None = None,
) -> TableRecon:
    """Gán Recon_Status cho một bảng (thuần, PA5-10, Req 9.8–9.10).

    ``keyed = scope_rows − empty_key_rows``; ``duplicates = keyed − distinct_keys``;
    ``expected_rows = distinct_keys``. Bảng ``FACT`` có ``duplicates > 0`` chỉ so số dòng
    (``SKIPPED_DUPLICATE_KEY``, Req 9.9). ``ValueError`` khi số đếm âm hoặc không nhất quán
    (``empty_key_rows + distinct_keys > scope_rows``). ``source`` chỉ được là ``None`` khi chưa có
    watermark (bảng chưa nạp không cần câu nguồn).

    ``key_check`` (PA5-20) chỉ được dùng khi phép so số dòng cho ``FAIL``/``DWH_GREATER``; khi đó
    ``classify_deleted`` quyết định ``SOURCE_DELETED`` hay ``FAIL`` với lý do chi tiết. Ở mọi nhánh khác
    ``key_check`` bị bỏ qua (không ghi vào kết quả).
    """
    dwh_rows = _count(dwh.rows, "dwh.rows")
    dq_out = {str(k): int(v) for k, v in sorted(dq.items())}
    is_fact = spec_table.kind == "FACT"

    if source is None:
        if watermark_present:
            raise ValueError("RECON_AGGREGATE_INVALID: source missing for loaded table")
        return TableRecon(
            dwh_table=spec_table.dwh_table,
            logical=logical,
            status=STATUS_NOT_LOADED,
            expected_rows=None,
            dwh_rows=dwh_rows,
            source=None,
            exclusions={},
            measures={},
            measure_check=MEASURE_NOT_APPLICABLE,
            dq=dq_out,
            reason=REASON_NO_WATERMARK,
        )

    scope = _count(source.scope_rows, "scope_rows")
    before = _count(source.before_lsd_rows, "before_lsd_rows")
    empty = _count(source.empty_key_rows, "empty_key_rows")
    distinct = _count(source.distinct_keys, "distinct_keys")
    late = _count(source.late_rows, "late_rows")
    if empty + distinct > scope:
        raise ValueError("RECON_AGGREGATE_INVALID: empty_key_rows + distinct_keys > scope_rows")

    duplicates = scope - empty - distinct
    exclusions = {
        EXCL_BEFORE_LOAD_START: before,
        EXCL_EMPTY_KEY: empty,
        EXCL_DUPLICATE_KEY: duplicates,
    }
    expected = distinct

    if not is_fact:
        measure_check: MeasureCheck = MEASURE_NOT_APPLICABLE
    elif duplicates > 0:
        measure_check = MEASURE_SKIPPED_DUPLICATE_KEY
    else:
        measure_check = MEASURE_COMPARED

    measures: dict[str, dict[str, str | None]] = {}
    measures_equal = True
    if is_fact:
        src_m = source.measures or {}
        dwh_m = dwh.measures or {}
        for col in spec_table.measures:
            s_val = to_decimal(src_m.get(col))
            d_val = to_decimal(dwh_m.get(col))
            measures[col] = {"source": _render(s_val), "dwh": _render(d_val)}
            if s_val is None or d_val is None or s_val != d_val:
                measures_equal = False

    if not watermark_present:
        status, reason = STATUS_NOT_LOADED, REASON_NO_WATERMARK
    elif late > 0:
        status, reason = STATUS_DRIFT, REASON_LATE_ROWS
    elif expected != dwh_rows:
        status = STATUS_FAIL
        reason = REASON_DWH_GREATER if dwh_rows > expected else REASON_SOURCE_GREATER
    elif measure_check == MEASURE_COMPARED and not measures_equal:
        status, reason = STATUS_FAIL, REASON_MEASURE_MISMATCH
    else:
        status, reason = STATUS_PASS, ""

    used_key_check: KeyCheck | None = None
    if status == STATUS_FAIL and reason == REASON_DWH_GREATER and key_check is not None:
        used_key_check = key_check
        status, reason = classify_deleted(
            key_check,
            expected_rows=expected,
            dwh_rows=dwh_rows,
            measure_check=measure_check,
            source_measures=source.measures or {},
            measures=spec_table.measures if is_fact else (),
        )

    return TableRecon(
        dwh_table=spec_table.dwh_table,
        logical=logical,
        status=status,
        expected_rows=expected,
        dwh_rows=dwh_rows,
        source=source,
        exclusions=exclusions,
        measures=measures,
        measure_check=measure_check,
        dq=dq_out,
        reason=reason,
        key_check=used_key_check,
    )


def recon_exit_code(tables: Sequence[TableRecon], checks: Sequence[InternalCheck]) -> int:
    """0 khi mọi bảng ``PASS`` hoặc ``SOURCE_DELETED`` (PA5-20) và mọi DWH_Internal_Check đạt; 5 trong
    trường hợp còn lại (Req 9.13, 10.4)."""
    if all(t.status in NON_BLOCKING_STATUSES for t in tables) and all(c.ok for c in checks):
        return EXIT_OK
    return EXIT_RECON
