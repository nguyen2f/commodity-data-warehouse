"""Property test cho ``dwh_discovery.baseline.compare`` và phần môi trường của
``DATABASE_DISCOVERY.md`` (so sánh mốc số bảng và phiên bản PostgreSQL).

Mọi số bảng, chuỗi phiên bản và mốc trong file này là dữ liệu bịa, sinh ngẫu nhiên lúc chạy;
không lấy từ DB hay ``.env``.
"""

from __future__ import annotations

from datetime import datetime, timezone

from hypothesis import example, given, settings
from hypothesis import strategies as st

from dwh_discovery.baseline import compare
from dwh_discovery.docgen.discovery_doc import render
from dwh_discovery.docgen.markdown import EMPTY_CELL, md_escape
from dwh_discovery.models import AllcodeSnapshot, Baseline, DbSnapshot, DiscoveryModel

NOW = datetime(2030, 2, 3, 4, 5, tzinfo=timezone.utc)

# ---------------------------------------------------------------------------
# Generators
# ---------------------------------------------------------------------------

_SUFFIXES = ["", " (fake build)", " (Zz 1.2-3.zz+1)", " on zz64", "devel", "beta1", "rc2 (x)"]


@st.composite
def parseable_versions(draw):
    """``server_version`` dạng ``<major>.<minor>[suffix]``; trả (chuỗi thô, phiên bản kỳ vọng)."""
    major = draw(st.integers(min_value=1, max_value=99))
    minor = draw(st.integers(min_value=0, max_value=99))
    lead = draw(st.sampled_from(["", " ", "  "]))
    suffix = draw(st.sampled_from(_SUFFIXES))
    version = f"{major}.{minor}"
    return lead + version + suffix, version


# Chuỗi không có tiền tố số có dấu chấm: không chứa chữ số thập phân, hoặc là biến dạng cố định.
_UNPARSEABLE_FIXED = ["", "   ", "17devel", "16", "16.", ".6", "v16.6", "zz 16.6", "16 .6", "x|y`z"]
unparseable_versions = st.one_of(
    st.sampled_from(_UNPARSEABLE_FIXED),
    st.text(alphabet=st.characters(blacklist_categories=("Nd", "Cs")), max_size=20),
)


@st.composite
def scenarios(draw):
    observed_tables = draw(st.integers(min_value=0, max_value=5000))
    tc_mode = draw(st.sampled_from(["unset", "equal", "other"]))
    if tc_mode == "unset":
        baseline_tables = None
    elif tc_mode == "equal":
        baseline_tables = observed_tables
    else:
        baseline_tables = draw(st.integers(min_value=0, max_value=5000).filter(lambda n: n != observed_tables))

    if draw(st.booleans()):
        server_version, parsed = draw(parseable_versions())
    else:
        server_version, parsed = draw(unparseable_versions), None

    pv_mode = draw(st.sampled_from(["unset", "equal", "other"]))
    if pv_mode == "unset":
        baseline_version = None
    elif pv_mode == "equal" and parsed is not None:
        baseline_version = parsed
    else:
        b_major = draw(st.integers(min_value=1, max_value=99))
        b_minor = draw(st.integers(min_value=0, max_value=99))
        baseline_version = f"{b_major}.{b_minor}"
        if pv_mode == "equal":
            pass  # parsed is None: mốc đặt nhưng phiên bản không parse được -> DIFF
    partition_children = draw(st.one_of(st.none(), st.integers(min_value=0, max_value=50)))
    return (observed_tables, baseline_tables, server_version, parsed, baseline_version,
            partition_children)


# ---------------------------------------------------------------------------
# Mô hình tham chiếu và helper render
# ---------------------------------------------------------------------------


def _expected(observed_tables, baseline_tables, server_version, parsed, baseline_version):
    """(metric, status, observed, baseline) kỳ vọng cho từng chỉ số."""
    if baseline_tables is None:
        tc = ("TABLE_COUNT", "BASELINE_NOT_SET", str(observed_tables), None)
    elif observed_tables == baseline_tables:
        tc = ("TABLE_COUNT", "MATCH", str(observed_tables), str(baseline_tables))
    else:
        tc = ("TABLE_COUNT", "DIFF", str(observed_tables), str(baseline_tables))

    # Phiên bản không parse được: giá trị quan sát là chuỗi thô đã strip (rỗng -> None).
    obs_v = parsed if parsed is not None else (server_version.strip() or None)
    if baseline_version is None:
        pv = ("PG_VERSION", "BASELINE_NOT_SET", obs_v, None)
    elif parsed is not None and parsed == baseline_version:
        pv = ("PG_VERSION", "MATCH", obs_v, baseline_version)
    else:
        pv = ("PG_VERSION", "DIFF", obs_v, baseline_version)
    return [tc, pv]


def _cell(value: str | None) -> str:
    return md_escape(EMPTY_CELL if value is None or value == "" else value)


def _model(diffs, table_count: int, server_version: str) -> DiscoveryModel:
    snap = DbSnapshot(
        env_label="ZZ", host="db.example.invalid", port=6543, dbname="zz_db",
        source_schema="zz_src", status="OK", server_version=server_version, discovered_at=NOW,
        is_superuser=False, session_settings={}, table_count=table_count,
        partition_child_count=0, baseline_diffs=diffs, relations=[], core_tables={},
        missing_core=[], pk_baseline=[], candidate_keys={}, relationships=[],
        allcode=AllcodeSnapshot(location=None, columns=[], names=[], values=[], note=None),
    )
    return DiscoveryModel(
        snapshot=snap, ddl={}, watermarks=[], history_pairs=[], column_codes=[],
        business_map=[], needs_confirmation=[], risks=[], decision_impacts=[], regeneration=None,
    )


# ---------------------------------------------------------------------------
# Property 30
# ---------------------------------------------------------------------------


# Feature: dwh-phase1-database-discovery, Property 30: So sánh baseline môi trường đúng theo từng chỉ số
@settings(max_examples=100, deadline=None)
@given(sc=scenarios())
@example(sc=(123, 123, "42.7 (fake)", "42.7", "42.7", None))
@example(sc=(123, 120, "42.7", "42.7", "41.0", 3))
@example(sc=(0, None, "", None, None, None))
@example(sc=(5, 5, "17devel", None, "17.0", 0))
@example(sc=(7, 8, "x|y`z", None, "3.1", None))
def test_p30_env_baseline(sc) -> None:
    """**Validates: Requirements 2.9, 2.10**"""
    observed_tables, baseline_tables, server_version, parsed, baseline_version, parts = sc
    baseline = Baseline(table_count=baseline_tables, pg_version=baseline_version, pk=None)

    diffs = compare(observed_tables, server_version, baseline, partition_child_count=parts)

    # Đúng một BaselineDiff cho mỗi chỉ số, trạng thái và giá trị khớp mô hình tham chiếu.
    assert [d.metric for d in diffs] == ["TABLE_COUNT", "PG_VERSION"]
    want = _expected(observed_tables, baseline_tables, server_version, parsed, baseline_version)
    got = [(d.metric, d.status, d.observed, d.baseline) for d in diffs]
    assert got == want

    # Phần môi trường của DATABASE_DISCOVERY.md.
    text = render(_model(diffs, observed_tables, server_version))
    env = text.split("\n## 2.")[0]
    assert "### 1.2. So sánh với mốc môi trường" in env
    lines = env.split("\n")
    for d in diffs:
        # Mỗi chỉ số có một dòng trong bảng so sánh mốc.
        row_prefix = (
            f"| {d.metric} | {d.status} | {_cell(d.observed)} | {_cell(d.baseline)} |"
        )
        assert sum(1 for ln in lines if ln.startswith(row_prefix)) == 1, row_prefix

        diff_lines = [ln for ln in lines if ln.startswith(f"- {d.metric}: ")]
        if d.status == "DIFF":
            # DIFF nêu cả giá trị quan sát và giá trị mốc (Req 2.10).
            assert len(diff_lines) == 1
            assert diff_lines[0].startswith(
                f"- {d.metric}: quan sát {_cell(d.observed)}, mốc {_cell(d.baseline)}"
            )
            assert d.baseline is not None
        else:
            assert diff_lines == []
