"""Property 15: Mapping_Checker khớp mô hình tham chiếu.

**Validates: Requirements 2.1, 2.2, 2.3, 2.4, 2.5, 2.6, 2.7, 2.8, 2.9, 3.6, 10.5, 25.3**

Sinh một kịch bản sạch (Phase1_Snapshot thu gọn, Confirmed_Meanings_File, catalog ``dwh`` kèm bảng
nhiễu ngoài schema ``dwh``, Source_Mapping_File nhất quán với catalog và đủ ``EXPECTED_DROPPED``) rồi
áp một chuỗi đột biến ngẫu nhiên: mục trùng, thiếu mục, mục thừa, cột catalog thừa/thiếu, phân loại sai,
Source_Column thiếu nguồn, Derived_Column thiếu ``derivation``/``inputs``, Technical_Column sai
``technical_kind``, cột nguồn không có trong snapshot, cột nguồn PII (snapshot hoặc meanings), kiểu khác
độ dài/precision/scale, cột nguồn mất ``type_sql``, input DWH hoặc lookup không tồn tại, cờ
``fact_grain_date``, Dropped_Attribute thiếu/thừa/lặp/thiếu bằng chứng, và thay một mục bằng mục ngẫu
nhiên. Kiểm tra:

- tập ``(mã, bảng, cột)`` của ``validate_offline``, ``check_against_catalog`` và
  ``run_mapping_checker`` bằng đúng tập do mô hình tham chiếu viết độc lập trong file này tính;
- kết quả đã sắp xếp, không lặp; Mapping_Checker đạt khi và chỉ khi tập đó rỗng; kịch bản không đột
  biến luôn đạt;
- ``parse_mapping(render_mapping(m)) == m`` và render xác định, cả với chuỗi Unicode tùy ý.

Toàn bộ tên bảng/cột nguồn là tổng hợp; không đọc file nào.
"""

from __future__ import annotations

import dataclasses
from collections import Counter
from datetime import date
from typing import Any

from hypothesis import HealthCheck, event, given, settings
from hypothesis import strategies as st

from dwh_warehouse.mapping import (
    EXPECTED_DROPPED,
    DroppedAttribute,
    DwhInput,
    GeneratedInput,
    Lookup,
    MappingEntry,
    OpenQuestion,
    PaStatus,
    SourceInput,
    SourceMapping,
    SourceRef,
    check_against_catalog,
    parse_mapping,
    render_mapping,
    run_mapping_checker,
    snapshot_from_raw,
    validate_offline,
)
from dwh_warehouse.models import CatalogSnapshot, ColumnSpec, TableSpec

_SETTINGS = settings(
    max_examples=300,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)

# Hằng của mô hình tham chiếu: viết lại theo đặc tả, không import từ module được kiểm.
REF_CLASSIFICATIONS = frozenset({"SOURCE_COLUMN", "TECHNICAL_COLUMN", "DERIVED_COLUMN"})
REF_DERIVATIONS = frozenset({"DIMENSION_LOOKUP", "DATE_KEY", "TIME_KEY", "CALENDAR_ATTRIBUTE", "AGGREGATE"})
REF_TECHNICAL_KINDS = frozenset({"SURROGATE_KEY", "SCD2", "AUDIT"})
REF_GENERATED = ("DATE_RANGE", "SECONDS_OF_DAY")
REF_GRAIN_TABLES = frozenset({"fact_orders", "fact_order_events", "fact_trades"})

# Tên nguồn tổng hợp.
SRC_TABLES = ("src_alpha", "src_beta", "src_gamma")
GHOST_TABLE = "src_ghost"
SRC_COLS = ("col_one", "col_two", "col_three", "col_four")
GHOST_COL = "col_ghost"
ALL_SRC_REFS = tuple((t, c) for t in (*SRC_TABLES, GHOST_TABLE) for c in (*SRC_COLS, GHOST_COL))

DWH_TABLES = ("dim_aa", "dim_bb", "fact_orders", "fact_order_events", "fact_trades",
              "fact_daily_trading_summary")
DWH_COLS = ("k_a", "k_b", "k_c", "k_d", "k_e")
GHOST_DWH_COL = "zz_ghost"
TYPES = (
    "integer", "bigint", "date", "text", "character varying(20)", "character varying(30)",
    "numeric(20,6)", "numeric(18,6)", "numeric(20,4)", "timestamp(3) without time zone",
)
NON_DWH_SCHEMAS = ("etl", "staging_x")
EVIDENCE = ("E-01", "PA-05: đã xác nhận", "xem mục 4 – bằng chứng")


# ---------------------------------------------------------------------------
# Kịch bản
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class Scenario:
    snap: dict[str, dict[str, tuple[str | None, bool]]]      # bảng → cột → (type_sql, is_pii)
    meanings: dict[str, bool]                                 # "<bảng>.<cột>" → is_pii
    entries: list[MappingEntry]
    catalog: dict[tuple[str, str], str]                       # (bảng dwh, cột) → format_type
    noise: dict[tuple[str, str], dict[str, str]]              # (schema khác dwh, bảng) → cột → kiểu
    dropped: list[DroppedAttribute]
    pa: tuple[PaStatus, ...]
    questions: tuple[OpenQuestion, ...]


def _is_pii(snap: dict, meanings: dict, t: str, c: str) -> bool:
    info = snap.get(t, {}).get(c)
    return (info is not None and info[1]) or meanings.get(f"{t}.{c}", False)


_opt_text = st.one_of(st.none(), st.sampled_from(["vai trò", "NATURAL_KEY", "ghi chú | `x`"]))


@st.composite
def clean_scenarios(draw) -> Scenario:
    snap: dict[str, dict[str, tuple[str | None, bool]]] = {}
    for t in sorted(draw(st.sets(st.sampled_from(SRC_TABLES), min_size=1))):
        cols = sorted(draw(st.sets(st.sampled_from(SRC_COLS), min_size=1)))
        snap[t] = {c: (draw(st.sampled_from((*TYPES, None))), draw(st.booleans())) for c in cols}
    meanings = draw(st.dictionaries(st.sampled_from([f"{t}.{c}" for t, c in ALL_SRC_REFS]),
                                    st.booleans(), max_size=5))
    clean_src = [(t, c) for t, cols in snap.items() for c, (ty, _) in cols.items()
                 if ty is not None and not _is_pii(snap, meanings, t, c)]

    keys = sorted(draw(st.sets(st.tuples(st.sampled_from(DWH_TABLES), st.sampled_from(DWH_COLS)),
                               min_size=1, max_size=10)))
    grain_keys = {min(k for k in keys if k[0] == t) for t in REF_GRAIN_TABLES if any(k[0] == t for k in keys)}

    input_opts = [st.sampled_from(REF_GENERATED).map(GeneratedInput),
                  st.sampled_from(keys).map(lambda k: DwhInput(*k))]
    if clean_src:
        input_opts.append(st.sampled_from(clean_src).map(lambda r: SourceInput(*r)))
    clean_inputs = st.lists(st.one_of(*input_opts), min_size=1, max_size=3).map(tuple)

    entries: list[MappingEntry] = []
    catalog: dict[tuple[str, str], str] = {}
    for k in keys:
        t, c = k
        extra = {"role": draw(_opt_text), "note": draw(_opt_text)}
        if k in grain_keys:
            e = MappingEntry(t, c, "DERIVED_COLUMN", derivation="DATE_KEY", inputs=draw(clean_inputs),
                             fact_grain_date=True, **extra)
            ty = "integer"
        else:
            kinds = ["TECHNICAL_COLUMN", "DERIVED_COLUMN"] + (["SOURCE_COLUMN"] * 3 if clean_src else [])
            cls = draw(st.sampled_from(kinds))
            fgd = draw(st.sampled_from([None, False]))
            ty = draw(st.sampled_from(TYPES))
            if cls == "SOURCE_COLUMN":
                st_, sc_ = draw(st.sampled_from(clean_src))
                e = MappingEntry(t, c, cls, source=SourceRef(st_, sc_), fact_grain_date=fgd, **extra)
                ty = snap[st_][sc_][0]
            elif cls == "TECHNICAL_COLUMN":
                e = MappingEntry(t, c, cls, technical_kind=draw(st.sampled_from(sorted(REF_TECHNICAL_KINDS))),
                                 fact_grain_date=fgd, **extra)
            else:
                lookup = draw(st.one_of(st.none(), st.sampled_from(keys).map(lambda x: Lookup(*x))))
                e = MappingEntry(t, c, cls, derivation=draw(st.sampled_from(sorted(REF_DERIVATIONS))),
                                 inputs=draw(clean_inputs), fact_grain_date=fgd, lookup=lookup, **extra)
        entries.append(e)
        catalog[k] = ty
    entries = draw(st.permutations(entries))

    noise: dict[tuple[str, str], dict[str, str]] = {}
    for s, t in draw(st.sets(st.tuples(st.sampled_from(NON_DWH_SCHEMAS),
                                       st.sampled_from((*DWH_TABLES, "etl_job_log"))), max_size=3)):
        noise[(s, t)] = draw(st.dictionaries(st.sampled_from((*DWH_COLS, "zz_noise")), st.sampled_from(TYPES),
                                             min_size=1, max_size=3))

    dropped = [DroppedAttribute(t, a, draw(st.sampled_from([None, "", "LOẠI"])), draw(st.sampled_from(EVIDENCE)))
               for t, a in draw(st.permutations(sorted(EXPECTED_DROPPED)))]
    pa = (PaStatus("PA-01", "Đã giải quyết", draw(st.sampled_from([None, "", "Đồng ý"]))),)
    questions = (OpenQuestion("Q-P2-01", "Câu một?", "Đã trả lời", "ok"),
                 OpenQuestion("Q-P2-05", "Câu năm?", "Mở", None))
    return Scenario(snap, meanings, list(entries), catalog, noise, dropped, pa, questions)


# ---------------------------------------------------------------------------
# Đột biến
# ---------------------------------------------------------------------------

_any_input = st.one_of(
    st.sampled_from(REF_GENERATED).map(GeneratedInput),
    st.sampled_from(ALL_SRC_REFS).map(lambda r: SourceInput(*r)),
    st.tuples(st.sampled_from(DWH_TABLES), st.sampled_from((*DWH_COLS, GHOST_DWH_COL))).map(lambda k: DwhInput(*k)),
)


def _random_entry(table: str, column: str):
    return st.builds(
        MappingEntry,
        dwh_table=st.just(table),
        dwh_column=st.just(column),
        classification=st.sampled_from([*sorted(REF_CLASSIFICATIONS), "MYSTERY"]),
        source=st.one_of(st.none(), st.builds(
            SourceRef,
            st.one_of(st.none(), st.sampled_from((*SRC_TABLES, GHOST_TABLE))),
            st.one_of(st.none(), st.sampled_from((*SRC_COLS, GHOST_COL))))),
        role=_opt_text,
        note=st.none(),
        derivation=st.one_of(st.none(), st.sampled_from([*sorted(REF_DERIVATIONS), "GUESS"])),
        inputs=st.one_of(st.none(), st.lists(_any_input, max_size=3).map(tuple)),
        fact_grain_date=st.sampled_from([None, True, False]),
        lookup=st.one_of(st.none(), st.builds(Lookup, st.sampled_from(DWH_TABLES),
                                              st.sampled_from((*DWH_COLS, GHOST_DWH_COL)))),
        technical_kind=st.one_of(st.none(), st.sampled_from([*sorted(REF_TECHNICAL_KINDS), "BOGUS"])),
    )


MUTATIONS = (
    "dup_entry", "drop_entry", "extra_entry", "drop_catalog", "extra_catalog", "bad_classification",
    "source_incomplete", "derived_incomplete", "technical_bad", "source_ref", "source_pii", "input_ref",
    "type_change",
    "drop_type_sql", "pii_flip", "meaning_flip", "dwh_input_ghost", "lookup_ghost", "grain_flag",
    "chaos_entry", "dropped_remove", "dropped_extra", "dropped_dup", "dropped_evidence",
)


def _mutate(data, sc: Scenario, name: str) -> None:
    d = data.draw
    if name == "drop_catalog":
        if sc.catalog:
            del sc.catalog[d(st.sampled_from(sorted(sc.catalog)))]
        return
    if name == "extra_catalog":
        sc.catalog[(d(st.sampled_from(DWH_TABLES)), f"zz_cat_{d(st.integers(0, 3))}")] = d(st.sampled_from(TYPES))
        return
    # Ưu tiên cột đang được Source_Column tham chiếu để TYPE_MISMATCH/PII xuất hiện thường xuyên.
    src_keys = sorted({(e.dwh_table, e.dwh_column) for e in sc.entries
                       if e.classification == "SOURCE_COLUMN" and (e.dwh_table, e.dwh_column) in sc.catalog})
    src_refs = sorted({r for e in sc.entries for r in _full_refs(e)
                       if r[0] in sc.snap and r[1] in sc.snap[r[0]]})
    if name == "type_change":
        pool = src_keys or sorted(sc.catalog)
        if pool:
            k = d(st.sampled_from(pool))
            sc.catalog[k] = d(st.sampled_from([ty for ty in TYPES if ty != sc.catalog[k]]))
        return
    if name in ("drop_type_sql", "pii_flip"):
        if src_refs and d(st.booleans()):
            t, c = d(st.sampled_from(src_refs))
        else:
            t = d(st.sampled_from(sorted(sc.snap)))
            c = d(st.sampled_from(sorted(sc.snap[t])))
        ty, pii = sc.snap[t][c]
        sc.snap[t][c] = (None, pii) if name == "drop_type_sql" else (ty, not pii)
        return
    if name == "meaning_flip":
        t, c = d(st.sampled_from(ALL_SRC_REFS))
        sc.meanings[f"{t}.{c}"] = d(st.booleans())
        return
    if name == "extra_entry":
        sc.entries.append(MappingEntry(d(st.sampled_from(DWH_TABLES)), f"zz_extra_{d(st.integers(0, 3))}",
                                       "TECHNICAL_COLUMN", technical_kind="AUDIT"))
        return
    if name.startswith("dropped_"):
        if name == "dropped_extra":
            sc.dropped.append(DroppedAttribute(d(st.sampled_from((*DWH_TABLES, "dim_zz"))),
                                               d(st.sampled_from(["is_trading_day", "member_key", "zz_attr"])),
                                               "LOẠI", "E-99"))
        elif sc.dropped:
            i = d(st.integers(0, len(sc.dropped) - 1))
            if name == "dropped_remove":
                sc.dropped.pop(i)
            elif name == "dropped_dup":
                sc.dropped.append(sc.dropped[i])
            else:
                sc.dropped[i] = dataclasses.replace(sc.dropped[i], evidence=d(st.sampled_from([None, "", "   "])))
        return

    if not sc.entries:
        return
    i = d(st.integers(0, len(sc.entries) - 1))
    e = sc.entries[i]
    rep = dataclasses.replace
    if name == "dup_entry":
        sc.entries.insert(d(st.integers(0, len(sc.entries))), rep(e, note=d(_opt_text)))
    elif name == "drop_entry":
        sc.entries.pop(i)
    elif name == "bad_classification":
        sc.entries[i] = rep(e, classification=d(st.sampled_from(
            ["MYSTERY", "source_column", *sorted(REF_CLASSIFICATIONS)])))
    elif name == "source_incomplete":
        sc.entries[i] = rep(e, classification="SOURCE_COLUMN", source=d(st.sampled_from(
            [None, SourceRef(None, None), SourceRef(SRC_TABLES[0], None), SourceRef(None, SRC_COLS[0])])))
    elif name == "derived_incomplete":
        sc.entries[i] = rep(e, classification="DERIVED_COLUMN",
                            derivation=d(st.sampled_from([None, "GUESS", *sorted(REF_DERIVATIONS)])),
                            inputs=d(st.sampled_from([None, (), e.inputs])))
    elif name == "technical_bad":
        sc.entries[i] = rep(e, classification="TECHNICAL_COLUMN",
                            technical_kind=d(st.sampled_from([None, "BOGUS", "surrogate_key"])))
    elif name == "source_ref":
        sc.entries[i] = rep(e, source=SourceRef(*d(st.sampled_from(ALL_SRC_REFS))))
    elif name == "source_pii":
        pii_refs = sorted({(t, c) for t, c in ALL_SRC_REFS if _is_pii(sc.snap, sc.meanings, t, c)})
        if pii_refs:
            ref = d(st.sampled_from(pii_refs))
            if d(st.booleans()):
                sc.entries[i] = rep(e, source=SourceRef(*ref))
            else:
                sc.entries[i] = rep(e, inputs=(*(e.inputs or ()), SourceInput(*ref)))
    elif name == "input_ref":
        sc.entries[i] = rep(e, inputs=(*(e.inputs or ()), SourceInput(*d(st.sampled_from(ALL_SRC_REFS)))))
    elif name == "dwh_input_ghost":
        sc.entries[i] = rep(e, inputs=(*(e.inputs or ()), DwhInput(d(st.sampled_from(DWH_TABLES)), GHOST_DWH_COL)))
    elif name == "lookup_ghost":
        sc.entries[i] = rep(e, lookup=Lookup(d(st.sampled_from(DWH_TABLES)),
                                             d(st.sampled_from((*DWH_COLS, GHOST_DWH_COL)))))
    elif name == "grain_flag":
        sc.entries[i] = rep(e, fact_grain_date=d(st.sampled_from([None, True, False])))
    elif name == "chaos_entry":
        sc.entries[i] = d(_random_entry(e.dwh_table, e.dwh_column))
    else:  # pragma: no cover
        raise AssertionError(name)


# ---------------------------------------------------------------------------
# Dựng đầu vào cho Mapping_Checker
# ---------------------------------------------------------------------------


def _mapping(sc: Scenario) -> SourceMapping:
    return SourceMapping("dwh-source-mapping", 1, "2026-01-01", tuple(sc.entries), tuple(sc.dropped),
                         sc.pa, sc.questions)


def _raw_snapshot(sc: Scenario, as_list: bool) -> dict[str, Any]:
    tables = [
        {
            "name": t,
            "columns": [{"name": c, "is_pii": pii} for c, (_, pii) in cols.items()],
            "attributes": [{"name": c, "type_sql": ty} for c, (ty, _) in cols.items() if ty is not None],
        }
        for t, cols in sorted(sc.snap.items())
    ]
    core: Any = tables if as_list else {tb["name"]: tb for tb in tables}
    return {"source_schema": "src_schema_synth", "core_tables": core}


def _catalog(sc: Scenario) -> CatalogSnapshot:
    grouped: dict[tuple[str, str], dict[str, str]] = {}
    for (t, c), ty in sorted(sc.catalog.items()):
        grouped.setdefault(("dwh", t), {})[c] = ty
    for key, cols in sc.noise.items():
        grouped.setdefault(key, {}).update(cols)
    specs = {
        f"{s}.{t}": TableSpec(s, t, None, tuple(ColumnSpec(c, ty, False, "", None, None) for c, ty in cols.items()),
                              (), ())
        for (s, t), cols in grouped.items()
    }
    return CatalogSnapshot(frozenset({"dwh", *NON_DWH_SCHEMAS}), specs)


# ---------------------------------------------------------------------------
# Mô hình tham chiếu
# ---------------------------------------------------------------------------

Triple = tuple[str, str, Any]


def _full_refs(e: MappingEntry) -> list[tuple[str, str]]:
    refs = []
    if e.source is not None and e.source.table is not None and e.source.column is not None:
        refs.append((e.source.table, e.source.column))
    refs.extend((x.source_table, x.source_column) for x in (e.inputs or ()) if isinstance(x, SourceInput))
    return refs


def ref_offline(sc: Scenario) -> set[Triple]:
    out: set[Triple] = set()
    keys = [(e.dwh_table, e.dwh_column) for e in sc.entries]
    out |= {("DUPLICATE_ENTRY", t, c) for (t, c), n in Counter(keys).items() if n >= 2}

    for e in sc.entries:
        k = (e.dwh_table, e.dwh_column)
        if e.classification == "SOURCE_COLUMN":
            bad = e.source is None or e.source.table is None or e.source.column is None
        elif e.classification == "DERIVED_COLUMN":
            bad = e.derivation not in REF_DERIVATIONS or not e.inputs
        elif e.classification == "TECHNICAL_COLUMN":
            bad = e.technical_kind not in REF_TECHNICAL_KINDS
        else:
            bad = True
        if bad:
            out.add(("BAD_CLASSIFICATION", *k))
        for t, c in _full_refs(e):
            if t not in sc.snap or c not in sc.snap[t]:
                out.add(("SOURCE_NOT_IN_SNAPSHOT", *k))
            if _is_pii(sc.snap, sc.meanings, t, c):
                out.add(("PII_REFERENCED", *k))

    pairs = Counter((x.plan_table, x.attribute) for x in sc.dropped)
    for p, n in pairs.items():
        if p not in EXPECTED_DROPPED or n >= 2:
            out.add(("DROPPED_MISMATCH", *p))
    out |= {("DROPPED_MISMATCH", *p) for p in EXPECTED_DROPPED if p not in pairs}
    out |= {("DROPPED_MISMATCH", x.plan_table, x.attribute)
            for x in sc.dropped if x.evidence is None or x.evidence.strip() == ""}

    for t in {e.dwh_table for e in sc.entries}:
        flagged = [e for e in sc.entries if e.dwh_table == t and e.fact_grain_date is True]
        if t in REF_GRAIN_TABLES:
            ok = (len(flagged) == 1 and flagged[0].classification == "DERIVED_COLUMN"
                  and flagged[0].derivation == "DATE_KEY")
        else:
            ok = not flagged
        if not ok:
            out.add(("FACT_GRAIN_DATE", t, None))
    return out


def _ref_widened_or_equal(src: str | None, dwh: str) -> bool:
    """Bằng nguyên văn, hoặc cả hai ``character varying(n)`` và DWH không hẹp hơn (PA-UC-14)."""
    if src is None:
        return False
    if src == dwh:
        return True
    prefix = "character varying("
    if not (src.startswith(prefix) and dwh.startswith(prefix) and src.endswith(")") and dwh.endswith(")")):
        return False
    n_src, n_dwh = src[len(prefix):-1], dwh[len(prefix):-1]
    return n_src.isdigit() and n_dwh.isdigit() and int(n_dwh) >= int(n_src)


def ref_catalog(sc: Scenario) -> set[Triple]:
    out: set[Triple] = set()
    cat = sc.catalog
    mapped = {(e.dwh_table, e.dwh_column) for e in sc.entries}
    out |= {("COLUMN_NOT_IN_MAPPING", *k) for k in cat if k not in mapped}
    out |= {("MAPPING_NOT_IN_CATALOG", *k) for k in mapped if k not in cat}
    for e in sc.entries:
        k = (e.dwh_table, e.dwh_column)
        if (e.classification == "SOURCE_COLUMN" and k in cat and e.source is not None
                and e.source.table is not None and e.source.column is not None):
            info = sc.snap.get(e.source.table, {}).get(e.source.column)
            if info is not None and not _ref_widened_or_equal(info[0], cat[k]):
                out.add(("TYPE_MISMATCH", *k))
        targets = [(x.dwh_table, x.dwh_column) for x in (e.inputs or ()) if isinstance(x, DwhInput)]
        if e.lookup is not None:
            targets.append((e.lookup.dimension, e.lookup.natural_key))
        if any(tk not in cat for tk in targets):
            out.add(("DWH_INPUT_UNKNOWN", *k))
    return out


def _triples(findings) -> set[Triple]:
    return {(f.code, f.dwh_table, f.dwh_column) for f in findings}


def _assert_sorted_unique(findings) -> None:
    assert findings == sorted(set(findings))


# ---------------------------------------------------------------------------
# Property
# ---------------------------------------------------------------------------


@_SETTINGS
@given(sc=clean_scenarios(), data=st.data())
def test_mapping_checker_matches_reference_model(sc: Scenario, data) -> None:
    muts = data.draw(st.lists(st.sampled_from(MUTATIONS), max_size=6), label="mutations")
    for name in muts:
        _mutate(data, sc, name)

    m = _mapping(sc)
    raw = _raw_snapshot(sc, as_list=data.draw(st.booleans(), label="core_tables_as_list"))
    snapshot = snapshot_from_raw(raw) if data.draw(st.booleans(), label="parsed_snapshot") else raw
    meanings: Any = {"columns": {k: {"meaning": "nghĩa", "is_pii": v} for k, v in sorted(sc.meanings.items())}}
    if not any(sc.meanings.values()) and data.draw(st.booleans(), label="meanings_none"):
        meanings = None
    catalog = _catalog(sc)

    offline = validate_offline(m, snapshot, meanings)
    online = check_against_catalog(m, catalog, snapshot)
    combined = run_mapping_checker(m, catalog, snapshot, meanings)
    for fs in (offline, online, combined):
        _assert_sorted_unique(fs)

    exp_offline, exp_online = ref_offline(sc), ref_catalog(sc)
    for code in sorted({c for c, _, _ in exp_offline | exp_online}):
        event(f"finding {code}")
    assert _triples(offline) == exp_offline
    assert _triples(online) == exp_online
    assert _triples(combined) == exp_offline | exp_online
    assert (combined == []) == (not (exp_offline | exp_online))
    # Bảng ngoài schema dwh không bao giờ sinh finding catalog.
    assert all(f.dwh_table != "etl_job_log" for f in online)
    if not muts:
        assert combined == []

    text = render_mapping(m)
    assert parse_mapping(text) == m
    assert render_mapping(parse_mapping(text)) == text


# Round trip với chuỗi Unicode tùy ý (|, xuống dòng, backtick, dấu tiếng Việt...).
_TXT = st.text(st.characters(blacklist_categories=("Cs",)), min_size=1, max_size=12)
_ANY_TXT = st.text(st.characters(blacklist_categories=("Cs",)), max_size=12)
_OPT_TXT = st.one_of(st.none(), _TXT)
_OPT_ANY = st.one_of(st.none(), _ANY_TXT)

_rt_input = st.one_of(
    st.sampled_from(REF_GENERATED).map(GeneratedInput),
    st.builds(SourceInput, _TXT, _TXT),
    st.builds(DwhInput, _TXT, _TXT),
)
_rt_entry = st.builds(
    MappingEntry,
    dwh_table=_TXT, dwh_column=_TXT, classification=_TXT,
    source=st.one_of(st.none(), st.builds(SourceRef, _OPT_TXT, _OPT_TXT)),
    role=_OPT_TXT, note=_OPT_TXT, derivation=_OPT_TXT,
    inputs=st.one_of(st.none(), st.lists(_rt_input, max_size=3).map(tuple)),
    fact_grain_date=st.sampled_from([None, True, False]),
    lookup=st.one_of(st.none(), st.builds(Lookup, _TXT, _TXT)),
    technical_kind=_OPT_TXT,
)
_rt_mapping = st.builds(
    SourceMapping,
    format=st.just("dwh-source-mapping"),
    version=st.just(1),
    load_start_date=st.dates(min_value=date(1000, 1, 1)).map(date.isoformat),
    columns=st.lists(_rt_entry, max_size=5).map(tuple),
    dropped_attributes=st.lists(st.builds(DroppedAttribute, _TXT, _TXT, _OPT_ANY, _OPT_ANY), max_size=4).map(tuple),
    pa_status=st.lists(st.builds(PaStatus, _TXT, _TXT, _OPT_ANY, _OPT_ANY), max_size=3).map(tuple),
    open_questions=st.lists(st.builds(OpenQuestion, _TXT, _TXT, _TXT, _OPT_ANY), max_size=3).map(tuple),
)


@_SETTINGS
@given(m=_rt_mapping)
def test_render_parse_round_trip(m: SourceMapping) -> None:
    text = render_mapping(m)
    assert parse_mapping(text) == m
    assert render_mapping(parse_mapping(text)) == text
