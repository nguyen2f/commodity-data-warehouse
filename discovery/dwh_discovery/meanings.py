"""Nguồn diễn giải cột, Needs_Confirmation_Column và giá trị mẫu (design component 16; CD-5).

Req 8.9, 13.3, 13.6, 13.7, 17.1, 17.3, 17.4, 17.5.

Thứ tự ưu tiên nguồn diễn giải (``resolve``):

1. ``DATA_ENGINEER``: Confirmed_Meanings_File có ``meaning`` không rỗng cho cột (hoặc cột đã
   mang ``ColumnMeaning`` nguồn ``DATA_ENGINEER`` từ bước áp dụng file trước đó);
2. ``DB_COMMENT``: comment cột trong ``pg_description`` (tag ``LIVE``);
3. ``ALLCODE``: cột khớp ``cdname`` của ``allcode`` (``MAPPED``/``AMBIGUOUS``, tag ``LIVE``);
4. ``INFERRED_GENERIC``: tên cột thuộc ``GENERIC_MEANINGS`` (tag ``INFERRED``);
5. ``NONE``: Needs_Confirmation_Column, hiển thị ``CẦN XÁC NHẬN``; gợi ý của ``business_map``
   (nếu có) nằm ở ``ColumnMeaning.hint``.

Phân loại giá trị (``value_class``), lấy lớp đầu tiên khớp: ``PII`` → ``CODE`` →
``ACCOUNT_NO`` → ``BUSINESS_ID`` → ``FREE_TEXT`` → ``OTHER``. ``sample_values`` chỉ trả
``SampleValue`` có ``kind`` khớp lớp (``CODE`` → ``CODE_VALUE``, ``ACCOUNT_NO`` →
``ACCOUNT_NO``, ``BUSINESS_ID`` → ``BUSINESS_ID``); lớp ``PII``, ``FREE_TEXT``, ``OTHER`` luôn
rỗng (Req 13.3). ``min``/``max`` của ``FREE_TEXT`` chỉ nằm trong ``discovery/output/``; docgen
hiển thị ``LOCAL_ONLY`` (Req 13.6, 13.7).

Module là phân tích thuần, không kết nối DB và không import ``confirmed_meanings``: đầu vào
Confirmed_Meanings_File là ``ConfirmedMeanings`` của ``models`` hoặc một mapping
``"table.column"`` → ``ConfirmedMeaningEntry`` / chuỗi diễn giải.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, Union

from .business_map import (
    ACCOUNT_NO_FIELDS,
    BUSINESS_KEY_FIELDS,
    columns_for_fields,
    hint_for,
)
from .code_values import is_code_column
from .models import (
    BusinessFieldMapping,
    CandidateKeySearch,
    ColumnCodeMapping,
    ColumnInfo,
    ColumnMeaning,
    ConfirmedMeaningEntry,
    ConfirmedMeanings,
    DbSnapshot,
    DiscoveryModel,
    MeaningSource,
    NeedsConfirmationItem,
    SampleValue,
    TableInfo,
    ValueClass,
)

__all__ = [
    "ACCOUNT_NAME_TOKENS",
    "FREE_TEXT_TYPES",
    "GENERIC_MEANINGS",
    "NEEDS_CONFIRMATION_LABEL",
    "SAMPLE_KIND_BY_CLASS",
    "SAMPLE_LIMIT",
    "SOURCE_LABELS",
    "ConfirmedInput",
    "annotate_tables",
    "business_key_columns",
    "confirmed_lookup",
    "display_text",
    "needs_confirmation",
    "needs_confirmation_summary",
    "resolve",
    "sample_values",
    "source_label",
    "value_class",
]

NEEDS_CONFIRMATION_LABEL = "CẦN XÁC NHẬN"
SAMPLE_LIMIT = 5

# Nhãn nguồn diễn giải hiển thị trong DATA_DICTIONARY.md (Req 17.1).
SOURCE_LABELS: dict[str, str] = {
    "DATA_ENGINEER": "Data_Engineer xác nhận",
    "DB_COMMENT": "comment DB",
    "ALLCODE": "Allcode_Table",
    "INFERRED_GENERIC": "suy luận",
    "NONE": "chưa có",
}

# Chỉ cột kỹ thuật chung có ý nghĩa ổn định trong FLEX (thời điểm ghi/sửa, khóa tự tăng,
# ghi chú, cờ xóa logic). KHÔNG thêm cột nghiệp vụ vào đây: cột nghiệp vụ không có comment
# hay allcode phải là Needs_Confirmation_Column (CD-5). Khóa là tên cột lower-case.
GENERIC_MEANINGS: dict[str, str] = {
    "autoid": "Khóa kỹ thuật tự tăng của bản ghi",
    "lastchange": "Thời điểm bản ghi được thay đổi lần cuối",
    "last_change": "Thời điểm bản ghi được thay đổi lần cuối",
    "logtime": "Thời điểm ghi log bản ghi",
    "created_at": "Thời điểm tạo bản ghi",
    "created_date": "Thời điểm tạo bản ghi",
    "updated_at": "Thời điểm cập nhật bản ghi lần cuối",
    "updated_date": "Thời điểm cập nhật bản ghi lần cuối",
    "modified_date": "Thời điểm sửa bản ghi lần cuối",
    "note": "Ghi chú tự do",
    "notes": "Ghi chú tự do",
    "deltd": "Cờ xóa logic bản ghi (FLEX)",
}

# Token tên cột của lớp ACCOUNT_NO (so khớp chuỗi con trên tên lower-case, bỏ "_").
ACCOUNT_NAME_TOKENS: tuple[str, ...] = ("acctno", "accountno", "account", "custodycd")

FREE_TEXT_TYPES: frozenset[str] = frozenset({"character", "character varying", "text"})

SAMPLE_KIND_BY_CLASS: dict[str, str] = {
    "CODE": "CODE_VALUE",
    "ACCOUNT_NO": "ACCOUNT_NO",
    "BUSINESS_ID": "BUSINESS_ID",
}

ConfirmedInput = Union[ConfirmedMeanings, Mapping[str, Union[ConfirmedMeaningEntry, str]], None]


# ---------------------------------------------------------------------------
# Tiện ích
# ---------------------------------------------------------------------------


def _table_name(table: TableInfo | str | None) -> str | None:
    if table is None:
        return None
    return table if isinstance(table, str) else table.name


def _key(table: str, column: str) -> str:
    return f"{table}.{column}".lower()


def _norm(name: str) -> str:
    return name.lower().replace("_", "")


def confirmed_lookup(
    confirmed: ConfirmedInput, table: str, column: str,
) -> tuple[str, str | None, str | None] | None:
    """Diễn giải đã xác nhận ``(meaning, confirmed_by, confirmed_at)`` cho cột, hoặc ``None``.

    Khóa so khớp không phân biệt hoa thường. ``meaning`` rỗng/chỉ khoảng trắng nghĩa là
    "chưa điền" và trả ``None``. Với ``ConfirmedMeanings``, ``confirmed_by``/``confirmed_at``
    của cột rỗng thì lấy giá trị cấp file.
    """
    if confirmed is None:
        return None
    file_by: str | None = None
    file_at: str | None = None
    if isinstance(confirmed, ConfirmedMeanings):
        columns: Mapping[str, Any] = confirmed.columns
        file_by, file_at = confirmed.confirmed_by or None, confirmed.confirmed_at or None
    else:
        columns = confirmed
    wanted = _key(table, column)
    entry: Any = None
    for k, v in columns.items():
        if str(k).lower() == wanted:
            entry = v
            break
    if entry is None:
        return None
    if isinstance(entry, str):
        text, by, at = entry, None, None
    elif isinstance(entry, ConfirmedMeaningEntry):
        text, by, at = entry.meaning, entry.confirmed_by or None, entry.confirmed_at or None
    else:
        raise TypeError("diễn giải xác nhận phải là ConfirmedMeaningEntry hoặc chuỗi")
    if not isinstance(text, str) or not text.strip():
        return None
    return text, by or file_by, at or file_at


def _allcode_text(m: ColumnCodeMapping) -> str:
    cdtypes = [t for t in m.cdtypes if t]
    if m.status == "AMBIGUOUS":
        return (f"Giá trị mã theo allcode, cdname '{m.cdname}' khớp nhiều cdtype: "
                f"{', '.join(cdtypes) or '(rỗng)'} (cần xác nhận cdtype)")
    if cdtypes:
        return f"Giá trị mã theo allcode, cdname '{m.cdname}', cdtype '{cdtypes[0]}'"
    return f"Giá trị mã theo allcode, cdname '{m.cdname}'"


# ---------------------------------------------------------------------------
# Nguồn diễn giải
# ---------------------------------------------------------------------------


def resolve(
    col: ColumnInfo,
    table: TableInfo | str,
    code_mapping: ColumnCodeMapping | None = None,
    confirmed: ConfirmedInput = None,
    bmap: Iterable[BusinessFieldMapping] = (),
) -> ColumnMeaning:
    """Diễn giải của cột theo thứ tự ``DATA_ENGINEER > DB_COMMENT > ALLCODE > INFERRED_GENERIC > NONE``.

    - ``DATA_ENGINEER``: từ ``confirmed``; không có file thì giữ ``col.meaning`` nếu nguồn đã là
      ``DATA_ENGINEER``. Tag ``INFERRED`` vì thông tin không lấy từ catalog/dữ liệu CCP_DB.
    - ``DB_COMMENT``/``ALLCODE``: tag ``LIVE``. ``ALLCODE`` chỉ khi ``code_mapping`` của cột có
      trạng thái ``MAPPED`` hoặc ``AMBIGUOUS``.
    - ``INFERRED_GENERIC``: tag ``INFERRED``.
    - ``NONE``: ``text = None``, ``hint`` là gợi ý từ ``business_map`` (``INFERRED``).
    """
    tname = _table_name(table)
    assert tname is not None

    hit = confirmed_lookup(confirmed, tname, col.name)
    if hit is not None:
        text, by, at = hit
        return ColumnMeaning(source="DATA_ENGINEER", text=text, hint=None,
                             source_tag="INFERRED", confirmed_by=by, confirmed_at=at)
    prev = col.meaning
    if confirmed is None and prev is not None and prev.source == "DATA_ENGINEER" and prev.text:
        return ColumnMeaning(source="DATA_ENGINEER", text=prev.text, hint=None,
                             source_tag="INFERRED", confirmed_by=prev.confirmed_by,
                             confirmed_at=prev.confirmed_at)

    if col.comment and col.comment.strip():
        return ColumnMeaning(source="DB_COMMENT", text=col.comment.strip(), hint=None,
                             source_tag="LIVE", confirmed_by=None, confirmed_at=None)

    if (code_mapping is not None and code_mapping.status in ("MAPPED", "AMBIGUOUS")
            and code_mapping.cdname is not None):
        return ColumnMeaning(source="ALLCODE", text=_allcode_text(code_mapping), hint=None,
                             source_tag="LIVE", confirmed_by=None, confirmed_at=None)

    generic = GENERIC_MEANINGS.get(col.name.lower())
    if generic is not None:
        return ColumnMeaning(source="INFERRED_GENERIC", text=generic, hint=None,
                             source_tag="INFERRED", confirmed_by=None, confirmed_at=None)

    return ColumnMeaning(source="NONE", text=None, hint=hint_for(bmap, tname, col.name),
                         source_tag="INFERRED", confirmed_by=None, confirmed_at=None)


def needs_confirmation(m: ColumnMeaning | None) -> bool:
    """Needs_Confirmation_Column: chưa có diễn giải (``source == NONE``) (Req 17.4)."""
    return m is None or m.source == "NONE"


def display_text(m: ColumnMeaning | None) -> str:
    """Ý nghĩa hiển thị: ``CẦN XÁC NHẬN`` cho Needs_Confirmation_Column, ngược lại ``text``."""
    if needs_confirmation(m) or not m.text:  # type: ignore[union-attr]
        return NEEDS_CONFIRMATION_LABEL
    return m.text  # type: ignore[union-attr]


def source_label(m: ColumnMeaning | None) -> str:
    """Nhãn nguồn diễn giải (Req 17.1)."""
    source: MeaningSource = "NONE" if m is None else m.source
    return SOURCE_LABELS[source]


# ---------------------------------------------------------------------------
# Cột khóa nghiệp vụ và lớp giá trị
# ---------------------------------------------------------------------------


def business_key_columns(
    table: TableInfo,
    cbk: CandidateKeySearch | None = None,
    bmap: Iterable[BusinessFieldMapping] = (),
) -> set[str]:
    """Cột NOT NULL theo nghiệp vụ (Req 8.9): PK, cột của Candidate_Business_Key và cột
    ``business_map`` ánh xạ tới order id, member id/code, mã hợp đồng/symbol, mã hàng hóa,
    số tài khoản. Trả tên cột đúng chữ hoa/thường của catalog.
    """
    names = {c.name.lower(): c.name for c in table.columns}
    out: set[str] = {c.name for c in table.columns if c.is_pk}
    for con in table.constraints:
        if con.type == "p":
            out.update(names.get(c.lower(), c) for c in con.columns)
    if cbk is not None:
        for key in cbk.candidate_keys:
            out.update(names.get(c.lower(), c) for c in key.columns)
    for c in columns_for_fields(bmap, table.name, BUSINESS_KEY_FIELDS):
        out.add(names.get(c.lower(), c))
    return out


def _is_account_no(col: ColumnInfo, bmap: Iterable[BusinessFieldMapping], table: str | None) -> bool:
    name = _norm(col.name)
    if any(t in name for t in ACCOUNT_NAME_TOKENS):
        return True
    if table is None:
        return False
    return col.name.lower() in {c.lower() for c in columns_for_fields(bmap, table, ACCOUNT_NO_FIELDS)}


def value_class(
    col: ColumnInfo,
    code_mapping: ColumnCodeMapping | None,
    bk_cols: Iterable[str],
    bmap: Iterable[BusinessFieldMapping] = (),
    table: TableInfo | str | None = None,
) -> ValueClass:
    """Lớp giá trị của cột theo bảng 6 lớp của design, lấy lớp đầu tiên khớp.

    ``CODE``: có ``code_mapping`` (cột khớp ``cdname`` hoặc cột mã ``UNMAPPED_CODE``) hoặc
    ``is_code_column``. ``ACCOUNT_NO``: tên chứa ``acctno|accountno|account|custodycd`` hoặc
    ``business_map`` ánh xạ là số tài khoản (cần ``table``). ``BUSINESS_ID``: thuộc
    ``bk_cols``. ``FREE_TEXT``: kiểu ký tự còn lại. ``OTHER``: phần còn lại.
    """
    if col.is_pii:
        return "PII"
    if code_mapping is not None or is_code_column(col):
        return "CODE"
    tname = _table_name(table) or (code_mapping.table if code_mapping is not None else None)
    bmap = list(bmap)
    if _is_account_no(col, bmap, tname):
        return "ACCOUNT_NO"
    if col.name.lower() in {c.lower() for c in bk_cols}:
        return "BUSINESS_ID"
    if (col.data_type or "").lower() in FREE_TEXT_TYPES:
        return "FREE_TEXT"
    return "OTHER"


def sample_values(
    col: ColumnInfo,
    vclass: ValueClass | None,
    code_mapping: ColumnCodeMapping | None = None,
    limit: int = SAMPLE_LIMIT,
    table: TableInfo | str | None = None,
) -> list[SampleValue]:
    """Tối đa ``limit`` giá trị mẫu (Req 13.3, 17.5).

    Nguồn: giá trị quan sát Q14 (``code_mapping.observed_values`` rồi
    ``profile.observed_values``), nếu không có thì ``pg_stats.most_common_vals`` (bỏ NULL).
    Giá trị trùng chỉ lấy một lần. Cột PII hoặc lớp ``PII``/``FREE_TEXT``/``OTHER``/``None``
    luôn trả danh sách rỗng.
    """
    kind = SAMPLE_KIND_BY_CLASS.get(vclass or "")
    if kind is None or col.is_pii or limit <= 0:
        return []
    tname = _table_name(table) or (code_mapping.table if code_mapping is not None else None)
    if tname is None:
        raise ValueError("sample_values cần tên bảng (table hoặc code_mapping.table)")

    source: list[Any] | None = None
    if code_mapping is not None and code_mapping.observed_values:
        source = list(code_mapping.observed_values)
    elif col.profile is not None and col.profile.observed_values:
        source = list(col.profile.observed_values)
    elif (col.profile is not None and col.profile.pg_stats is not None
          and col.profile.pg_stats.most_common_vals):
        source = list(col.profile.pg_stats.most_common_vals)
    if not source:
        return []

    out: list[SampleValue] = []
    seen: set[str] = set()
    for v in source:
        if v is None:
            continue
        text = v if isinstance(v, str) else str(v)
        if text in seen:
            continue
        seen.add(text)
        out.append(SampleValue(kind=kind, value=text, table=tname, column=col.name))  # type: ignore[arg-type]
        if len(out) >= limit:
            break
    return out


# ---------------------------------------------------------------------------
# Áp dụng cho toàn bộ bảng và bảng tổng hợp
# ---------------------------------------------------------------------------


def _tables_of(
    source: DiscoveryModel | DbSnapshot | Mapping[str, TableInfo] | Iterable[TableInfo],
) -> list[TableInfo]:
    if isinstance(source, DiscoveryModel):
        return list(source.snapshot.core_tables.values())
    if isinstance(source, DbSnapshot):
        return list(source.core_tables.values())
    if isinstance(source, Mapping):
        return list(source.values())
    return list(source)


def _mapping_index(mappings: Iterable[ColumnCodeMapping]) -> dict[tuple[str, str], ColumnCodeMapping]:
    out: dict[tuple[str, str], ColumnCodeMapping] = {}
    for m in mappings:
        out.setdefault((m.table.lower(), m.column.lower()), m)
    return out


def annotate_tables(
    tables: Mapping[str, TableInfo] | Iterable[TableInfo],
    code_mappings: Iterable[ColumnCodeMapping] = (),
    candidate_keys: Mapping[str, CandidateKeySearch] | None = None,
    bmap: Iterable[BusinessFieldMapping] = (),
    confirmed: ConfirmedInput = None,
) -> None:
    """Điền ``ColumnInfo.meaning`` và ``ColumnInfo.value_class`` cho mọi cột.

    Chạy lại ở mỗi lần phân tích (kể cả ``--docs-only``), nên cột trở thành PII qua
    Confirmed_Meanings_File chuyển sang lớp ``PII``.
    """
    bmap = list(bmap)
    index = _mapping_index(code_mappings)
    cks = {k.lower(): v for k, v in (candidate_keys or {}).items()}
    for table in _tables_of(tables):
        bk = business_key_columns(table, cks.get(table.name.lower()), bmap)
        for col in table.columns:
            cm = index.get((table.name.lower(), col.name.lower()))
            col.meaning = resolve(col, table, cm, confirmed, bmap)
            col.value_class = value_class(col, cm, bk, bmap, table)


def needs_confirmation_summary(
    model: DiscoveryModel | DbSnapshot | Mapping[str, TableInfo] | Iterable[TableInfo],
    code_mappings: Iterable[ColumnCodeMapping] | None = None,
    limit: int = SAMPLE_LIMIT,
) -> list[NeedsConfirmationItem]:
    """Bảng tổng hợp Needs_Confirmation_Column (Req 17.5, 20.3).

    Mỗi cột có nguồn ``NONE`` (hoặc chưa có ``meaning``) đúng một lần, theo thứ tự bảng đầu
    vào và ``ordinal``. Giá trị mẫu lấy qua ``sample_values`` theo ``value_class`` đã điền
    (chưa điền thì không có mẫu). ``code_mappings`` mặc định là ``model.column_codes`` khi
    ``model`` là ``DiscoveryModel``.
    """
    if code_mappings is None and isinstance(model, DiscoveryModel):
        code_mappings = model.column_codes
    index = _mapping_index(code_mappings or ())
    out: list[NeedsConfirmationItem] = []
    for table in _tables_of(model):
        for col in sorted(table.columns, key=lambda c: c.ordinal):
            if not needs_confirmation(col.meaning):
                continue
            cm = index.get((table.name.lower(), col.name.lower()))
            prof = col.profile
            out.append(NeedsConfirmationItem(
                table=table.name,
                column=col.name,
                data_type=col.data_type,
                null_ratio=prof.null_ratio if prof is not None else None,
                distinct_count=prof.distinct_count if prof is not None else None,
                method=prof.method if prof is not None else "TIMEOUT",
                samples=sample_values(col, col.value_class, cm, limit, table),
                hint=col.meaning.hint if col.meaning is not None else None,
            ))
    return out
