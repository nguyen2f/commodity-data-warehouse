"""Property 11: Quy ước schema được kiểm đúng.

Với mọi ``CatalogSnapshot`` sinh ngẫu nhiên (tên có chữ hoa, ký tự đặc biệt, dài hơn 63 ký tự; bảng
thiếu tiền tố; PK sai tên hoặc sai kiểu; thiếu hoặc sai Audit_Column; FK của Fact nullable hoặc không
là cột đầu của index nào; bảng/cột thiếu comment; có cột trong danh sách cấm; ``dim_account`` có FK tới
``dim_member``), ``check_conventions`` trả đúng tập finding mà cài đặt tham chiếu ``_reference`` (viết
độc lập, duyệt từng quy tắc theo bảng quy ước của design) tính được, và không trả finding nào cho
catalog dựng từ Schema_Manifest thật.

So sánh theo tập ``(code, object_type, key)``: ``detail`` là văn bản mô tả, chỉ kiểm không rỗng.
Catalog sinh ra xuất phát từ catalog của Schema_Manifest thật rồi áp đột biến ngẫu nhiên, kèm bảng
dựng hoàn toàn ngẫu nhiên, để vừa gần dữ liệu thật vừa phủ đầu vào bất thường.
"""

from __future__ import annotations

import dataclasses
import json

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_warehouse.manifest import CONVENTION_CODES, check_conventions, load_manifest, to_catalog_shape
from dwh_warehouse.models import CatalogSnapshot, ColumnSpec, ConstraintSpec, IndexSpec, TableSpec
from dwh_warehouse.paths import MANIFEST_PATH

MANIFEST = load_manifest(MANIFEST_PATH)
BASE = to_catalog_shape(MANIFEST)
# Thực thể của Surrogate_Key đọc thẳng từ JSON (không qua ``SchemaManifest.table``).
ENTITIES: dict[str, str] = {
    f"{t['schema']}.{t['name']}": t["entity"]
    for t in json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))["tables"]
}

# ---------------------------------------------------------------------------
# Cài đặt tham chiếu (bảng quy ước của design, mục 7 manifest.py; D15, D16)
# ---------------------------------------------------------------------------

_LOWER = frozenset("abcdefghijklmnopqrstuvwxyz")
_NAME_CHARS = _LOWER | frozenset("0123456789_")
_AUDIT = {
    "dwh_inserted_at": ("timestamp with time zone", True, "now()"),
    "dwh_updated_at": ("timestamp with time zone", False, None),
    "dwh_job_id": ("bigint", False, None),
}
_FORBIDDEN_ANY = {"is_trading_day", "is_cancelled", "member_type", "total_match_value"}
_FORBIDDEN_IN = {
    "dim_contract": {"tick_size", "tick_value", "price_step"},   # Req 9.5: bước giá
    "dim_member": {"email", "address", "phone", "fax"},          # Req 10.5: PII_Column
}


def _name_ok(name: str) -> bool:
    return 0 < len(name) <= 63 and name[0] in _LOWER and all(ch in _NAME_CHARS for ch in name)


def _blank(text: str | None) -> bool:
    return text is None or text.strip() == ""


def _ref(ref_table: str | None) -> tuple[str | None, str]:
    if not ref_table:
        return None, ""
    schema, dot, name = ref_table.partition(".")
    return (schema, name) if dot else (None, ref_table)


def _refs_dwh(c: ConstraintSpec, predicate) -> bool:
    schema, name = _ref(c.ref_table)
    return c.kind == "f" and schema in (None, "dwh") and predicate(name)


def _all_chars_ok(rest: str) -> bool:
    return all(ch in _NAME_CHARS for ch in rest)


def _forbidden_column(table: str, col: str) -> bool:
    if col in _FORBIDDEN_ANY or col in _FORBIDDEN_IN.get(table, set()):
        return True
    if col.startswith("trading_value_") and _all_chars_ok(col[len("trading_value_"):]):
        return True
    for side in ("buy_", "sell_"):
        rest = col[len(side):]
        if col.startswith(side) and rest.endswith("_key") and _all_chars_ok(rest):
            return True
    return False


def _reference(cat: CatalogSnapshot) -> set[tuple[str, str, str]]:
    out: set[tuple[str, str, str]] = set()
    for s in cat.schemas:
        if not _name_ok(s):
            out.add(("NAME_CASE", "schema", s))
    for key, t in cat.tables.items():
        # NAME_CASE, COMMENT_MISSING: mọi bảng
        if not _name_ok(t.name):
            out.add(("NAME_CASE", "table", key))
        for kind, items in (("column", t.columns), ("constraint", t.constraints), ("index", t.indexes)):
            for item in items:
                if not _name_ok(item.name):
                    out.add(("NAME_CASE", kind, f"{key}.{item.name}"))
        if _blank(t.comment):
            out.add(("COMMENT_MISSING", "table", key))
        for c in t.columns:
            if _blank(c.comment):
                out.add(("COMMENT_MISSING", "column", f"{key}.{c.name}"))
        if t.schema != "dwh":
            continue

        if not t.name.startswith(("dim_", "fact_")):
            out.add(("TABLE_PREFIX", "table", key))

        cols = {c.name: c for c in t.columns}

        # SURROGATE_KEY
        pks = [c for c in t.constraints if c.kind == "p"]
        if len(pks) != 1:
            out.add(("SURROGATE_KEY", "table", key))
        else:
            pk = pks[0]
            entity = ENTITIES.get(key)
            if entity is not None:
                shape_ok = list(pk.columns) == [entity + "_key"]
            else:
                shape_ok = len(pk.columns) == 1 and pk.columns[0].endswith("_key")
            if not shape_ok:
                out.add(("SURROGATE_KEY", "constraint", f"{key}.{pk.name}"))
            else:
                col = cols.get(pk.columns[0])
                date_time = t.name in ("dim_date", "dim_time")
                want = ("integer", "") if date_time else ("bigint", "d")
                if col is None or (col.type, col.identity) != want:
                    out.add(("SURROGATE_KEY", "column", f"{key}.{pk.columns[0]}"))

        # AUDIT_COLUMNS
        for name, (typ, not_null, default) in _AUDIT.items():
            c = cols.get(name)
            if c is None or (c.type, c.not_null, c.default, c.identity) != (typ, not_null, default, ""):
                out.add(("AUDIT_COLUMNS", "column", f"{key}.{name}"))
        if not any(c.kind == "f" and list(c.columns) == ["dwh_job_id"] and c.ref_table == "etl.etl_job_log"
                   and list(c.ref_columns) == ["job_id"] for c in t.constraints):
            out.add(("AUDIT_COLUMNS", "column", f"{key}.dwh_job_id"))

        # FACT_FK_NOT_NULL, FACT_FK_INDEXED
        if t.name.startswith("fact_"):
            heads = {x.columns[0] for x in t.indexes if x.columns}
            heads |= {c.columns[0] for c in t.constraints if c.kind in ("p", "u") and c.columns}
            for fk in t.constraints:
                if not _refs_dwh(fk, lambda n: n.startswith("dim_")):
                    continue
                for name in fk.columns:
                    c = cols.get(name)
                    if c is None or not c.not_null:
                        out.add(("FACT_FK_NOT_NULL", "column", f"{key}.{name}"))
                    if name not in heads:
                        out.add(("FACT_FK_INDEXED", "column", f"{key}.{name}"))

        # FORBIDDEN_COLUMN
        for c in t.columns:
            if _forbidden_column(t.name, c.name):
                out.add(("FORBIDDEN_COLUMN", "column", f"{key}.{c.name}"))
        if t.name == "dim_account":
            for c in t.constraints:
                if _refs_dwh(c, lambda n: n == "dim_member"):
                    out.add(("FORBIDDEN_COLUMN", "constraint", f"{key}.{c.name}"))
    return out


# ---------------------------------------------------------------------------
# Generator
# ---------------------------------------------------------------------------

_BAD_NAMES = [
    "Order_Key", "ORDERS", "order-key", "order key", "1abc", "_abc", "abc$", "đơn_hàng", "abc\n", "",
    "a" * 64, "dim_" + "x" * 60, "dim_Date", "fact_orders;", "ｄim_x", "x\u00e9",
]
_EDGE_VALID = ["a" * 63, "dim_" + "x" * 59, "a", "a1_"]
_NAMES = st.one_of(
    st.from_regex(r"[a-z][a-z0-9_]{0,15}", fullmatch=True),
    st.sampled_from(_BAD_NAMES + _EDGE_VALID),
    st.text(max_size=6),
)
_TABLE_NAMES = st.one_of(
    st.sampled_from([
        "dim_date", "dim_time", "dim_member", "dim_account", "dim_contract", "dim_commodity", "fact_orders",
        "fact_x", "dim_", "fact_", "orders", "dimension_x", "factx", "etl_job_log",
    ]),
    _NAMES,
)
_INTERESTING_COLUMNS = [
    "is_trading_day", "is_cancelled", "member_type", "total_match_value", "tick_size", "tick_value",
    "price_step", "email", "address", "phone", "fax", "trading_value_vnd", "trading_value_", "trading_value_USD",
    "buy_member_key", "sell_account_key", "buy__key", "buy_key", "sell_key", "buy_match_qty", "sell_match_qty",
    "buy_Member_key", "dwh_inserted_at", "dwh_updated_at", "dwh_job_id", "member_key", "contract_key",
    "date_key", "time_key", "order_key", "x_key",
]
_COLUMN_NAMES = st.one_of(st.sampled_from(_INTERESTING_COLUMNS), _NAMES)
_TYPES = st.sampled_from([
    "integer", "bigint", "timestamp with time zone", "timestamp without time zone", "text", "numeric(20,6)",
    "character varying(20)",
])
_IDENTITY = st.sampled_from(["", "d", "a"])
_DEFAULTS = st.sampled_from([None, "now()", "CURRENT_TIMESTAMP", "0", "'x'::text"])
_COMMENTS = st.one_of(st.sampled_from([None, "", " ", "\t\n", "\u3000", "Mô tả"]), st.text(max_size=4))
_REF_TABLES = st.sampled_from([
    "dwh.dim_member", "dwh.dim_date", "dwh.dim_time", "dwh.dim_contract", "dim_member", "dim_account",
    "etl.etl_job_log", "etl.dim_member", "dwh.fact_orders", "public.dim_x", None,
])
_REF_COLUMNS = st.sampled_from(["job_id", "member_key", "date_key", "x"])
_POOL_EXTRA = ["dwh_job_id", "member_key", "missing_col"]

_columns = st.builds(
    ColumnSpec, name=_COLUMN_NAMES, type=_TYPES, not_null=st.booleans(), identity=_IDENTITY,
    default=_DEFAULTS, comment=_COMMENTS,
)


def _audit_columns() -> tuple[ColumnSpec, ...]:
    return tuple(ColumnSpec(n, typ, nn, "", d, "audit") for n, (typ, nn, d) in _AUDIT.items())


def _draw_constraint(draw: st.DrawFn, col_names: list[str]) -> ConstraintSpec:
    kind = draw(st.sampled_from(["p", "u", "f", "c"]))
    pool = st.sampled_from(col_names + _POOL_EXTRA)
    cols = tuple(draw(st.lists(pool, min_size=0 if kind == "c" else 1, max_size=3)))
    if kind == "f":
        ref_table = draw(_REF_TABLES)
        ref_cols = tuple(draw(_REF_COLUMNS) for _ in cols)
    else:
        ref_table, ref_cols = None, ()
    return ConstraintSpec(draw(_NAMES), kind, cols, ref_table, ref_cols)


def _draw_index(draw: st.DrawFn, col_names: list[str]) -> IndexSpec:
    cols = tuple(draw(st.lists(st.sampled_from(col_names + _POOL_EXTRA), max_size=3)))
    return IndexSpec(draw(_NAMES), cols, draw(st.booleans()), draw(st.sampled_from([None, "(is_current = true)"])))


@st.composite
def _random_table(draw: st.DrawFn) -> TableSpec:
    schema = draw(st.sampled_from(["dwh", "dwh", "etl"]))
    # Tên cột trong một bảng luôn duy nhất (PostgreSQL không cho phép trùng).
    columns = tuple(draw(st.lists(_columns, max_size=6, unique_by=lambda c: c.name)))
    if draw(st.booleans()):
        existing = {c.name for c in columns}
        columns += tuple(a for a in _audit_columns() if a.name not in existing)
    names = [c.name for c in columns]
    constraints = tuple(_draw_constraint(draw, names) for _ in range(draw(st.integers(0, 5))))
    indexes = tuple(_draw_index(draw, names) for _ in range(draw(st.integers(0, 3))))
    return TableSpec(schema, draw(_TABLE_NAMES), draw(_COMMENTS), columns, constraints, indexes)


def _pick(draw: st.DrawFn, seq: tuple) -> int | None:
    return draw(st.integers(0, len(seq) - 1)) if seq else None


def _set(seq: tuple, i: int, value) -> tuple:
    return seq[:i] + (value,) + seq[i + 1:]


def _drop(seq: tuple, i: int) -> tuple:
    return seq[:i] + seq[i + 1:]


def _mutate_table(draw: st.DrawFn, t: TableSpec) -> TableSpec:
    rep = dataclasses.replace
    names = [c.name for c in t.columns]
    op = draw(st.sampled_from([
        "rename", "comment", "col_rename", "col_attr", "col_comment", "col_drop", "col_add",
        "con_drop", "con_add", "con_rename", "con_cols", "con_ref", "idx_drop", "idx_add", "idx_rename", "idx_cols",
    ]))
    if op == "rename":
        return rep(t, name=draw(_TABLE_NAMES))
    if op == "comment":
        return rep(t, comment=draw(_COMMENTS))
    if op == "col_add":
        new = draw(_columns)
        if new.name in names:  # giữ tên cột duy nhất trong bảng
            return t
        return rep(t, columns=t.columns + (new,))
    if op == "con_add":
        return rep(t, constraints=t.constraints + (_draw_constraint(draw, names),))
    if op == "idx_add":
        return rep(t, indexes=t.indexes + (_draw_index(draw, names),))

    if op.startswith("col_"):
        i = _pick(draw, t.columns)
        if i is None:
            return t
        c = t.columns[i]
        if op == "col_drop":
            return rep(t, columns=_drop(t.columns, i))
        if op == "col_rename":
            new_name = draw(_COLUMN_NAMES)
            if new_name in names[:i] + names[i + 1:]:  # giữ tên cột duy nhất trong bảng
                return t
            c = rep(c, name=new_name)
        elif op == "col_comment":
            c = rep(c, comment=draw(_COMMENTS))
        else:
            attr = draw(st.sampled_from(["type", "not_null", "identity", "default"]))
            value = {"type": _TYPES, "not_null": st.booleans(), "identity": _IDENTITY, "default": _DEFAULTS}[attr]
            c = rep(c, **{attr: draw(value)})
        return rep(t, columns=_set(t.columns, i, c))

    if op.startswith("con_"):
        i = _pick(draw, t.constraints)
        if i is None:
            return t
        c = t.constraints[i]
        if op == "con_drop":
            return rep(t, constraints=_drop(t.constraints, i))
        if op == "con_rename":
            c = rep(c, name=draw(_NAMES))
        elif op == "con_cols":
            cols = draw(st.lists(st.sampled_from(names + _POOL_EXTRA), min_size=1, max_size=3))
            c = rep(c, columns=tuple(cols),
                    ref_columns=tuple(draw(_REF_COLUMNS) for _ in cols) if c.kind == "f" else ())
        elif c.kind == "f":
            c = rep(c, ref_table=draw(_REF_TABLES))
        return rep(t, constraints=_set(t.constraints, i, c))

    i = _pick(draw, t.indexes)
    if i is None:
        return t
    x = t.indexes[i]
    if op == "idx_drop":
        return rep(t, indexes=_drop(t.indexes, i))
    if op == "idx_rename":
        x = rep(x, name=draw(_NAMES))
    else:
        x = rep(x, columns=tuple(draw(st.permutations(list(x.columns) + draw(
            st.lists(st.sampled_from(names + _POOL_EXTRA), max_size=1))))))
    return rep(t, indexes=_set(t.indexes, i, x))


@st.composite
def catalogs(draw: st.DrawFn) -> CatalogSnapshot:
    tables = dict(BASE.tables)
    for key in draw(st.lists(st.sampled_from(sorted(tables)), unique=True, max_size=3)):
        del tables[key]
    for _ in range(draw(st.integers(0, 8))):
        if not tables or draw(st.integers(0, 4)) == 0:
            t = draw(_random_table())
        else:
            t = _mutate_table(draw, tables.pop(draw(st.sampled_from(sorted(tables)))))
        tables[f"{t.schema}.{t.name}"] = t
    schemas = set(BASE.schemas) | set(draw(st.lists(
        st.sampled_from(["Dwh", "stg", "bad-schema", "s" * 64, "s" * 63]), max_size=2)))
    return CatalogSnapshot(frozenset(schemas), tables)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

_OBJECT_TYPES = {"schema", "table", "column", "constraint", "index"}


def _assert_well_formed(findings: list) -> None:
    assert findings == sorted(findings)
    assert len(findings) == len(set(findings))
    for f in findings:
        assert f.code in CONVENTION_CODES
        assert f.object_type in _OBJECT_TYPES
        assert isinstance(f.detail, str) and f.detail.strip()


def test_p11_real_manifest_catalog_has_no_findings() -> None:
    """**Validates: Requirements 3.2, 3.3, 3.5, 3.7, 3.8, 5.1, 5.5, 5.6**"""
    assert check_conventions(BASE, MANIFEST) == []
    assert _reference(BASE) == set()


# Feature: dwh-phase2-star-schema, Property 11: Quy ước schema được kiểm đúng
@settings(max_examples=300, deadline=None)
@given(catalogs())
def test_p11_conventions_match_reference(cat: CatalogSnapshot) -> None:
    """**Validates: Requirements 3.2, 3.3, 3.5, 3.7, 3.8, 5.1, 5.5, 5.6, 6.7, 9.5, 10.5, 11.3, 12.5, 14.5, 15.5**"""
    before = dict(cat.tables)
    findings = check_conventions(cat, MANIFEST)
    assert cat.tables == before  # hàm thuần, không sửa đầu vào
    _assert_well_formed(findings)
    assert {(f.code, f.object_type, f.key) for f in findings} == _reference(cat)
    # Bảng etl chỉ chịu NAME_CASE và COMMENT_MISSING.
    etl = {f.code for f in findings if f.key.startswith("etl.")}
    assert etl <= {"NAME_CASE", "COMMENT_MISSING"}


# Đột biến đơn lẻ trên catalog thật: finding mong đợi phải xuất hiện, và mọi finding thuộc bảng bị đột biến.
_DWH_KEYS = sorted(k for k in BASE.tables if k.startswith("dwh."))
_FACT_FK_COLS = sorted(
    (key, col)
    for key, t in BASE.tables.items() if t.name.startswith("fact_")
    for c in t.constraints if c.kind == "f" and (c.ref_table or "").startswith("dwh.dim_")
    for col in c.columns
)


@st.composite
def single_violation(draw: st.DrawFn) -> tuple[CatalogSnapshot, str, tuple[str, str, str]]:
    rep = dataclasses.replace
    tables = dict(BASE.tables)
    kind = draw(st.sampled_from([
        "bad_table_name", "bad_column_name", "no_prefix", "pk_type", "pk_name", "audit_missing", "audit_wrong",
        "audit_fk_missing", "fk_nullable", "fk_unindexed", "comment_table", "comment_column", "forbidden_column",
        "account_member_fk",
    ]))
    if kind in ("fk_nullable", "fk_unindexed"):
        key, col = draw(st.sampled_from(_FACT_FK_COLS))
    elif kind == "account_member_fk":
        key = "dwh.dim_account"
    elif kind in ("bad_table_name", "bad_column_name", "comment_table", "comment_column"):
        key = draw(st.sampled_from(sorted(tables)))
    else:
        key = draw(st.sampled_from(_DWH_KEYS))
    t = tables.pop(key)
    cols = t.columns

    if kind in ("bad_table_name", "no_prefix"):
        new = draw(st.sampled_from(_BAD_NAMES[:-1] if kind == "bad_table_name" else ["orders", "factx", "x_" + t.name]))
        t = rep(t, name=new)
        nk = f"{t.schema}.{new}"
        expected = ("NAME_CASE" if kind == "bad_table_name" else "TABLE_PREFIX", "table", nk)
    elif kind == "bad_column_name":
        i = draw(st.integers(0, len(cols) - 1))
        new = draw(st.sampled_from(["Bad_Name", "bad-name", "1bad", "x" * 64, "tên"]))
        t = rep(t, columns=_set(cols, i, rep(cols[i], name=new)))
        expected = ("NAME_CASE", "column", f"{key}.{new}")
    elif kind in ("pk_type", "pk_name"):
        pk = next(c for c in t.constraints if c.kind == "p")
        if kind == "pk_type":
            i = next(j for j, c in enumerate(cols) if c.name == pk.columns[0])
            new_type = "bigint" if cols[i].type == "integer" else "integer"
            t = rep(t, columns=_set(cols, i, rep(cols[i], type=new_type)))
            expected = ("SURROGATE_KEY", "column", f"{key}.{pk.columns[0]}")
        else:
            other = draw(st.sampled_from([c.name for c in cols if c.name != pk.columns[0]]))
            i = t.constraints.index(pk)
            t = rep(t, constraints=_set(t.constraints, i, rep(pk, columns=(other,))))
            expected = ("SURROGATE_KEY", "constraint", f"{key}.{pk.name}")
    elif kind in ("audit_missing", "audit_wrong"):
        name = draw(st.sampled_from(sorted(_AUDIT)))
        i = next(j for j, c in enumerate(cols) if c.name == name)
        if kind == "audit_missing":
            t = rep(t, columns=_drop(cols, i))
        else:
            attr = draw(st.sampled_from(["type", "not_null", "default", "identity"]))
            c = cols[i]
            value = {"type": "timestamp without time zone" if c.type != "timestamp without time zone" else "text",
                     "not_null": not c.not_null, "default": "CURRENT_TIMESTAMP", "identity": "d"}[attr]
            t = rep(t, columns=_set(cols, i, rep(c, **{attr: value})))
        expected = ("AUDIT_COLUMNS", "column", f"{key}.{name}")
    elif kind == "audit_fk_missing":
        t = rep(t, constraints=tuple(c for c in t.constraints if c.columns != ("dwh_job_id",)))
        expected = ("AUDIT_COLUMNS", "column", f"{key}.dwh_job_id")
    elif kind == "fk_nullable":
        i = next(j for j, c in enumerate(cols) if c.name == col)
        t = rep(t, columns=_set(cols, i, rep(cols[i], not_null=False)))
        expected = ("FACT_FK_NOT_NULL", "column", f"{key}.{col}")
    elif kind == "fk_unindexed":
        t = rep(t, indexes=tuple(x for x in t.indexes if x.columns[:1] != (col,)),
                constraints=tuple(c for c in t.constraints if not (c.kind in ("p", "u") and c.columns[:1] == (col,))))
        expected = ("FACT_FK_INDEXED", "column", f"{key}.{col}")
    elif kind == "comment_table":
        t = rep(t, comment=draw(st.sampled_from([None, "", "  ", "\n\t"])))
        expected = ("COMMENT_MISSING", "table", key)
    elif kind == "comment_column":
        i = draw(st.integers(0, len(cols) - 1))
        t = rep(t, columns=_set(cols, i, rep(cols[i], comment=draw(st.sampled_from([None, "", " "])))))
        expected = ("COMMENT_MISSING", "column", f"{key}.{cols[i].name}")
    elif kind == "forbidden_column":
        options = ["is_trading_day", "is_cancelled", "member_type", "total_match_value", "trading_value_usd",
                   "buy_account_key", "sell_member_key", *sorted(_FORBIDDEN_IN.get(t.name, ()))]
        name = draw(st.sampled_from(options))
        t = rep(t, columns=cols + (ColumnSpec(name, "bigint", False, "", None, "c"),))
        expected = ("FORBIDDEN_COLUMN", "column", f"{key}.{name}")
    else:  # account_member_fk
        fk = ConstraintSpec("fk_dim_account_member_key", "f", ("account_key",), "dwh.dim_member", ("member_key",))
        t = rep(t, constraints=t.constraints + (fk,))
        expected = ("FORBIDDEN_COLUMN", "constraint", f"{key}.{fk.name}")

    nk = f"{t.schema}.{t.name}"
    tables[nk] = t
    return CatalogSnapshot(BASE.schemas, tables), nk, expected


# Feature: dwh-phase2-star-schema, Property 11: Quy ước schema được kiểm đúng
@settings(max_examples=200, deadline=None)
@given(single_violation())
def test_p11_single_violation_detected(case: tuple[CatalogSnapshot, str, tuple[str, str, str]]) -> None:
    """**Validates: Requirements 3.2, 3.3, 3.5, 3.7, 3.8, 5.1, 5.5, 5.6, 6.7, 9.5, 10.5, 11.3, 12.5, 14.5, 15.5**"""
    cat, table_key, expected = case
    findings = check_conventions(cat, MANIFEST)
    _assert_well_formed(findings)
    got = {(f.code, f.object_type, f.key) for f in findings}
    assert expected in got
    assert got == _reference(cat)
    assert all(f.key == table_key or f.key.startswith(table_key + ".") for f in findings)
