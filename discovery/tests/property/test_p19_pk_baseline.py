"""Property 19: So sánh Verified_PK_Baseline.

Tên bảng/cột đều là giả lập (tiền tố ``t_`` cho Core_Tables, ``x_`` cho bảng ngoài Core_Tables);
test không chứa Verified_PK_Baseline thật, vì mốc chỉ đến từ ``.env`` (D14).

Quy ước đầu vào ``actual`` của ``compare_pk_baseline``: bảng vắng mặt khỏi ``actual`` = bảng không
có trong ``SOURCE_SCHEMA``; giá trị ``None`` hoặc ``[]`` = bảng có mặt nhưng không có PK.
"""

from __future__ import annotations

from datetime import datetime, timezone

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_discovery.config import parse_pk_baseline, render_pk_baseline
from dwh_discovery.docgen.discovery_doc import render
from dwh_discovery.keys import compare_pk_baseline
from dwh_discovery.models import AllcodeSnapshot, DbSnapshot, DiscoveryModel

# Identifier không chứa ký tự phân cách của PK_BASELINE (``;``, ``:``, ``,``) và không bị
# md_escape biến đổi, để so khớp trực tiếp trong văn bản Markdown.
_ident = st.from_regex(r"[a-z][a-z0-9_]{0,7}", fullmatch=True)
_col_lists = st.lists(_ident.map(lambda s: "c_" + s), min_size=1, max_size=4, unique=True)

_NOW = datetime(2026, 1, 15, 8, 0, tzinfo=timezone.utc)


@st.composite
def _scenarios(draw):
    core = draw(st.lists(_ident.map(lambda s: "t_" + s), min_size=1, max_size=6, unique=True))

    actual: dict[str, list[str] | None] = {}
    for t in core:
        kind = draw(st.sampled_from(["absent", "none", "empty", "cols"]))
        if kind == "none":
            actual[t] = None
        elif kind == "empty":
            actual[t] = []
        elif kind == "cols":
            actual[t] = draw(_col_lists)
    # Bảng ngoài Core_Tables trong actual không được sinh kết quả.
    for x in draw(st.lists(_ident.map(lambda s: "x_" + s), max_size=2, unique=True)):
        actual[x] = draw(_col_lists)

    if draw(st.booleans()) and draw(st.booleans()):
        return core, actual, None

    baseline: dict[str, list[str]] = {}
    for t in core:
        kind = draw(st.sampled_from(["missing", "same", "permuted", "no_pk", "other"]))
        act = list(actual.get(t) or [])
        if kind == "missing":
            continue
        if kind == "same":
            baseline[t] = act
        elif kind == "permuted":
            baseline[t] = draw(st.permutations(act)) if act else draw(_col_lists)
        elif kind == "no_pk":
            baseline[t] = []
        else:
            baseline[t] = draw(_col_lists)
    # Mục trong mốc không thuộc Core_Tables bị bỏ qua.
    for x in draw(st.lists(_ident.map(lambda s: "x_" + s), max_size=2, unique=True)):
        baseline[x] = draw(_col_lists)
    return core, actual, baseline


def _expected(table, actual, baseline):
    act = list(actual[table] or []) if table in actual else None
    base = list(baseline[table]) if baseline is not None and table in baseline else None
    if base is None:
        status = "BASELINE_NOT_SET"
    elif act is not None and act == base:
        status = "MATCH"
    else:
        status = "DIFF"
    return act, base, status


def _cell(cols, none_text):
    if cols is None:
        return none_text
    return ", ".join(cols) if cols else "không có PK"


def _model(pk_diffs) -> DiscoveryModel:
    snap = DbSnapshot(
        env_label="DEV", host="<host>", port=1, dbname="zz_db", source_schema="zz_schema",
        status="OK", server_version="0.0 (fake)", discovered_at=_NOW, is_superuser=False,
        session_settings={}, table_count=0, partition_child_count=0, baseline_diffs=[],
        relations=[], core_tables={}, missing_core=[], pk_baseline=pk_diffs,
        candidate_keys={}, relationships=[],
        allcode=AllcodeSnapshot(location=None, columns=[], names=[], values=[], note=None),
    )
    return DiscoveryModel(
        snapshot=snap, ddl={}, watermarks=[], history_pairs=[], column_codes=[],
        business_map=[], needs_confirmation=[], risks=[], decision_impacts=[], regeneration=None,
    )


def _keys_section(text: str) -> str:
    return text.split("\n## 4.")[1].split("\n## ")[0]


# Feature: dwh-phase1-database-discovery, Property 19: So sánh Verified_PK_Baseline
@settings(max_examples=100, deadline=None)
@given(_scenarios())
def test_property_19_pk_baseline_comparison(scenario):
    """**Validates: Requirements 6.4, 6.5**"""
    core, actual, baseline = scenario

    # Round trip cú pháp PK_BASELINE; mốc đã parse là đầu vào của phép so sánh.
    if baseline is not None:
        parsed = parse_pk_baseline(render_pk_baseline(baseline))
        assert parsed == baseline
        assert list(parsed) == list(baseline)
        baseline = parsed

    diffs = compare_pk_baseline(actual, baseline, core)

    # Đúng một kết quả cho mỗi Core_Tables, theo thứ tự Core_Tables.
    assert [d.table for d in diffs] == core
    for d in diffs:
        act, base, status = _expected(d.table, actual, baseline)
        assert (d.actual, d.baseline, d.status) == (act, base, status), d.table

    # Mỗi DIFF xuất hiện trong DATABASE_DISCOVERY.md kèm PK thực tế và PK baseline.
    keys = _keys_section(render(_model(diffs)))
    diff_lines = [ln for ln in keys.splitlines() if ln.startswith("- t_")]
    expected_lines = []
    for d in diffs:
        actual_cell = _cell(d.actual, "bảng vắng mặt")
        baseline_cell = _cell(d.baseline, "chưa đặt")
        assert f"| {d.table} | {actual_cell} | {baseline_cell} | {d.status} | LIVE |" in keys
        if d.status == "DIFF":
            expected_lines.append(f"- {d.table}: PK thực tế {actual_cell}; PK baseline {baseline_cell}")
    assert sorted(diff_lines) == sorted(expected_lines)
