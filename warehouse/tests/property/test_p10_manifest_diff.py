"""Property 10: So khớp Schema_Manifest.

**Validates: Requirements 16.3, 19.2, 19.8**

Sinh Schema_Manifest ngẫu nhiên (JSON hợp lệ đi qua ``parse_manifest``) hoặc dùng
``warehouse/schema_manifest.json`` thật, dựng ``x = to_catalog_shape(m)`` rồi áp một tập đột biến
lên bản sao ``y`` của ``x``. Mỗi đối tượng (bảng, cột, constraint, index) nhận tối đa một đột biến;
bảng bị xóa thì không nhận đột biến nào bên trong. Kiểm tra:

- ``diff(x, y)`` trả đúng một ``ManifestDiff`` cho mỗi đột biến có hiệu lực, với ``kind``,
  ``object_type`` và ``key`` tương ứng (``MISSING``/``EXTRA``/``CHANGED``), không thừa diff nào;
- đột biến không được so theo quy tắc của ``diff`` không sinh diff: đổi cột/bảng tham chiếu của
  CHECK (CHECK chỉ so tên và bảng), đổi default của cột không phải ``dwh_inserted_at`` và không phải
  cột ``etl`` có ``DEFAULT now()``, đổi comment, đảo thứ tự cột;
- ``diff(x, x)``, ``diff(y, y)`` và ``diff`` giữa hai bản dựng độc lập của cùng manifest đều rỗng;
- ``diff`` không thay đổi đầu vào.

Hàm thuần, không I/O ngoài việc đọc Schema_Manifest thật một lần khi import.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from dwh_warehouse.manifest import SchemaManifest, diff, load_manifest, parse_manifest, to_catalog_shape
from dwh_warehouse.models import CatalogSnapshot, ColumnSpec, ConstraintSpec, IndexSpec, TableSpec

REAL_MANIFEST_PATH = Path(__file__).resolve().parents[2] / "schema_manifest.json"
REAL_MANIFEST = load_manifest(REAL_MANIFEST_PATH)

ETL = "etl"
# Tên mới đều có tiền tố ``zz_`` để không trùng tên sinh ngẫu nhiên hay tên trong manifest thật.
FRESH = "zz_new"

_SETTINGS = settings(
    max_examples=300,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)

# ---------------------------------------------------------------------------
# Strategy: Schema_Manifest ngẫu nhiên
# ---------------------------------------------------------------------------

_TYPES = [
    "integer", "bigint", "smallint", "boolean", "date", "text", "character varying(20)",
    "numeric(20,6)", "timestamp with time zone", "time(0) without time zone",
]
_DEFAULTS = [None, None, "now()", "0", "false", "'x'::text"]
_COLUMN_POOL = ["dwh_inserted_at", "dwh_updated_at", "dwh_job_id", "job_id", *(f"c{j}" for j in range(8))]
_PREDICATES = [None, "(c0 IS NOT NULL)", "(is_current = true)"]


@st.composite
def random_manifests(draw: st.DrawFn) -> SchemaManifest:
    schemas = ["dwh", ETL] + (["aux"] if draw(st.booleans()) else [])
    tables: list[dict[str, Any]] = []
    for i in range(draw(st.integers(1, 5))):
        name = f"{draw(st.sampled_from(['dim', 'fact', 'etl', 'tbl']))}_t{i}"
        cols = draw(st.lists(st.sampled_from(_COLUMN_POOL), min_size=1, max_size=6, unique=True))

        def key_cols() -> list[str]:
            return draw(st.lists(st.sampled_from(cols), min_size=1, max_size=min(3, len(cols)), unique=True))

        columns = []
        for c in cols:
            col: dict[str, Any] = {
                "name": c,
                "type": draw(st.sampled_from(_TYPES)),
                "not_null": draw(st.booleans()),
                "identity": draw(st.sampled_from(["", "d"])),
                "default": draw(st.sampled_from(_DEFAULTS)),
            }
            if draw(st.booleans()):
                col["comment"] = f"cột {c}"
            columns.append(col)
        table: dict[str, Any] = {
            "schema": draw(st.sampled_from(schemas)),
            "name": name,
            "entity": name.split("_", 1)[1],
            "expected_rows": draw(st.integers(0, 3)),
            "columns": columns,
            "primary_key": {"name": f"pk_{name}", "columns": key_cols()},
            "unique": [{"name": f"uq_{name}_{j}", "columns": key_cols()} for j in range(draw(st.integers(0, 2)))],
            "foreign_keys": [],
            "checks": [f"ck_{name}_{j}" for j in range(draw(st.integers(0, 2)))],
            "indexes": [
                {"name": f"ix_{name}_{j}", "columns": key_cols(), "unique": draw(st.booleans()),
                 "predicate": draw(st.sampled_from(_PREDICATES))}
                for j in range(draw(st.integers(0, 2)))
            ],
        }
        if draw(st.booleans()):
            table["comment"] = f"bảng {name}"
        tables.append(table)

    for t in tables:
        own_cols = [c["name"] for c in t["columns"]]
        for j in range(draw(st.integers(0, 2))):
            ref = draw(st.sampled_from(tables))
            ref_cols = [c["name"] for c in ref["columns"]]
            k = draw(st.integers(1, min(len(own_cols), len(ref_cols), 3)))
            t["foreign_keys"].append({
                "name": f"fk_{t['name']}_{j}",
                "columns": draw(st.lists(st.sampled_from(own_cols), min_size=k, max_size=k, unique=True)),
                "ref_table": f"{ref['schema']}.{ref['name']}",
                "ref_columns": draw(st.lists(st.sampled_from(ref_cols), min_size=k, max_size=k, unique=True)),
            })

    text = json.dumps({"format": "dwh-schema-manifest", "version": 1, "schemas": schemas, "tables": tables},
                      ensure_ascii=False)
    return parse_manifest(text)


manifests = st.one_of(st.just(REAL_MANIFEST), random_manifests())

# ---------------------------------------------------------------------------
# Đột biến
# ---------------------------------------------------------------------------

Expected = tuple[str, str, str] | None  # (kind, object_type, key); None: đột biến không được so


@dataclasses.dataclass(frozen=True)
class Candidate:
    op: str
    tkey: str          # "schema.table"; với add_table là tên schema
    obj: str | None    # tên cột/constraint/index; None với thao tác mức bảng hoặc thêm mới
    category: str      # column | constraint | index | table | add


def _default_is_compared(schema: str, c: ColumnSpec) -> bool:
    return c.name == "dwh_inserted_at" or (schema == ETL and c.default == "now()")


def candidates(x: CatalogSnapshot) -> list[Candidate]:
    out: list[Candidate] = [Candidate("add_table", s, None, "add") for s in sorted(x.schemas)]
    for tkey, t in sorted(x.tables.items()):
        out += [Candidate(op, tkey, None, "table") for op in ("remove_table", "reorder_columns", "table_comment")]
        out += [Candidate(op, tkey, None, "add") for op in ("add_column", "add_constraint", "add_index")]
        for c in t.columns:
            ops = ["remove_column", "type", "not_null", "identity", "column_comment"]
            ops.append("default_compared" if _default_is_compared(t.schema, c) else "default_ignored")
            out += [Candidate(op, tkey, c.name, "column") for op in ops]
        for c in t.constraints:
            ops = ["remove_constraint", "kind"]
            if c.kind == "c":
                ops.append("check_body")
            else:
                ops.append("constraint_columns")
            if c.kind == "f":
                ops += ["ref_table", "ref_columns"]
            out += [Candidate(op, tkey, c.name, "constraint") for op in ops]
        for x_ in t.indexes:
            out += [Candidate(op, tkey, x_.name, "index")
                    for op in ("remove_index", "index_columns", "index_unique", "index_predicate")]
    return out


def _replace_in(items: tuple[Any, ...], name: str, fn: Any) -> tuple[Any, ...]:
    return tuple(fn(i) if i.name == name else i for i in items)


def apply(tables: dict[str, TableSpec], c: Candidate, n: int, draw: Any) -> Expected:
    """Áp ``c`` lên ``tables`` (tại chỗ); trả diff mong đợi. ``n`` để sinh tên mới duy nhất."""
    R = dataclasses.replace
    if c.op == "add_table":
        name = f"{FRESH}_table_{n}"
        key = f"{c.tkey}.{name}"
        tables[key] = TableSpec(
            c.tkey, name, "bảng mới",
            (ColumnSpec("zz_key", "bigint", True, "d", None, "khóa"),),
            (ConstraintSpec(f"pk_{name}", "p", ("zz_key",), None, ()),),
            (),
        )
        return ("EXTRA", "table", key)

    key, t = c.tkey, tables[c.tkey]
    k = f"{key}.{c.obj}"

    if c.op == "remove_table":
        del tables[key]
        return ("MISSING", "table", key)
    if c.op == "reorder_columns":
        tables[key] = R(t, columns=tuple(reversed(t.columns)))
        return None
    if c.op == "table_comment":
        tables[key] = R(t, comment=(t.comment or "") + " (đổi)")
        return None
    if c.op == "add_column":
        name = f"{FRESH}_col_{n}"
        col = ColumnSpec(name, draw(st.sampled_from(_TYPES)), draw(st.booleans()), "", None, "cột mới")
        tables[key] = R(t, columns=t.columns + (col,))
        return ("EXTRA", "column", f"{key}.{name}")
    if c.op == "add_constraint":
        name = f"{FRESH}_con_{n}"
        kind = draw(st.sampled_from(["p", "u", "f", "c"]))
        con = ConstraintSpec(
            name, kind, () if kind == "c" else ("zz_c",),
            "etl.etl_job_log" if kind == "f" else None, ("job_id",) if kind == "f" else (),
        )
        tables[key] = R(t, constraints=t.constraints + (con,))
        return ("EXTRA", "constraint", f"{key}.{name}")
    if c.op == "add_index":
        name = f"{FRESH}_ix_{n}"
        tables[key] = R(t, indexes=t.indexes + (IndexSpec(name, ("zz_c",), draw(st.booleans()), None),))
        return ("EXTRA", "index", f"{key}.{name}")

    # Cột
    if c.op == "remove_column":
        tables[key] = R(t, columns=tuple(col for col in t.columns if col.name != c.obj))
        return ("MISSING", "column", k)
    col_ops = {
        "type": lambda col: R(col, type=col.type + "[]"),
        "not_null": lambda col: R(col, not_null=not col.not_null),
        "identity": lambda col: R(col, identity="" if col.identity == "d" else "d"),
        "column_comment": lambda col: R(col, comment=None if col.comment else "comment mới"),
        "default_compared": lambda col: R(col, default="CURRENT_TIMESTAMP" if col.default == "now()" else "now()"),
        # Không so: giá trị mới không bao giờ là now(), và giá trị cũ không là now() nếu cột thuộc etl.
        "default_ignored": lambda col: R(col, default=None if col.default is not None else "0"),
    }
    if c.op in col_ops:
        tables[key] = R(t, columns=_replace_in(t.columns, c.obj, col_ops[c.op]))
        if c.op in ("column_comment", "default_ignored"):
            return None
        return ("CHANGED", "column.default" if c.op == "default_compared" else f"column.{c.op}", k)

    # Constraint
    if c.op == "remove_constraint":
        tables[key] = R(t, constraints=tuple(x for x in t.constraints if x.name != c.obj))
        return ("MISSING", "constraint", k)
    con_ops = {
        "kind": lambda x: R(x, kind="p" if x.kind == "u" else "u"),
        "constraint_columns": lambda x: R(x, columns=x.columns + ("zz_c",)),
        "ref_table": lambda x: R(x, ref_table=f"{x.ref_table}_zz"),
        "ref_columns": lambda x: R(x, ref_columns=x.ref_columns + ("zz_c",)),
        "check_body": lambda x: R(x, columns=("zz_c",), ref_table="etl.zz_t", ref_columns=("zz_c",)),
    }
    if c.op in con_ops:
        tables[key] = R(t, constraints=_replace_in(t.constraints, c.obj, con_ops[c.op]))
        if c.op == "check_body":
            return None
        attr = {"kind": "kind", "constraint_columns": "columns"}.get(c.op, c.op)
        return ("CHANGED", f"constraint.{attr}", k)

    # Index
    if c.op == "remove_index":
        tables[key] = R(t, indexes=tuple(x for x in t.indexes if x.name != c.obj))
        return ("MISSING", "index", k)
    idx_ops = {
        "index_columns": lambda x: R(x, columns=x.columns + ("zz_c",)),
        "index_unique": lambda x: R(x, unique=not x.unique),
        "index_predicate": lambda x: R(x, predicate="(zz_flag IS TRUE)" if x.predicate is None else None),
    }
    tables[key] = R(t, indexes=_replace_in(t.indexes, c.obj, idx_ops[c.op]))
    return ("CHANGED", f"index.{c.op.removeprefix('index_')}", k)


def mutate(x: CatalogSnapshot, data: st.DataObject) -> tuple[CatalogSnapshot, list[Expected]]:
    """Chọn ngẫu nhiên đột biến không chồng lấn và áp lên bản sao của ``x``."""
    pool = candidates(x)
    tables = dict(x.tables)
    used: set[tuple[str, str, str]] = set()   # (category, tkey, obj|op) đã có đột biến
    removed: set[str] = set()                 # bảng đã xóa
    touched: set[str] = set()                 # bảng có đột biến bên trong
    expected: list[Expected] = []
    for n in range(data.draw(st.integers(0, 10), label="mutation_count")):
        def ok(c: Candidate) -> bool:
            if c.category == "add":
                return c.op == "add_table" or c.tkey not in removed
            if c.tkey in removed:
                return False
            if c.op == "remove_table" and c.tkey in touched:
                return False
            target = (c.category, c.tkey, c.obj if c.obj is not None else c.op)
            return target not in used

        avail = [c for c in pool if ok(c)]
        if not avail:
            break
        c = data.draw(st.sampled_from(avail), label="mutation")
        expected.append(apply(tables, c, n, data.draw))
        if c.op == "remove_table":
            removed.add(c.tkey)
        elif c.op != "add_table":
            touched.add(c.tkey)
        if c.category != "add":
            used.add((c.category, c.tkey, c.obj if c.obj is not None else c.op))
    return CatalogSnapshot(schemas=x.schemas, tables=tables), expected


def _triples(diffs: list[Any]) -> list[tuple[str, str, str]]:
    return sorted((d.kind, d.object_type, d.key) for d in diffs)


# ---------------------------------------------------------------------------
# Property 10
# ---------------------------------------------------------------------------


@_SETTINGS
@given(m=manifests, data=st.data())
def test_diff_reports_exactly_one_entry_per_mutation(m: SchemaManifest, data: st.DataObject) -> None:
    x = to_catalog_shape(m)
    x_before = dataclasses.replace(x, tables=dict(x.tables))
    y, expected = mutate(x, data)

    got = diff(x, y)

    assert _triples(got) == sorted(e for e in expected if e is not None)
    for d in got:
        if d.kind == "MISSING":
            assert d.observed is None and d.expected is not None
        elif d.kind == "EXTRA":
            assert d.expected is None and d.observed is not None
        else:
            assert d.kind == "CHANGED" and d.expected != d.observed
    # Thứ tự xác định và hàm thuần.
    assert diff(x, y) == got
    assert x == x_before
    # Đảo vai trò: MISSING <-> EXTRA, CHANGED giữ nguyên khóa.
    swap = {"MISSING": "EXTRA", "EXTRA": "MISSING", "CHANGED": "CHANGED"}
    assert _triples(diff(y, x)) == sorted((swap[k], o, key) for k, o, key in _triples(got))
    # diff(x, x) rỗng với mọi x, kể cả catalog đã đột biến.
    assert diff(y, y) == []


@_SETTINGS
@given(m=manifests)
def test_diff_of_identical_catalogs_is_empty(m: SchemaManifest) -> None:
    x = to_catalog_shape(m)
    assert diff(x, x) == []
    # Hai bản dựng độc lập (đối tượng khác nhau, nội dung bằng nhau).
    assert diff(x, to_catalog_shape(m)) == []


def test_real_manifest_has_expected_shape() -> None:
    """Neo cho strategy: manifest thật có 13 bảng ở hai schema ``dwh`` và ``etl``."""
    x = to_catalog_shape(REAL_MANIFEST)
    assert x.schemas == frozenset({"dwh", ETL})
    assert len(x.tables) == 13
    assert diff(x, x) == []
