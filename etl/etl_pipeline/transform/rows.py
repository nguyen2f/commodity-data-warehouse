"""Dựng dòng DWH từ dòng nguồn và khử trùng khóa nghiệp vụ Dimension (Req 8.1, 9.1, 10.4, 10.5, 12.2, 12.6).

Hàm thuần, không I/O (D7); riêng ``load_row_mappings``/``default_row_mappings`` đọc hai file JSON
chỉ đọc. Module không viết cứng tên bảng hay cột nguồn: quy tắc ánh xạ được biên dịch lúc chạy từ

- Source_Mapping_File (Phase 2, Local_Only_Artifact): cột DWH nào lấy từ Source_Column nào, cột dẫn
  xuất nào (``DATE_KEY``, ``TIME_KEY``, ``DIMENSION_LOOKUP``) dùng đầu vào nào, cột nào là
  Fact_Grain_Date, cột nào là khóa (``role`` ``NATURAL_KEY``/``SOURCE_KEY``);
- Schema_Manifest (Phase 2): kiểu và thứ tự cột của bảng ``dwh`` đích (Req 8.1, 8.2).

Kết quả biên dịch là ``RowMappings`` (một ``TargetMapping`` cho mỗi bảng ``dwh`` có khóa lấy từ
Source_Column). Chỉ cột có trong ánh xạ mới được đọc từ dòng nguồn, nên PII_Column (không được ánh
xạ, Extract_Plan cũng không đọc) không bao giờ đi vào ``DimRow``/``FactRow`` (D17, L9); khóa thừa
của dòng nguồn bị bỏ qua.

Quy tắc dựng dòng:

- Dimension (``build_dim_row``): Natural_Key null hoặc ``""`` → không tạo ``DimRow``, một
  ``DqEvent('EMPTY_NATURAL_KEY')`` (L6, Req 10.4). Cột ``DIMENSION_LOOKUP`` của Dimension (ví dụ
  ``dim_contract.commodity_key``) tra như khóa ngoại Fact (L4). Cột kỹ thuật (Surrogate_Key, audit,
  SCD2) không được đặt ở đây; Loader đặt chúng.
- Fact (``build_fact_row``):
  1. Fact_Grain_Date khác null và nhỏ hơn Load_Start_Date → trả ``(None, [])``: dòng nằm ngoài phạm
     vi, không ghi ``data_quality_log`` (L2, Req 7.2). Extractor đã lọc ở câu ``WHERE``; kiểm lại
     ở đây để Transformer không bao giờ nạp dòng ngoài phạm vi. Bước này đứng trước bước 2.
  2. Business_Key null hoặc ``""`` → ``(None, [DqEvent('EMPTY_BUSINESS_KEY')])`` (Req 12.6).
  3. Mọi khóa ngoại Dimension được gán tường minh, kể cả ``-1`` (Req 12.2): Date_Key qua
     ``date_key_or_unknown`` (null → ``-1`` không log, L2a; ngoài Date_Range → ``-1`` +
     ``DATE_OUT_OF_RANGE``, L5), Time_Key (null → ``-1``), Surrogate_Key qua ``lookup_key`` (L4),
     ``member_key`` qua tài khoản hoặc trực tiếp theo mã thành viên rồi chọn phiên bản SCD2 theo
     thời điểm sự kiện (L8/L8a), ``commodity_key`` qua thuộc tính của Dimension hợp đồng đã tra.
  ``DqEvent.table_name`` là bảng Fact; ``record_key`` là Business_Key của dòng (L9).
- Thời điểm sự kiện để chọn phiên bản thành viên (D12): Fact_Grain_Date nếu cột đó vừa tạo Date_Key
  vừa tạo Time_Key; nếu không, cột nguồn đầu tiên vừa tạo Date_Key vừa tạo Time_Key; nếu không có,
  Fact_Grain_Date (giá trị ``date`` được hiểu là nửa đêm).
- Khử trùng (``dedup_commodity``, Q-P2-05, L7): nhóm theo Natural_Key; giữ dòng đứng đầu theo cột
  watermark giảm dần, rồi cột watermark dự phòng giảm dần (null luôn xếp sau), rồi bộ giá trị các
  cột được ánh xạ tăng dần theo thứ tự văn bản (null sau cùng), rồi bộ giá trị mọi cột của dòng
  (cùng quy tắc, để kết quả không phụ thuộc thứ tự đầu vào); mỗi dòng bị bỏ → một
  ``DqEvent('DUPLICATE_SOURCE_KEY')`` với ``record_key`` là Natural_Key.
"""

from __future__ import annotations

import functools
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time
from pathlib import Path
from types import MappingProxyType
from typing import Any

from etl_pipeline.extract_plan import BUSINESS_KEY_ROLES, TablePlan
from etl_pipeline.models import DimRow, DqEvent, FactRow
from etl_pipeline.paths import MANIFEST_PATH, SOURCE_MAPPING_PATH
from etl_pipeline.transform.cast import (
    DATE_RANGE_END,
    DATE_RANGE_START,
    UNKNOWN_KEY,
    cast_date,
    cast_text,
    cast_timestamp,
    cast_value,
    date_key_or_unknown,
    to_time_key,
)
from etl_pipeline.transform.lookup import (
    DimIndex,
    is_missing_key,
    lookup_commodity_via_contract,
    lookup_key,
    lookup_member_via_account,
    normalize_natural_key,
)
from etl_pipeline.transform.scd2 import DIM_MEMBER_TABLE, MemberVersion, resolve_member_key

__all__ = [
    "DATE_KEY",
    "DIM_COMMODITY_TABLE",
    "DUPLICATE_SOURCE_KEY",
    "EMPTY_BUSINESS_KEY",
    "EMPTY_NATURAL_KEY",
    "LOOKUP",
    "MEMBER_DIRECT",
    "MEMBER_VIA_ACCOUNT",
    "SOURCE",
    "TIME_KEY",
    "VIA_DIM_ATTRIBUTE",
    "ColumnRule",
    "DedupSpec",
    "DimIndexes",
    "RowMappingError",
    "RowMappings",
    "TargetMapping",
    "build_dim_row",
    "build_fact_row",
    "build_row_mappings",
    "dedup_by_key",
    "dedup_commodity",
    "dedup_spec_for",
    "default_row_mappings",
    "load_row_mappings",
]

EMPTY_NATURAL_KEY = "EMPTY_NATURAL_KEY"
EMPTY_BUSINESS_KEY = "EMPTY_BUSINESS_KEY"
DUPLICATE_SOURCE_KEY = "DUPLICATE_SOURCE_KEY"

DIM_COMMODITY_TABLE = "dim_commodity"
DWH_SCHEMA = "dwh"
SOURCE_LAST_CHANGE = "source_last_change"  # cột DWH nhận giá trị watermark của Dimension

# Loại quy tắc cột
SOURCE = "SOURCE"
DATE_KEY = "DATE_KEY"
TIME_KEY = "TIME_KEY"
LOOKUP = "LOOKUP"
MEMBER_DIRECT = "MEMBER_DIRECT"
MEMBER_VIA_ACCOUNT = "MEMBER_VIA_ACCOUNT"
VIA_DIM_ATTRIBUTE = "VIA_DIM_ATTRIBUTE"

_DIM_PREFIX = "dim_"
_FACT_PREFIX = "fact_"


class RowMappingError(Exception):
    """Không biên dịch được quy tắc ánh xạ. ``problems`` liệt kê từng vấn đề (bảng, cột DWH)."""

    def __init__(self, problems: Sequence[str]) -> None:
        self.problems: list[str] = list(problems)
        super().__init__("Quy tắc ánh xạ không hợp lệ: " + "; ".join(self.problems))


# ---------------------------------------------------------------------------
# Quy tắc ánh xạ (biên dịch từ Source_Mapping_File + Schema_Manifest)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ColumnRule:
    """Cách tính một cột DWH.

    - ``SOURCE``: ``cast_value(row[source_column], dwh_type)``.
    - ``DATE_KEY``/``TIME_KEY``: khóa ngày/giờ từ ``row[source_column]``; ``fact_grain_date`` đánh
      dấu cột tạo Date_Key từ Fact_Grain_Date.
    - ``LOOKUP``: Surrogate_Key của ``dimension`` theo ``row[source_column]``.
    - ``MEMBER_DIRECT``: ``member_key`` theo mã thành viên ``row[source_column]``.
    - ``MEMBER_VIA_ACCOUNT``: ``member_key`` theo số tài khoản ``row[source_column]``.
    - ``VIA_DIM_ATTRIBUTE``: thuộc tính ``via_attribute = (dimension, cột)`` của Dimension mà cột DWH
      ``via_column`` (đã tính) tham chiếu, ví dụ ``commodity_key`` qua ``contract_key``.
    """

    dwh_column: str
    dwh_type: str
    kind: str
    source_column: str | None = None
    dimension: str | None = None
    fact_grain_date: bool = False
    via_column: str | None = None
    via_attribute: tuple[str, str] | None = None


@dataclass(frozen=True)
class TargetMapping:
    """Quy tắc dựng dòng của một bảng ``dwh`` từ một bảng nguồn.

    ``rules`` theo thứ tự cột trong Schema_Manifest (chỉ cột lấy từ nguồn hoặc dẫn xuất; không gồm
    cột kỹ thuật). ``key_*`` là Natural_Key (Dimension) hoặc Business_Key (Fact).
    """

    dwh_table: str
    source_table: str
    key_dwh_column: str
    key_source_column: str
    rules: tuple[ColumnRule, ...]
    grain_column: str | None = None
    event_ts_column: str | None = None

    @property
    def is_fact(self) -> bool:
        return self.dwh_table.startswith(_FACT_PREFIX)

    @property
    def is_dimension(self) -> bool:
        return self.dwh_table.startswith(_DIM_PREFIX)

    @property
    def dwh_columns(self) -> tuple[str, ...]:
        return tuple(r.dwh_column for r in self.rules)

    def source_columns(self) -> tuple[str, ...]:
        """Cột nguồn mà quy tắc đọc (không trùng, theo thứ tự cột DWH)."""
        cols = [r.source_column for r in self.rules if r.source_column is not None]
        if self.event_ts_column is not None:
            cols.append(self.event_ts_column)
        return tuple(dict.fromkeys(cols))

    def rule(self, dwh_column: str) -> ColumnRule:
        for r in self.rules:
            if r.dwh_column == dwh_column:
                return r
        raise KeyError(dwh_column)

    def source_of(self, dwh_column: str) -> str | None:
        """Cột nguồn của một cột DWH kiểu ``SOURCE``; ``None`` khi không có."""
        for r in self.rules:
            if r.dwh_column == dwh_column and r.kind == SOURCE:
                return r.source_column
        return None


@dataclass(frozen=True)
class RowMappings:
    targets: Mapping[str, TargetMapping] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "targets", MappingProxyType(dict(self.targets)))

    def target(self, dwh_table: str) -> TargetMapping:
        try:
            return self.targets[dwh_table]
        except KeyError:
            raise KeyError(f"không có quy tắc ánh xạ cho {dwh_table}") from None

    def dimension_for_source(self, source_table: str) -> TargetMapping:
        """Dimension duy nhất nạp từ ``source_table``."""
        found = [t for t in self.targets.values() if t.is_dimension and t.source_table == source_table]
        if len(found) != 1:
            raise KeyError(f"cần đúng một Dimension cho bảng nguồn {source_table}, có {len(found)}")
        return found[0]


def _manifest_columns(manifest: Mapping[str, Any]) -> dict[str, list[tuple[str, str]]]:
    out: dict[str, list[tuple[str, str]]] = {}
    for t in manifest.get("tables") or ():
        if not isinstance(t, Mapping) or t.get("schema") != DWH_SCHEMA or not isinstance(t.get("name"), str):
            continue
        out[t["name"]] = [
            (str(c["name"]), str(c["type"]))
            for c in t.get("columns") or ()
            if isinstance(c, Mapping) and c.get("name") and c.get("type")
        ]
    return out


def _source_inputs(entry: Mapping[str, Any]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for inp in entry.get("inputs") or ():
        if isinstance(inp, Mapping) and inp.get("source_table") and inp.get("source_column"):
            out.append((str(inp["source_table"]), str(inp["source_column"])))
    return out


def _dwh_inputs(entry: Mapping[str, Any]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for inp in entry.get("inputs") or ():
        if isinstance(inp, Mapping) and inp.get("dwh_table") and inp.get("dwh_column"):
            out.append((str(inp["dwh_table"]), str(inp["dwh_column"])))
    return out


def _compile_entry(
    dwh_table: str,
    entry: Mapping[str, Any],
    source_table: str,
    dwh_type: str,
    problems: list[str],
) -> ColumnRule | None:
    col = str(entry.get("dwh_column"))
    where = f"{dwh_table}.{col}"
    cls = entry.get("classification")
    if cls == "SOURCE_COLUMN":
        src = entry.get("source") or {}
        if src.get("table") != source_table:
            problems.append(f"{where}: Source_Column lấy từ bảng nguồn khác bảng của khóa")
            return None
        return ColumnRule(col, dwh_type, SOURCE, source_column=str(src["column"]))
    if cls != "DERIVED_COLUMN":
        return None
    derivation = entry.get("derivation")
    own = [c for t, c in _source_inputs(entry) if t == source_table]
    foreign = [c for t, c in _source_inputs(entry) if t != source_table]
    if derivation in (DATE_KEY, TIME_KEY):
        if len(own) != 1 or foreign:
            problems.append(f"{where}: {derivation} cần đúng một cột nguồn của bảng")
            return None
        return ColumnRule(
            col,
            dwh_type,
            derivation,
            source_column=own[0],
            fact_grain_date=derivation == DATE_KEY and entry.get("fact_grain_date") is True,
        )
    if derivation == "DIMENSION_LOOKUP":
        lookup = entry.get("lookup") if isinstance(entry.get("lookup"), Mapping) else None
        if lookup is None:
            refs = _dwh_inputs(entry)
            if len(refs) == 2 and refs[0][0] == dwh_table and refs[1][0].startswith(_DIM_PREFIX):
                return ColumnRule(col, dwh_type, VIA_DIM_ATTRIBUTE, via_column=refs[0][1], via_attribute=refs[1])
            problems.append(f"{where}: DIMENSION_LOOKUP không có lookup và không tra qua Dimension")
            return None
        dim = str(lookup.get("dimension"))
        if not own:
            problems.append(f"{where}: DIMENSION_LOOKUP không có cột nguồn của bảng")
            return None
        if dim == DIM_MEMBER_TABLE:
            kind = MEMBER_VIA_ACCOUNT if foreign else MEMBER_DIRECT
            return ColumnRule(col, dwh_type, kind, source_column=own[0], dimension=dim)
        if foreign:
            problems.append(f"{where}: tra {dim} qua bảng nguồn khác chưa được hỗ trợ")
            return None
        return ColumnRule(col, dwh_type, LOOKUP, source_column=own[0], dimension=dim)
    return None


def _event_ts_column(rules: Sequence[ColumnRule], grain: str | None) -> str | None:
    date_src = {r.source_column for r in rules if r.kind == DATE_KEY}
    time_src = [r.source_column for r in rules if r.kind == TIME_KEY]
    both = [c for c in time_src if c in date_src]
    if grain is not None and grain in both:
        return grain
    if both:
        return both[0]
    return grain


def build_row_mappings(source_mapping: Mapping[str, Any], manifest: Mapping[str, Any]) -> RowMappings:
    """Biên dịch ``RowMappings`` cho mọi bảng ``dim_*``/``fact_*`` có khóa lấy từ một Source_Column.

    Bảng không có Source_Column khóa (lịch, tổng hợp ngày) bị bỏ qua. Raise ``RowMappingError`` khi
    cột DWH không có trong Schema_Manifest, khóa nhiều hơn một cột, hoặc cột dẫn xuất không hiểu được.
    """
    problems: list[str] = []
    manifest_cols = _manifest_columns(manifest)
    by_table: dict[str, list[Mapping[str, Any]]] = {}
    for entry in source_mapping.get("columns") or ():
        if not isinstance(entry, Mapping):
            continue
        t = entry.get("dwh_table")
        if isinstance(t, str) and t.startswith((_DIM_PREFIX, _FACT_PREFIX)):
            by_table.setdefault(t, []).append(entry)

    targets: dict[str, TargetMapping] = {}
    for dwh_table in sorted(by_table):
        entries = by_table[dwh_table]
        keys = [
            e
            for e in entries
            if e.get("classification") == "SOURCE_COLUMN" and e.get("role") in BUSINESS_KEY_ROLES
        ]
        if not keys:
            continue
        if len(keys) > 1:
            problems.append(f"{dwh_table}: khóa nhiều hơn một cột")
            continue
        key_src = keys[0].get("source") or {}
        if not key_src.get("table") or not key_src.get("column"):
            problems.append(f"{dwh_table}: khóa thiếu bảng/cột nguồn")
            continue
        source_table = str(key_src["table"])
        cols = manifest_cols.get(dwh_table)
        if cols is None:
            problems.append(f"{dwh_table}: bảng không có trong Schema_Manifest")
            continue
        types = dict(cols)
        order = {name: i for i, (name, _t) in enumerate(cols)}
        rules: list[ColumnRule] = []
        for e in entries:
            col = str(e.get("dwh_column"))
            if e.get("classification") not in ("SOURCE_COLUMN", "DERIVED_COLUMN"):
                continue
            if col not in types:
                problems.append(f"{dwh_table}.{col}: cột không có trong Schema_Manifest")
                continue
            rule = _compile_entry(dwh_table, e, source_table, types[col], problems)
            if rule is not None:
                rules.append(rule)
        rules.sort(key=lambda r: order[r.dwh_column])
        grains = [r.source_column for r in rules if r.fact_grain_date]
        if len(grains) > 1:
            problems.append(f"{dwh_table}: có nhiều hơn một Fact_Grain_Date")
            continue
        grain = grains[0] if grains else None
        is_fact = dwh_table.startswith(_FACT_PREFIX)
        targets[dwh_table] = TargetMapping(
            dwh_table=dwh_table,
            source_table=source_table,
            key_dwh_column=str(keys[0]["dwh_column"]),
            key_source_column=str(key_src["column"]),
            rules=tuple(rules),
            grain_column=grain,
            event_ts_column=_event_ts_column(rules, grain) if is_fact else None,
        )
    if problems:
        raise RowMappingError(problems)
    return RowMappings(targets)


def load_row_mappings(
    source_mapping_path: Path = SOURCE_MAPPING_PATH,
    manifest_path: Path = MANIFEST_PATH,
) -> RowMappings:
    """Đọc Source_Mapping_File và Schema_Manifest (chỉ đọc) rồi biên dịch ``RowMappings``."""
    source_mapping = json.loads(Path(source_mapping_path).read_text(encoding="utf-8-sig"))
    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8-sig"))
    return build_row_mappings(source_mapping, manifest)


@functools.lru_cache(maxsize=1)
def default_row_mappings() -> RowMappings:
    """``RowMappings`` từ đường dẫn mặc định của Git_Repo (đọc một lần, dùng lại)."""
    return load_row_mappings()


def _mappings(mappings: RowMappings | None) -> RowMappings:
    return default_row_mappings() if mappings is None else mappings


# ---------------------------------------------------------------------------
# Chỉ mục Dimension dùng khi dựng dòng
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DimIndexes:
    """Các chỉ mục tra cứu (đọc từ DWH đích trước khi dựng dòng).

    - ``dims``: tên Dimension SCD1 → ``DimIndex`` (Natural_Key → Surrogate_Key). Dimension vắng
      được coi là chỉ có ``""`` → ``-1``.
    - ``account_member``: số tài khoản → mã thành viên (``dim_account.member_code``).
    - ``dim_attributes``: ``(dimension, cột)`` → (Surrogate_Key → giá trị), ví dụ
      ``("dim_contract", "commodity_key")`` → ``contract_key → commodity_key``.
    """

    dims: Mapping[str, DimIndex] = field(default_factory=dict)
    account_member: Mapping[str, str | None] = field(default_factory=dict)
    dim_attributes: Mapping[tuple[str, str], Mapping[int, int]] = field(default_factory=dict)

    def dim(self, name: str) -> DimIndex:
        idx = self.dims.get(name)
        return idx if idx is not None else DimIndex()


def _as_indexes(dim_indexes: DimIndexes | Mapping[str, DimIndex] | None) -> DimIndexes:
    if dim_indexes is None:
        return DimIndexes()
    if isinstance(dim_indexes, DimIndexes):
        return dim_indexes
    return DimIndexes(dims=dict(dim_indexes))


# ---------------------------------------------------------------------------
# Hỗ trợ tính giá trị
# ---------------------------------------------------------------------------


def _date_value(value: Any) -> date | None:
    if value is None or isinstance(value, (date, datetime)):
        return value
    return cast_date(value)


def _time_key(value: Any) -> int:
    if value is None:
        return UNKNOWN_KEY
    if isinstance(value, str):
        value = cast_timestamp(value)
        if value is None:
            return UNKNOWN_KEY
    if isinstance(value, (datetime, time)):
        key = to_time_key(value)
        return UNKNOWN_KEY if key is None else key
    # ``date`` thuần không có giờ: không suy ra được Time_Key.
    return UNKNOWN_KEY


def _event_ts(value: Any) -> datetime | None:
    if value is None:
        return None
    return cast_timestamp(value)


def _member_direct(
    member_scd: Mapping[str, Sequence[MemberVersion]],
    member_code: Any,
    event_ts: datetime | None,
    *,
    business_key: str,
    table_name: str,
) -> tuple[int, DqEvent | None]:
    """``member_key`` theo mã thành viên trên dòng Fact rồi chọn phiên bản theo thời điểm (L4, L8/L8a)."""
    code = normalize_natural_key(member_code)
    if is_missing_key(code):
        return UNKNOWN_KEY, None
    versions = member_scd.get(code)  # type: ignore[arg-type]
    if not versions:
        # Cùng thông điệp với lookup_key: mã không rỗng nhưng không có trong Dimension.
        return lookup_key(
            DimIndex(),
            code,
            business_key=business_key,
            dim_name=DIM_MEMBER_TABLE,
            table_name=table_name,
            key_name="member_code",
        )
    return resolve_member_key(versions, event_ts, business_key=business_key, table_name=table_name)


def _compute(
    tm: TargetMapping,
    source_row: Mapping[str, Any],
    indexes: DimIndexes,
    member_scd: Mapping[str, Sequence[MemberVersion]],
    *,
    record_key: str,
    load_start_date: date,
    date_range_end: date,
) -> tuple[dict[str, Any], list[DqEvent]]:
    values: dict[str, Any] = {}
    events: list[DqEvent] = []

    def note(event: DqEvent | None) -> None:
        if event is not None:
            events.append(event)

    event_ts = _event_ts(source_row.get(tm.event_ts_column)) if tm.event_ts_column else None
    deferred: list[ColumnRule] = []
    for r in tm.rules:
        raw = source_row.get(r.source_column) if r.source_column is not None else None
        if r.kind == SOURCE:
            values[r.dwh_column] = cast_value(raw, r.dwh_type)
        elif r.kind == DATE_KEY:
            key, ev = date_key_or_unknown(
                _date_value(raw),
                load_start_date,
                date_range_end,
                table_name=tm.dwh_table,
                record_key=record_key,
                column=r.dwh_column,
            )
            values[r.dwh_column] = key
            note(ev)
        elif r.kind == TIME_KEY:
            values[r.dwh_column] = _time_key(raw)
        elif r.kind == LOOKUP:
            key, ev = lookup_key(
                indexes.dim(r.dimension or ""),
                raw,
                business_key=record_key,
                dim_name=r.dimension or "",
                table_name=tm.dwh_table,
                key_name=r.dwh_column,
            )
            values[r.dwh_column] = key
            note(ev)
        elif r.kind == MEMBER_VIA_ACCOUNT:
            key, ev = lookup_member_via_account(
                indexes.account_member,
                member_scd,
                raw,
                event_ts,
                record_key,
                table_name=tm.dwh_table,
            )
            values[r.dwh_column] = key
            note(ev)
        elif r.kind == MEMBER_DIRECT:
            key, ev = _member_direct(member_scd, raw, event_ts, business_key=record_key, table_name=tm.dwh_table)
            values[r.dwh_column] = key
            note(ev)
        elif r.kind == VIA_DIM_ATTRIBUTE:
            deferred.append(r)
        else:  # pragma: no cover - build_row_mappings chỉ sinh các loại trên
            raise ValueError(f"loại quy tắc không hỗ trợ: {r.kind}")
    for r in deferred:
        via = values.get(r.via_column or "", UNKNOWN_KEY)
        attr_index = indexes.dim_attributes.get(r.via_attribute) if r.via_attribute else None
        values[r.dwh_column] = lookup_commodity_via_contract(attr_index or {}, int(via))
    # Giữ đúng thứ tự cột DWH (Req 8.1).
    return {c: values[c] for c in tm.dwh_columns}, events


# ---------------------------------------------------------------------------
# build_dim_row / build_fact_row
# ---------------------------------------------------------------------------


def _dimension_mapping(tp: TablePlan | str, mappings: RowMappings, dwh_table: str | None) -> TargetMapping:
    if dwh_table is not None:
        return mappings.target(dwh_table)
    if isinstance(tp, str):
        return mappings.target(tp) if tp in mappings.targets else mappings.dimension_for_source(tp)
    dims = [t for t in tp.targets if t.startswith(_DIM_PREFIX) and t in mappings.targets]
    if len(dims) == 1:
        return mappings.target(dims[0])
    if not dims:
        return mappings.dimension_for_source(tp.logical)
    raise KeyError(f"bảng nguồn {tp.logical} nạp nhiều Dimension; truyền dwh_table")


def build_dim_row(
    tp: TablePlan | str,
    source_row: Mapping[str, Any],
    dim_indexes: DimIndexes | Mapping[str, DimIndex] | None = None,
    *,
    mappings: RowMappings | None = None,
    dwh_table: str | None = None,
    load_start_date: date = DATE_RANGE_START,
    date_range_end: date = DATE_RANGE_END,
) -> tuple[DimRow | None, list[DqEvent]]:
    """Dựng một dòng Dimension từ dòng nguồn (L6, Req 8.1–8.3, 10.4).

    ``tp`` là ``TablePlan`` của bảng nguồn (Dimension đích lấy từ ``tp.targets``), hoặc tên bảng
    ``dwh``/tên bảng nguồn. ``mappings`` mặc định là ``default_row_mappings()``.

    Natural_Key null hoặc ``""`` → ``(None, [DqEvent('EMPTY_NATURAL_KEY')])`` với ``record_key``
    ``None``. Ngược lại trả ``DimRow`` (cột theo thứ tự Schema_Manifest, không gồm cột kỹ thuật) kèm
    sự kiện của cột tra cứu (``ORPHAN_LOOKUP``) nếu có.
    """
    tm = _dimension_mapping(tp, _mappings(mappings), dwh_table)
    nk_raw = source_row.get(tm.key_source_column)
    nk = cast_text(nk_raw) if nk_raw is not None else None
    if is_missing_key(nk):
        return None, [
            DqEvent(
                rule_code=EMPTY_NATURAL_KEY,
                table_name=tm.dwh_table,
                record_key=None,
                message=f"Natural_Key {tm.key_dwh_column} null hoặc rỗng; bỏ dòng",
            )
        ]
    values, events = _compute(
        tm,
        source_row,
        _as_indexes(dim_indexes),
        {},
        record_key=nk,  # type: ignore[arg-type]
        load_start_date=load_start_date,
        date_range_end=date_range_end,
    )
    return DimRow(dwh_table=tm.dwh_table, natural_key=nk, values=values), events  # type: ignore[arg-type]


def build_fact_row(
    fact_name: str,
    source_row: Mapping[str, Any],
    dim_indexes: DimIndexes | Mapping[str, DimIndex] | None = None,
    member_scd: Mapping[str, Sequence[MemberVersion]] | None = None,
    load_start_date: date = DATE_RANGE_START,
    *,
    mappings: RowMappings | None = None,
    date_range_end: date = DATE_RANGE_END,
) -> tuple[FactRow | None, list[DqEvent]]:
    """Dựng một dòng Fact ``fact_name`` từ dòng nguồn (L1/L2/L2a, L4, L5, L8/L8a; Req 12.2, 12.6).

    ``member_scd``: mã thành viên → các ``MemberVersion`` của ``dim_member``.

    - Fact_Grain_Date khác null và nhỏ hơn ``load_start_date`` → ``(None, [])`` (L2, không log).
    - Business_Key null hoặc ``""`` → ``(None, [DqEvent('EMPTY_BUSINESS_KEY')])``, ``record_key``
      ``None``.
    - Ngược lại → ``FactRow`` với mọi cột ánh xạ (theo thứ tự Schema_Manifest) và mọi khóa ngoại
      Dimension gán tường minh (kể cả ``-1``), kèm các sự kiện ``DATE_OUT_OF_RANGE``,
      ``ORPHAN_LOOKUP``, ``MEMBER_BEFORE_FIRST_VERSION`` phát sinh.
    """
    tm = _mappings(mappings).target(fact_name)
    if not tm.is_fact:
        raise ValueError(f"{fact_name} không phải bảng Fact")
    if tm.grain_column is not None:
        grain = _date_value(source_row.get(tm.grain_column))
        if grain is not None:
            grain_day = grain.date() if isinstance(grain, datetime) else grain
            if grain_day < load_start_date:
                return None, []
    bk_raw = source_row.get(tm.key_source_column)
    bk = cast_text(bk_raw) if bk_raw is not None else None
    if is_missing_key(bk):
        return None, [
            DqEvent(
                rule_code=EMPTY_BUSINESS_KEY,
                table_name=tm.dwh_table,
                record_key=None,
                message=f"Business_Key {tm.key_dwh_column} null hoặc rỗng; bỏ dòng",
            )
        ]
    values, events = _compute(
        tm,
        source_row,
        _as_indexes(dim_indexes),
        member_scd or {},
        record_key=bk,  # type: ignore[arg-type]
        load_start_date=load_start_date,
        date_range_end=date_range_end,
    )
    return FactRow(fact_table=tm.dwh_table, business_key=bk, values=values), events  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Khử trùng khóa nghiệp vụ (Q-P2-05, L7)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DedupSpec:
    """Tiêu chí khử trùng: nhóm theo ``key_column``; ``desc_columns`` xếp giảm dần (null sau cùng);
    ``value_columns`` xếp tăng dần theo thứ tự văn bản (null sau cùng)."""

    dwh_table: str
    key_column: str
    desc_columns: tuple[str, ...]
    value_columns: tuple[str, ...]


def dedup_spec_for(
    tp: TablePlan | None = None,
    *,
    mappings: RowMappings | None = None,
    dwh_table: str = DIM_COMMODITY_TABLE,
) -> DedupSpec:
    """Tiêu chí khử trùng cho Dimension ``dwh_table``.

    Natural_Key và cột được ánh xạ lấy từ ``RowMappings``. Cột giảm dần: cột watermark rồi cột
    watermark dự phòng của ``tp`` khi có; không có ``tp`` thì dùng cột nguồn của
    ``source_last_change`` (chính là cột watermark của Dimension) và không có cột dự phòng.
    """
    m = _mappings(mappings)
    target = dwh_table
    if tp is not None:
        dims = [t for t in tp.targets if t.startswith(_DIM_PREFIX) and t in m.targets]
        if len(dims) == 1:
            target = dims[0]
    tm = m.target(target)
    if tp is not None:
        desc = tuple(c for c in (tp.watermark_column, tp.watermark_fallback) if c)
    else:
        last = tm.source_of(SOURCE_LAST_CHANGE)
        desc = (last,) if last else ()
    values = tuple(r.source_column for r in tm.rules if r.kind == SOURCE and r.source_column)
    return DedupSpec(tm.dwh_table, tm.key_source_column, desc, values)


def _text_key(value: Any) -> tuple[int, str]:
    if value is None:
        return (1, "")
    try:
        text = cast_text(value)
    except TypeError:
        text = repr(value)
    return (0, text or "")


def _cmp_desc(a: Any, b: Any) -> int:
    """So sánh giảm dần, null sau cùng; kiểu không so được thì so theo văn bản."""
    if a is None or b is None:
        return (a is None) - (b is None)
    try:
        if a > b:
            return -1
        if a < b:
            return 1
        return 0
    except TypeError:
        ta, tb = _text_key(a), _text_key(b)
        return (ta < tb) - (ta > tb)


def _row_cmp(spec: DedupSpec):
    def cmp(a: Mapping[str, Any], b: Mapping[str, Any]) -> int:
        for col in spec.desc_columns:
            c = _cmp_desc(a.get(col), b.get(col))
            if c:
                return c
        va = tuple(_text_key(a.get(c)) for c in spec.value_columns)
        vb = tuple(_text_key(b.get(c)) for c in spec.value_columns)
        if va != vb:
            return -1 if va < vb else 1
        cols = sorted(set(a) | set(b))
        fa = tuple(_text_key(a.get(c)) for c in cols)
        fb = tuple(_text_key(b.get(c)) for c in cols)
        return (fa > fb) - (fa < fb)

    return cmp


def dedup_by_key(rows: Iterable[Mapping[str, Any]], spec: DedupSpec) -> tuple[list[dict[str, Any]], list[DqEvent]]:
    """Giữ một dòng cho mỗi Natural_Key theo ``spec``; mỗi dòng bị bỏ → ``DUPLICATE_SOURCE_KEY``.

    Dòng có Natural_Key null/``""`` không được nhóm và được giữ nguyên (``build_dim_row`` ghi
    ``EMPTY_NATURAL_KEY``). Kết quả xếp theo Natural_Key rồi theo thứ tự của ``spec`` nên không phụ
    thuộc thứ tự đầu vào; sự kiện xếp theo Natural_Key.
    """
    cmp = functools.cmp_to_key(_row_cmp(spec))
    groups: dict[str, list[dict[str, Any]]] = {}
    empty: list[dict[str, Any]] = []
    for row in rows:
        r = dict(row)
        raw = r.get(spec.key_column)
        nk = cast_text(raw) if raw is not None else None
        if is_missing_key(nk):
            empty.append(r)
        else:
            groups.setdefault(nk, []).append(r)  # type: ignore[arg-type]
    kept: list[dict[str, Any]] = []
    events: list[DqEvent] = []
    for nk in sorted(groups):
        ordered = sorted(groups[nk], key=cmp)
        kept.append(ordered[0])
        for _dropped in ordered[1:]:
            events.append(
                DqEvent(
                    rule_code=DUPLICATE_SOURCE_KEY,
                    table_name=spec.dwh_table,
                    record_key=nk,
                    message="Natural_Key trùng trong nguồn; giữ dòng mới nhất theo watermark, bỏ dòng này",
                )
            )
    kept.extend(sorted(empty, key=cmp))
    return kept, events


def dedup_commodity(
    rows: Iterable[Mapping[str, Any]],
    tp: TablePlan | None = None,
    *,
    spec: DedupSpec | None = None,
    mappings: RowMappings | None = None,
) -> tuple[list[dict[str, Any]], list[DqEvent]]:
    """Khử trùng dòng nguồn của ``dim_commodity`` theo Q-P2-05 (Req 10.5).

    Tiêu chí: ``spec`` nếu truyền; ngược lại ``dedup_spec_for(tp, mappings=mappings)`` (truyền ``tp``
    để có cột watermark dự phòng làm tiêu chí thứ hai).
    """
    return dedup_by_key(rows, spec if spec is not None else dedup_spec_for(tp, mappings=mappings))
