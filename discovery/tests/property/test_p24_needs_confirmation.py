"""Property test cho thứ tự cột, nhãn ``CẦN XÁC NHẬN`` và bảng tổng hợp Needs_Confirmation_Column.

Design component 16 (``meanings``) và 20 (``docgen.source_schema_doc``, ``docgen.data_dictionary_doc``).

Mỗi kịch bản sinh một tập bảng (tập con Core_Tables cộng một bảng ngoài phạm vi), cột với
``ordinal`` hoán vị ngẫu nhiên, tên lấy từ ``GENERIC_MEANINGS``, tên nghiệp vụ minh họa hoặc tên
ngẫu nhiên có ký tự Markdown đặc biệt (``|``, backtick); comment rỗng/chỉ khoảng trắng/có nội dung;
cờ PII/PK; profiling với giá trị quan sát và ``most_common_vals``; ánh xạ ``allcode``
(``MAPPED``/``AMBIGUOUS``/``UNMAPPED_CODE``) và Confirmed_Meanings_File (diễn giải rỗng, chỉ
khoảng trắng hoặc có nội dung, khóa khác hoa/thường).

Kiểm tra (Property 24):

- cột trong ``SOURCE_SCHEMA.md`` (và từ điển cột trong ``DATA_DICTIONARY.md``) theo
  ``ordinal_position`` tăng dần;
- nguồn diễn giải khớp mô hình tham chiếu ``DATA_ENGINEER > DB_COMMENT > ALLCODE >
  INFERRED_GENERIC > NONE``; ý nghĩa ``INFERRED_GENERIC`` mang tag ``INFERRED``;
- dòng của cột trong ``DATA_DICTIONARY.md`` chứa ``CẦN XÁC NHẬN`` khi và chỉ khi nguồn là ``NONE``;
- bảng tổng hợp chứa đúng tập cột nguồn ``NONE``, mỗi cột một lần, với kiểu, tỷ lệ null, số giá
  trị phân biệt khớp profiling; giá trị mẫu chỉ là ``SampleValue`` của cột không phải PII_Column.

Tên bảng/cột/comment/giá trị đều là giá trị sinh ngẫu nhiên, không lấy từ DB.
"""

# Feature: dwh-phase1-database-discovery, Property 24: Thứ tự cột, nhãn CẦN XÁC NHẬN và bảng tổng hợp

from __future__ import annotations

from datetime import datetime

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_discovery import business_map as bm
from dwh_discovery.collectors import CORE_TABLES
from dwh_discovery.docgen import data_dictionary_doc, source_schema_doc
from dwh_discovery.docgen.data_dictionary_doc import no_sample_reason
from dwh_discovery.docgen.markdown import fmt_count, fmt_ratio, md_unescape, value_display, with_method
from dwh_discovery.meanings import (
    GENERIC_MEANINGS,
    NEEDS_CONFIRMATION_LABEL,
    SAMPLE_KIND_BY_CLASS,
    SAMPLE_LIMIT,
    annotate_tables,
    needs_confirmation_summary,
)
from dwh_discovery.models import (
    AllcodeSnapshot,
    ColumnCodeMapping,
    ColumnInfo,
    ColumnProfile,
    DbSnapshot,
    DdlBundle,
    DiscoveryModel,
    PgStatsInfo,
    SampleValue,
    TableInfo,
)

SCHEMA = "zz_src"
TABLE_NAMES = list(CORE_TABLES) + ["zz_extra"]
NAMED_COLUMNS = sorted(GENERIC_MEANINGS) + [
    "zzstatus", "zzside", "zzphone", "acctno", "orderid", "symbol", "zzmystery", "zzqty",
]
DATA_TYPES = [
    "character varying", "character", "text", "integer", "bigint", "numeric",
    "timestamp without time zone", "date", "boolean",
]
CHAR_TYPES = {"character varying", "character", "text"}
METHODS = ["FULL", "SAMPLED", "TIMEOUT"]
# Bảng chữ giá trị/comment không thể ghép thành nhãn "CẦN XÁC NHẬN".
VALUE_ALPHABET = "abcXYZ019 ,|`-"
TEXT_ALPHABET = "abcdeghkmnostuxyzđưạáồ .-"

# ---------------------------------------------------------------------------
# Generators
# ---------------------------------------------------------------------------

values_list = st.lists(st.text(alphabet=VALUE_ALPHABET, min_size=1, max_size=6), max_size=8)
random_col_names = st.text(alphabet="abcxyz_|`", min_size=1, max_size=8)


@st.composite
def case_variant(draw, text: str) -> str:
    flips = draw(st.lists(st.booleans(), min_size=len(text), max_size=len(text)))
    return "".join(ch.upper() if f else ch for ch, f in zip(text, flips))


@st.composite
def profiles(draw, is_pii: bool) -> ColumnProfile:
    method = draw(st.sampled_from(METHODS))
    mcv = draw(st.one_of(st.none(), st.lists(st.one_of(st.none(), st.text(alphabet=VALUE_ALPHABET,
                                                                          min_size=1, max_size=6)),
                                             max_size=6)))
    minv = None if is_pii else draw(st.one_of(st.none(), st.text(alphabet=VALUE_ALPHABET, max_size=6)))
    maxv = None if is_pii else draw(st.one_of(st.none(), st.text(alphabet=VALUE_ALPHABET, max_size=6)))
    return ColumnProfile(
        total_rows=draw(st.one_of(st.none(), st.integers(0, 10_000))),
        null_count=draw(st.one_of(st.none(), st.integers(0, 10_000))),
        null_ratio=draw(st.one_of(st.none(), st.floats(0, 1, allow_nan=False))),
        distinct_count=draw(st.one_of(st.none(), st.integers(0, 10_000))),
        distinct_na=draw(st.booleans()),
        min_value=minv,
        max_value=maxv,
        minmax_status="SKIPPED_PII" if is_pii else draw(st.sampled_from(["VALUE", "N/A", "TIMEOUT"])),
        method=method,
        pg_stats=None if is_pii or mcv is None else PgStatsInfo(
            null_frac=None, n_distinct=None, n_distinct_abs=None, most_common_vals=mcv),
        observed_values=None if is_pii else draw(st.one_of(st.none(), values_list)),
        observed_truncated=False,
    )


@st.composite
def columns(draw) -> list[ColumnInfo]:
    names = draw(st.lists(st.one_of(st.sampled_from(NAMED_COLUMNS), random_col_names),
                          max_size=9, unique_by=str.lower))
    ordinals = draw(st.permutations(list(range(1, len(names) + 1))))
    out = []
    for name, ordinal in zip(names, ordinals):
        dtype = draw(st.sampled_from(DATA_TYPES))
        is_pii = draw(st.booleans())
        out.append(ColumnInfo(
            name=name, ordinal=ordinal, data_type=dtype, udt_name=None,
            char_max_len=draw(st.one_of(st.none(), st.integers(1, 50))) if dtype in CHAR_TYPES else None,
            num_precision=None, num_scale=None, is_nullable=draw(st.booleans()), default=None,
            is_identity=False,
            comment=draw(st.one_of(st.none(), st.just(""), st.just("  "),
                                   st.text(alphabet=TEXT_ALPHABET, min_size=1, max_size=12))),
            is_pk=draw(st.booleans()), is_fk=False, is_pii=is_pii,
            pii_reason="token" if is_pii else None, value_class=None, source_tag="LIVE",
            profile=draw(profiles(is_pii)), meaning=None,
        ))
    # Thứ tự trong danh sách khác thứ tự ordinal để kiểm tra sắp xếp.
    return draw(st.permutations(out))


@st.composite
def code_mapping(draw, table: str, col: ColumnInfo) -> ColumnCodeMapping | None:
    kind = draw(st.integers(0, 5))
    observed = None if col.is_pii else draw(st.one_of(st.none(), values_list))
    if kind == 0:
        return ColumnCodeMapping(table=table, column=col.name, status="MAPPED", cdname=col.name.upper(),
                                 cdtypes=["OD"], observed_values=observed, observed_unmapped=None)
    if kind == 1:
        return ColumnCodeMapping(table=table, column=col.name, status="AMBIGUOUS", cdname=col.name.upper(),
                                 cdtypes=["OD", "SE"], observed_values=observed, observed_unmapped=None)
    if kind == 2:
        return ColumnCodeMapping(table=table, column=col.name, status="UNMAPPED_CODE", cdname=None,
                                 cdtypes=[], observed_values=observed, observed_unmapped=None)
    return None


@st.composite
def scenarios(draw):
    names = draw(st.lists(st.sampled_from(TABLE_NAMES), unique=True, max_size=4))
    tables: dict[str, TableInfo] = {}
    mappings: list[ColumnCodeMapping] = []
    confirmed: dict[str, str] = {}
    for name in names:
        cols = draw(columns())
        tables[name] = TableInfo(
            schema=SCHEMA, name=name, comment=None, source_tag="LIVE", size_class="SMALL",
            row_count=draw(st.one_of(st.none(), st.integers(0, 10_000))), row_count_method="EXACT",
            columns=cols, attributes=[], constraints=[], indexes=[], sequences=[],
        )
        for col in cols:
            m = draw(code_mapping(name, col))
            if m is not None:
                mappings.append(m)
            if draw(st.integers(0, 3)) == 0:
                key = draw(case_variant(f"{name}.{col.name}"))
                confirmed[key] = draw(st.one_of(st.just(""), st.just("   "),
                                                st.text(alphabet=TEXT_ALPHABET, min_size=1, max_size=12)))
    use_confirmed = draw(st.booleans())
    return tables, mappings, (confirmed if use_confirmed else None)


# ---------------------------------------------------------------------------
# Mô hình tham chiếu và helper đọc Markdown
# ---------------------------------------------------------------------------


def expected_source(table: str, col: ColumnInfo, mapping: ColumnCodeMapping | None,
                    confirmed: dict[str, str] | None) -> str:
    key = f"{table}.{col.name}".lower()
    for k, v in (confirmed or {}).items():
        if k.lower() == key and v.strip():
            return "DATA_ENGINEER"
    if col.comment and col.comment.strip():
        return "DB_COMMENT"
    if mapping is not None and mapping.status in ("MAPPED", "AMBIGUOUS") and mapping.cdname is not None:
        return "ALLCODE"
    if col.name.lower() in GENERIC_MEANINGS:
        return "INFERRED_GENERIC"
    return "NONE"


def table_rows(region: str) -> list[list[str]]:
    """Ô (đã unescape) của các dòng dữ liệu của bảng Markdown đầu tiên trong ``region``."""
    lines = [ln for ln in region.splitlines() if ln.startswith("|")]
    rows = []
    for ln in lines[2:]:
        rows.append([md_unescape(c[1:-1]) for c in ln.split("|")[1:-1]])
    return rows


def between(text: str, start: str, end: str | None) -> str:
    i = text.index(start) + len(start)
    if end is None:
        return text[i:]
    j = text.find(end, i)
    return text[i:] if j < 0 else text[i:j]


def build_model(tables, mappings, items) -> DiscoveryModel:
    snap = DbSnapshot(
        env_label="DEV", host="<host>", port=1, dbname="zzdb", source_schema=SCHEMA, status="OK",
        server_version="16.6", discovered_at=datetime(2026, 1, 15, 8, 0, 0), is_superuser=True,
        session_settings={}, table_count=len(tables), partition_child_count=0, baseline_diffs=[],
        relations=[], core_tables=tables, missing_core=[], pk_baseline=[], candidate_keys={},
        relationships=[], allcode=AllcodeSnapshot(location=(SCHEMA, "allcode"),
                                                  columns=["cdtype", "cdname", "cdval"], names=[],
                                                  values=[], note=None),
    )
    ddl = {name: DdlBundle(table=name, create_table=f"CREATE TABLE {SCHEMA}.{name} ();",
                           indexes=[], comments=[]) for name in tables}
    return DiscoveryModel(
        snapshot=snap, ddl=ddl, watermarks=[], history_pairs=[], column_codes=mappings,
        business_map=bm.map_business_fields(tables), needs_confirmation=items, risks=[],
        decision_impacts=[], regeneration=None,
    )


# ---------------------------------------------------------------------------
# Property 24
# ---------------------------------------------------------------------------


@settings(max_examples=100, deadline=None)
@given(scenario=scenarios())
def test_p24_column_order_needs_confirmation_label_and_summary(scenario):
    """**Validates: Requirements 16.2, 17.3, 17.4, 17.5**"""
    tables, mappings, confirmed = scenario
    bmap = bm.map_business_fields(tables)
    annotate_tables(tables, mappings, None, bmap, confirmed)
    items = needs_confirmation_summary(tables, mappings)
    model = build_model(tables, mappings, items)
    schema_md = source_schema_doc.render(model)
    dict_md = data_dictionary_doc.render(model)

    mapping_of = {(m.table.lower(), m.column.lower()): m for m in mappings}
    expected_items: list[tuple[str, str]] = []

    dict_columns = between(dict_md, "## 2. Từ điển cột theo bảng", "## 3. Giá trị mã từ Allcode_Table")
    for name, table in tables.items():
        ordered = sorted(table.columns, key=lambda c: c.ordinal)

        # Req 16.2: SOURCE_SCHEMA.md liệt kê cột theo ordinal_position tăng dần.
        section = between(schema_md, f"## {SCHEMA}.{name}\n", None)
        schema_rows = table_rows(between(section, "### Cột\n", "### Constraint"))
        assert [r[0] for r in schema_rows] == [str(c.ordinal) for c in ordered]
        assert [r[1] for r in schema_rows] == [c.name for c in ordered]

        dict_rows = table_rows(between(dict_columns, f"### {name}\n", "\n### "))
        assert [r[1] for r in dict_rows] == [c.name for c in ordered]

        for col, row in zip(ordered, dict_rows):
            mapping = mapping_of.get((name.lower(), col.name.lower()))
            source = expected_source(name, col, mapping, confirmed)
            assert col.meaning is not None and col.meaning.source == source
            # Req 17.3: ý nghĩa suy luận từ tên cột kỹ thuật mang tag INFERRED.
            if source == "INFERRED_GENERIC":
                assert col.meaning.source_tag == "INFERRED"
                assert row[4] == "suy luận (INFERRED)"
            elif source in ("DB_COMMENT", "ALLCODE"):
                assert col.meaning.source_tag == "LIVE"
            # Req 17.4: nhãn CẦN XÁC NHẬN khi và chỉ khi không có nguồn diễn giải.
            has_label = any(NEEDS_CONFIRMATION_LABEL in cell for cell in row)
            assert has_label == (source == "NONE"), (name, col.name, source, row)
            if source == "NONE":
                expected_items.append((name, col.name))

    # Req 17.5: bảng tổng hợp chứa đúng tập Needs_Confirmation_Column, mỗi cột một lần.
    assert [(i.table, i.column) for i in items] == expected_items
    cols_by_key = {(t, c.name): c for t, tbl in tables.items() for c in tbl.columns}
    for item in items:
        col = cols_by_key[(item.table, item.column)]
        assert item.data_type == col.data_type
        assert item.null_ratio == col.profile.null_ratio
        assert item.distinct_count == col.profile.distinct_count
        assert item.method == col.profile.method
        assert len(item.samples) <= SAMPLE_LIMIT
        if col.is_pii:
            assert item.samples == []
        for s in item.samples:
            assert isinstance(s, SampleValue)
            assert s.kind == SAMPLE_KIND_BY_CLASS[col.value_class]
            assert (s.table, s.column) == (item.table, item.column)
        mapping = mapping_of.get((item.table.lower(), item.column.lower()))
        pool = set((mapping.observed_values if mapping and mapping.observed_values else None)
                   or col.profile.observed_values
                   or (col.profile.pg_stats.most_common_vals if col.profile.pg_stats else None)
                   or [])
        assert {s.value for s in item.samples} <= pool

    summary = between(dict_md, "## 5. Tổng hợp cột cần xác nhận", "## 6.")
    rows = table_rows(summary) if items else []
    assert [(r[0], r[1]) for r in rows] == expected_items
    for item, row in zip(items, rows):
        col = cols_by_key[(item.table, item.column)]
        assert row[2] == col.data_type
        assert row[3] == with_method(fmt_ratio(col.profile.null_ratio), col.profile.method)
        if not col.profile.distinct_na:
            assert row[4] == with_method(fmt_count(col.profile.distinct_count), col.profile.method)
        if item.samples:
            assert row[5] == ", ".join(value_display(s.value) for s in item.samples)
        else:
            assert row[5] == f"— ({no_sample_reason(col)})"
        if col.is_pii:
            assert row[5] == "— (cột PII, không hiển thị giá trị)"
