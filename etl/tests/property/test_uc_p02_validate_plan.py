"""Property 2: Kiểm Extract_Plan gồm Change_Column.

Feature: dwh-etl-update-capture, Property 2: Kiểm Extract_Plan gồm Change_Column

*Với mọi* Extract_Plan có Change_Column và mọi Phase1_Snapshot, ``validate_plan_against_snapshot``
có đúng một lỗi cho mỗi cột tham chiếu vắng (gồm Change_Column) và rỗng khi mọi cột có mặt.

**Validates: Requirements 2.6**

Mọi tên schema/bảng/cột và token cập nhật là tên tổng hợp sinh lúc chạy (tiền tố ``s_``, ``t_``,
``c_``...; token từ bảng chữ ``uvwxyz`` không giao với bảng chữ của tên cột khác), không dùng tên
nguồn thật hay token thật của Phase 1.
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
    plan_to_dict,
    validate_plan_against_snapshot,
)

_ALPHABET = "abcdefghij"
_TOKEN_ALPHABET = "uvwxyz"
_PRESENT, _ABSENT, _OTHER_SCHEMA = "present", "absent", "other_schema"


def _ident(prefix: str) -> st.SearchStrategy[str]:
    return st.text(alphabet=_ALPHABET, min_size=1, max_size=3).map(lambda s: prefix + s)


def _token() -> st.SearchStrategy[str]:
    return st.text(alphabet=_TOKEN_ALPHABET, min_size=2, max_size=3)


def _parse(error: str) -> tuple[str, str]:
    """``"<bảng>.<cột>: ..."`` -> ``(bảng, cột)``; tên tổng hợp không chứa ``.`` hay ``:``."""
    head = error.split(":", 1)[0]
    table, column = head.split(".", 1)
    return table, column


def _referenced(tp: TablePlan) -> set[str]:
    """Mô hình độc lập của tập cột plan tham chiếu (theo design mục 2, D-UC-7)."""
    names = {c.name for c in tp.columns} | {tp.watermark_column} | set(tp.business_key)
    for extra in (tp.watermark_fallback, tp.change_column, tp.fact_grain_date):
        if extra is not None:
            names.add(extra)
    return names


@st.composite
def _entry_columns(draw: st.DrawFn, names: set[str]) -> dict[str, Any]:
    """Chia tên cột vào ``attributes`` / ``columns`` / cả hai; ``is_pii`` ngẫu nhiên (vẫn là cột có mặt)."""
    attributes: list[dict[str, Any]] = []
    columns: list[dict[str, Any]] = []
    for i, name in enumerate(sorted(names), start=1):
        where = draw(st.sampled_from(["attr", "col", "both"]))
        if where in ("attr", "both"):
            attributes.append({"name": name, "attnum": i, "type_sql": "timestamp"})
        if where in ("col", "both"):
            columns.append({"name": name, "ordinal": i, "is_pii": draw(st.booleans())})
    return {"attributes": attributes, "columns": columns}


@st.composite
def plan_and_snapshot(draw: st.DrawFn) -> tuple[ExtractPlan, dict[str, Any], set[tuple[str, str]]]:
    """Plan có ít nhất một bảng mang Change_Column; snapshot thiếu ngẫu nhiên một phần cột/bảng."""
    schema = draw(_ident("s_"))
    table_names = draw(st.lists(_ident("t_"), min_size=1, max_size=4, unique=True))
    core: dict[str, Any] = {}
    tables: list[TablePlan] = []
    expected_missing: set[tuple[str, str]] = set()

    for idx, t in enumerate(table_names):
        pool = draw(st.lists(_ident("c_"), min_size=1, max_size=8, unique=True))
        cols = draw(st.lists(st.sampled_from(pool), max_size=len(pool), unique=True))
        wm = draw(st.sampled_from(pool))
        fallback = draw(st.none() | st.sampled_from(pool))
        grain = draw(st.none() | st.sampled_from(pool))
        bk = draw(st.lists(st.sampled_from(pool), min_size=1, max_size=3, unique=True))
        # Change_Column: bảng đầu luôn có; tên riêng (chứa token) hoặc trùng một cột đã đọc.
        own = "c_" + draw(_token())
        change_choices = st.sampled_from([own]) | st.sampled_from([c for c in pool if c != wm] or [own])
        change = draw(change_choices) if idx == 0 else draw(st.none() | change_choices)
        tp = TablePlan(
            logical=t,
            schema=schema,
            table=t,
            columns=tuple(SourceColumnPlan(name=c, type_sql="timestamp") for c in cols),
            watermark_column=wm,
            watermark_type="TIMESTAMP",
            fact_grain_date=grain,
            business_key=tuple(bk),
            watermark_fallback=fallback,
            change_column=change,
        )
        tables.append(tp)
        referenced = _referenced(tp)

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

    plan = ExtractPlan(load_start_date=date(2024, 1, 1), tables=tuple(tables))
    return plan, {"core_tables": core}, expected_missing


@settings(max_examples=200, deadline=None)
@given(plan_and_snapshot())
def test_uc_p02_one_error_per_missing_column_including_change_column(
    case: tuple[ExtractPlan, dict[str, Any], set[tuple[str, str]]],
) -> None:
    """Feature: dwh-etl-update-capture, Property 2: Kiểm Extract_Plan gồm Change_Column."""
    plan, snapshot, expected_missing = case
    for tp in plan.tables:
        assert set(tp.referenced_columns()) == _referenced(tp)
        assert len(tp.referenced_columns()) == len(set(tp.referenced_columns()))

    errors = validate_plan_against_snapshot(plan, snapshot)

    assert (errors == []) == (not expected_missing)
    reported = Counter(_parse(e) for e in errors)
    assert set(reported) == expected_missing
    assert all(count == 1 for count in reported.values()), reported


# ---------------------------------------------------------------------------
# Plan dựng bằng build_extract_plan (có Change_Column) khớp snapshot; gỡ Change_Column -> một lỗi
# ---------------------------------------------------------------------------


@st.composite
def build_inputs(
    draw: st.DrawFn,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], tuple[str, ...], dict[str, str]]:
    schema = draw(_ident("s_"))
    table_names = draw(st.lists(_ident("t_"), min_size=1, max_size=3, unique=True))
    tokens = tuple(draw(st.lists(_token(), min_size=1, max_size=3, unique=True)))
    core: dict[str, Any] = {}
    mapping_cols: list[dict[str, Any]] = []
    watermarks: list[dict[str, Any]] = []
    change_by_table: dict[str, str] = {}

    for t in table_names:
        names = draw(st.lists(_ident("c_"), min_size=2, max_size=6, unique=True))
        wm, key, others = names[0], names[1], names[2:]
        tok = draw(st.sampled_from(tokens))
        change = "c_" + draw(st.text(alphabet=_ALPHABET, max_size=2)) + tok
        change_by_table[t] = change
        mapped = draw(st.sets(st.sampled_from(others))) if others else set()
        grain = draw(st.none() | st.sampled_from(others)) if others else None
        position = draw(st.integers(min_value=0, max_value=len(names)))
        ordered = names[:position] + [change] + names[position:]

        def _type(n: str) -> str:
            return "timestamp" if n in (wm, change) else "text"

        core[t] = {
            "name": t,
            "schema": schema,
            "attributes": [
                {"name": n, "attnum": i, "type_sql": _type(n)} for i, n in enumerate(ordered, start=1)
            ],
            "columns": [{"name": n, "ordinal": i, "is_pii": False} for i, n in enumerate(ordered, start=1)],
        }
        dwh_table = "fact_" + t
        mapping_cols.append(
            {
                "dwh_table": dwh_table,
                "dwh_column": "d_" + key,
                "classification": "SOURCE_COLUMN",
                "role": "SOURCE_KEY",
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
        watermarks.append({"table": t, "primary": wm, "fallback": None})

    snapshot = {"core_tables": core}
    mapping = {"load_start_date": "2024-01-01", "columns": mapping_cols}
    analysis = {"watermarks": watermarks}
    return snapshot, mapping, analysis, tokens, change_by_table


@settings(max_examples=100, deadline=None)
@given(build_inputs(), st.data())
def test_uc_p02_built_plan_with_change_column_matches_snapshot(
    inputs: tuple[dict[str, Any], dict[str, Any], dict[str, Any], tuple[str, ...], dict[str, str]],
    data: st.DataObject,
) -> None:
    """Feature: dwh-etl-update-capture, Property 2: Kiểm Extract_Plan gồm Change_Column."""
    snapshot, mapping, analysis, tokens, change_by_table = inputs
    plan = build_extract_plan(snapshot, mapping, analysis, update_tokens=tokens)

    payload = {t["logical"]: t for t in plan_to_dict(plan)["tables"]}
    for tp in plan.tables:
        assert tp.change_column == change_by_table[tp.logical]
        assert tp.change_column in tp.column_names
        assert tp.change_column in tp.referenced_columns()
        assert payload[tp.logical]["change_column"] == tp.change_column
    assert validate_plan_against_snapshot(plan, snapshot) == []

    # Gỡ Change_Column (hoặc một cột tham chiếu khác) khỏi snapshot -> đúng một lỗi nêu bảng và cột đó.
    tp = data.draw(st.sampled_from(plan.tables))
    victim = data.draw(st.sampled_from([tp.change_column]) | st.sampled_from(tp.referenced_columns()))
    broken = copy.deepcopy(snapshot)
    entry = broken["core_tables"][tp.table]
    entry["attributes"] = [a for a in entry["attributes"] if a["name"] != victim]
    entry["columns"] = [c for c in entry["columns"] if c["name"] != victim]

    errors = validate_plan_against_snapshot(plan, broken)
    assert [_parse(e) for e in errors] == [(tp.table, victim)]
