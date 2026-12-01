"""Property test: giá trị PII không bao giờ được lưu hay render (design component 8, 9, 16, 20).

Mỗi kịch bản sinh 1–3 Core_Tables với cột ngẫu nhiên (tên gợi ý lớp giá trị, kiểu PostgreSQL thực
tế, cờ PII, PK, độ dài, số giá trị phân biệt). Mọi giá trị dữ liệu của mọi cột là một chuỗi
sentinel duy nhất, chỉ gồm chữ và số để ``md_escape`` không biến đổi nó, độ rộng cố định để
không sentinel nào là chuỗi con của sentinel khác:

- ``min``/``max`` (như Q11 trả về; cột PII cũng bị "rò" sentinel để kiểm tra ``redact_pii``);
- ``most_common_vals`` đi qua đường thật ``apply_pg_stats`` (literal mảng PostgreSQL của Q09);
- ``observed_values`` (như Q14; cột PII cũng bị "rò").

Sau đó mô hình được dựng bằng đúng các bước phân tích của pipeline (``match_columns``,
``map_business_fields``, ``annotate_tables``, ``needs_confirmation_summary``, ``recommend_all``,
``analyze_history_pairs``, ``build_risks``, ``decision_impacts``), serialize JSON bằng
``models.to_json`` và sinh 4 Discovery_Docs bằng ``render_all``.

Dữ liệu trong file là dữ liệu bịa, không lấy từ DB.
"""

# Feature: dwh-phase1-database-discovery, Property 10: Giá trị PII không bao giờ được lưu hay render

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_discovery.business_map import map_business_fields
from dwh_discovery.code_values import match_columns, observed_unmapped
from dwh_discovery.docgen import render_all
from dwh_discovery.docgen.project_plan_doc import decision_impacts
from dwh_discovery.meanings import SAMPLE_KIND_BY_CLASS, annotate_tables, needs_confirmation_summary
from dwh_discovery.models import (
    AllcodeSnapshot,
    AttributeInfo,
    CodeValue,
    ColumnCodeMapping,
    ColumnInfo,
    ColumnProfile,
    ConstraintInfo,
    DbSnapshot,
    DiscoveryModel,
    RelationInfo,
    TableInfo,
    TableStats,
    to_json,
)
from dwh_discovery.pg_array import render_pg_array
from dwh_discovery.profiler import apply_pg_stats, minmax_plan_status, redact_pii
from dwh_discovery.risks import build_risks
from dwh_discovery.watermark import analyze_history_pairs, recommend_all

NOW = datetime(2026, 1, 31, 12, 0, tzinfo=timezone.utc)
SCHEMA = "zz_src"

TABLE_NAMES = ("orders", "ordershist", "accounts", "members")

# Tên gốc gợi ý các lớp giá trị khác nhau (PII, mã, số tài khoản, định danh, văn bản tự do, số,
# ngày giờ). Lớp thực tế do ``meanings.value_class`` quyết định, không do test gán.
BASE_NAMES = (
    "phone", "email", "diachi", "remark", "description", "side", "status", "ordertype",
    "acctno", "custodycd", "orderid", "membercode", "symbol", "qty", "price", "txdate",
    "lastchange", "note",
)
DATA_TYPES = (
    "character varying", "character", "text", "integer", "smallint", "bigint", "numeric",
    "date", "timestamp without time zone", "boolean", "json",
)
CHAR_TYPES = ("character varying", "character", "text")


# ---------------------------------------------------------------------------
# Sentinel
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Sentinels:
    min_value: str
    max_value: str
    mcv: tuple[str, ...]
    observed: tuple[str, ...]

    @property
    def all(self) -> tuple[str, ...]:
        return (self.min_value, self.max_value, *self.mcv, *self.observed)

    @property
    def samples(self) -> tuple[str, ...]:
        return (*self.mcv, *self.observed)


def _sentinels(k: int) -> Sentinels:
    def s(tag: str) -> str:
        return f"QQPV{k:04d}{tag}ZQ"

    return Sentinels(
        min_value=s("MIN0"), max_value=s("MAX0"),
        mcv=(s("MCV0"), s("MCV1"), s("MCV2")),
        observed=(s("OBS0"), s("OBS1"), s("OBS2")),
    )


# ---------------------------------------------------------------------------
# Generator
# ---------------------------------------------------------------------------

column_specs = st.fixed_dictionaries({
    "base": st.sampled_from(BASE_NAMES),
    "data_type": st.sampled_from(DATA_TYPES),
    "is_pii": st.booleans(),
    "is_pk": st.booleans(),
    "nullable": st.booleans(),
    "char_max_len": st.sampled_from([None, 1, 10, 20, 200]),
    "distinct": st.sampled_from([None, 0, 1, 2, 30, 50, 51, 999]),
    "in_allcode": st.booleans(),
})

table_specs = st.lists(
    st.tuples(st.sampled_from(TABLE_NAMES), st.lists(column_specs, min_size=1, max_size=6)),
    min_size=1, max_size=3, unique_by=lambda t: t[0],
)


# ---------------------------------------------------------------------------
# Dựng snapshot "thô" rồi chạy các bước profiler (redact) + phân tích
# ---------------------------------------------------------------------------


def _column(name: str, ordinal: int, spec: dict, sent: Sentinels) -> ColumnInfo:
    dtype = spec["data_type"]
    col = ColumnInfo(
        name=name, ordinal=ordinal, data_type=dtype, udt_name=None,
        char_max_len=spec["char_max_len"] if dtype in CHAR_TYPES else None,
        num_precision=18 if dtype == "numeric" else None, num_scale=0 if dtype == "numeric" else None,
        is_nullable=spec["nullable"] and not spec["is_pk"], default=None, is_identity=False,
        comment=None, is_pk=spec["is_pk"], is_fk=False, is_pii=spec["is_pii"],
        pii_reason="token PII trong tên cột (test)" if spec["is_pii"] else None,
        value_class=None, source_tag="LIVE",
        profile=ColumnProfile(
            total_rows=100, null_count=0 if not spec["nullable"] else 3,
            null_ratio=0.0 if not spec["nullable"] else 0.03,
            distinct_count=spec["distinct"], distinct_na=dtype == "json",
            min_value=None, max_value=None, minmax_status="N/A", method="FULL",
            pg_stats=None, observed_values=list(sent.observed), observed_truncated=False,
        ),
        meaning=None,
    )
    plan = minmax_plan_status(col)
    if plan == "VALUE" or col.is_pii:
        # Cột PII: giả lập giá trị bị "rò" vào kết quả thô để kiểm tra redact_pii.
        col.profile.min_value = sent.min_value
        col.profile.max_value = sent.max_value
        col.profile.minmax_status = "VALUE"
    else:
        col.profile.minmax_status = plan
    return col


def _table(name: str, cols: list[ColumnInfo]) -> TableInfo:
    pk_cols = [c.name for c in cols if c.is_pk]
    constraints = []
    if pk_cols:
        constraints.append(ConstraintInfo(
            name=f"pk_{name}", type="p", columns=pk_cols,
            definition=f"PRIMARY KEY ({', '.join(pk_cols)})",
            ref_schema=None, ref_table=None, ref_columns=[],
        ))
    attributes = [
        AttributeInfo(attnum=c.ordinal, name=c.name, type_sql=c.data_type, not_null=not c.is_nullable,
                      identity="", generated="", default_expr=None)
        for c in cols
    ]
    return TableInfo(
        schema=SCHEMA, name=name, comment=None, source_tag="LIVE", size_class="SMALL",
        row_count=100, row_count_method="EXACT", columns=cols, attributes=attributes,
        constraints=constraints, indexes=[], sequences=[],
    )


def _relation(relid: int, table: TableInfo) -> RelationInfo:
    stats = TableStats(
        total_bytes=81920, heap_bytes=40960, index_bytes=40960, n_live_tup=100, n_dead_tup=2,
        n_tup_ins=120, n_tup_upd=10, n_tup_del=20, last_vacuum=None, last_autovacuum=NOW,
        last_analyze=NOW, last_autoanalyze=None, storage_per_row=819.2,
    )
    return RelationInfo(
        relid=relid, schema=SCHEMA, name=table.name, kind="table", partition_of=None,
        partkey=None, reltuples=100, has_stats=True, row_count=100, row_count_method="EXACT",
        size_class="SMALL", stats=stats, has_pk=any(c.type == "p" for c in table.constraints),
        is_core=True, is_related=False,
    )


@dataclass
class Scenario:
    model: DiscoveryModel
    sentinels: dict[tuple[str, str], Sentinels]
    in_allcode: dict[tuple[str, str], bool]


def build_scenario(spec: list[tuple[str, list[dict]]]) -> Scenario:
    sentinels: dict[tuple[str, str], Sentinels] = {}
    in_allcode: dict[tuple[str, str], bool] = {}
    tables: dict[str, TableInfo] = {}
    k = 0
    for t_idx, (tname, col_specs) in enumerate(spec):
        cols: list[ColumnInfo] = []
        pk_used = False
        for c_idx, cs in enumerate(col_specs):
            cs = dict(cs)
            if cs["is_pk"] and pk_used:
                cs["is_pk"] = False
            pk_used = pk_used or cs["is_pk"]
            # Tên cột duy nhất toàn mô hình; tiền tố không chứa token PII/mã/tài khoản.
            name = f"t{t_idx}c{c_idx}_{cs['base']}"
            sent = _sentinels(k)
            k += 1
            sentinels[(tname, name)] = sent
            in_allcode[(tname, name)] = cs["in_allcode"]
            cols.append(_column(name, c_idx + 1, cs, sent))
        table = _table(tname, cols)
        # Q09 qua đường thật: MCV dạng literal mảng PostgreSQL; apply_pg_stats bỏ MCV của cột PII.
        apply_pg_stats(table, [
            {"table_name": tname, "column_name": c.name, "inherited": False, "null_frac": 0.03,
             "n_distinct": -0.5, "mcv_text": render_pg_array(list(sentinels[(tname, c.name)].mcv))}
            for c in cols
        ])
        redact_pii(table)
        tables[tname] = table

    # allcode: cdname = tên cột (kể cả cột PII; match_columns phải bỏ qua cột PII).
    names: list[tuple[str, str]] = []
    values: list[CodeValue] = []
    for i, ((tname, cname), flag) in enumerate(sorted(in_allcode.items())):
        if not flag:
            continue
        cdname = cname.upper()
        names.append(("ZT", cdname))
        values.append(CodeValue(cdtype="ZT", cdname=cdname, cdval=f"AC{i:04d}V", cdcontent="nội dung mã",
                                en_cdcontent="code content", lstodr=1))
    allcode = AllcodeSnapshot(location=(SCHEMA, "allcode"),
                              columns=["cdtype", "cdname", "cdval", "cdcontent", "lstodr", "en_cdcontent"],
                              names=names, values=values, note=None)

    mappings: list[ColumnCodeMapping] = match_columns(tables, names)
    by_name = {(t.name, c.name): c for t in tables.values() for c in t.columns}
    for m in mappings:
        col = by_name[(m.table, m.column)]
        obs = col.profile.observed_values
        m.observed_values = list(obs) if obs is not None else None
        cdvals = [v.cdval for v in values if m.cdname is not None and v.cdname.upper() == m.cdname.upper()]
        m.observed_unmapped = observed_unmapped(obs, cdvals) if obs is not None else None

    bmap = map_business_fields(tables)
    annotate_tables(tables, mappings, {}, bmap)

    relations = [_relation(i + 1, t) for i, t in enumerate(tables.values())]
    snap = DbSnapshot(
        env_label="DEV", host="<host>", port=5432, dbname="zz_db", source_schema=SCHEMA, status="OK",
        server_version="16.6 (fake)", discovered_at=NOW, is_superuser=True,
        session_settings={"transaction_read_only": "on"}, table_count=len(tables),
        partition_child_count=0, baseline_diffs=[], relations=relations, core_tables=tables,
        missing_core=[], pk_baseline=[], candidate_keys={}, relationships=[], allcode=allcode,
    )
    watermarks = recommend_all(tables)
    model = DiscoveryModel(
        snapshot=snap, ddl={}, watermarks=watermarks,
        history_pairs=analyze_history_pairs(tables, relations),
        column_codes=mappings, business_map=bmap,
        needs_confirmation=needs_confirmation_summary(tables, mappings),
        risks=build_risks(snap, watermarks=watermarks, column_codes=mappings, business_map=bmap),
        decision_impacts=[], regeneration=None,
    )
    model.decision_impacts = decision_impacts(model)
    return Scenario(model=model, sentinels=sentinels, in_allcode=in_allcode)


# ---------------------------------------------------------------------------
# Tiện ích đọc tài liệu
# ---------------------------------------------------------------------------


def _row_cells(doc: str, ordinal: int, name: str) -> list[str]:
    """Ô của dòng bảng cột ``| <ordinal> | <name> | ...`` (tên cột duy nhất toàn mô hình)."""
    prefix = f"| {ordinal} | {name} |"
    rows = [line for line in doc.splitlines() if line.startswith(prefix)]
    assert len(rows) == 1, f"cần đúng một dòng cột {name}, có {len(rows)}"
    return [c.strip() for c in rows[0].strip().strip("|").split(" | ")]


# ---------------------------------------------------------------------------
# Property
# ---------------------------------------------------------------------------


@settings(max_examples=100, deadline=None)
@given(spec=table_specs)
def test_pii_values_never_stored_or_rendered(spec):
    """**Validates: Requirements 8.10, 13.2, 13.3, 13.4, 13.6, 13.7, 14.3**"""
    sc = build_scenario(spec)
    model = sc.model
    snapshot_json = to_json(model.snapshot)
    model_json = to_json(model)
    docs = render_all(model)
    all_docs = "\n".join(docs.values())
    source_schema = docs["SOURCE_SCHEMA.md"]
    data_dictionary = docs["DATA_DICTIONARY.md"]

    for table in model.snapshot.core_tables.values():
        for col in table.columns:
            sent = sc.sentinels[(table.name, col.name)]
            p = col.profile
            dd_cells = _row_cells(data_dictionary, col.ordinal, col.name)

            if col.is_pii:
                assert col.value_class == "PII"
                # (a) không còn giá trị nào trong snapshot.
                assert p.min_value is None and p.max_value is None
                assert p.observed_values is None
                assert p.pg_stats is None or p.pg_stats.most_common_vals is None
                # (b) không sentinel nào của cột PII trong JSON hay Discovery_Docs.
                for v in sent.all:
                    assert v not in snapshot_json, f"{col.name}: {v} trong ccp_snapshot.json"
                    assert v not in model_json, f"{col.name}: {v} trong JSON phân tích"
                    assert v not in all_docs, f"{col.name}: {v} trong Discovery_Docs"
                # (c) nhãn PII trong SOURCE_SCHEMA.md và DATA_DICTIONARY.md.
                ss_cells = _row_cells(source_schema, col.ordinal, col.name)
                assert "PII" in ss_cells[7].split(", ")
                assert "PII" in dd_cells[6].split(", ")
                assert dd_cells[9] == dd_cells[10] == "SKIPPED_PII"
                continue

            assert col.value_class != "PII"
            if col.value_class in ("FREE_TEXT", "OTHER"):
                # (d) lớp FREE_TEXT/OTHER không có giá trị mẫu nào được render.
                for v in sent.samples:
                    assert v not in all_docs, f"{col.name} ({col.value_class}): {v} được render"
            if col.value_class == "FREE_TEXT":
                # (e) min/max chỉ nằm trong snapshot thô; tài liệu hiển thị LOCAL_ONLY.
                assert p.min_value == sent.min_value and p.max_value == sent.max_value
                assert sent.min_value in snapshot_json and sent.max_value in snapshot_json
                assert sent.min_value not in all_docs and sent.max_value not in all_docs
                assert dd_cells[9] == dd_cells[10] == "LOCAL_ONLY"

    # (d) mọi giá trị mẫu trong bảng tổng hợp là SampleValue có kind khớp value_class của cột.
    cols = {(t.name, c.name): c for t in model.snapshot.core_tables.values() for c in t.columns}
    for item in model.needs_confirmation:
        col = cols[(item.table, item.column)]
        expected = SAMPLE_KIND_BY_CLASS.get(col.value_class or "")
        if expected is None:
            assert item.samples == []
        for s in item.samples:
            assert s.kind == expected and s.table == item.table and s.column == item.column
    # Ánh xạ mã không bao giờ thuộc cột PII.
    for m in model.column_codes:
        assert not cols[(m.table, m.column)].is_pii
