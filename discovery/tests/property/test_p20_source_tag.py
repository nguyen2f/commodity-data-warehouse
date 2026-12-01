"""Property test cho Fact_Source_Tag và Profiling_Method trong 4 Discovery_Docs (design component 20).

Sinh ``DiscoveryModel`` ngẫu nhiên (Core_Tables, cột với kiểu/PII/comment/Profiling_Method ngẫu
nhiên, ánh xạ allcode, PK hoặc Candidate_Business_Key, FK vật lý, quan hệ ``INFERRED`` có/không có
Key_Side_Column, watermark, cặp bảng lịch sử), render bằng ``render_all`` rồi parse lại các bảng
Markdown để kiểm tra:

- Mọi bảng, cột, relation, quan hệ được render mang đúng một tag thuộc ``{LIVE, INFERRED}``.
- Thông tin catalog (bảng, cột, relation, FK vật lý, DDL) mang ``LIVE``; quan hệ ``INFERRED``,
  Candidate_Business_Key, đề xuất watermark, cặp bảng lịch sử và ý nghĩa ``INFERRED_GENERIC``
  mang ``INFERRED``.
- Mỗi số đo profiling/orphan được render kèm đúng method của nó.
- Đổi tag của một mục bất kỳ được render thành giá trị không hợp lệ thì ``render_all`` raise
  ``MissingSourceTag``.

Tên bảng/cột và giá trị trong file này là dữ liệu minh họa, không lấy từ DB.
"""

# Feature: dwh-phase1-database-discovery, Property 20: Mọi mục tài liệu có Fact_Source_Tag và Profiling_Method hợp lệ

from __future__ import annotations

from collections import Counter
from datetime import datetime

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_discovery.collectors import CORE_TABLES
from dwh_discovery.ddl_builder import build_ddl
from dwh_discovery.docgen import render_all
from dwh_discovery.docgen.markdown import EMPTY_CELL, MissingSourceTag, md_unescape, minmax_kind
from dwh_discovery.meanings import annotate_tables, needs_confirmation_summary
from dwh_discovery.models import (
    AllcodeSnapshot,
    CandidateKeySearch,
    ColumnCodeMapping,
    ColumnInfo,
    ColumnProfile,
    ConstraintInfo,
    DbSnapshot,
    DiscoveryModel,
    HistoryPairAnalysis,
    KeyCheckResult,
    RelationInfo,
    Relationship,
    TableInfo,
    WatermarkRecommendation,
)
from dwh_discovery.profiler import ORDERABLE_TYPES

SCHEMA = "zz_src"
TAGS = frozenset({"LIVE", "INFERRED"})
METHODS = ("FULL", "SAMPLED", "TIMEOUT")
BAD_TAGS = (None, "", "REPO", "live", "Inferred", "UNKNOWN", " LIVE")
NAME_POOL = (
    "orderid", "acctno", "status", "lastchange", "note", "autoid", "txdate", "symbol", "phone",
    "price", "qty", "side", "zzmystery", "membercode", "logtime", "remark", "updated_at",
)
DTYPES = (
    "character varying", "text", "integer", "bigint", "numeric", "date",
    "timestamp without time zone", "boolean", "json",
)
COMMENTS = ("Khối lượng đặt", "Mã lệnh", "Ghi chú nghiệp vụ")
INFERRED_RULES = ("EXACT", "UNDERSCORE_INSENSITIVE", "KEY_SUFFIX", "ALIAS")
EXPECTED_SOURCE_CELL = {
    "DB_COMMENT": "comment DB (LIVE)",
    "ALLCODE": "Allcode_Table (LIVE)",
    "INFERRED_GENERIC": "suy luận (INFERRED)",
    "NONE": "chưa có",
}
EXPECTED_MEANING_TAG = {"DB_COMMENT": "LIVE", "ALLCODE": "LIVE", "INFERRED_GENERIC": "INFERRED"}


# ---------------------------------------------------------------------------
# Generator
# ---------------------------------------------------------------------------


@st.composite
def columns(draw, name: str, ordinal: int) -> ColumnInfo:
    dtype = draw(st.sampled_from(DTYPES))
    method = draw(st.sampled_from(METHODS))
    is_pii = draw(st.integers(0, 4)) == 0
    minv = maxv = None
    if is_pii:
        status = "SKIPPED_PII"
    elif dtype not in ORDERABLE_TYPES:
        status = "N/A"
    elif method == "TIMEOUT":
        status = "TIMEOUT"
    else:
        status = "VALUE"
        minv = draw(st.one_of(st.none(), st.text("abc019", min_size=1, max_size=5)))
        maxv = draw(st.one_of(st.none(), st.text("xyz789", min_size=1, max_size=5)))
    distinct_na = dtype == "json"
    timed_out = method == "TIMEOUT"
    null_count = None if timed_out else draw(st.integers(0, 10))
    return ColumnInfo(
        name=name, ordinal=ordinal, data_type=dtype, udt_name=None, char_max_len=None,
        num_precision=None, num_scale=None, is_nullable=True, default=None, is_identity=False,
        comment=draw(st.one_of(st.none(), st.sampled_from(COMMENTS))), is_pk=False, is_fk=False,
        is_pii=is_pii, pii_reason="token" if is_pii else None, value_class=None, source_tag="LIVE",
        profile=ColumnProfile(
            total_rows=None if timed_out else 10, null_count=null_count,
            null_ratio=None if null_count is None else null_count / 10,
            distinct_count=None if timed_out or distinct_na else draw(st.integers(0, 10)),
            distinct_na=distinct_na, min_value=minv, max_value=maxv,
            minmax_status=status,  # type: ignore[arg-type]
            method=method,  # type: ignore[arg-type]
            pg_stats=None, observed_values=None, observed_truncated=False,
        ),
        meaning=None,
    )


@st.composite
def tables(draw, name: str) -> TableInfo:
    names = draw(st.lists(st.sampled_from(NAME_POOL), min_size=1, max_size=6, unique=True))
    cols = [draw(columns(n, i + 1)) for i, n in enumerate(names)]
    cons: list[ConstraintInfo] = []
    if draw(st.booleans()):
        pk = cols[0]
        pk.is_pk, pk.is_nullable = True, False
        cons.append(ConstraintInfo(name=f"pk_{name}", type="p", columns=[pk.name],
                                   definition=f"PRIMARY KEY ({pk.name})", ref_schema=None,
                                   ref_table=None, ref_columns=[]))
    return TableInfo(
        schema=SCHEMA, name=name, comment=None, source_tag="LIVE", size_class="SMALL",
        row_count=10, row_count_method="EXACT", columns=cols, attributes=[], constraints=cons,
        indexes=[], sequences=[],
    )


def _relation(relid: int, name: str, *, core: bool, kind: str = "table") -> RelationInfo:
    view = kind == "view"
    return RelationInfo(
        relid=relid, schema=SCHEMA, name=name, kind=kind,  # type: ignore[arg-type]
        partition_of=None, partkey=None, reltuples=10, has_stats=not view,
        row_count=None if view else 10,
        row_count_method="NOT_APPLICABLE" if view else "EXACT",  # type: ignore[arg-type]
        size_class=None if view else "SMALL", stats=None, has_pk=None if view else True,
        is_core=core, is_related=False,
    )


@st.composite
def relationships(draw, tbls: list[TableInfo]) -> Relationship:
    t1, t2 = draw(st.permutations(tbls))[:2]
    c1 = draw(st.sampled_from(t1.columns)).name
    c2 = draw(st.sampled_from(t2.columns)).name
    kind = draw(st.sampled_from(("FK", "INF_KEY", "INF_NONKEY")))
    base = dict(from_table=t1.name, from_columns=[c1], to_table=t2.name, to_columns=[c2],
                composite_key=False, note=None)
    if kind == "FK":
        return Relationship(**base, kind="FK", source_tag="LIVE", match_rule="PHYSICAL_FK",
                            key_side=True, key_side_kind="PK", child_rows=None, non_null_rows=None,
                            orphan_rows=None, orphan_ratio=None, orphan_method="NOT_APPLICABLE")
    rule = draw(st.sampled_from(INFERRED_RULES))
    if kind == "INF_NONKEY":
        return Relationship(**base, kind="INFERRED", source_tag="INFERRED", match_rule=rule,
                            key_side=False, key_side_kind=None, child_rows=None,
                            non_null_rows=None, orphan_rows=None, orphan_ratio=None,
                            orphan_method="NOT_APPLICABLE")
    method = draw(st.sampled_from(METHODS))
    orphan = None if method == "TIMEOUT" else draw(st.integers(0, 8))
    return Relationship(
        **base, kind="INFERRED", source_tag="INFERRED", match_rule=rule, key_side=True,
        key_side_kind=draw(st.sampled_from(("PK", "UNIQUE", "UNIQUE_INDEX"))),
        child_rows=None if orphan is None else 10, non_null_rows=None if orphan is None else 8,
        orphan_rows=orphan, orphan_ratio=None if orphan is None else orphan / 8,
        orphan_method=method,
    )


def _key(cols: tuple[str, ...], *, ok: bool) -> KeyCheckResult:
    return KeyCheckResult(columns=cols, total=10, distinct=10 if ok else 7, null_rows=0 if ok else 1,
                          duplicate_ratio=0.0 if ok else 0.3, is_candidate_key=ok, timed_out=False)


@st.composite
def discovery_models(draw) -> DiscoveryModel:
    names = draw(st.lists(st.sampled_from(CORE_TABLES), min_size=2, max_size=4, unique=True))
    tbls = [draw(tables(n)) for n in names]
    core = {t.name: t for t in tbls}

    relations = [_relation(i + 1, t.name, core=True) for i, t in enumerate(tbls)]
    for j in range(draw(st.integers(0, 2))):
        relations.append(_relation(100 + j, f"zz_extra{j}", core=False,
                                   kind=draw(st.sampled_from(("table", "view")))))

    mappings: list[ColumnCodeMapping] = []
    for t in tbls:
        for c in t.columns:
            if not c.is_pii and draw(st.integers(0, 3)) == 0:
                ambiguous = draw(st.booleans())
                mappings.append(ColumnCodeMapping(
                    table=t.name, column=c.name, status="AMBIGUOUS" if ambiguous else "MAPPED",
                    cdname=c.name.upper(), cdtypes=["OD", "OT"] if ambiguous else ["OD"],
                    observed_values=None, observed_unmapped=None,
                ))

    cks: dict[str, CandidateKeySearch] = {}
    for t in tbls:
        if any(c.type == "p" for c in t.constraints):
            continue
        cols = [c.name for c in t.columns]
        keys = draw(st.lists(st.sampled_from(cols), max_size=2, unique=True))
        best = None
        if not keys and draw(st.booleans()):
            best = _key((cols[0],), ok=False)
        cks[t.name] = CandidateKeySearch(
            table=t.name, candidate_columns=cols, excluded_columns=[],
            checks=[_key((k,), ok=True) for k in keys] + ([best] if best else []),
            candidate_keys=[_key((k,), ok=True) for k in keys], best_non_key=best,
        )

    rels = draw(st.lists(relationships(tbls), max_size=6))
    watermarks = [
        WatermarkRecommendation(
            table=t.name, strategy=draw(st.sampled_from(("INCREMENTAL", "FULL_LOAD", "SNAPSHOT_DIFF"))),
            primary=draw(st.one_of(st.none(), st.sampled_from([c.name for c in t.columns]))),
            fallback=None, rationale="lý do minh họa",
        )
        for t in tbls if draw(st.booleans())
    ]
    history = [HistoryPairAnalysis(
        current=tbls[0].name, history=tbls[1].name, common_columns=[], only_current=[],
        only_history=[], evidence={"zz": "1"}, description="Mô tả suy luận minh họa",
    )]

    annotate_tables(core, mappings, cks, [])
    snap = DbSnapshot(
        env_label="DEV", host="<host>", port=1, dbname="zzdb", source_schema=SCHEMA, status="OK",
        server_version="16.6", discovered_at=datetime(2026, 1, 15, 8, 0, 0), is_superuser=True,
        session_settings={}, table_count=len(relations), partition_child_count=0, baseline_diffs=[],
        relations=relations, core_tables=core, missing_core=[], pk_baseline=[], candidate_keys=cks,
        relationships=rels,
        allcode=AllcodeSnapshot(location=(SCHEMA, "allcode"), columns=["cdtype", "cdname", "cdval"],
                                names=[], values=[], note=None),
    )
    return DiscoveryModel(
        snapshot=snap, ddl={t.name: build_ddl(t) for t in tbls}, watermarks=watermarks,
        history_pairs=history, column_codes=mappings, business_map=[],
        needs_confirmation=needs_confirmation_summary(core, mappings), risks=[],
        decision_impacts=[], regeneration=None,
    )


# ---------------------------------------------------------------------------
# Parse Markdown
# ---------------------------------------------------------------------------


def _between(text: str, start: str, end: str | None = None) -> str:
    rest = text[text.index(start) + len(start):]
    if end is not None and end in rest:
        rest = rest[: rest.index(end)]
    return rest


def _cells(line: str) -> list[str]:
    return [md_unescape(seg[1:-1]) for seg in line[1:-1].split("|")]


def _rows(chunk: str) -> list[list[str]]:
    """Dòng dữ liệu của mọi bảng Markdown trong ``chunk`` (bỏ header và dòng phân cách)."""
    out: list[list[str]] = []
    pos_in_table = 0
    for line in chunk.splitlines():
        if line.startswith("|"):
            pos_in_table += 1
            if pos_in_table > 2:
                out.append(_cells(line))
        else:
            pos_in_table = 0
    return out


def _ends_with_method(cell: str, method: str) -> bool:
    return cell.endswith(f" ({method})")


# ---------------------------------------------------------------------------
# Kiểm tra từng tài liệu
# ---------------------------------------------------------------------------


def _check_source_schema(model: DiscoveryModel, text: str) -> None:
    toc = [r for r in _rows(_between(text, "## Mục lục", "\n## ")) if len(r) == 5]
    assert sorted(r[0] for r in toc) == sorted(model.snapshot.core_tables)
    assert all(r[2] == "LIVE" for r in toc)
    for t in model.snapshot.core_tables.values():
        section = _between(text, f"\n## {t.schema}.{t.name}\n", "\n## ")
        info = {r[0]: r[1] for r in _rows(section) if len(r) == 2}
        assert info["Fact_Source_Tag"] == t.source_tag == "LIVE"
        rows = [r for r in _rows(_between(section, "### Cột\n", "### Constraint")) if len(r) == 9]
        assert len(rows) == len(t.columns)
        by_col = {(r[0], r[1]): r for r in rows}
        for c in t.columns:
            tag = by_col[(str(c.ordinal), c.name)][-1]
            assert tag in TAGS and tag == c.source_tag == "LIVE"
        assert f"### DDL tái dựng từ catalog ({model.ddl[t.name].source_tag})" in section
        assert model.ddl[t.name].source_tag == "LIVE"


def _check_data_dictionary(model: DiscoveryModel, text: str) -> None:
    sec2 = _between(text, "## 2. Từ điển cột theo bảng", "\n## 3. ")
    for t in model.snapshot.core_tables.values():
        rows = [r for r in _rows(_between(sec2, f"### {t.name}\n", "\n### ")) if len(r) == 11]
        assert len(rows) == len(t.columns)
        by_col = {(r[0], r[1]): r for r in rows}
        for c in t.columns:
            r = by_col[(str(c.ordinal), c.name)]
            m = c.profile.method
            assert r[5] in TAGS and r[5] == c.source_tag
            src = c.meaning.source
            assert r[4] == EXPECTED_SOURCE_CELL[src]
            if src in EXPECTED_MEANING_TAG:
                assert c.meaning.source_tag == EXPECTED_MEANING_TAG[src]
            assert _ends_with_method(r[7], m) and _ends_with_method(r[8], m)
            kind = minmax_kind(c)
            if kind == "VALUE":
                for cell, v in ((r[9], c.profile.min_value), (r[10], c.profile.max_value)):
                    assert cell == f"{EMPTY_CELL if v is None else v} ({m})"
            else:
                assert r[9] == r[10] == kind

    items = model.needs_confirmation
    sec5 = _between(text, "## 5. Tổng hợp cột cần xác nhận", "\n## 6. ")
    rows = [r for r in _rows(sec5) if len(r) == 7]
    assert len(rows) == len(items)
    for r, item in zip(rows, items):
        col = next(c for c in model.snapshot.core_tables[item.table].columns if c.name == item.column)
        assert (r[0], r[1]) == (item.table, item.column)
        assert item.method == col.profile.method
        assert _ends_with_method(r[3], item.method) and _ends_with_method(r[4], item.method)


def _check_discovery(model: DiscoveryModel, text: str) -> None:
    snap = model.snapshot
    inv = {r[0]: r for r in _rows(_between(text, "## 2. Inventory schema", "### 2.1.")) if len(r) == 9}
    assert set(inv) == {rel.name for rel in snap.relations}
    for rel in snap.relations:
        assert inv[rel.name][-1] in TAGS and inv[rel.name][-1] == rel.source_tag == "LIVE"

    # Candidate_Business_Key
    ck_rows = _rows(_between(text, "### 4.2.", "### 4.3."))
    found = [r for r in ck_rows if len(r) == 7]
    none = [r for r in ck_rows if len(r) == 9]
    searches = snap.candidate_keys.values()
    assert len(found) == sum(len(s.candidate_keys) for s in searches)
    assert len(none) == sum(1 for s in searches if not s.candidate_keys)
    assert all(r[5] == "INFERRED" for r in found) and all(r[8] == "INFERRED" for r in none)

    # Quan hệ
    fks = [r for r in snap.relationships if r.kind == "FK"]
    inf_key = [r for r in snap.relationships if r.kind == "INFERRED" and r.key_side]
    inf_nonkey = [r for r in snap.relationships if r.kind == "INFERRED" and not r.key_side]
    fk_rows = [r for r in _rows(_between(text, "### 5.1.", "### 5.2.")) if len(r) == 6]
    assert len(fk_rows) == len(fks) and all(r[4] == "LIVE" for r in fk_rows)
    key_rows = [r for r in _rows(_between(text, "### 5.2.", "### 5.3.")) if len(r) == 13]
    assert len(key_rows) == len(inf_key) and all(r[11] == "INFERRED" for r in key_rows)
    row_methods = []
    for r in key_rows:
        method = r[7].rsplit("(", 1)[1].rstrip(")")
        assert all(_ends_with_method(cell, method) for cell in r[7:11])
        row_methods.append(method)
    assert Counter(row_methods) == Counter(r.orphan_method for r in inf_key)
    nonkey_rows = [r for r in _rows(_between(text, "### 5.4.", "\n## 6.")) if len(r) == 7]
    assert len(nonkey_rows) == len(inf_nonkey) and all(r[5] == "INFERRED" for r in nonkey_rows)
    er = _between(text, "```mermaid\n", "```")
    for line in er.splitlines()[1:]:
        if "%%" in line:
            continue
        label_tag = line.rsplit("(", 1)[1].split(",", 1)[0]
        assert label_tag in TAGS
        assert ("||--" in line) == (label_tag == "LIVE")

    # Watermark
    wm_rows = [r for r in _rows(_between(text, "## 7. Watermark_Column", "### 7.1.")) if len(r) == 6]
    assert len(wm_rows) == len(model.watermarks) and all(r[-1] == "INFERRED" for r in wm_rows)
    for r in [r for r in _rows(_between(text, "### 7.1.", "\n## 8.")) if len(r) == 8]:
        col = next(c for c in snap.core_tables[r[0]].columns if c.name == r[1])
        assert all(_ends_with_method(cell, col.profile.method) for cell in r[4:7])

    for h in model.history_pairs:
        assert f"### {h.current} / {h.history} ({h.source_tag})" in text
        assert h.source_tag == "INFERRED"


def _check_project_plan(model: DiscoveryModel, text: str) -> None:
    for s in model.snapshot.candidate_keys.values():
        assert s.source_tag == "INFERRED"
        if s.candidate_keys:
            assert text.count(f"của bảng {s.table} [INFERRED]") == len(s.candidate_keys)
    for h in model.history_pairs:
        assert f"{h.current}/{h.history}: ETL" in text and "[INFERRED]." in text


# ---------------------------------------------------------------------------
# Mục bị đổi tag thành giá trị không hợp lệ
# ---------------------------------------------------------------------------


def _targets(model: DiscoveryModel) -> dict[str, list[object]]:
    snap = model.snapshot
    tbls = list(snap.core_tables.values())
    rels = snap.relationships
    out: dict[str, list[object]] = {
        "table": tbls,
        "column": [c for t in tbls for c in t.columns],
        "relation": list(snap.relations),
        "ddl": list(model.ddl.values()),
        "history": list(model.history_pairs),
        "candidate_key": list(snap.candidate_keys.values()),
        "watermark": list(model.watermarks),
        "fk": [r for r in rels if r.kind == "FK"],
        "inferred_key": [r for r in rels if r.kind == "INFERRED" and r.key_side],
        "inferred_nonkey": [r for r in rels if r.kind == "INFERRED" and not r.key_side],
        "meaning": [c.meaning for t in tbls for c in t.columns
                    if c.meaning is not None and c.meaning.source != "NONE"],
    }
    return {k: v for k, v in out.items() if v}


# ---------------------------------------------------------------------------
# Property 20
# ---------------------------------------------------------------------------


@settings(max_examples=100, deadline=None)
@given(model=discovery_models(), data=st.data())
def test_every_rendered_item_has_valid_source_tag_and_method(model: DiscoveryModel, data) -> None:
    """**Validates: Requirements 8.8, 11.4, 11.5, 16.1**"""
    docs = render_all(model)
    _check_discovery(model, docs["DATABASE_DISCOVERY.md"])
    _check_source_schema(model, docs["SOURCE_SCHEMA.md"])
    _check_data_dictionary(model, docs["DATA_DICTIONARY.md"])
    _check_project_plan(model, docs["PROJECT_PLAN.md"])

    targets = _targets(model)
    kind = data.draw(st.sampled_from(sorted(targets)), label="target kind")
    item = data.draw(st.sampled_from(targets[kind]), label="target item")
    item.source_tag = data.draw(st.sampled_from(BAD_TAGS), label="bad tag")  # type: ignore[attr-defined]
    with pytest.raises(MissingSourceTag):
        render_all(model)
