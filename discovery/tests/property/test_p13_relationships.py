"""Property test cho tập quan hệ (``relationships``; design component 11, CD-2).

Mỗi kịch bản sinh 2–4 bảng với tên cột (sinh có chủ đích các biến thể ``_``, hậu tố
``no|id|code|cd``, cặp alias, chữ hoa, tên ngẫu nhiên trên bảng chữ cái nhỏ), kiểu cột, PK,
unique constraint, unique index (gồm index có phần tử biểu thức, partial index, cột ``INCLUDE``),
index thường và FK vật lý (tới bảng trong tập hoặc ngoài tập, một hoặc nhiều cột).

Mô hình tham chiếu viết độc lập bằng vòng lặp lồng, phản ánh các quyết định cài đặt:

- Ghép tên trên tên lower-case, thứ tự ``EXACT`` → ``UNDERSCORE_INSENSITIVE`` → ``KEY_SUFFIX``
  (gốc ≥ 4 ký tự, xét sau khi bỏ ``_``) → ``ALIAS``.
- Nhóm kiểu tương thích: text, integer+numeric, date-time, boolean; kiểu khác (kể cả
  ``real``/``double precision``, mảng) chỉ tương thích với chính nó.
- Key_Side_Column: PK, unique constraint, unique index không có phần tử biểu thức và không
  partial (định nghĩa chứa `` WHERE ``). Cột thuộc nhiều khóa: khóa một cột trước khóa ghép,
  rồi ``PK`` → ``UNIQUE`` → ``UNIQUE_INDEX``.
- Orphan check chạy cho mọi quan hệ ``key_side = True`` một cột có cả hai bảng trong tập; FK
  nhiều cột hoặc tới bảng ngoài tập giữ ``NOT_APPLICABLE`` kèm ghi chú.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_discovery import relationships as rl
from dwh_discovery import sql_catalog, sql_guard
from dwh_discovery.models import ColumnInfo, ColumnProfile, ConstraintInfo, IndexInfo, TableInfo
from tests.conftest import FakeSession

SCHEMA = "s"
OUTSIDE_SCHEMA = "other"
OUTSIDE_TABLE = "ext"

# ---------------------------------------------------------------------------
# Mô hình tham chiếu
# ---------------------------------------------------------------------------

REF_SUFFIXES = ("no", "id", "code", "cd")
REF_ALIASES = {frozenset({"acctno", "account"}), frozenset({"acctno", "accountno"})}
REF_GROUPS = {
    "character varying": "text", "character": "text", "text": "text",
    "smallint": "number", "integer": "number", "bigint": "number", "numeric": "number",
    "date": "datetime", "timestamp without time zone": "datetime",
    "timestamp with time zone": "datetime", "time without time zone": "datetime",
    "boolean": "boolean",
}
KIND_RANK = {"PK": 0, "UNIQUE": 1, "UNIQUE_INDEX": 2}


def ref_match_rule(a: str, b: str) -> str | None:
    if a.lower() == b.lower():
        return "EXACT"
    na, nb = a.lower().replace("_", ""), b.lower().replace("_", "")
    if na and na == nb:
        return "UNDERSCORE_INSENSITIVE"
    for root, other in ((na, nb), (nb, na)):
        if len(root) >= 4 and any(other == root + s for s in REF_SUFFIXES):
            return "KEY_SUFFIX"
    if frozenset({na, nb}) in REF_ALIASES:
        return "ALIAS"
    return None


def ref_type(col: ColumnInfo) -> str:
    udt = (col.udt_name or "").lower()
    if col.data_type.lower() == "array" or udt.startswith("_"):
        return "array:" + udt
    return col.data_type.lower()


def ref_compatible(x: ColumnInfo, y: ColumnInfo) -> bool:
    tx, ty = ref_type(x), ref_type(y)
    if tx == ty:
        return True
    return tx in REF_GROUPS and REF_GROUPS.get(tx) == REF_GROUPS.get(ty)


def ref_keys(t: TableInfo) -> list[tuple[str, tuple[str, ...]]]:
    keys: list[tuple[str, tuple[str, ...]]] = []
    for c in t.constraints:
        if c.type == "p" and c.columns:
            keys.append(("PK", tuple(c.columns)))
        elif c.type == "u" and c.columns:
            keys.append(("UNIQUE", tuple(c.columns)))
    for ix in t.indexes:
        if not ix.is_unique or " where " in ix.definition.lower():
            continue
        cols = ix.columns[: ix.n_key_columns]
        if cols and all(c is not None for c in cols):
            keys.append(("UNIQUE_INDEX", tuple(c for c in cols if c is not None)))
    return keys


def ref_best(keys: list[tuple[str, tuple[str, ...]]]) -> tuple[str, bool] | None:
    """(kind, composite) của khóa tốt nhất; các khóa cùng (composite, kind) cho cùng kết quả."""
    if not keys:
        return None
    kind, cols = min(keys, key=lambda k: (len(k[1]) > 1, KIND_RANK[k[0]]))
    return kind, len(cols) > 1


def ref_key_side(t: TableInfo, col: str) -> tuple[str, bool] | None:
    return ref_best([k for k in ref_keys(t) if col in k[1]])


RelKey = tuple[str, tuple[str, ...], str, tuple[str, ...], str, str, str, bool, str | None, bool]


def ref_relationships(tables: list[TableInfo]) -> list[RelKey]:
    by_name = {t.name: t for t in tables}
    out: list[RelKey] = []
    fk_pairs: set[frozenset[tuple[str, str]]] = set()

    for t in tables:
        for c in t.constraints:
            if c.type != "f":
                continue
            same_schema = (c.ref_schema or t.schema) == t.schema
            to_name = c.ref_table if same_schema else f"{c.ref_schema}.{c.ref_table}"
            parent = by_name.get(c.ref_table) if same_schema else None
            kind = None
            if parent is not None:
                best = ref_best([k for k in ref_keys(parent) if set(k[1]) == set(c.ref_columns)])
                kind = best[0] if best else None
            out.append((t.name, tuple(c.columns), to_name, tuple(c.ref_columns),
                        "FK", "LIVE", "PHYSICAL_FK", True, kind, len(c.ref_columns) > 1))
            if same_schema:
                for x, y in zip(c.columns, c.ref_columns):
                    fk_pairs.add(frozenset({(t.name, x), (c.ref_table, y)}))

    for a in tables:
        for b in tables:
            if a.name >= b.name:
                continue  # mỗi cặp bảng không thứ tự một lần
            for x in a.columns:
                for y in b.columns:
                    rule = ref_match_rule(x.name, y.name)
                    if rule is None or not ref_compatible(x, y):
                        continue
                    if frozenset({(a.name, x.name), (b.name, y.name)}) in fk_pairs:
                        continue
                    ka, kb = ref_key_side(a, x.name), ref_key_side(b, y.name)
                    if ka is None and kb is None:
                        out.append((a.name, (x.name,), b.name, (y.name,),
                                    "INFERRED", "INFERRED", rule, False, None, False))
                    if kb is not None:
                        out.append((a.name, (x.name,), b.name, (y.name,),
                                    "INFERRED", "INFERRED", rule, True, kb[0], kb[1]))
                    if ka is not None:
                        out.append((b.name, (y.name,), a.name, (x.name,),
                                    "INFERRED", "INFERRED", rule, True, ka[0], ka[1]))
    return out


def rel_key(r: Any) -> RelKey:
    return (r.from_table, tuple(r.from_columns), r.to_table, tuple(r.to_columns), r.kind,
            r.source_tag, r.match_rule, r.key_side, r.key_side_kind, r.composite_key)


# ---------------------------------------------------------------------------
# Generators
# ---------------------------------------------------------------------------

TABLE_NAMES = ("accounts", "commodity", "instruments", "members", "orders", "ordershist")

NAME_POOL = (
    "member", "Member", "member_code", "membercode", "memberid", "member_id", "MEMBER_NO",
    "acct", "acctno", "acct_no", "account", "account_no", "accountno", "AcctNo",
    "sym", "symid", "symbol", "symbolcd", "symbol_code",
    "order", "orderid", "order_id", "orderno", "status", "Status", "side", "lastchange",
)

COLUMN_TYPES: tuple[tuple[str, str], ...] = (
    ("character varying", "varchar"), ("text", "text"), ("character", "bpchar"),
    ("integer", "int4"), ("bigint", "int8"), ("numeric", "numeric"), ("smallint", "int2"),
    ("date", "date"), ("timestamp without time zone", "timestamp"),
    ("boolean", "bool"), ("real", "float4"), ("double precision", "float8"),
    ("uuid", "uuid"), ("ARRAY", "_int4"), ("ARRAY", "_varchar"),
)

column_names = st.one_of(
    st.sampled_from(NAME_POOL),
    st.text(alphabet="abcdeino_", min_size=1, max_size=7).filter(lambda s: s.strip("_")),
)


def _profile() -> ColumnProfile:
    return ColumnProfile(
        total_rows=None, null_count=None, null_ratio=None, distinct_count=None, distinct_na=False,
        min_value=None, max_value=None, minmax_status="VALUE", method="FULL", pg_stats=None,
        observed_values=None, observed_truncated=False,
    )


def _col(name: str, data_type: str, udt: str, ordinal: int) -> ColumnInfo:
    return ColumnInfo(
        name=name, ordinal=ordinal, data_type=data_type, udt_name=udt, char_max_len=None,
        num_precision=None, num_scale=None, is_nullable=True, default=None, is_identity=False,
        comment=None, is_pk=False, is_fk=False, is_pii=False, pii_reason=None, value_class=None,
        source_tag="LIVE", profile=_profile(), meaning=None,
    )


def _subset(draw: st.DrawFn, names: list[str], max_size: int = 2) -> list[str]:
    return draw(st.lists(st.sampled_from(names), min_size=1,
                         max_size=min(max_size, len(names)), unique=True))


@st.composite
def _table(draw: st.DrawFn, name: str) -> TableInfo:
    names = draw(st.lists(column_names, min_size=1, max_size=6, unique=True))
    types = draw(st.lists(st.sampled_from(COLUMN_TYPES), min_size=len(names), max_size=len(names)))
    # Ordinal xáo trộn để kiểm tra kết quả không phụ thuộc thứ tự danh sách cột.
    ordinals = draw(st.permutations(list(range(1, len(names) + 1))))
    cols = [_col(n, dt, udt, o) for n, (dt, udt), o in zip(names, types, ordinals)]

    constraints: list[ConstraintInfo] = []
    if draw(st.booleans()):
        pk = _subset(draw, names)
        constraints.append(ConstraintInfo(f"{name}_pk", "p", pk, "PRIMARY KEY (...)", None, None, []))
    for i in range(draw(st.integers(0, 2))):
        uq = _subset(draw, names)
        constraints.append(ConstraintInfo(f"{name}_uq{i}", "u", uq, "UNIQUE (...)", None, None, []))

    indexes: list[IndexInfo] = []
    for i in range(draw(st.integers(0, 3))):
        unique = draw(st.booleans())
        key_cols: list[str | None] = [
            None if draw(st.integers(0, 5)) == 0 else c for c in _subset(draw, names)
        ]
        include = draw(st.lists(st.sampled_from(names), max_size=1))
        partial = draw(st.booleans())
        definition = (f"CREATE {'UNIQUE ' if unique else ''}INDEX ix{i} ON {SCHEMA}.{name} "
                      f"USING btree (...)" + (" WHERE (x IS NOT NULL)" if partial else ""))
        indexes.append(IndexInfo(f"{name}_ix{i}", key_cols + include, len(key_cols), unique,
                                 False, "btree", definition, None))

    return TableInfo(
        schema=SCHEMA, name=name, comment=None, source_tag="LIVE", size_class="SMALL",
        row_count=10, row_count_method="EXACT", columns=cols, attributes=[],
        constraints=constraints, indexes=indexes, sequences=[],
    )


@st.composite
def table_sets(draw: st.DrawFn) -> list[TableInfo]:
    names = draw(st.lists(st.sampled_from(TABLE_NAMES), min_size=2, max_size=4, unique=True))
    tables = [draw(_table(n)) for n in names]
    for t in tables:
        child_cols = [c.name for c in t.columns]
        for i in range(draw(st.integers(0, 2))):
            others = [p for p in tables if p.name != t.name]
            if draw(st.integers(0, 4)) == 0:  # FK tới bảng ngoài tập (schema khác)
                n = draw(st.integers(1, min(2, len(child_cols))))
                ccols = draw(st.lists(st.sampled_from(child_cols), min_size=n, max_size=n, unique=True))
                rcols = [f"r{j}" for j in range(n)]
                rschema, rtable = OUTSIDE_SCHEMA, OUTSIDE_TABLE
            else:
                parent = draw(st.sampled_from(others))
                pcols = [c.name for c in parent.columns]
                n = draw(st.integers(1, min(2, len(child_cols), len(pcols))))
                ccols = draw(st.lists(st.sampled_from(child_cols), min_size=n, max_size=n, unique=True))
                rcols = draw(st.lists(st.sampled_from(pcols), min_size=n, max_size=n, unique=True))
                rschema, rtable = draw(st.sampled_from([SCHEMA, None])), parent.name
            t.constraints.append(ConstraintInfo(f"{t.name}_fk{i}", "f", ccols, "FOREIGN KEY (...)",
                                                rschema, rtable, rcols))
    return tables


# ---------------------------------------------------------------------------
# Responder Q13
# ---------------------------------------------------------------------------

_Q13_TEXT = sql_catalog.statements("Q13_orphan")[0]
ORPHAN_RESULT = {"child_rows": 4, "non_null_rows": 2, "orphan_rows": 1}


@dataclass
class Q13Log:
    calls: list[tuple[str, str, str, str]]


def _q13_responder(log: Q13Log):
    def respond(qid: str, params: dict, idents: dict, fragments: dict) -> list[dict[str, Any]]:
        final = sql_catalog.render_preview(_Q13_TEXT, params, idents, fragments)
        assert sql_guard.check(final).allowed, final
        assert fragments["sample"] == sql_catalog.SAMPLE_NONE  # bảng nhỏ: FULL
        assert idents["cschema"] == SCHEMA and idents["pschema"] == SCHEMA
        log.calls.append((idents["ctable"], idents["ccol"], idents["ptable"], idents["pcol"]))
        return [dict(ORPHAN_RESULT)]
    return respond


# ---------------------------------------------------------------------------
# Property 13
# ---------------------------------------------------------------------------


# Feature: dwh-phase1-database-discovery, Property 13: Tập quan hệ khớp mô hình tham chiếu
@settings(max_examples=100, deadline=None)
@given(tables=table_sets())
def test_p13_relationships_match_reference(tables: list[TableInfo]) -> None:
    """**Validates: Requirements 7.1, 7.2, 7.3, 7.4**"""
    by_name = {t.name: t for t in tables}

    # Thứ tự đầu vào không ảnh hưởng kết quả.
    fks = rl.physical_fks(tables)
    inferred = rl.inferred_pairs(list(reversed(tables)))
    assert [rel_key(r) for r in rl.physical_fks(by_name)] == [rel_key(r) for r in fks]
    assert [rel_key(r) for r in rl.inferred_pairs(by_name)] == [rel_key(r) for r in inferred]
    rels = fks + inferred

    # (1) Tập quan hệ bằng đúng mô hình tham chiếu.
    assert Counter(rel_key(r) for r in rels) == Counter(ref_relationships(tables))

    # (2) Tính chất từng quan hệ.
    for r in fks:
        assert (r.kind, r.source_tag, r.match_rule, r.key_side) == ("FK", "LIVE", "PHYSICAL_FK", True)
        assert all(c in {x.name for x in by_name[r.from_table].columns} for c in r.from_columns)
        if r.to_table in by_name:
            assert all(c in {x.name for x in by_name[r.to_table].columns} for c in r.to_columns)
    for r in inferred:
        assert r.kind == "INFERRED" and r.source_tag == "INFERRED"
        assert r.from_table != r.to_table
        (fc,), (tc,) = r.from_columns, r.to_columns
        assert fc in {x.name for x in by_name[r.from_table].columns}
        assert tc in {x.name for x in by_name[r.to_table].columns}
        assert r.match_rule == ref_match_rule(fc, tc)
        if r.key_side:
            assert ref_key_side(by_name[r.to_table], tc) is not None  # phía cha là Key_Side_Column
        else:
            assert ref_key_side(by_name[r.from_table], fc) is None
            assert ref_key_side(by_name[r.to_table], tc) is None
            assert r.orphan_method == "NOT_APPLICABLE" and r.key_side_kind is None

    # (3) select_for_orphan_check trả đúng các quan hệ key_side = True.
    selected = rl.select_for_orphan_check(rels)
    assert [id(r) for r in selected] == [id(r) for r in rels if r.key_side]

    # (4) Orphan check: quan hệ một cột có cả hai bảng trong tập → FULL; FK nhiều cột hoặc tới
    #     bảng ngoài tập → NOT_APPLICABLE kèm ghi chú; quan hệ không có khóa không bị kiểm tra.
    eligible = [r for r in selected if len(r.from_columns) == 1 and len(r.to_columns) == 1
                and r.from_table in by_name and r.to_table in by_name]
    log = Q13Log([])
    rl.run_orphan_checks(FakeSession({"Q13_orphan": _q13_responder(log)}), rels, by_name)
    assert Counter(log.calls) == Counter(
        (r.from_table, r.from_columns[0], r.to_table, r.to_columns[0]) for r in eligible)
    eligible_ids = {id(r) for r in eligible}
    for r in rels:
        if id(r) in eligible_ids:
            assert r.orphan_method == "FULL"
            assert (r.child_rows, r.non_null_rows, r.orphan_rows) == (4, 2, 1)
            assert r.orphan_ratio == 0.5
        else:
            assert r.orphan_method == "NOT_APPLICABLE" and r.orphan_rows is None
            if r.key_side:
                note = r.note or ""
                if len(r.from_columns) != 1 or len(r.to_columns) != 1:
                    assert rl.MULTI_COLUMN_NOTE in note
                else:
                    assert rl.PARENT_UNKNOWN_NOTE in note
