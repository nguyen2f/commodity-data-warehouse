"""Sinh ``DATA_DICTIONARY.md`` (design component 20; CD-5).

Req 10.5, 13.2, 13.3, 13.7, 17.1, 17.2, 17.3, 17.4, 17.5, 17.9.

Hàm thuần: chỉ đọc ``DiscoveryModel``, không I/O, không kết nối DB; output có thứ tự xác định
(D8). ``DATA_DICTIONARY.md`` là Local_Only_Artifact nên được phép chứa giá trị mã của
``allcode`` (``cdval``/``cdcontent``) và giá trị quan sát của Code_Column (Req 21.2). Module
không chứa bất kỳ giá trị mã hay kết quả khảo sát nào.

Quy tắc an toàn giá trị:

- Mọi giá trị dữ liệu (giá trị mẫu, giá trị quan sát Q14, ``cdval``) chỉ được render qua
  ``markdown.render_samples`` dưới dạng ``SampleValue`` (Req 13.3).
- Cột PII không có giá trị nào được render: không giá trị mẫu, không giá trị quan sát, không
  bảng giá trị mã; ``min``/``max`` hiển thị ``SKIPPED_PII`` (Req 13.2, 8.10).
- ``min``/``max`` hiển thị qua ``markdown.minmax_display``: Free_Text_Column → ``LOCAL_ONLY``
  (Req 13.7).

Bố cục:

1. Thông tin chung và chú thích nhãn.
2. Bảng thuật ngữ nghiệp vụ (Req 17.9).
3. Từ điển cột theo Core_Tables: kiểu, ý nghĩa, nguồn diễn giải, Fact_Source_Tag, nhãn
   ``PK``/``PII``/trạng thái mã, profiling kèm Profiling_Method (Req 17.1, 17.3, 17.4, 8.8).
4. Giá trị mã từ Allcode_Table cho cột ``MAPPED``/``AMBIGUOUS`` (Req 17.2, 10.3).
5. Cột mã ``UNMAPPED_CODE`` kèm giá trị phân biệt quan sát ``LIMIT 50`` (Req 10.5).
6. Bảng tổng hợp Needs_Confirmation_Column (Req 17.5).
7. Kết quả sinh lại từ Confirmed_Meanings_File (khi có).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from ..code_values import OBSERVED_LIMIT
from ..collectors import CORE_TABLES
from ..meanings import (
    NEEDS_CONFIRMATION_LABEL,
    SAMPLE_LIMIT,
    display_text,
    needs_confirmation,
    source_label,
)
from ..models import (
    CodeValue,
    ColumnCodeMapping,
    ColumnInfo,
    ColumnMeaning,
    DiscoveryModel,
    NeedsConfirmationItem,
    SampleValue,
    TableInfo,
)
from .markdown import (
    EMPTY_CELL,
    EMPTY_STRING_DISPLAY,
    fmt_count,
    fmt_ratio,
    md_escape,
    md_table,
    minmax_display,
    minmax_kind,
    render_samples,
    require_source_tag,
    with_method,
)

__all__ = [
    "CODE_STATUS_LABELS",
    "COLUMN_HEADERS",
    "DOC_NAME",
    "GLOSSARY",
    "GLOSSARY_HEADERS",
    "NEEDS_CONFIRMATION_HEADERS",
    "UNMAPPED_HEADERS",
    "CODE_VALUE_HEADERS",
    "meaning_cell",
    "no_sample_reason",
    "render",
]

DOC_NAME = "DATA_DICTIONARY.md"

COLUMN_HEADERS = (
    "#", "Cột", "Kiểu dữ liệu", "Ý nghĩa nghiệp vụ", "Nguồn diễn giải", "Fact_Source_Tag",
    "Nhãn", "Tỷ lệ null", "Số giá trị phân biệt", "min", "max",
)
CODE_VALUE_HEADERS = ("cdtype", "cdval", "cdcontent", "en_cdcontent", "lstodr")
UNMAPPED_HEADERS = (
    "Bảng", "Cột", "Kiểu dữ liệu", "Fact_Source_Tag",
    f"Giá trị phân biệt quan sát (LIMIT {OBSERVED_LIMIT})", "Ghi chú",
)
NEEDS_CONFIRMATION_HEADERS = (
    "Bảng", "Cột", "Kiểu dữ liệu", "Tỷ lệ null", "Số giá trị phân biệt",
    f"Giá trị mẫu (tối đa {SAMPLE_LIMIT})", "Gợi ý (INFERRED)",
)
GLOSSARY_HEADERS = ("Thuật ngữ", "Tiếng Việt", "Định nghĩa dùng trong Discovery_Docs", "Bảng nguồn liên quan")

CODE_STATUS_LABELS: dict[str, str] = {
    "MAPPED": "MAPPED",
    "AMBIGUOUS": "AMBIGUOUS (CẦN XÁC NHẬN cdtype)",
    "UNMAPPED_CODE": "UNMAPPED_CODE",
}

# Thuật ngữ nghiệp vụ sàn hàng hóa (Req 17.9). Chỉ là định nghĩa thuật ngữ chung, không chứa
# giá trị dữ liệu hay kết quả khảo sát.
GLOSSARY: tuple[tuple[str, str, str, str], ...] = (
    ("commodity", "Hàng hóa",
     "Loại hàng hóa cơ sở được giao dịch (ví dụ nông sản, kim loại, năng lượng); "
     "một hàng hóa có thể có nhiều hợp đồng", "commodity"),
    ("instrument / contract", "Hợp đồng / sản phẩm giao dịch",
     "Hợp đồng kỳ hạn hoặc quyền chọn trên một hàng hóa, nhận diện bằng mã symbol, "
     "có tháng đáo hạn và thông số giao dịch riêng", "instruments"),
    ("tick size", "Bước giá",
     "Mức thay đổi giá nhỏ nhất được phép của một hợp đồng", "instruments"),
    ("multiplier", "Hệ số nhân / độ lớn hợp đồng",
     "Số đơn vị hàng hóa trong một hợp đồng; giá trị hợp đồng = giá × multiplier × khối lượng",
     "instruments"),
    ("order", "Lệnh",
     "Yêu cầu mua hoặc bán một hợp đồng với khối lượng, giá và loại lệnh xác định; "
     "lệnh hiện hành và lệnh lịch sử nằm ở hai bảng", "orders, ordershist"),
    ("match", "Khớp lệnh / giao dịch khớp",
     "Kết quả khớp giữa lệnh mua và lệnh bán, gồm giá khớp, khối lượng khớp và thời gian khớp",
     "matchorders"),
    ("member", "Thành viên",
     "Tổ chức tham gia sàn (thành viên giao dịch, môi giới hoặc bù trừ)", "members"),
    ("FCM", "Thành viên bù trừ (Futures Commission Merchant)",
     "Thành viên chịu trách nhiệm bù trừ, thanh toán cho các thành viên giao dịch liên kết",
     "fcm_members"),
    ("account", "Tài khoản giao dịch",
     "Tài khoản của khách hàng hoặc thành viên dùng để đặt lệnh và ghi nhận vị thế, tiền ký quỹ; "
     "số tài khoản là mã định danh nghiệp vụ, không phải PII", "accounts"),
)

_NO_SAMPLE_REASONS: dict[str, str] = {
    "PII": "cột PII, không hiển thị giá trị",
    "FREE_TEXT": "Free_Text_Column, giá trị chỉ lưu cục bộ trong discovery/output/",
    "OTHER": "không thuộc loại giá trị mẫu được phép (BUSINESS_ID, ACCOUNT_NO, CODE_VALUE)",
}


# ---------------------------------------------------------------------------
# Tiện ích
# ---------------------------------------------------------------------------


def _ordered_tables(model: DiscoveryModel) -> list[TableInfo]:
    """Core_Tables theo thứ tự ``CORE_TABLES``, bảng khác (nếu có) theo tên."""
    rank = {name: i for i, name in enumerate(CORE_TABLES)}
    tables = list(model.snapshot.core_tables.values())
    return sorted(tables, key=lambda t: (rank.get(t.name, len(rank)), t.name))


def _column_index(tables: Iterable[TableInfo]) -> dict[tuple[str, str], tuple[TableInfo, ColumnInfo]]:
    out: dict[tuple[str, str], tuple[TableInfo, ColumnInfo]] = {}
    for t in tables:
        for c in t.columns:
            out.setdefault((t.name.lower(), c.name.lower()), (t, c))
    return out


def _mapping_index(mappings: Iterable[ColumnCodeMapping]) -> dict[tuple[str, str], ColumnCodeMapping]:
    out: dict[tuple[str, str], ColumnCodeMapping] = {}
    for m in mappings:
        out.setdefault((m.table.lower(), m.column.lower()), m)
    return out


def _is_pii(col: ColumnInfo | None) -> bool:
    return col is not None and (col.is_pii or col.value_class == "PII")


def _type_text(col: ColumnInfo) -> str:
    dtype = col.data_type or EMPTY_CELL
    if col.char_max_len is not None and (col.data_type or "").lower() in ("character", "character varying"):
        return f"{dtype}({col.char_max_len})"
    if col.num_precision is not None and (col.data_type or "").lower() == "numeric":
        if col.num_scale is not None:
            return f"{dtype}({col.num_precision},{col.num_scale})"
        return f"{dtype}({col.num_precision})"
    return dtype


def meaning_cell(m: ColumnMeaning | None) -> str:
    """Ý nghĩa hiển thị (Req 17.4): ``CẦN XÁC NHẬN`` cho nguồn ``NONE``, kèm gợi ý ``INFERRED``."""
    text = display_text(m)
    if needs_confirmation(m) and m is not None and m.hint:
        return f"{NEEDS_CONFIRMATION_LABEL} — gợi ý (INFERRED): {m.hint}"
    return text


def _source_cell(m: ColumnMeaning | None) -> str:
    """Nguồn diễn giải kèm Fact_Source_Tag của ý nghĩa (Req 17.1, 17.3)."""
    label = source_label(m)
    if needs_confirmation(m):
        return label
    tag = require_source_tag(m, "ý nghĩa cột")
    extra = [x for x in (m.confirmed_by, m.confirmed_at) if x] if m is not None and m.source == "DATA_ENGINEER" else []
    return f"{label} ({', '.join([tag, *extra])})"


def _labels(col: ColumnInfo, mapping: ColumnCodeMapping | None) -> str:
    labels: list[str] = []
    if col.is_pk:
        labels.append("PK")
    if _is_pii(col):
        labels.append("PII")
    if mapping is not None and not _is_pii(col):
        labels.append(mapping.status)
    return ", ".join(labels) if labels else EMPTY_CELL


def _distinct_text(col: ColumnInfo) -> str:
    p = col.profile
    if p.distinct_na:
        return with_method("N/A", p.method)
    return with_method(fmt_count(p.distinct_count), p.method)


def _minmax_cells(col: ColumnInfo) -> tuple[str, str]:
    lo, hi = minmax_display(col)
    if minmax_kind(col) == "VALUE":
        return with_method(lo, col.profile.method), with_method(hi, col.profile.method)
    return lo, hi


def no_sample_reason(col: ColumnInfo | None) -> str:
    """Lý do không có giá trị mẫu cho bảng tổng hợp (Req 17.5)."""
    if col is None:
        return "không tìm thấy cột trong kết quả khám phá"
    if _is_pii(col):
        return _NO_SAMPLE_REASONS["PII"]
    if col.value_class is None:
        return "chưa phân loại lớp giá trị"
    reason = _NO_SAMPLE_REASONS.get(col.value_class)
    if reason is not None:
        return reason
    if col.value_class in ("BUSINESS_ID", "ACCOUNT_NO"):
        # Q14 chỉ chạy cho Code_Column; mẫu của mã định danh lấy từ pg_stats.most_common_vals.
        return "pg_stats.most_common_vals không có giá trị; xem min/max ở mục 2"
    return "không có giá trị quan sát"


def _code_samples(values: Sequence[str], table: str, col: ColumnInfo | None) -> list[SampleValue]:
    column = col.name if col is not None else ""
    return [SampleValue(kind="CODE_VALUE", value=v, table=table, column=column) for v in values]


def _render_code_values(
    values: Sequence[str] | None,
    table: str,
    col: ColumnInfo | None,
    *,
    empty: str,
) -> str:
    """Giá trị mã/giá trị quan sát qua ``render_samples`` (``SampleValue`` loại ``CODE_VALUE``).

    Cột PII không bao giờ có giá trị được render. Kiểm tra ``kind`` khớp ``value_class`` khi
    cột đã được phân loại là ``CODE``.
    """
    if col is None:
        # Không có cột tương ứng trong snapshot: không render giá trị.
        return f"{EMPTY_CELL} (không tìm thấy cột trong kết quả khám phá)"
    if _is_pii(col):
        return f"{EMPTY_CELL} ({_NO_SAMPLE_REASONS['PII']})"
    if col.value_class not in (None, "CODE"):
        return f"{EMPTY_CELL} (lớp giá trị {col.value_class} không phải Code_Column)"
    if not values:
        return empty
    check_col = col if col.value_class == "CODE" else None
    return render_samples(_code_samples(values, table, col), check_col, table=table, empty=empty)


# ---------------------------------------------------------------------------
# Các mục
# ---------------------------------------------------------------------------


def _header(model: DiscoveryModel) -> list[str]:
    snap = model.snapshot
    return [
        "# DATA_DICTIONARY – Từ điển dữ liệu nguồn (Phase 1)",
        "",
        "> Local_Only_Artifact: tài liệu này chứa chi tiết schema nội bộ và giá trị mã, "
        "chỉ lưu cục bộ, không commit lên repo public.",
        "",
        md_table(
            ("Thông tin", "Giá trị"),
            [
                ["Source_DB", f"CCP_DB ({snap.dbname})"],
                ["Schema", snap.source_schema],
                ["Môi trường", snap.env_label],
                ["Thời điểm khám phá", snap.discovered_at.isoformat()],
                ["Số Core_Tables mô tả", str(len(snap.core_tables))],
            ],
        ),
        "Chú thích:",
        "",
        "- Nguồn diễn giải: `comment DB` (pg_description), `Allcode_Table` (bảng allcode), "
        "`suy luận` (tên cột kỹ thuật chung, INFERRED), `Data_Engineer xác nhận` "
        "(Confirmed_Meanings_File), `chưa có`.",
        f"- `{NEEDS_CONFIRMATION_LABEL}`: Needs_Confirmation_Column, chưa có comment DB, ánh xạ "
        "allcode hay suy luận chắc chắn; gợi ý (nếu có) là INFERRED.",
        "- Fact_Source_Tag: `LIVE` (catalog/dữ liệu CCP_DB), `INFERRED` (suy luận).",
        "- Số đo profiling ghi kèm Profiling_Method: `FULL`, `SAMPLED`, `TIMEOUT`.",
        "- `min`/`max`: `SKIPPED_PII` (cột PII), `LOCAL_ONLY` (Free_Text_Column, giá trị chỉ có "
        "trong discovery/output/), `N/A` (kiểu không so sánh thứ tự), `TIMEOUT`.",
        f"- `{EMPTY_STRING_DISPLAY}`: giá trị dữ liệu là chuỗi rỗng (khác NULL); `—`: không có giá trị.",
        "",
    ]


def _glossary() -> list[str]:
    return [
        "## 1. Bảng thuật ngữ",
        "",
        md_table(GLOSSARY_HEADERS, [list(row) for row in GLOSSARY]),
    ]


def _column_rows(table: TableInfo, mappings: dict[tuple[str, str], ColumnCodeMapping]) -> list[list[str]]:
    rows: list[list[str]] = []
    for col in sorted(table.columns, key=lambda c: c.ordinal):
        tag = require_source_tag(col, f"cột {table.name}.{col.name}")
        mapping = mappings.get((table.name.lower(), col.name.lower()))
        lo, hi = _minmax_cells(col)
        rows.append([
            str(col.ordinal),
            col.name,
            _type_text(col),
            meaning_cell(col.meaning),
            _source_cell(col.meaning),
            tag,
            _labels(col, mapping),
            with_method(fmt_ratio(col.profile.null_ratio), col.profile.method),
            _distinct_text(col),
            lo,
            hi,
        ])
    return rows


def _columns_section(model: DiscoveryModel, tables: list[TableInfo],
                     mappings: dict[tuple[str, str], ColumnCodeMapping]) -> list[str]:
    snap = model.snapshot
    out = ["## 2. Từ điển cột theo bảng", ""]
    if not tables:
        out += ["Không có Core_Tables nào trong kết quả khám phá.", ""]
    for table in tables:
        tag = require_source_tag(table, f"bảng {table.name}")
        out += [
            f"### {md_escape(table.name)}",
            "",
            f"- Vị trí: CCP_DB, schema `{md_escape(table.schema)}`, bảng `{md_escape(table.name)}` ({tag})",
        ]
        if table.comment:
            out.append(f"- Comment bảng (LIVE): {md_escape(table.comment)}")
        out += ["", md_table(COLUMN_HEADERS, _column_rows(table, mappings))]
    if snap.missing_core:
        out += ["Core_Tables không có trong schema khảo sát (xem rủi ro `CORE_TABLE_NOT_IN_FCOM` "
                "trong DATABASE_DISCOVERY.md):", ""]
        for f in sorted(snap.missing_core, key=lambda f: f.table):
            out.append(f"- `{md_escape(f.table)}`")
        out.append("")
    return out


def _values_for(mapping: ColumnCodeMapping, values: Iterable[CodeValue]) -> list[CodeValue]:
    if mapping.cdname is None:
        return []
    want = mapping.cdname.upper()
    cdtypes = set(mapping.cdtypes)
    out = [
        v for v in values
        if v.cdname.upper() == want and (not cdtypes or (v.cdtype or "") in cdtypes)
    ]
    return sorted(out, key=lambda v: (v.cdtype or "", v.lstodr is None, v.lstodr or 0, v.cdval,
                                      v.cdcontent or "", v.en_cdcontent or ""))


def _ordered_mappings(model: DiscoveryModel, tables: list[TableInfo]) -> list[ColumnCodeMapping]:
    rank = {t.name.lower(): i for i, t in enumerate(tables)}
    ordinals = {(t.name.lower(), c.name.lower()): c.ordinal for t in tables for c in t.columns}
    return sorted(
        model.column_codes,
        key=lambda m: (rank.get(m.table.lower(), len(rank)), m.table,
                       ordinals.get((m.table.lower(), m.column.lower()), 0), m.column),
    )


def _code_values_section(model: DiscoveryModel, ordered: list[ColumnCodeMapping],
                         columns: dict[tuple[str, str], tuple[TableInfo, ColumnInfo]]) -> list[str]:
    allcode = model.snapshot.allcode
    out = ["## 3. Giá trị mã từ Allcode_Table", ""]
    if allcode.location is not None:
        out.append(f"- Allcode_Table: `{md_escape(allcode.location[0])}.{md_escape(allcode.location[1])}` (LIVE)")
    else:
        out.append("- Allcode_Table: không dùng được (LIVE)")
    if allcode.note:
        out.append(f"- Ghi chú: {md_escape(allcode.note)}")
    out.append("")

    mapped = [m for m in ordered if m.status in ("MAPPED", "AMBIGUOUS")]
    if not mapped:
        out += ["Không có cột nào của Core_Tables khớp mã trường (`cdname`) trong Allcode_Table.", ""]
        return out

    for m in mapped:
        hit = columns.get((m.table.lower(), m.column.lower()))
        col = hit[1] if hit is not None else None
        tag = "LIVE" if m.status == "MAPPED" else "INFERRED"
        out += [
            f"### {md_escape(m.table)}.{md_escape(m.column)}",
            "",
            f"- Trạng thái: {CODE_STATUS_LABELS[m.status]} ({tag})",
            f"- cdname: `{md_escape(m.cdname or '')}`; cdtype: "
            f"{md_escape(', '.join(t or '(rỗng)' for t in m.cdtypes) or EMPTY_CELL)}",
        ]
        if _is_pii(col):
            out += [f"- Giá trị: {EMPTY_CELL} ({_NO_SAMPLE_REASONS['PII']})", ""]
            continue
        values = _values_for(m, allcode.values)
        rows = []
        for v in values:
            rows.append([
                v.cdtype if v.cdtype else EMPTY_CELL,
                _render_code_values([v.cdval], m.table, col, empty=EMPTY_CELL),
                v.cdcontent if v.cdcontent is not None else EMPTY_CELL,
                v.en_cdcontent if v.en_cdcontent is not None else EMPTY_CELL,
                fmt_count(v.lstodr),
            ])
        observed = m.observed_values
        truncated = _truncated(col, observed)
        unmapped_text = (
            "chưa thu thập (Q14 TIMEOUT hoặc kiểu không hỗ trợ DISTINCT)" if m.observed_unmapped is None
            else _render_code_values(m.observed_unmapped, m.table, col, empty="không có")
        )
        out += [
            f"- Giá trị phân biệt quan sát (LIMIT {OBSERVED_LIMIT}): "
            + md_escape(_observed_text(observed, m.table, col, truncated)),
            "- Giá trị quan sát không có diễn giải trong Allcode_Table: " + md_escape(unmapped_text),
            "",
        ]
        if rows:
            out.append(md_table(CODE_VALUE_HEADERS, rows))
        else:
            out += ["Allcode_Table không có giá trị cho mã trường này.", ""]
    return out


def _truncated(col: ColumnInfo | None, observed: Sequence[str] | None) -> bool:
    if observed is None:
        return False
    if col is not None and col.profile.observed_truncated:
        return True
    return len(observed) >= OBSERVED_LIMIT


def _observed_text(observed: Sequence[str] | None, table: str, col: ColumnInfo | None,
                   truncated: bool) -> str:
    if observed is None:
        return "chưa thu thập (Q14 TIMEOUT hoặc kiểu không hỗ trợ DISTINCT)"
    text = _render_code_values(observed, table, col, empty="không có giá trị không null")
    if truncated and not _is_pii(col):
        text += f" (danh sách đã cắt ở {OBSERVED_LIMIT} giá trị)"
    return text


def _unmapped_section(model: DiscoveryModel, ordered: list[ColumnCodeMapping],
                      columns: dict[tuple[str, str], tuple[TableInfo, ColumnInfo]]) -> list[str]:
    allcode = model.snapshot.allcode
    out = ["## 4. Cột mã chưa ánh xạ (UNMAPPED_CODE)", ""]
    unmapped = [m for m in ordered if m.status == "UNMAPPED_CODE"]
    if not unmapped:
        out += ["Không có cột mã nào ở trạng thái `UNMAPPED_CODE`.", ""]
        return out
    if allcode.location is None or allcode.note:
        evidence = allcode.note or "Allcode_Table không dùng được"
        out += [f"Bằng chứng về Allcode_Table: {md_escape(evidence)}", ""]
    rows = []
    for m in unmapped:
        hit = columns.get((m.table.lower(), m.column.lower()))
        col = hit[1] if hit is not None else None
        observed = m.observed_values
        rows.append([
            m.table,
            m.column,
            _type_text(col) if col is not None else EMPTY_CELL,
            "INFERRED",
            _observed_text(observed, m.table, col, _truncated(col, observed)),
            "Cột mã không có ánh xạ trong Allcode_Table; " + NEEDS_CONFIRMATION_LABEL,
        ])
    out.append(md_table(UNMAPPED_HEADERS, rows))
    return out


def _needs_confirmation_rows(
    items: Sequence[NeedsConfirmationItem],
    columns: dict[tuple[str, str], tuple[TableInfo, ColumnInfo]],
) -> list[list[str]]:
    rows: list[list[str]] = []
    for item in items:
        hit = columns.get((item.table.lower(), item.column.lower()))
        col = hit[1] if hit is not None else None
        empty = f"{EMPTY_CELL} ({no_sample_reason(col)})"
        if col is None or _is_pii(col):
            samples_text = empty
        else:
            samples_text = render_samples(item.samples[:SAMPLE_LIMIT], col, table=item.table, empty=empty)
        distinct = (
            with_method("N/A", item.method) if col is not None and col.profile.distinct_na
            else with_method(fmt_count(item.distinct_count), item.method)
        )
        rows.append([
            item.table,
            item.column,
            item.data_type,
            with_method(fmt_ratio(item.null_ratio), item.method),
            distinct,
            samples_text,
            item.hint or EMPTY_CELL,
        ])
    return rows


def _needs_confirmation_section(model: DiscoveryModel,
                                columns: dict[tuple[str, str], tuple[TableInfo, ColumnInfo]]) -> list[str]:
    items = list(model.needs_confirmation)
    out = [
        "## 5. Tổng hợp cột cần xác nhận (Needs_Confirmation_Column)",
        "",
        f"Số cột `{NEEDS_CONFIRMATION_LABEL}`: {len(items)}. Data_Engineer điền diễn giải vào "
        "`discovery/output/confirmed_meanings.json` theo template "
        "`confirmed_meanings.template.json`, rồi chạy lại với `--docs-only`.",
        "",
    ]
    if not items:
        out += ["Không có Needs_Confirmation_Column.", ""]
        return out
    out.append(md_table(NEEDS_CONFIRMATION_HEADERS, _needs_confirmation_rows(items, columns)))
    return out


def _regeneration_section(model: DiscoveryModel) -> list[str]:
    r = model.regeneration
    if r is None:
        return []
    out = [
        "## 6. Kết quả sinh lại từ Confirmed_Meanings_File",
        "",
        md_table(
            ("Hạng mục", "Số lượng"),
            [
                ["Cột đã áp dụng diễn giải", str(len(r.applied))],
                ["Mục bỏ qua vì diễn giải rỗng", str(len(r.skipped_empty))],
                ["Tham chiếu không có trong kết quả khám phá", str(len(r.unknown_refs))],
                ["Cột được xác nhận là PII", str(len(r.pii_added))],
                ["Cột giữ cờ PII (is_pii = false bị bỏ qua)", str(len(r.pii_unset_ignored))],
            ],
        ),
    ]
    if r.unknown_refs:
        out += ["Tham chiếu không có trong kết quả khám phá:", ""]
        out += [f"- `{md_escape(k)}`" for k in sorted(r.unknown_refs)]
        out.append("")
    if r.pii_unset_ignored:
        out += ["Cột giữ cờ PII; giá trị của cột chưa từng được thu thập, cần chạy lại khám phá "
                "(không dùng `--docs-only`) để thu thập:", ""]
        out += [f"- `{md_escape(k)}`" for k in sorted(r.pii_unset_ignored)]
        out.append("")
    return out


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


def render(model: DiscoveryModel) -> str:
    """Nội dung ``DATA_DICTIONARY.md`` (xác định: cùng model cho cùng văn bản)."""
    tables = _ordered_tables(model)
    columns = _column_index(tables)
    mappings = _mapping_index(model.column_codes)
    ordered = _ordered_mappings(model, tables)

    parts: list[str] = []
    parts += _header(model)
    parts += _glossary()
    parts += _columns_section(model, tables, mappings)
    parts += _code_values_section(model, ordered, columns)
    parts += _unmapped_section(model, ordered, columns)
    parts += _needs_confirmation_section(model, columns)
    parts += _regeneration_section(model)

    text = "\n".join(parts)
    while "\n\n\n" in text:
        text = text.replace("\n\n\n", "\n\n")
    return text.rstrip("\n") + "\n"
