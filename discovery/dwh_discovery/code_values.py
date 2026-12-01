"""Giá trị mã LIVE từ bảng ``allcode`` của CCP_DB (Req 10.1–10.5, 21.2; design component 13).

Thứ tự thu thập (``collect_code_values``):

1. Q15: vị trí bảng ``allcode`` (tên truyền bằng bind param). Chỉ dùng bảng nằm trong
   ``SOURCE_SCHEMA`` (Req 10.4); bảng cùng tên ở schema khác chỉ được ghi vào ``note``.
2. Q16: cột của ``allcode`` từ ``information_schema.columns`` (Req 10.1), đọc **trước** mọi
   truy vấn dữ liệu của bảng.
3. Q17: danh sách ``(cdtype, cdname)``.
4. Khớp cột Core_Tables với ``cdname`` (``match_columns``).
5. Q18: giá trị mã cho các ``cdname`` khớp. Q17/Q18 chỉ chọn cột thuộc ``ALLCODE_EXPECTED``
   **và** tồn tại LIVE theo Q16.
6. Q14 (``LIMIT 50``) qua ``measure.run_with_fallback`` cho mọi cột mã không PII: giá trị
   phân biệt quan sát được (Req 10.3, 10.5).

``allcode`` vắng mặt trong ``SOURCE_SCHEMA`` hoặc thiếu ``cdname``/``cdval``: không chạy
Q16–Q18 (hoặc Q17–Q18), ``AllcodeSnapshot.note`` nêu bằng chứng, mọi cột mã là
``UNMAPPED_CODE``; Q14 vẫn chạy để có danh sách giá trị quan sát.

Quy ước:

- Tên bảng ``allcode`` và tên cột kỳ vọng là hằng thuật ngữ của design, không phải giá trị
  khảo sát. Module không chứa bất kỳ giá trị mã nào (``cdval``/``cdcontent``).
- Tên schema/bảng/cột luôn đi qua identifier placeholder hoặc bind param (Req 3.3).
- ``cdtype`` có thể vắng mặt LIVE: Q17 khi đó dùng cột ``cdname`` cho cả placeholder
  ``{cdtype}`` và giá trị ``cdtype`` của mọi cặp được ghi là chuỗi rỗng (một nhóm duy nhất).
  ``cdtype`` NULL trong dữ liệu cũng được ghi là chuỗi rỗng.
- Giá trị mã chỉ nằm trong ``AllcodeSnapshot``/``ColumnCodeMapping``, tức chỉ được lưu vào
  ``discovery/output/`` hoặc Discovery_Docs (Req 21.2); module không ghi file.

Module không import ``psycopg2`` ở mức module: ``sql_catalog`` chỉ được import khi thực sự
gửi truy vấn (giống ``profiler``).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Protocol

from .collectors import is_large_table
from .measure import run_with_fallback
from .models import (
    AllcodeSnapshot,
    CodeValue,
    ColumnCodeMapping,
    ColumnInfo,
    ProfilingMethod,
    TableInfo,
)
from .profiler import distinct_supported

__all__ = [
    "ALLCODE_EXPECTED",
    "ALLCODE_TABLE",
    "CODE_NAME_SUFFIXES",
    "CODE_TYPES",
    "MAX_CODE_DISTINCT",
    "MAX_CODE_LENGTH",
    "OBSERVED_LIMIT",
    "QID_ALLCODE_COLUMNS",
    "QID_ALLCODE_NAMES",
    "QID_ALLCODE_VALUES",
    "QID_DISTINCT_VALUES",
    "QID_FIND_ALLCODE",
    "AllcodeColumnMap",
    "CodeValuesResult",
    "collect_allcode",
    "collect_code_values",
    "collect_observed_values",
    "is_code_column",
    "match_columns",
    "observed_unmapped",
    "resolve_allcode_columns",
]

QID_DISTINCT_VALUES = "Q14_distinct_values"
QID_FIND_ALLCODE = "Q15_find_allcode"
QID_ALLCODE_COLUMNS = "Q16_allcode_columns"
QID_ALLCODE_NAMES = "Q17_allcode_names"
QID_ALLCODE_VALUES = "Q18_allcode_values"

ALLCODE_TABLE = "allcode"
ALLCODE_EXPECTED: tuple[str, ...] = ("cdtype", "cdname", "cdval", "cdcontent", "lstodr", "en_cdcontent")

OBSERVED_LIMIT = 50  # Req 10.5: SELECT DISTINCT ... LIMIT 50

CODE_TYPES: frozenset[str] = frozenset({"character", "character varying", "smallint", "integer"})
CODE_NAME_SUFFIXES: tuple[str, ...] = ("status", "sts", "type", "side", "flag", "kind", "cd")
MAX_CODE_DISTINCT = 50
MAX_CODE_LENGTH = 20

_CHAR_TYPES = frozenset({"character", "character varying"})


class Session(Protocol):
    def query(
        self,
        qid: str,
        params: Mapping[str, Any] | None = None,
        idents: Mapping[str, Any] | None = None,
        fragments: Mapping[str, Any] | None = None,
    ) -> list[dict[str, Any]]: ...


# ---------------------------------------------------------------------------
# Cột của allcode
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AllcodeColumnMap:
    """Tên cột LIVE (đúng chữ hoa/thường như catalog) cho từng cột kỳ vọng; ``None`` khi vắng mặt."""

    cdname: str
    cdval: str
    cdtype: str | None = None
    cdcontent: str | None = None
    lstodr: str | None = None
    en_cdcontent: str | None = None
    cdval_is_char: bool = False  # cdval kiểu ``character``: bỏ khoảng trắng đệm cuối khi so khớp

    def actual(self, expected: str) -> str | None:
        if expected not in ALLCODE_EXPECTED:
            raise KeyError(expected)
        return getattr(self, expected)

    def present(self) -> list[str]:
        """Tên cột LIVE của các cột kỳ vọng có mặt, theo thứ tự ``ALLCODE_EXPECTED``."""
        return [a for e in ALLCODE_EXPECTED if (a := self.actual(e)) is not None]

    def missing(self) -> list[str]:
        """Cột kỳ vọng vắng mặt LIVE."""
        return [e for e in ALLCODE_EXPECTED if self.actual(e) is None]


def _column_name(c: Any) -> str | None:
    if isinstance(c, ColumnInfo):
        return c.name
    if isinstance(c, str):
        return c
    if isinstance(c, Mapping):
        v = c.get("column_name")
        return None if v is None else str(v)
    raise TypeError("cột phải là ColumnInfo, tên cột hoặc dòng Q16")


def _column_type(c: Any) -> str | None:
    if isinstance(c, ColumnInfo):
        return c.data_type
    if isinstance(c, Mapping):
        v = c.get("data_type")
        return None if v is None else str(v)
    return None


def resolve_allcode_columns(cols: Iterable[ColumnInfo | str | Mapping[str, Any]]) -> AllcodeColumnMap | None:
    """Ánh xạ cột kỳ vọng → cột LIVE (so khớp không phân biệt hoa thường).

    ``None`` khi thiếu ``cdname`` hoặc ``cdval`` (Req 10.4). Nhiều cột LIVE cùng tên sau khi
    lower-case: lấy cột đầu tiên theo thứ tự đầu vào.
    """
    found: dict[str, str] = {}
    types: dict[str, str | None] = {}
    for c in cols:
        name = _column_name(c)
        if not name:
            continue
        key = name.lower()
        if key in ALLCODE_EXPECTED and key not in found:
            found[key] = name
            types[key] = _column_type(c)
    if "cdname" not in found or "cdval" not in found:
        return None
    return AllcodeColumnMap(
        cdname=found["cdname"],
        cdval=found["cdval"],
        cdtype=found.get("cdtype"),
        cdcontent=found.get("cdcontent"),
        lstodr=found.get("lstodr"),
        en_cdcontent=found.get("en_cdcontent"),
        cdval_is_char=(types.get("cdval") or "").lower() == "character",
    )


# ---------------------------------------------------------------------------
# Nhận diện cột mã (INFERRED) và ánh xạ
# ---------------------------------------------------------------------------


def is_code_column(col: ColumnInfo) -> bool:
    """Cột mã suy luận (Fact_Source_Tag ``INFERRED``).

    Kiểu ``character``/``character varying``/``smallint``/``integer``, không PII, không PK, và
    (tên kết thúc bằng ``status|sts|type|side|flag|kind|cd`` hoặc
    ``0 < distinct_count ≤ 50`` với độ dài ký tự ≤ 20). Điều kiện độ dài chỉ áp dụng cho kiểu
    ký tự; kiểu ký tự không khai báo độ dài không thỏa điều kiện này.
    """
    dtype = (col.data_type or "").lower()
    if dtype not in CODE_TYPES or col.is_pii or col.is_pk:
        return False
    name = col.name.lower()
    if name.endswith(CODE_NAME_SUFFIXES):
        return True
    distinct = col.profile.distinct_count if col.profile is not None else None
    if distinct is None or not 0 < distinct <= MAX_CODE_DISTINCT:
        return False
    if dtype in _CHAR_TYPES:
        return col.char_max_len is not None and col.char_max_len <= MAX_CODE_LENGTH
    return True


def _tables_of(tables: Mapping[str, TableInfo] | Iterable[TableInfo]) -> list[TableInfo]:
    if isinstance(tables, Mapping):
        return list(tables.values())
    return list(tables)


def _cdname_index(names: Iterable[tuple[str | None, str | None]]) -> dict[str, tuple[str, list[str]]]:
    """``upper(cdname)`` → (cdname đại diện, các ``cdtype`` phân biệt đã sắp xếp)."""
    groups: dict[str, tuple[list[str], set[str]]] = {}
    for cdtype, cdname in names:
        if cdname is None:
            continue
        key = cdname.upper()
        spellings, cdtypes = groups.setdefault(key, ([], set()))
        spellings.append(cdname)
        cdtypes.add("" if cdtype is None else cdtype)
    return {k: (min(sp), sorted(ts)) for k, (sp, ts) in groups.items()}


def match_columns(
    tables: Mapping[str, TableInfo] | Iterable[TableInfo],
    names: Iterable[tuple[str | None, str | None]],
) -> list[ColumnCodeMapping]:
    """Ánh xạ cột mã của Core_Tables với ``(cdtype, cdname)`` của ``allcode`` (Req 10.2, 10.4, 10.5).

    Cột được xét: cột không PII và (``upper(column) == upper(cdname)`` của một cặp, hoặc
    ``is_code_column``). Mỗi cột có đúng một kết quả:

    - ``MAPPED``: khớp một ``cdname`` có đúng một ``cdtype``;
    - ``AMBIGUOUS``: khớp ``cdname`` có nhiều ``cdtype`` (giữ mọi ``cdtype``, cần xác nhận);
    - ``UNMAPPED_CODE``: không khớp (kể cả khi ``names`` rỗng vì ``allcode`` không dùng được).

    ``observed_values``/``observed_unmapped`` để ``None``; ``collect_observed_values`` điền sau.
    Thứ tự: theo thứ tự bảng đầu vào, cột theo ``ordinal``.
    """
    index = _cdname_index(names)
    out: list[ColumnCodeMapping] = []
    for table in _tables_of(tables):
        for col in sorted(table.columns, key=lambda c: c.ordinal):
            if col.is_pii:
                continue
            hit = index.get(col.name.upper())
            if hit is None:
                if not is_code_column(col):
                    continue
                out.append(ColumnCodeMapping(
                    table=table.name, column=col.name, status="UNMAPPED_CODE",
                    cdname=None, cdtypes=[], observed_values=None, observed_unmapped=None,
                ))
                continue
            cdname, cdtypes = hit
            out.append(ColumnCodeMapping(
                table=table.name, column=col.name,
                status="MAPPED" if len(cdtypes) == 1 else "AMBIGUOUS",
                cdname=cdname, cdtypes=list(cdtypes),
                observed_values=None, observed_unmapped=None,
            ))
    return out


def observed_unmapped(observed: Iterable[str], mapped: Iterable[str]) -> list[str]:
    """Giá trị quan sát không có trong ``allcode``: hiệu tập hợp, mỗi giá trị một lần, giữ thứ tự."""
    known = set(mapped)
    seen: set[str] = set()
    out: list[str] = []
    for v in observed:
        if v in known or v in seen:
            continue
        seen.add(v)
        out.append(v)
    return out


# ---------------------------------------------------------------------------
# Thu thập (truy vấn)
# ---------------------------------------------------------------------------


def _str(value: Any) -> str | None:
    if value is None:
        return None
    return value if isinstance(value, str) else str(value)


def _int_or_none(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else None
    try:
        return int(str(value).strip())
    except ValueError:
        return None


def _cdval_text(value: Any, cmap: AllcodeColumnMap) -> str:
    text = "" if value is None else _str(value) or ""
    return text.rstrip(" ") if cmap.cdval_is_char else text


def collect_allcode(
    s: Session,
    schema: str,
    tables: Mapping[str, TableInfo] | Iterable[TableInfo],
) -> tuple[AllcodeSnapshot, list[ColumnCodeMapping]]:
    """Q15 → Q16 → Q17 → (khớp cột) → Q18. Trả snapshot ``allcode`` và ánh xạ cột (chưa có Q14)."""
    table_list = _tables_of(tables)

    # Q15: vị trí allcode, ưu tiên SOURCE_SCHEMA; chỉ dùng bảng trong SOURCE_SCHEMA (Req 10.4).
    loc_rows = s.query(QID_FIND_ALLCODE, {"name": ALLCODE_TABLE, "schema": schema})
    location: tuple[str, str] | None = None
    elsewhere: list[str] = []
    for r in loc_rows:
        sch, rel = _str(r.get("schema_name")), _str(r.get("rel_name"))
        if sch is None or rel is None:
            continue
        if sch == schema and location is None:
            location = (sch, rel)
        elif sch != schema:
            elsewhere.append(sch)
    if location is None:
        note = f"Bảng {ALLCODE_TABLE} không tồn tại trong schema {schema}"
        if elsewhere:
            note += f"; có bảng cùng tên ở schema khác (không dùng): {', '.join(sorted(set(elsewhere)))}"
        snap = AllcodeSnapshot(location=None, columns=[], names=[], values=[], note=note)
        return snap, match_columns(table_list, [])

    loc_schema, relname = location

    # Q16: cấu trúc cột, đọc trước dữ liệu (Req 10.1).
    col_rows = s.query(QID_ALLCODE_COLUMNS, {"schema": loc_schema, "tables": [relname]})
    col_rows = [r for r in col_rows if _str(r.get("table_name")) in (None, relname)]
    col_rows.sort(key=lambda r: _int_or_none(r.get("ordinal_position")) or 0)
    live_columns = [n for r in col_rows if (n := _str(r.get("column_name")))]
    cmap = resolve_allcode_columns(col_rows)
    if cmap is None:
        lower = {c.lower() for c in live_columns}
        missing = [c for c in ("cdname", "cdval") if c not in lower]
        note = f"Bảng {ALLCODE_TABLE} trong schema {loc_schema} thiếu cột: {', '.join(missing)}"
        snap = AllcodeSnapshot(location=location, columns=live_columns, names=[], values=[], note=note)
        return snap, match_columns(table_list, [])

    notes: list[str] = []
    if cmap.cdtype is None:
        notes.append(f"Bảng {ALLCODE_TABLE} không có cột cdtype; mọi mã trường được xem là một nhóm cdtype")

    # Q17: (cdtype, cdname).
    base_idents = {"schema": loc_schema, "allcode_table": relname}
    name_rows = s.query(
        QID_ALLCODE_NAMES,
        None,
        {**base_idents, "cdtype": cmap.cdtype or cmap.cdname, "cdname": cmap.cdname},
    )
    pairs: set[tuple[str, str]] = set()
    for r in name_rows:
        cdname = _str(r.get("cdname"))
        if cdname is None:
            continue
        cdtype = (_str(r.get("cdtype")) or "") if cmap.cdtype is not None else ""
        pairs.add((cdtype, cdname))
    names = sorted(pairs, key=lambda p: (p[1], p[0]))

    mappings = match_columns(table_list, names)

    # Q18: giá trị mã cho các cdname khớp; chỉ cột kỳ vọng tồn tại LIVE.
    values: list[CodeValue] = []
    matched = sorted({m.cdname.upper() for m in mappings if m.cdname is not None})
    if matched:
        from . import sql_catalog  # import muộn: chỉ cần khi thực sự gửi truy vấn

        value_rows = s.query(
            QID_ALLCODE_VALUES,
            {"names": matched},
            {**base_idents, "cdname": cmap.cdname, "cdval": cmap.cdval},
            {"cols": sql_catalog.column_list(cmap.present())},
        )
        for r in value_rows:
            cdname = _str(r.get(cmap.cdname))
            if cdname is None:
                continue
            values.append(CodeValue(
                cdtype=_str(r.get(cmap.cdtype)) if cmap.cdtype else None,
                cdname=cdname,
                cdval=_cdval_text(r.get(cmap.cdval), cmap),
                cdcontent=_str(r.get(cmap.cdcontent)) if cmap.cdcontent else None,
                en_cdcontent=_str(r.get(cmap.en_cdcontent)) if cmap.en_cdcontent else None,
                lstodr=_int_or_none(r.get(cmap.lstodr)) if cmap.lstodr else None,
            ))

    snap = AllcodeSnapshot(
        location=location,
        columns=live_columns,
        names=names,
        values=values,
        note="; ".join(notes) if notes else None,
    )
    return snap, mappings


@dataclass
class CodeValuesResult:
    allcode: AllcodeSnapshot
    mappings: list[ColumnCodeMapping]
    observed_methods: dict[str, ProfilingMethod]  # "table.column" → phương pháp Q14


def _run_q14(s: Session, table: TableInfo, column: str, sampled: bool) -> list[str]:
    from . import sql_catalog  # import muộn

    rows = s.query(
        QID_DISTINCT_VALUES,
        {"limit": OBSERVED_LIMIT},
        {"schema": table.schema, "table": table.name, "col": column},
        {"sample": sql_catalog.SAMPLE_SYSTEM if sampled else sql_catalog.SAMPLE_NONE},
    )
    out: list[str] = []
    for r in rows:
        v = _str(r.get("v"))
        if v is not None:
            out.append(v)
    return out


def collect_observed_values(
    s: Session,
    tables: Mapping[str, TableInfo] | Iterable[TableInfo],
    mappings: Sequence[ColumnCodeMapping],
    allcode: AllcodeSnapshot,
) -> dict[str, ProfilingMethod]:
    """Q14 (``LIMIT 50``) qua ``run_with_fallback`` cho mọi cột mã không PII (Req 10.3, 10.5).

    - Bảng Large_Table (``collectors.is_large_table``): chạy thẳng trên mẫu.
    - Ghi ``observed_values`` vào ``ColumnCodeMapping`` và ``ColumnProfile``;
      ``observed_truncated`` khi ``distinct_count > 50`` (hoặc chưa biết ``distinct_count`` mà
      Q14 trả đủ 50 giá trị).
    - ``MAPPED``/``AMBIGUOUS``: ``observed_unmapped`` = giá trị quan sát không có trong ``cdval``
      của ``cdname`` khớp. ``UNMAPPED_CODE``: ``observed_unmapped = None``.
    - ``TIMEOUT``: giữ ``observed_values = None``.

    Trả phương pháp đo theo khóa ``"table.column"``.
    """
    by_table = {t.name: t for t in _tables_of(tables)}
    cdvals: dict[str, set[str]] = {}
    for v in allcode.values:  # cdval đã chuẩn hóa khi đọc Q18 (bỏ đệm cuối nếu kiểu character)
        cdvals.setdefault(v.cdname.upper(), set()).add(v.cdval)

    methods: dict[str, ProfilingMethod] = {}
    for m in mappings:
        table = by_table.get(m.table)
        if table is None:
            continue
        col = next((c for c in table.columns if c.name == m.column), None)
        if col is None or col.is_pii or not distinct_supported(col):
            continue

        large = is_large_table(table)

        def full_fn(t: TableInfo = table, c: str = col.name) -> list[str]:
            return _run_q14(s, t, c, sampled=False)

        def sampled_fn(t: TableInfo = table, c: str = col.name) -> list[str]:
            return _run_q14(s, t, c, sampled=True)

        observed, method = run_with_fallback(None if large else full_fn, sampled_fn)
        methods[f"{m.table}.{m.column}"] = method
        if observed is None:
            continue

        distinct = col.profile.distinct_count if col.profile is not None else None
        truncated = (distinct > OBSERVED_LIMIT) if distinct is not None else len(observed) >= OBSERVED_LIMIT
        m.observed_values = list(observed)
        if m.status in ("MAPPED", "AMBIGUOUS") and m.cdname is not None:
            m.observed_unmapped = observed_unmapped(observed, cdvals.get(m.cdname.upper(), set()))
        else:
            m.observed_unmapped = None
        col.profile.observed_values = list(observed)
        col.profile.observed_truncated = truncated
    return methods


def collect_code_values(
    s: Session,
    schema: str,
    tables: Mapping[str, TableInfo] | Iterable[TableInfo],
) -> CodeValuesResult:
    """Toàn bộ bước giá trị mã: Q15 → Q16 → Q17 → Q18, rồi Q14 cho cột mã không PII."""
    table_list = _tables_of(tables)
    snap, mappings = collect_allcode(s, schema, table_list)
    methods = collect_observed_values(s, table_list, mappings, snap)
    return CodeValuesResult(allcode=snap, mappings=mappings, observed_methods=methods)
