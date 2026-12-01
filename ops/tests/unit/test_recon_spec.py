"""Unit test cho ``recon_manifest`` và ``recon_spec`` (task 5.9).

- ``check_recon_manifest`` trên Recon_Manifest và Schema_Manifest thật không có lỗi.
- ``resolve_recon_specs`` với Extract_Plan/RowMappings tổng hợp: đủ 7 bảng, alias ``m1..mn``, scale
  lấy từ kiểu cột DWH; cột PII → lỗi; kiểu khóa ``character(n)`` → lỗi (D12).

Tên schema, bảng và cột nguồn tổng hợp được sinh ngẫu nhiên lúc chạy; file không chứa tên nguồn
thật nào. Thông báo assertion chỉ nêu tên DWH hoặc số đếm.

**Validates: Requirements 9.1, 9.2, 9.3, 9.12**
"""

from __future__ import annotations

import json
import secrets
from types import SimpleNamespace
from typing import Any

import pytest

from dwh_ops.paths import MANIFEST_PATH, RECON_MANIFEST_PATH
from dwh_ops.recon_manifest import (
    REQUIRED_RECON_TABLES,
    check_recon_manifest,
    dwh_column_types,
    load_recon_manifest,
    numeric_scale,
)
from dwh_ops.recon_spec import key_type_allowed, resolve_recon_specs

KEY_TYPE = "character varying(64)"
WM_TYPE = "timestamp(6) without time zone"
GRAIN_TYPE = "date"
MEASURE_TYPE = "numeric(20,4)"


def _syn(prefix: str) -> str:
    return prefix + secrets.token_hex(4)


@pytest.fixture(scope="module")
def schema_manifest() -> dict[str, Any]:
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8-sig"))


@pytest.fixture(scope="module")
def recon_tables() -> tuple[Any, ...]:
    return load_recon_manifest(RECON_MANIFEST_PATH)


class SynSource:
    """Extract_Plan và RowMappings tổng hợp cho 7 bảng Recon_Manifest (tên nguồn sinh lúc chạy)."""

    def __init__(self, reused: Any, tables: tuple[Any, ...], *, key_type: str = KEY_TYPE) -> None:
        ep = reused.extract_plan
        self.schema = _syn("sch_")
        self.plans: list[Any] = []
        self.targets: dict[str, Any] = {}
        self.key_col: dict[str, str] = {}
        self.measure_src: dict[str, dict[str, str]] = {}
        self.physical: dict[str, str] = {}
        for t in tables:
            logical = _syn("lg_")
            physical = _syn("tb_")
            key = _syn("k_")
            wm = _syn("w_")
            grain = _syn("g_") if t.kind == "FACT" else None
            measures = {m: _syn("q_") for m in t.measures}
            cols = [ep.SourceColumnPlan(name=key, type_sql=key_type), ep.SourceColumnPlan(name=wm, type_sql=WM_TYPE)]
            if grain is not None:
                cols.append(ep.SourceColumnPlan(name=grain, type_sql=GRAIN_TYPE))
            cols.extend(ep.SourceColumnPlan(name=src, type_sql=MEASURE_TYPE) for src in measures.values())
            self.plans.append(
                ep.TablePlan(
                    logical=logical,
                    schema=self.schema,
                    table=physical,
                    columns=tuple(cols),
                    watermark_column=wm,
                    watermark_type="TIMESTAMP",
                    fact_grain_date=grain,
                    business_key=(key,),
                    targets=(t.dwh_table,),
                )
            )
            self.targets[t.dwh_table] = SimpleNamespace(
                source_table=logical,
                key_dwh_column=t.key,
                key_source_column=key,
                source_of=measures.get,
            )
            self.key_col[t.dwh_table] = key
            self.measure_src[t.dwh_table] = measures
            self.physical[t.dwh_table] = physical

    @property
    def plan(self) -> Any:
        return SimpleNamespace(tables=tuple(self.plans))

    @property
    def mappings(self) -> Any:
        return SimpleNamespace(targets=dict(self.targets))


# ---------------------------------------------------------------------------
# recon_manifest
# ---------------------------------------------------------------------------


def test_real_recon_manifest_matches_schema_manifest(recon_tables, schema_manifest):
    problems = check_recon_manifest(recon_tables, schema_manifest)
    assert problems == []
    assert tuple(t.dwh_table for t in recon_tables) == REQUIRED_RECON_TABLES


def test_check_recon_manifest_reports_missing_table_and_bad_measure(recon_tables, schema_manifest):
    import dataclasses

    trimmed = tuple(t for t in recon_tables if t.dwh_table != "dim_account")
    assert any(p.startswith("dim_account:") for p in check_recon_manifest(trimmed, schema_manifest))

    bad = tuple(
        dataclasses.replace(t, measures=(*t.measures, t.key)) if t.dwh_table == "fact_trades" else t
        for t in recon_tables
    )
    problems = check_recon_manifest(bad, schema_manifest)
    assert any("fact_trades." in p and "numeric" in p for p in problems)


def test_numeric_scale_and_key_type_allowed():
    assert numeric_scale("numeric(20,4)") == (True, 4)
    assert numeric_scale("numeric(18)") == (True, 0)
    assert numeric_scale("numeric") == (True, None)
    assert numeric_scale("bigint") == (False, None)
    assert key_type_allowed("character varying(32)")
    assert key_type_allowed("bigint")
    assert key_type_allowed("numeric(20,0)")
    assert not key_type_allowed("character(8)")
    assert not key_type_allowed("bpchar")
    assert not key_type_allowed("")
    assert not key_type_allowed(None)


# ---------------------------------------------------------------------------
# resolve_recon_specs
# ---------------------------------------------------------------------------


def test_resolve_recon_specs_on_synthetic_plan(reused, recon_tables, schema_manifest):
    syn = SynSource(reused, recon_tables)
    specs, errors = resolve_recon_specs(
        recon_tables, syn.plan, syn.mappings, schema_manifest, {}, cast_type_sql=reused.cast_type_sql
    )
    assert errors == []
    assert [s.table.dwh_table for s in specs] == list(REQUIRED_RECON_TABLES)

    dwh_types = dwh_column_types(schema_manifest)
    for spec in specs:
        t = spec.table
        assert spec.schema == syn.schema, t.dwh_table
        assert spec.source_table == syn.physical[t.dwh_table], t.dwh_table
        assert spec.key_column == syn.key_col[t.dwh_table], t.dwh_table
        assert spec.watermark_cast == reused.cast_type_sql(WM_TYPE), t.dwh_table
        assert (spec.grain_column is not None) == (t.kind == "FACT"), t.dwh_table
        assert [m.alias for m in spec.measures] == [f"m{i}" for i in range(1, len(t.measures) + 1)], t.dwh_table
        assert [m.dwh_column for m in spec.measures] == list(t.measures), t.dwh_table
        for m in spec.measures:
            assert m.source_column == syn.measure_src[t.dwh_table][m.dwh_column], t.dwh_table
            assert m.scale == numeric_scale(dwh_types[t.dwh_table][m.dwh_column])[1], t.dwh_table
    assert sum(len(s.measures) for s in specs) == 6


def _errors_mention_only_dwh(errors: list[str], syn: SynSource) -> bool:
    source_names = {syn.schema, *syn.physical.values(), *syn.key_col.values()}
    for measures in syn.measure_src.values():
        source_names.update(measures.values())
    return not any(name in e for e in errors for name in source_names)


@pytest.mark.parametrize("by", ["physical", "logical"])
def test_pii_key_column_is_rejected(reused, recon_tables, schema_manifest, by):
    syn = SynSource(reused, recon_tables)
    tp = next(p for p in syn.plans if p.targets == ("dim_member",))
    pii = {(tp.table if by == "physical" else tp.logical): frozenset({syn.key_col["dim_member"]})}
    specs, errors = resolve_recon_specs(
        recon_tables, syn.plan, syn.mappings, schema_manifest, pii, cast_type_sql=reused.cast_type_sql
    )
    assert len(errors) == 1
    assert errors[0].startswith("dim_member:") and "PII_Column" in errors[0]
    assert "dim_member" not in [s.table.dwh_table for s in specs]
    assert len(specs) == 6
    assert _errors_mention_only_dwh(errors, syn)


def test_pii_measure_column_is_rejected(reused, recon_tables, schema_manifest):
    syn = SynSource(reused, recon_tables)
    tp = next(p for p in syn.plans if p.targets == ("fact_trades",))
    pii = {tp.table: frozenset(syn.measure_src["fact_trades"].values())}
    _specs, errors = resolve_recon_specs(
        recon_tables, syn.plan, syn.mappings, schema_manifest, pii, cast_type_sql=reused.cast_type_sql
    )
    assert len(errors) == 1
    assert errors[0].startswith("fact_trades:") and "PII_Column" in errors[0]
    assert _errors_mention_only_dwh(errors, syn)


def test_fixed_char_key_type_is_rejected(reused, recon_tables, schema_manifest):
    syn = SynSource(reused, recon_tables, key_type="character(12)")
    specs, errors = resolve_recon_specs(
        recon_tables, syn.plan, syn.mappings, schema_manifest, {}, cast_type_sql=reused.cast_type_sql
    )
    assert specs == []
    assert len(errors) == len(REQUIRED_RECON_TABLES)
    assert all("D12" in e for e in errors)
    assert _errors_mention_only_dwh(errors, syn)


def test_unmapped_measure_and_missing_plan_table_are_rejected(reused, recon_tables, schema_manifest):
    syn = SynSource(reused, recon_tables)
    syn.targets["fact_orders"] = SimpleNamespace(
        **{**vars(syn.targets["fact_orders"]), "source_of": lambda _m: None}
    )
    syn.plans = [p for p in syn.plans if p.targets != ("dim_contract",)]
    specs, errors = resolve_recon_specs(
        recon_tables, syn.plan, syn.mappings, schema_manifest, {}, cast_type_sql=reused.cast_type_sql
    )
    assert any(e.startswith("dim_contract:") for e in errors)
    assert sum(1 for e in errors if e.startswith("fact_orders.")) == 3
    assert {s.table.dwh_table for s in specs} == set(REQUIRED_RECON_TABLES) - {"dim_contract", "fact_orders"}
