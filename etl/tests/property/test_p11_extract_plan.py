"""Property 11: Kiểm tra Extract_Plan so với Phase1_Snapshot.

Feature: dwh-phase3-etl, Property 11: Kiểm tra Extract_Plan so với Phase1_Snapshot

*Với mọi* Extract_Plan và Phase1_Snapshot, danh sách lỗi của ``validate_plan_against_snapshot``
rỗng khi và chỉ khi mọi cột (cột đọc, cột watermark, cột dự phòng, Fact_Grain_Date, khóa nghiệp vụ)
của mọi bảng trong plan đều có trong snapshot; mỗi cột vắng sinh đúng một lỗi nêu bảng và cột.

**Validates: Requirements 4.4**

Mọi tên schema/bảng/cột là tên tổng hợp sinh lúc chạy (tiền tố ``s_``, ``t_``, ``c_``...), không
dùng tên nguồn thật.
"""

from __future__ import annotations

import copy
from collections import Counter
from datetime import date
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from etl_pipeline.extract_plan import (
    ExtractPlan,
    SourceColumnPlan,
    TablePlan,
    build_extract_plan,
    validate_plan_against_snapshot,
)

_ALPHABET = "abcdefghij"
_PRESENT, _ABSENT, _OTHER_SCHEMA = "present", "absent", "other_schema"


def _ident(prefix: str) -> st.SearchStrategy[str]:
    return st.text(alphabet=_ALPHABET, min_size=1, max_size=3).map(lambda s: prefix + s)


def _referenced(cols: list[str], wm: str, fallback: str | None, grain: str | None, bk: list[str]) -> set[str]:
    names = set(cols) | {wm} | set(bk)
    if fallback is not None:
        names.add(fallback)
    if grain is not None:
        names.add(grain)
    return names


def _parse(error: str) -> tuple[str, str]:
    """``"<bảng>.<cột>: ..."`` -> ``(bảng, cột)``; tên tổng hợp không chứa ``.`` hay ``:``."""
    head = error.split(":", 1)[0]
    table, column = head.split(".", 1)
    return table, column


@st.composite
def _entry_columns(draw: st.DrawFn, names: set[str]) -> dict[str, Any]:
    """Chia tên cột vào ``attributes`` / ``columns`` / cả hai; ``is_pii`` ngẫu nhiên (vẫn là cột có mặt)."""
    attributes: list[dict[str, Any]] = []
    columns: list[dict[str, Any]] = []
    for i, name in enumerate(sorted(names), start=1):
        where = draw(st.sampled_from(["attr", "col", "both"]))
        if where in ("attr", "both"):
            attributes.append({"name": name, "attnum": i, "type_sql": "text"})
        if where in ("col", "both"):
            columns.append({"name": name, "ordinal": i, "is_pii": draw(st.booleans())})
    return {"attributes": attributes, "columns": columns}


@st.composite
def plan_and_snapshot(draw: st.DrawFn) -> tuple[ExtractPlan, dict[str, Any], set[tuple[str, str]]]:
    schema = draw(_ident("s_"))
    table_names = draw(st.lists(_ident("t_"), max_size=4, unique=True))
    core: dict[str, Any] = {}
    tables: list[TablePlan] = []
    expected_missing: set[tuple[str, str]] = set()

    for t in table_names:
        pool = draw(st.lists(_ident("c_"), min_size=1, max_size=8, unique=True))
        cols = draw(st.lists(st.sampled_from(pool), max_size=len(pool), unique=True))
        wm = draw(st.sampled_from(pool))
        fallback = draw(st.none() | st.sampled_from(pool))
        grain = draw(st.none() | st.sampled_from(pool))
        bk = draw(st.lists(st.sampled_from(pool), min_size=1, max_size=3, unique=True))
        tables.append(
            TablePlan(
                logical=t,
                schema=schema,
                table=t,
                columns=tuple(SourceColumnPlan(name=c, type_sql="text") for c in cols),
                watermark_column=wm,
                watermark_type="TIMESTAMP",
                fact_grain_date=grain,
                business_key=tuple(bk),
                watermark_fallback=fallback,
            )
        )
        referenced = _referenced(cols, wm, fallback, grain, bk)

        state = draw(st.sampled_from([_PRESENT, _PRESENT, _ABSENT, _OTHER_SCHEMA]))
        if state == _ABSENT:
            expected_missing |= {(t, c) for c in referenced}
            continue
        present = draw(st.sets(st.sampled_from(sorted(referenced))))
        noise = draw(st.sets(_ident("x_"), max_size=3))
        entry = draw(_entry_columns(present | noise))
        entry["name"] = t
        entry["schema"] = schema if state == _PRESENT else "z_" + schema
        key = t if draw(st.booleans()) else "k_" + t  # tra theo khóa hoặc theo "name"
        core[key] = entry
        missing = referenced if state == _OTHER_SCHEMA else referenced - present
        expected_missing |= {(t, c) for c in missing}

    # Bảng nhiễu không có trong plan, có thể trùng tên cột với plan: không ảnh hưởng kết quả.
    for n in draw(st.lists(_ident("n_"), max_size=2, unique=True)):
        entry = draw(_entry_columns(draw(st.sets(_ident("c_"), max_size=4))))
        entry["name"] = n
        entry["schema"] = schema
        core[n] = entry

    plan = ExtractPlan(load_start_date=date(2024, 1, 1), tables=tuple(tables))
    return plan, {"core_tables": core}, expected_missing


@settings(max_examples=200, deadline=None)
@given(plan_and_snapshot())
def test_p11_one_error_per_missing_column(case: tuple[ExtractPlan, dict[str, Any], set[tuple[str, str]]]) -> None:
    """Feature: dwh-phase3-etl, Property 11: Kiểm tra Extract_Plan so với Phase1_Snapshot."""
    plan, snapshot, expected_missing = case
    errors = validate_plan_against_snapshot(plan, snapshot)

    assert (errors == []) == (not expected_missing)
    reported = Counter(_parse(e) for e in errors)
    assert set(reported) == expected_missing
    assert all(count == 1 for count in reported.values()), reported


# ---------------------------------------------------------------------------
# Plan dựng bằng build_extract_plan khớp snapshot của nó; PII_Column không vào cột đọc
# ---------------------------------------------------------------------------


@st.composite
def build_inputs(draw: st.DrawFn) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, set[str]]]:
    schema = draw(_ident("s_"))
    table_names = draw(st.lists(_ident("t_"), min_size=1, max_size=3, unique=True))
    core: dict[str, Any] = {}
    mapping_cols: list[dict[str, Any]] = []
    watermarks: list[dict[str, Any]] = []
    pii_by_table: dict[str, set[str]] = {}

    for t in table_names:
        names = draw(st.lists(_ident("c_"), min_size=3, max_size=8, unique=True))
        wm, key, others = names[0], names[1], names[2:]
        pii = draw(st.sets(st.sampled_from(others)))
        pii_by_table[t] = pii
        non_pii = [n for n in names if n not in pii]
        fallback = draw(st.none() | st.sampled_from(names))
        grain = draw(st.none() | st.sampled_from(non_pii))
        mapped = draw(st.sets(st.sampled_from(others)))

        core[t] = {
            "name": t,
            "schema": schema,
            "attributes": [
                {"name": n, "attnum": i, "type_sql": "timestamp" if n == wm else "text"}
                for i, n in enumerate(names, start=1)
            ],
            "columns": [{"name": n, "ordinal": i, "is_pii": n in pii} for i, n in enumerate(names, start=1)],
        }
        dwh_table = "dim_" + t
        mapping_cols.append(
            {
                "dwh_table": dwh_table,
                "dwh_column": "d_" + key,
                "classification": "SOURCE_COLUMN",
                "role": "NATURAL_KEY",
                "source": {"table": t, "column": key},
            }
        )
        for n in sorted(mapped):
            mapping_cols.append(
                {
                    "dwh_table": dwh_table,
                    "dwh_column": "d_" + n,
                    "classification": "SOURCE_COLUMN",
                    "source": {"table": t, "column": n},
                }
            )
        if grain is not None:
            mapping_cols.append(
                {
                    "dwh_table": dwh_table,
                    "dwh_column": "k_" + grain,
                    "classification": "DERIVED_COLUMN",
                    "fact_grain_date": True,
                    "inputs": [{"source_table": t, "source_column": grain}],
                }
            )
        watermarks.append({"table": t, "primary": wm, "fallback": fallback})

    snapshot = {"core_tables": core}
    mapping = {"load_start_date": "2024-01-01", "columns": mapping_cols}
    analysis = {"watermarks": watermarks}
    return snapshot, mapping, analysis, pii_by_table


@settings(max_examples=100, deadline=None)
@given(build_inputs(), st.data())
def test_p11_built_plan_matches_snapshot_and_excludes_pii(
    inputs: tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, set[str]]],
    data: st.DataObject,
) -> None:
    """Feature: dwh-phase3-etl, Property 11: Kiểm tra Extract_Plan so với Phase1_Snapshot."""
    snapshot, mapping, analysis, pii_by_table = inputs
    plan = build_extract_plan(snapshot, mapping, analysis)

    for tp in plan.tables:
        assert not set(tp.column_names) & pii_by_table[tp.logical]
    assert validate_plan_against_snapshot(plan, snapshot) == []

    # Gỡ một cột plan tham chiếu khỏi snapshot -> đúng một lỗi nêu bảng và cột đó.
    tp = data.draw(st.sampled_from(plan.tables))
    victim = data.draw(st.sampled_from(tp.referenced_columns()))
    broken = copy.deepcopy(snapshot)
    entry = broken["core_tables"][tp.table]
    entry["attributes"] = [a for a in entry["attributes"] if a["name"] != victim]
    entry["columns"] = [c for c in entry["columns"] if c["name"] != victim]

    errors = validate_plan_against_snapshot(plan, broken)
    assert [_parse(e) for e in errors] == [(tp.table, victim)]
