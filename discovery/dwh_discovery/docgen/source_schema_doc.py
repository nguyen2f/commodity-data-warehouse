"""Sinh ``SOURCE_SCHEMA.md`` (design component 20; Req 13.2, 16.1–16.4).

Module thuần: chỉ đọc ``DiscoveryModel`` và trả chuỗi Markdown có thứ tự xác định (D8). Không I/O,
không kết nối DB.

Nội dung mỗi Core_Tables (theo thứ tự ``CORE_TABLES``, bảng khác nếu có theo tên):
- Thông tin bảng: Source_DB (CCP_DB), database, schema, tên bảng, Fact_Source_Tag (Req 16.1).
- Danh sách cột theo ``ordinal_position``: kiểu, độ dài/precision/scale, nullability, default,
  comment, nhãn ``PK``/``FK``/``PII`` và Fact_Source_Tag (Req 16.2, 13.2).
- Constraint (``pg_get_constraintdef``) và index (``pg_get_indexdef``) kèm định nghĩa (Req 16.3).
- DDL tái dựng từ ``DdlBundle`` của ``model.ddl`` (Req 16.4). Bảng chưa có bundle được dựng bằng
  ``ddl_builder.build_ddl`` với ``partkey`` từ ``RelationInfo`` để tài liệu luôn đầy đủ.

Tài liệu không chứa giá trị dữ liệu nào (không min/max, giá trị mẫu, MCV), nên không thể lộ giá
trị của PII_Column; cột PII chỉ mang nhãn ``PII``.
"""

from __future__ import annotations

from ..collectors import CORE_TABLES
from ..ddl_builder import build_ddl
from ..models import ColumnInfo, ConstraintInfo, DdlBundle, DiscoveryModel, IndexInfo, TableInfo
from .markdown import EMPTY_CELL, fenced, fmt_count, md_escape, md_table, require_source_tag

__all__ = [
    "COLUMN_HEADERS",
    "CONSTRAINT_HEADERS",
    "DOC_NAME",
    "INDEX_HEADERS",
    "column_labels",
    "ddl_text",
    "length_display",
    "ordered_tables",
    "render",
    "render_table_section",
    "type_display",
]

DOC_NAME = "SOURCE_SCHEMA.md"
SOURCE_DB_LABEL = "CCP_DB"

COLUMN_HEADERS = (
    "#", "Cột", "Kiểu dữ liệu", "Độ dài/Precision/Scale", "Nullable", "Default", "Comment",
    "Nhãn", "Fact_Source_Tag",
)
CONSTRAINT_HEADERS = ("Tên", "Loại", "Cột", "Bảng tham chiếu", "Định nghĩa", "Fact_Source_Tag")
INDEX_HEADERS = (
    "Tên", "Cột", "Unique", "Primary", "Phương thức", "Tạo bởi constraint", "Định nghĩa",
    "Fact_Source_Tag",
)

_CONSTRAINT_LABEL = {"p": "PRIMARY KEY", "u": "UNIQUE", "c": "CHECK", "f": "FOREIGN KEY"}
_CONSTRAINT_ORDER = {"p": 0, "u": 1, "c": 2, "f": 3}


# ---------------------------------------------------------------------------
# Helper hiển thị
# ---------------------------------------------------------------------------


def _yes_no(flag: bool) -> str:
    return "YES" if flag else "NO"


def type_display(col: ColumnInfo) -> str:
    """Kiểu dữ liệu từ ``information_schema``; ``ARRAY``/``USER-DEFINED`` kèm ``udt_name``."""
    dt = col.data_type or EMPTY_CELL
    if col.udt_name and dt.upper() in {"ARRAY", "USER-DEFINED"}:
        return f"{dt} ({col.udt_name})"
    return dt


def length_display(col: ColumnInfo) -> str:
    """``length=N`` cho kiểu ký tự; ``precision=P, scale=S`` cho kiểu số; ngược lại ``—``."""
    if col.char_max_len is not None:
        return f"length={col.char_max_len}"
    if col.num_precision is not None:
        if col.num_scale is not None:
            return f"precision={col.num_precision}, scale={col.num_scale}"
        return f"precision={col.num_precision}"
    if col.num_scale is not None:
        return f"scale={col.num_scale}"
    return EMPTY_CELL


def column_labels(col: ColumnInfo) -> str:
    """Nhãn ``PK``, ``FK``, ``IDENTITY``, ``PII`` (Req 13.2, 16.2); không có nhãn → ``—``."""
    labels: list[str] = []
    if col.is_pk:
        labels.append("PK")
    if col.is_fk:
        labels.append("FK")
    if col.is_identity:
        labels.append("IDENTITY")
    if col.is_pii or col.value_class == "PII":
        labels.append("PII")
    return ", ".join(labels) if labels else EMPTY_CELL


def ordered_tables(model: DiscoveryModel) -> list[TableInfo]:
    """Core_Tables theo thứ tự ``CORE_TABLES``; bảng khác trong ``core_tables`` theo tên."""
    tables = model.snapshot.core_tables
    rank = {name: i for i, name in enumerate(CORE_TABLES)}
    keys = sorted(tables, key=lambda k: (rank.get(k, len(rank)), k))
    return [tables[k] for k in keys]


def _partkey(model: DiscoveryModel, table: TableInfo) -> str | None:
    for rel in model.snapshot.relations:
        if rel.schema == table.schema and rel.name == table.name:
            return rel.partkey
    return None


def _bundle(model: DiscoveryModel, table: TableInfo) -> DdlBundle:
    bundle = model.ddl.get(table.name)
    if bundle is None:
        bundle = build_ddl(table, partkey=_partkey(model, table))
    return bundle


def ddl_text(bundle: DdlBundle) -> str:
    """Ghép ``CREATE TABLE``, index và ``COMMENT ON`` thành một khối SQL."""
    parts = [bundle.create_table]
    if bundle.indexes:
        parts.append("\n".join(bundle.indexes))
    if bundle.comments:
        parts.append("\n".join(bundle.comments))
    return "\n\n".join(parts) + "\n"


# ---------------------------------------------------------------------------
# Các phần của một mục bảng
# ---------------------------------------------------------------------------


def _columns_table(table: TableInfo) -> str:
    cols = sorted(table.columns, key=lambda c: (c.ordinal, c.name))
    rows = [
        [
            str(c.ordinal), c.name, type_display(c), length_display(c), _yes_no(c.is_nullable),
            c.default if c.default is not None else EMPTY_CELL,
            c.comment if c.comment is not None else EMPTY_CELL,
            column_labels(c), require_source_tag(c, f"cột {table.name}.{c.name}"),
        ]
        for c in cols
    ]
    return md_table(COLUMN_HEADERS, rows)


def _constraint_row(con: ConstraintInfo, tag: str) -> list[str]:
    ref = EMPTY_CELL
    if con.ref_table:
        ref_cols = ", ".join(con.ref_columns)
        target = f"{con.ref_schema}.{con.ref_table}" if con.ref_schema else con.ref_table
        ref = f"{target} ({ref_cols})" if ref_cols else target
    return [
        con.name, _CONSTRAINT_LABEL.get(con.type, con.type),
        ", ".join(con.columns) if con.columns else EMPTY_CELL, ref, con.definition, tag,
    ]


def _constraints_table(table: TableInfo, tag: str) -> str:
    cons = sorted(table.constraints, key=lambda c: (_CONSTRAINT_ORDER.get(c.type, 99), c.name))
    if not cons:
        return "_Không có constraint (PK/UNIQUE/CHECK/FK)._\n"
    return md_table(CONSTRAINT_HEADERS, [_constraint_row(c, tag) for c in cons])


def _index_columns(idx: IndexInfo) -> str:
    if not idx.columns:
        return EMPTY_CELL
    return ", ".join("(biểu thức)" if c is None else c for c in idx.columns)


def _indexes_table(table: TableInfo, tag: str) -> str:
    idxs = sorted(table.indexes, key=lambda i: i.name)
    if not idxs:
        return "_Không có index._\n"
    rows = [
        [
            i.name, _index_columns(i), _yes_no(i.is_unique), _yes_no(i.is_primary), i.method,
            i.constraint_name or EMPTY_CELL, i.definition, tag,
        ]
        for i in idxs
    ]
    return md_table(INDEX_HEADERS, rows)


def render_table_section(model: DiscoveryModel, table: TableInfo) -> str:
    """Mục Markdown của một Core_Tables."""
    tag = require_source_tag(table, f"bảng {table.name}")
    snap = model.snapshot
    bundle = _bundle(model, table)
    ddl_tag = require_source_tag(bundle, f"DDL {table.name}")
    pii_cols = [c.name for c in sorted(table.columns, key=lambda c: (c.ordinal, c.name))
                if c.is_pii or c.value_class == "PII"]

    info_rows = [
        ["Source_DB", SOURCE_DB_LABEL],
        ["Database", snap.dbname],
        ["Schema", table.schema],
        ["Bảng", table.name],
        ["Fact_Source_Tag", tag],
        ["Số dòng", f"{fmt_count(table.row_count)} ({table.row_count_method})"],
        ["Số cột", str(len(table.columns))],
        ["Comment bảng", table.comment if table.comment is not None else EMPTY_CELL],
        ["Cột PII", ", ".join(pii_cols) if pii_cols else EMPTY_CELL],
    ]

    out = [
        f"## {md_escape(table.schema)}.{md_escape(table.name)}\n",
        md_table(("Thuộc tính", "Giá trị"), info_rows),
        "### Cột\n",
        "Theo `ordinal_position`. Nhãn `PII`: cột được đánh dấu PII_Column, không thu thập giá trị.\n",
        _columns_table(table),
        "### Constraint\n",
        _constraints_table(table, tag),
        "### Index\n",
        _indexes_table(table, tag),
        f"### DDL tái dựng từ catalog ({ddl_tag})\n",
        "Văn bản tài liệu, không chạy trên database. Index do constraint tạo ra chỉ ghi dưới dạng "
        "comment.\n",
        fenced(ddl_text(bundle), "sql"),
    ]
    return "\n".join(out)


# ---------------------------------------------------------------------------
# Tài liệu
# ---------------------------------------------------------------------------


def render(model: DiscoveryModel) -> str:
    """Toàn bộ ``SOURCE_SCHEMA.md``; cùng model cho cùng văn bản."""
    snap = model.snapshot
    tables = ordered_tables(model)

    header = [
        "# SOURCE_SCHEMA – Schema nguồn Core_Tables (CCP_DB)\n",
        "> Local_Only_Artifact: tài liệu chứa chi tiết schema nội bộ, không commit lên repo public.\n"
        "> Nguồn schema duy nhất là catalog của CCP_DB (CD-4). Fact_Source_Tag: `LIVE` (lấy từ "
        "catalog CCP_DB), `INFERRED` (suy luận).\n",
        md_table(
            ("Thuộc tính", "Giá trị"),
            [
                ["Source_DB", SOURCE_DB_LABEL],
                ["Database", snap.dbname],
                ["Schema", snap.source_schema],
                ["Môi trường", snap.env_label],
                ["Thời điểm khám phá", snap.discovered_at.isoformat()],
                ["Phiên bản PostgreSQL", snap.server_version or EMPTY_CELL],
                ["Số Core_Tables mô tả", str(len(tables))],
            ],
        ),
        "## Mục lục\n",
    ]
    toc_rows = [
        [t.name, t.schema, require_source_tag(t, f"bảng {t.name}"), str(len(t.columns)),
         f"{fmt_count(t.row_count)} ({t.row_count_method})"]
        for t in tables
    ]
    header.append(md_table(("Bảng", "Schema", "Fact_Source_Tag", "Số cột", "Số dòng"), toc_rows))

    if snap.missing_core:
        missing = sorted(snap.missing_core, key=lambda m: m.table)
        header.append("## Core_Tables vắng mặt trong schema khảo sát\n")
        header.append(md_table(
            ("Bảng", "Tìm thấy ở schema khác"),
            [[m.table, ", ".join(f"{s} ({k})" for s, k in m.found_in) or EMPTY_CELL]
             for m in missing],
        ))

    sections = [render_table_section(model, t) for t in tables]
    return "\n".join(header + sections)
