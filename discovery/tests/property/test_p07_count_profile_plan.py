"""Property test cho kế hoạch đếm dòng (``collectors``) và kế hoạch profiling (``profiler``).

Luồng được kiểm tra giống pipeline: ``collect_inventory`` (Q01 + Q04 + Q04P + Q05) →
``plan_row_count`` → ``apply_exact_counts`` (Q10, có thể timeout) → ``effective_size_class`` →
``profile_table`` (Q11) trên ``FakeSession``. Kết quả so với mô hình tham chiếu viết lại từ
bảng quyết định của design (component 6 và 9).
"""

from __future__ import annotations

from dataclasses import dataclass

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_discovery import sql_catalog
from dwh_discovery.collectors import (
    CORE_TABLES,
    UNKNOWN_ESTIMATE_LABEL,
    apply_exact_counts,
    collect_inventory,
    effective_size_class,
    empty_profile,
    estimated_rows_display,
    plan_row_count,
    size_class,
    size_class_for_rows,
)
from dwh_discovery.errors import QueryTimeout
from dwh_discovery.models import ColumnInfo, TableInfo
from dwh_discovery.profiler import MAX_EXPRS_PER_STATEMENT, ORDERABLE_TYPES, column_plan, profile_table
from tests.conftest import FakeSession

SCHEMA = "fcom"

# ---------------------------------------------------------------------------
# Mô hình tham chiếu
# ---------------------------------------------------------------------------


def ref_size_class(est: int, has_stats: bool) -> str:
    if est == -1 or not has_stats:
        return "UNKNOWN"
    if 0 <= est <= 100_000:
        return "SMALL"
    if est > 1_000_000:
        return "LARGE"
    return "REGULAR"


def ref_plan(relkind: str, sc: str, is_core: bool) -> tuple[str, bool]:
    """(row_count_method, chạy Q10) theo bảng ``plan_row_count`` của design."""
    if relkind in ("v", "f"):
        return "NOT_APPLICABLE", False
    if relkind == "m":
        return ("UNKNOWN" if sc == "UNKNOWN" else "ESTIMATE"), False
    if is_core:
        return ("ESTIMATE", False) if sc == "LARGE" else ("EXACT", True)
    if sc == "SMALL":
        return "EXACT", True
    if sc == "UNKNOWN":
        return "UNKNOWN", False
    return "ESTIMATE", False


# ---------------------------------------------------------------------------
# Generators
# ---------------------------------------------------------------------------

BOUNDARIES = [-1, 0, 1, 100_000, 100_001, 1_000_000, 1_000_001]
reltuples_st = st.one_of(st.sampled_from(BOUNDARIES), st.integers(-1, 10**9))
exact_count_st = st.one_of(st.sampled_from([0, 100_000, 100_001, 1_000_000, 1_000_001]),
                           st.integers(0, 2_000_000))

NON_ORDERABLE_TYPES = ["boolean", "json", "jsonb", "xml", "bytea", "uuid", "point", "USER-DEFINED"]
ARRAY_UDTS = ["_int4", "_text", "_varchar", "_json", "_timestamp"]


@dataclass
class RelSpec:
    relid: int
    name: str
    relkind: str
    reltuples: int
    has_stats: bool
    partitions: list[int] | None  # chỉ relkind 'p'; None/[] = không có partition con
    exact_n: int
    q10_timeout: bool

    @property
    def is_core(self) -> bool:
        return self.name in CORE_TABLES

    @property
    def est(self) -> int:
        if self.relkind == "p" and self.partitions:
            return sum(max(x, 0) for x in self.partitions)
        return self.reltuples

    @property
    def est_has_stats(self) -> bool:
        if self.relkind == "p" and self.partitions:
            return True
        return self.has_stats


@st.composite
def rel_specs(draw) -> list[RelSpec]:
    core = draw(st.lists(st.sampled_from(CORE_TABLES), unique=True, max_size=len(CORE_TABLES)))
    n_other = draw(st.integers(0, 6))
    names = core + [f"other_{i}" for i in range(n_other)]
    specs: list[RelSpec] = []
    for i, name in enumerate(names, start=1):
        relkind = draw(st.sampled_from(["r", "r", "r", "p", "v", "m", "f"]))
        partitions = None
        if relkind == "p":
            partitions = draw(st.lists(reltuples_st, max_size=4))
        specs.append(RelSpec(
            relid=1000 + i,
            name=name,
            relkind=relkind,
            reltuples=draw(reltuples_st),
            has_stats=draw(st.booleans()),
            partitions=partitions,
            exact_n=draw(exact_count_st),
            q10_timeout=draw(st.booleans()),
        ))
    return specs


@dataclass
class ColSpec:
    data_type: str
    udt_name: str
    is_pii: bool


col_spec_st = st.one_of(
    st.builds(ColSpec, st.sampled_from(sorted(ORDERABLE_TYPES)), st.just("x"), st.booleans()),
    st.builds(ColSpec, st.sampled_from(NON_ORDERABLE_TYPES), st.just("x"), st.booleans()),
    st.builds(ColSpec, st.just("ARRAY"), st.sampled_from(ARRAY_UDTS), st.booleans()),
)


def make_column(i: int, spec: ColSpec) -> ColumnInfo:
    return ColumnInfo(
        name=f"c{i}", ordinal=i, data_type=spec.data_type, udt_name=spec.udt_name,
        char_max_len=None, num_precision=None, num_scale=None, is_nullable=True,
        default=None, is_identity=False, comment=None, is_pk=False, is_fk=False,
        is_pii=spec.is_pii, pii_reason="test" if spec.is_pii else None, value_class=None,
        source_tag="LIVE", profile=empty_profile(), meaning=None,
    )


# ---------------------------------------------------------------------------
# FakeSession responses
# ---------------------------------------------------------------------------


def build_session(specs: list[RelSpec]) -> FakeSession:
    by_name = {s.name: s for s in specs}
    q01 = [{"relid": s.relid, "schema_name": SCHEMA, "rel_name": s.name, "relkind": s.relkind,
            "relispartition": False, "reltuples": s.reltuples, "partkey": None} for s in specs]
    # Q04 chỉ trả relation r/p/m (LEFT JOIN pg_stat_user_tables → has_stats).
    q04 = [{"relid": s.relid, "rel_name": s.name, "reltuples": s.reltuples,
            "has_stats": s.has_stats, "total_bytes": 8192, "heap_bytes": 8192, "index_bytes": 0}
           for s in specs if s.relkind in ("r", "p", "m")]
    # Q04P: GROUP BY nên bảng cha không có partition con không có dòng.
    q04p = [{"parent_relid": s.relid, "n_partitions": len(s.partitions),
             "est_rows": sum(max(x, 0) for x in s.partitions),
             "total_bytes": 0, "heap_bytes": 0, "index_bytes": 0}
            for s in specs if s.relkind == "p" and s.partitions]

    def q10(qid, params, idents, fragments):
        spec = by_name[idents["table"]]
        if spec.q10_timeout:
            raise QueryTimeout("timeout")
        return [{"n": spec.exact_n}]

    return FakeSession({
        "Q01_relations": q01, "Q04_table_stats": q04, "Q04P_partition_rollup": q04p,
        "Q05_constraints": [], "Q10_exact_count": q10,
    })


def q11_responder(qid, params, idents, fragments):
    row = {"total": 7}
    row.update({f"e{i}": 3 for i in range(1, MAX_EXPRS_PER_STATEMENT + 1)})
    return [row]


# ---------------------------------------------------------------------------
# Property
# ---------------------------------------------------------------------------


# Feature: dwh-phase1-database-discovery, Property 7: Kế hoạch đếm dòng và profiling theo kích thước bảng
@settings(max_examples=100, deadline=None)
@given(specs=rel_specs(), col_specs=st.lists(col_spec_st, min_size=1, max_size=12))
def test_p07_count_and_profile_plan(specs: list[RelSpec], col_specs: list[ColSpec]) -> None:
    """**Validates: Requirements 5.4, 5.5, 5.6, 5.7, 8.1, 8.2, 8.3, 8.5**"""
    s = build_session(specs)
    inventory = collect_inventory(s, SCHEMA)
    by_name = {r.name: r for r in inventory}
    assert set(by_name) == {sp.name for sp in specs}

    expected: dict[str, tuple[str, str, bool]] = {}
    for sp in specs:
        rel = by_name[sp.name]
        assert rel.is_core == sp.is_core
        # (a) size_class theo ước lượng (cộng dồn partition)
        sc = ref_size_class(sp.est, sp.est_has_stats)
        if sp.relkind in ("v", "f"):
            assert rel.size_class is None
        else:
            assert size_class(rel) == sc
            assert rel.size_class == sc
        # (b), (c), (f): kế hoạch đếm dòng
        method, run_q10 = ref_plan(sp.relkind, sc, sp.is_core)
        plan = plan_row_count(rel, rel.is_core)
        assert (plan.method, plan.run_exact) == (method, run_q10)
        assert rel.row_count_method == method
        if sc == "UNKNOWN" and sp.relkind not in ("v", "f"):
            assert estimated_rows_display(rel) == UNKNOWN_ESTIMATE_LABEL  # Req 5.7
        expected[sp.name] = (sc, method, run_q10)

    calls_before = len(s.calls)
    apply_exact_counts(s, inventory)
    q10_calls = s.calls[calls_before:]
    # (b), (f): Q10 chạy đúng một lần cho mỗi bảng được lên kế hoạch, không bao giờ cho view/matview/foreign
    assert all(c.qid == "Q10_exact_count" for c in q10_calls)
    assert sorted(c.idents["table"] for c in q10_calls) == sorted(
        n for n, (_, _, run) in expected.items() if run)
    for c in q10_calls:
        assert by_name[c.idents["table"]].kind in ("table", "partitioned_table")
    assert not any("ANALYZE" in c.qid.upper() for c in s.calls)

    for sp in specs:
        rel = by_name[sp.name]
        sc, method, run_q10 = expected[sp.name]
        if run_q10:
            if sp.q10_timeout:
                assert rel.row_count_method == "TIMEOUT" and rel.row_count is None
            else:
                assert rel.row_count_method == "EXACT" and rel.row_count == sp.exact_n
        else:
            assert rel.row_count_method == method
            # (c) bảng ngoài Core_Tables chưa ANALYZE giữ UNKNOWN
            if not sp.is_core and sc == "UNKNOWN" and sp.relkind in ("r", "p"):
                assert rel.row_count_method == "UNKNOWN" and rel.row_count is None

    # (d), (e): profiling Core_Tables dạng bảng
    for sp in specs:
        if not sp.is_core or sp.relkind not in ("r", "p"):
            continue
        rel = by_name[sp.name]
        sc, _, run_q10 = expected[sp.name]
        if not run_q10:
            ref_large = True  # Core_Tables LARGE theo ước lượng
        elif sp.q10_timeout:
            ref_large = True  # Q10 timeout → xử lý như Large_Table
        else:
            ref_large = size_class_for_rows(sp.exact_n) == "LARGE"

        columns = [make_column(i, cs) for i, cs in enumerate(col_specs, start=1)]
        table = TableInfo(
            schema=SCHEMA, name=sp.name, comment=None, source_tag="LIVE",
            size_class=effective_size_class(rel), row_count=rel.row_count,
            row_count_method=rel.row_count_method, columns=columns, attributes=[],
            constraints=[], indexes=[], sequences=[],
        )
        ps = FakeSession({"Q11_column_profile": q11_responder})
        profile_table(ps, table)

        assert ps.calls and all(c.qid == "Q11_column_profile" for c in ps.calls)
        for c in ps.calls:
            assert c.idents == {"schema": SCHEMA, "table": sp.name}
            sample = c.fragments["sample"]
            # (d) bước FULL (không TABLESAMPLE) khi và chỉ khi không phải Large_Table
            assert sample is (sql_catalog.SAMPLE_SYSTEM if ref_large else sql_catalog.SAMPLE_NONE)
        for col, cs in zip(columns, col_specs):
            assert col.profile.method == ("SAMPLED" if ref_large else "FULL")
            assert col.profile.null_count == 4 and col.profile.total_rows == 7  # Req 8.1
            # (e) min/max được phát khi và chỉ khi kiểu so sánh được và cột không PII
            want_minmax = cs.data_type in ORDERABLE_TYPES and not cs.is_pii
            assert column_plan(col).has_minmax == want_minmax
            kinds = {e.kind for e in column_plan(col).exprs}
            assert ("MIN_TEXT" in kinds and "MAX_TEXT" in kinds) == want_minmax
            if want_minmax:
                assert col.profile.minmax_status == "VALUE"
                assert col.profile.min_value is not None and col.profile.max_value is not None
            else:
                assert col.profile.minmax_status == ("SKIPPED_PII" if cs.is_pii else "N/A")
                assert col.profile.min_value is None and col.profile.max_value is None
