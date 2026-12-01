"""Quan hệ giữa Core_Tables và orphan check (Req 6.10, 7.1–7.5; design component 11, D9, CD-2).

Nguồn quan hệ:

- ``physical_fks``: FK vật lý (constraint ``f``) → ``kind = FK``, tag ``LIVE``,
  ``match_rule = PHYSICAL_FK``, ghi chú khác kết quả kiểm tra trước đó (Req 6.10, 7.1).
- ``inferred_pairs``: mọi cặp cột ``(A.x, B.y)`` với ``A ≠ B``, ``match_rule(x, y)`` khác ``None``,
  kiểu tương thích và không có FK vật lý giữa hai cột → ``kind = INFERRED``, tag ``INFERRED``
  (Req 7.2, 7.3).

Quy tắc ghép tên (``match_rule``), xét trên tên lower-case, trả quy tắc **đầu tiên** khớp:

1. ``EXACT``: hai tên bằng nhau.
2. ``UNDERSCORE_INSENSITIVE``: bằng nhau sau khi bỏ ``_`` (``membercode`` / ``member_code``).
3. ``KEY_SUFFIX``: sau khi bỏ ``_``, tên này bằng tên kia cộng một hậu tố trong ``KEY_SUFFIXES``,
   phần gốc (tên ngắn hơn) dài ít nhất ``MIN_KEY_SUFFIX_ROOT`` ký tự (``member`` / ``memberid``).
4. ``ALIAS``: cặp tên (đã bỏ ``_``) nằm trong ``ALIASES``.

Key_Side_Column (``key_side``): cột thuộc primary key, unique constraint, hoặc unique index không
có phần tử biểu thức và không phải partial index. Một cột thuộc nhiều khóa thì chọn khóa một cột
trước khóa ghép, rồi theo thứ tự ``PK`` → ``UNIQUE`` → ``UNIQUE_INDEX``.

Phân loại cặp suy luận (CD-2):

- Đúng một phía là Key_Side_Column: phía đó là cha (``to_*``), ``key_side = True``.
- Cả hai phía: hai Relationship ngược chiều, cả hai ``key_side = True``.
- Không phía nào: một Relationship ``key_side = False``, ``orphan_method = NOT_APPLICABLE``; chỉ
  vào bảng "Cặp cột cùng tên chưa xác định khóa" (Req 7.7).

Orphan check (``run_orphan_checks``, Req 7.4, 7.5): mọi quan hệ ``key_side = True`` một cột, Q13
qua ``measure.run_with_fallback``. Bảng con là Large_Table → chạy thẳng trên mẫu
``TABLESAMPLE SYSTEM (1)`` (``SAMPLED``); FULL timeout → SAMPLED; vẫn timeout → ``TIMEOUT``.
Bảng cha luôn được tra toàn bộ qua ``NOT EXISTS``.

Module không import ``psycopg2`` ở mức module: ``sql_catalog`` chỉ được import khi thực sự chạy Q13.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .collectors import is_large_table
from .measure import run_with_fallback
from .models import (
    ColumnInfo,
    KeySideKind,
    MatchRule,
    OrphanMethod,
    RelationInfo,
    Relationship,
    TableInfo,
)

__all__ = [
    "ALIASES",
    "COMPOSITE_KEY_NOTE",
    "EMPTY_SAMPLE_NOTE",
    "FK_NOTE",
    "KEY_SUFFIXES",
    "MIN_KEY_SUFFIX_ROOT",
    "MULTI_COLUMN_NOTE",
    "NO_NON_NULL_NOTE",
    "ORPHAN_QID",
    "PARENT_UNKNOWN_NOTE",
    "KeySide",
    "column_type",
    "compatible",
    "inferred_pairs",
    "key_side",
    "key_side_for_columns",
    "match_rule",
    "non_key_pairs",
    "physical_fks",
    "run_orphan_checks",
    "select_for_er",
    "select_for_orphan_check",
]

ORPHAN_QID = "Q13_orphan"

KEY_SUFFIXES: tuple[str, ...] = ("no", "id", "code", "cd")
MIN_KEY_SUFFIX_ROOT = 4

# Alias chỉ gồm thuật ngữ đặt tên cột chung (không phải dữ liệu khảo sát). So khớp trên tên
# lower-case đã bỏ "_". Mỗi cặp phải có lý do:
ALIASES: frozenset[frozenset[str]] = frozenset({
    # Số tài khoản: bảng tài khoản dùng khóa "acctno" (viết tắt account number) trong khi bảng
    # lệnh/lịch sử lệnh dùng tên đầy đủ "account" cho cùng khái niệm (design component 11).
    frozenset({"acctno", "account"}),
    # Cùng khái niệm số tài khoản, dạng viết tắt "acctno" và dạng đầy đủ "accountno"
    # ("account_no" sau khi bỏ "_").
    frozenset({"acctno", "accountno"}),
})

FK_NOTE = "FK vật lý; khác kết quả kiểm tra trước đó (Core_Tables không có FK)"
COMPOSITE_KEY_NOTE = "khóa ghép: phía cha là một phần của khóa nhiều cột, quan hệ có thể là n:n"
NO_NON_NULL_NOTE = "phía con không có giá trị khác null; không tính được tỷ lệ orphan"
EMPTY_SAMPLE_NOTE = "mẫu rỗng"
MULTI_COLUMN_NOTE = "orphan check chỉ hỗ trợ quan hệ một cột"
PARENT_UNKNOWN_NOTE = "bảng cha hoặc bảng con không nằm trong tập bảng khảo sát; không kiểm tra orphan"

_KIND_RANK: dict[str, int] = {"PK": 0, "UNIQUE": 1, "UNIQUE_INDEX": 2}

# Nhóm kiểu tương thích (theo ``information_schema.columns.data_type``, lower-case).
_TYPE_GROUPS: dict[str, str] = {
    **{t: "text" for t in ("character varying", "character", "text", "varchar", "char", "bpchar")},
    **{t: "number" for t in ("smallint", "integer", "bigint", "numeric", "decimal")},
    **{t: "datetime" for t in (
        "date", "timestamp without time zone", "timestamp with time zone",
        "time without time zone", "time with time zone",
    )},
    "boolean": "boolean",
}


# ---------------------------------------------------------------------------
# Ghép tên và kiểu (hàm thuần)
# ---------------------------------------------------------------------------


def _norm(name: str) -> str:
    return name.lower().replace("_", "")


def _key_suffix_match(a: str, b: str) -> bool:
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    if len(short) < MIN_KEY_SUFFIX_ROOT or not long_.startswith(short):
        return False
    return long_[len(short):] in KEY_SUFFIXES


def match_rule(a: str, b: str) -> MatchRule | None:
    """Quy tắc ghép tên đầu tiên khớp (``EXACT`` → ``UNDERSCORE_INSENSITIVE`` → ``KEY_SUFFIX`` → ``ALIAS``)."""
    la, lb = a.lower(), b.lower()
    if la == lb:
        return "EXACT"
    na, nb = _norm(a), _norm(b)
    if na and na == nb:
        return "UNDERSCORE_INSENSITIVE"
    if _key_suffix_match(na, nb):
        return "KEY_SUFFIX"
    if frozenset({na, nb}) in ALIASES:
        return "ALIAS"
    return None


def column_type(col: ColumnInfo) -> str:
    """Kiểu dùng cho ``compatible``: ``data_type`` lower-case; mảng là ``array:<udt_name>``."""
    dt = col.data_type.lower()
    if dt == "array" or (col.udt_name or "").startswith("_"):
        return f"array:{(col.udt_name or '').lower()}"
    return dt


def compatible(t1: str, t2: str) -> bool:
    """Cùng nhóm text / integer+numeric / date-time / boolean, hoặc cùng kiểu chính xác."""
    a, b = t1.lower(), t2.lower()
    if a == b:
        return True
    ga, gb = _TYPE_GROUPS.get(a), _TYPE_GROUPS.get(b)
    return ga is not None and ga == gb


# ---------------------------------------------------------------------------
# Key_Side_Column
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class KeySide:
    kind: KeySideKind
    composite: bool
    columns: tuple[str, ...]


def _keys(table: TableInfo) -> list[KeySide]:
    """Mọi khóa của bảng: PK, unique constraint, unique index (không biểu thức, không partial)."""
    keys: list[KeySide] = []
    for c in table.constraints:
        if c.type in ("p", "u") and c.columns:
            kind: KeySideKind = "PK" if c.type == "p" else "UNIQUE"
            keys.append(KeySide(kind, len(c.columns) > 1, tuple(c.columns)))
    for ix in table.indexes:
        if not ix.is_unique:
            continue
        n = ix.n_key_columns if ix.n_key_columns > 0 else len(ix.columns)
        cols = ix.columns[:n]
        if not cols or any(c is None for c in cols):
            continue  # có phần tử biểu thức
        if " where " in ix.definition.lower():
            continue  # partial index: không bảo đảm duy nhất trên toàn bảng
        keys.append(KeySide("UNIQUE_INDEX", len(cols) > 1, tuple(c for c in cols if c is not None)))
    return keys


def _best(keys: Iterable[KeySide]) -> KeySide | None:
    ordered = sorted(keys, key=lambda k: (k.composite, _KIND_RANK[k.kind], k.columns))
    return ordered[0] if ordered else None


def key_side(table: TableInfo, column: str) -> KeySide | None:
    """Khóa tốt nhất chứa ``column`` (khóa một cột trước khóa ghép; ``PK`` → ``UNIQUE`` → ``UNIQUE_INDEX``)."""
    return _best(k for k in _keys(table) if column in k.columns)


def key_side_for_columns(table: TableInfo, columns: Sequence[str]) -> KeySide | None:
    """Khóa có tập cột đúng bằng ``columns`` (dùng cho phía được tham chiếu của FK vật lý)."""
    target = set(columns)
    return _best(k for k in _keys(table) if set(k.columns) == target)


# ---------------------------------------------------------------------------
# Sinh quan hệ
# ---------------------------------------------------------------------------


def _table_list(tables: Mapping[str, TableInfo] | Iterable[TableInfo]) -> list[TableInfo]:
    items = list(tables.values()) if isinstance(tables, Mapping) else list(tables)
    return sorted(items, key=lambda t: (t.name, t.schema))


def _new_rel(
    from_table: str, from_columns: list[str], to_table: str, to_columns: list[str], *,
    kind: str, source_tag: str, rule: MatchRule, key: KeySide | None, key_side_flag: bool,
    note: str | None,
) -> Relationship:
    return Relationship(
        from_table=from_table, from_columns=from_columns,
        to_table=to_table, to_columns=to_columns,
        kind=kind, source_tag=source_tag, match_rule=rule,  # type: ignore[arg-type]
        key_side=key_side_flag,
        key_side_kind=key.kind if key is not None else None,
        composite_key=key.composite if key is not None else False,
        child_rows=None, non_null_rows=None, orphan_rows=None, orphan_ratio=None,
        orphan_method="NOT_APPLICABLE", note=note,
    )


def _join_notes(*notes: str | None) -> str | None:
    parts: list[str] = []
    for n in notes:
        if not n:
            continue
        for p in n.split("; "):
            if p and p not in parts:
                parts.append(p)
    return "; ".join(parts) if parts else None


def physical_fks(tables: Mapping[str, TableInfo] | Iterable[TableInfo]) -> list[Relationship]:
    """FK vật lý của các bảng (Req 6.10, 7.1): tag ``LIVE``, ``match_rule = PHYSICAL_FK``.

    ``to_table`` là tên bảng được tham chiếu; khi bảng đó ở schema khác bảng con thì có dạng
    ``<schema>.<table>``. PostgreSQL bắt buộc cột được tham chiếu có PK/unique, nên ``key_side``
    luôn ``True``; ``key_side_kind`` lấy từ bảng cha khi bảng cha nằm trong ``tables``.
    """
    items = _table_list(tables)
    by_name = {(t.schema, t.name): t for t in items}
    out: list[Relationship] = []
    for t in items:
        for c in sorted((c for c in t.constraints if c.type == "f"), key=lambda c: c.name):
            ref_schema = c.ref_schema or t.schema
            ref_table = c.ref_table or ""
            to_name = ref_table if ref_schema == t.schema else f"{ref_schema}.{ref_table}"
            parent = by_name.get((ref_schema, ref_table))
            key = key_side_for_columns(parent, c.ref_columns) if parent is not None else None
            rel = _new_rel(
                t.name, list(c.columns), to_name, list(c.ref_columns),
                kind="FK", source_tag="LIVE", rule="PHYSICAL_FK", key=key, key_side_flag=True,
                note=FK_NOTE,
            )
            # Bảng cha ngoài tập khảo sát: không biết loại khóa (key_side_kind = None).
            rel.composite_key = len(c.ref_columns) > 1
            out.append(rel)
    return out


def _fk_column_pairs(tables: list[TableInfo]) -> set[frozenset[tuple[str, str]]]:
    """Tập cặp cột (không thứ tự) đã có FK vật lý, ghép theo vị trí trong constraint."""
    pairs: set[frozenset[tuple[str, str]]] = set()
    for t in tables:
        for c in t.constraints:
            if c.type != "f" or not c.ref_table:
                continue
            if (c.ref_schema or t.schema) != t.schema:
                continue
            for x, y in zip(c.columns, c.ref_columns):
                pairs.add(frozenset({(t.name, x), (c.ref_table, y)}))
    return pairs


def inferred_pairs(tables: Mapping[str, TableInfo] | Iterable[TableInfo]) -> list[Relationship]:
    """Quan hệ ``INFERRED`` từ ghép tên cột giữa hai bảng khác nhau (Req 7.2, 7.3; CD-2).

    Thứ tự kết quả xác định: cặp bảng theo tên, cột theo ``ordinal``.
    """
    items = _table_list(tables)
    fk_pairs = _fk_column_pairs(items)
    out: list[Relationship] = []
    for i, a in enumerate(items):
        for b in items[i + 1:]:
            if a.name == b.name:
                continue
            for x in sorted(a.columns, key=lambda c: c.ordinal):
                for y in sorted(b.columns, key=lambda c: c.ordinal):
                    rule = match_rule(x.name, y.name)
                    if rule is None or not compatible(column_type(x), column_type(y)):
                        continue
                    if frozenset({(a.name, x.name), (b.name, y.name)}) in fk_pairs:
                        continue
                    ka, kb = key_side(a, x.name), key_side(b, y.name)
                    if ka is None and kb is None:
                        out.append(_new_rel(
                            a.name, [x.name], b.name, [y.name], kind="INFERRED",
                            source_tag="INFERRED", rule=rule, key=None, key_side_flag=False,
                            note=None,
                        ))
                        continue
                    if kb is not None:  # b là cha
                        out.append(_new_rel(
                            a.name, [x.name], b.name, [y.name], kind="INFERRED",
                            source_tag="INFERRED", rule=rule, key=kb, key_side_flag=True,
                            note=COMPOSITE_KEY_NOTE if kb.composite else None,
                        ))
                    if ka is not None:  # a là cha
                        out.append(_new_rel(
                            b.name, [y.name], a.name, [x.name], kind="INFERRED",
                            source_tag="INFERRED", rule=rule, key=ka, key_side_flag=True,
                            note=COMPOSITE_KEY_NOTE if ka.composite else None,
                        ))
    return out


def select_for_er(rels: Iterable[Relationship]) -> list[Relationship]:
    """Quan hệ vẽ trong sơ đồ ER (Req 7.6): FK vật lý hoặc ``key_side = True``."""
    return [r for r in rels if r.kind == "FK" or r.key_side]


def select_for_orphan_check(rels: Iterable[Relationship]) -> list[Relationship]:
    """Quan hệ cần orphan check (Req 7.4): ``key_side = True``."""
    return [r for r in rels if r.key_side]


def non_key_pairs(rels: Iterable[Relationship]) -> list[Relationship]:
    """Bảng "Cặp cột cùng tên chưa xác định khóa" (Req 7.7)."""
    return [r for r in rels if r.kind == "INFERRED" and not r.key_side]


# ---------------------------------------------------------------------------
# Orphan check (Q13)
# ---------------------------------------------------------------------------


def _to_int(value: Any) -> int | None:
    return None if value is None else int(value)


def _run_q13(s: Any, child: TableInfo | RelationInfo, ccol: str,
             parent: TableInfo | RelationInfo, pcol: str, sampled: bool) -> dict[str, int | None]:
    from . import sql_catalog  # import muộn: chỉ cần khi thực sự gửi truy vấn

    rows = s.query(
        ORPHAN_QID,
        idents={
            "cschema": child.schema, "ctable": child.name, "ccol": ccol,
            "pschema": parent.schema, "ptable": parent.name, "pcol": pcol,
        },
        fragments={"sample": sql_catalog.SAMPLE_SYSTEM if sampled else sql_catalog.SAMPLE_NONE},
    )
    row = rows[0] if rows else {}
    return {
        "child_rows": _to_int(row.get("child_rows")),
        "non_null_rows": _to_int(row.get("non_null_rows")),
        "orphan_rows": _to_int(row.get("orphan_rows")),
    }


def _apply_orphan(rel: Relationship, result: Mapping[str, int | None] | None, method: OrphanMethod) -> None:
    rel.orphan_method = method
    if result is None:
        rel.child_rows = rel.non_null_rows = rel.orphan_rows = None
        rel.orphan_ratio = None
        return
    rel.child_rows = result.get("child_rows")
    rel.non_null_rows = result.get("non_null_rows")
    rel.orphan_rows = result.get("orphan_rows")
    notes: list[str | None] = [rel.note]
    if method == "SAMPLED" and rel.child_rows == 0:
        notes.append(EMPTY_SAMPLE_NOTE)
    if not rel.non_null_rows or rel.orphan_rows is None:
        rel.orphan_ratio = None
        if rel.non_null_rows == 0:
            notes.append(NO_NON_NULL_NOTE)
    else:
        rel.orphan_ratio = rel.orphan_rows / rel.non_null_rows
    rel.note = _join_notes(*notes)


def run_orphan_checks(
    s: Any,
    rels: Iterable[Relationship],
    tables: Mapping[str, TableInfo | RelationInfo],
    *,
    large_tables: Collection[str] | None = None,
) -> None:
    """Chạy Q13 cho mọi quan hệ ``key_side = True`` (Req 7.4, 7.5); ghi kết quả vào ``rels``.

    ``tables`` ánh xạ tên bảng → ``TableInfo``/``RelationInfo`` (lấy schema và cờ Large_Table qua
    ``collectors.is_large_table``). ``large_tables`` (tùy chọn) bổ sung tên bảng được coi là
    Large_Table. Quan hệ nhiều cột, hoặc có bảng không nằm trong ``tables``, giữ
    ``NOT_APPLICABLE`` kèm ghi chú. Lỗi khác ``QueryTimeout`` được raise lên.
    """
    extra_large = set(large_tables or ())
    for rel in select_for_orphan_check(list(rels)):
        if len(rel.from_columns) != 1 or len(rel.to_columns) != 1:
            rel.orphan_method = "NOT_APPLICABLE"
            rel.note = _join_notes(rel.note, MULTI_COLUMN_NOTE)
            continue
        child, parent = tables.get(rel.from_table), tables.get(rel.to_table)
        if child is None or parent is None:
            rel.orphan_method = "NOT_APPLICABLE"
            rel.note = _join_notes(rel.note, PARENT_UNKNOWN_NOTE)
            continue
        ccol, pcol = rel.from_columns[0], rel.to_columns[0]
        large = is_large_table(child) or rel.from_table in extra_large

        def full_fn(c=child, p=parent, cc=ccol, pc=pcol) -> dict[str, int | None]:
            return _run_q13(s, c, cc, p, pc, sampled=False)

        def sampled_fn(c=child, p=parent, cc=ccol, pc=pcol) -> dict[str, int | None]:
            return _run_q13(s, c, cc, p, pc, sampled=True)

        result, method = run_with_fallback(None if large else full_fn, sampled_fn)
        _apply_orphan(rel, result, method)
