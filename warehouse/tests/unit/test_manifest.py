"""Unit test cho ``manifest.py`` trên Schema_Manifest thật và vài đột biến mẫu.

Property 10/11 (so khớp, quy ước trên đầu vào ngẫu nhiên) nằm ở ``tests/property``.
"""

from __future__ import annotations

import dataclasses
import json

import pytest

from dwh_warehouse.manifest import (
    ManifestFormatError,
    check_conventions,
    diff,
    load_manifest,
    parse_manifest,
    to_catalog_shape,
)
from dwh_warehouse.models import CatalogSnapshot, ColumnSpec, ConstraintSpec, IndexSpec, TableSpec
from dwh_warehouse.paths import MANIFEST_PATH


@pytest.fixture(scope="module")
def manifest():
    return load_manifest(MANIFEST_PATH)


def _replace_table(cat: CatalogSnapshot, key: str, **changes) -> CatalogSnapshot:
    tables = dict(cat.tables)
    tables[key] = dataclasses.replace(tables[key], **changes)
    return CatalogSnapshot(cat.schemas, tables)


def _replace_column(cat: CatalogSnapshot, key: str, column: str, **changes) -> CatalogSnapshot:
    t = cat.tables[key]
    cols = tuple(dataclasses.replace(c, **changes) if c.name == column else c for c in t.columns)
    return _replace_table(cat, key, columns=cols)


def test_real_manifest_shape(manifest) -> None:
    assert manifest.schemas == ("dwh", "etl")
    dwh = [t for t in manifest.tables if t.schema == "dwh"]
    etl = [t for t in manifest.tables if t.schema == "etl"]
    assert len(dwh) == 10 and len(etl) == 4
    assert sum(len(t.columns) for t in dwh) == 162
    assert sum(len(t.columns) for t in etl) == 25
    assert manifest.table("dwh.dim_date").expected_rows == 3653
    assert manifest.table("dwh.dim_time").expected_rows == 86401


def test_real_manifest_self_diff_and_conventions_clean(manifest) -> None:
    cat = to_catalog_shape(manifest)
    assert diff(cat, cat) == []
    assert check_conventions(cat, manifest) == []


def test_diff_reports_one_change_per_attribute(manifest) -> None:
    exp = to_catalog_shape(manifest)
    obs = _replace_column(exp, "dwh.dim_commodity", "commodity_code", type="character varying(30)", not_null=False)
    got = diff(exp, obs)
    assert [(d.kind, d.object_type, d.key) for d in got] == [
        ("CHANGED", "column.type", "dwh.dim_commodity.commodity_code"),
        ("CHANGED", "column.not_null", "dwh.dim_commodity.commodity_code"),
    ]
    assert got[0].expected == "character varying(20)" and got[0].observed == "character varying(30)"


def test_diff_missing_extra_table_and_index(manifest) -> None:
    exp = to_catalog_shape(manifest)
    tables = dict(exp.tables)
    del tables["dwh.fact_trades"]
    t = tables["dwh.dim_account"]
    tables["dwh.dim_account"] = dataclasses.replace(
        t, indexes=t.indexes + (IndexSpec("ix_dim_account_status_code", ("status_code",), False, None),))
    tables["etl.extra_table"] = TableSpec("etl", "extra_table", "c", (), (), ())
    got = diff(exp, CatalogSnapshot(exp.schemas, tables))
    assert [(d.kind, d.object_type, d.key) for d in got] == [
        ("EXTRA", "index", "dwh.dim_account.ix_dim_account_status_code"),
        ("MISSING", "table", "dwh.fact_trades"),
        ("EXTRA", "table", "etl.extra_table"),
    ]


def test_diff_check_only_name_and_default_rules(manifest) -> None:
    exp = to_catalog_shape(manifest)
    key = "dwh.dim_date"
    t = exp.tables[key]
    # CHECK có cột trên catalog thật nhưng manifest không khai báo cột → không diff.
    cons = tuple(dataclasses.replace(c, columns=("date_key", "full_date")) if c.kind == "c" else c
                 for c in t.constraints)
    obs = _replace_table(exp, key, constraints=cons)
    # Default của cột không thuộc quy tắc so default → bỏ qua; dwh_inserted_at → báo.
    obs = _replace_column(obs, key, "year", default="2026")
    obs = _replace_column(obs, key, "dwh_inserted_at", default="CURRENT_TIMESTAMP")
    got = diff(exp, obs)
    assert [(d.kind, d.object_type, d.key) for d in got] == [
        ("CHANGED", "column.default", "dwh.dim_date.dwh_inserted_at"),
    ]
    # Cột etl có default now() ở một phía → báo.
    obs2 = _replace_column(exp, "etl.etl_job_log", "start_time", default=None)
    assert [(d.object_type, d.key) for d in diff(exp, obs2)] == [("column.default", "etl.etl_job_log.start_time")]


def test_conventions_detect_violations(manifest) -> None:
    cat = to_catalog_shape(manifest)
    # FK Fact nullable và không có index
    key = "dwh.fact_orders"
    t = cat.tables[key]
    cat = _replace_table(cat, key, indexes=tuple(x for x in t.indexes if x.name != "ix_fact_orders_member_key"))
    cat = _replace_column(cat, key, "member_key", not_null=False)
    # Surrogate key sai kiểu, thiếu comment, cột cấm, FK cấm
    cat = _replace_column(cat, "dwh.dim_member", "member_key", type="integer")
    cat = _replace_column(cat, "dwh.dim_time", "hour", comment=" ")
    t = cat.tables["dwh.dim_contract"]
    cat = _replace_table(cat, "dwh.dim_contract", columns=t.columns + (
        ColumnSpec("tick_size", "numeric(20,6)", False, "", None, "c"),))
    t = cat.tables["dwh.dim_account"]
    cat = _replace_table(cat, "dwh.dim_account", constraints=t.constraints + (
        ConstraintSpec("fk_dim_account_member_key", "f", ("account_key",), "dwh.dim_member", ("member_key",)),))
    # Tên sai và bảng thiếu tiền tố
    tables = dict(cat.tables)
    tables["dwh.Bad_Table"] = TableSpec("dwh", "Bad_Table", None, (), (), ())
    cat = CatalogSnapshot(cat.schemas, tables)

    got = {(f.code, f.key) for f in check_conventions(cat, manifest)}
    assert ("FACT_FK_NOT_NULL", "dwh.fact_orders.member_key") in got
    assert ("FACT_FK_INDEXED", "dwh.fact_orders.member_key") in got
    assert ("SURROGATE_KEY", "dwh.dim_member.member_key") in got
    assert ("COMMENT_MISSING", "dwh.dim_time.hour") in got
    assert ("FORBIDDEN_COLUMN", "dwh.dim_contract.tick_size") in got
    assert ("FORBIDDEN_COLUMN", "dwh.dim_account.fk_dim_account_member_key") in got
    assert ("NAME_CASE", "dwh.Bad_Table") in got
    assert ("TABLE_PREFIX", "dwh.Bad_Table") in got
    assert ("COMMENT_MISSING", "dwh.Bad_Table") in got
    assert ("SURROGATE_KEY", "dwh.Bad_Table") in got
    assert ("AUDIT_COLUMNS", "dwh.Bad_Table.dwh_job_id") in got
    # buy_match_qty / sell_match_qty là số đo, không phải khóa bên mua/bán
    assert not any(k.startswith("dwh.fact_daily_trading_summary.") for _, k in got)


def test_etl_tables_exempt_from_dwh_rules(manifest) -> None:
    cat = to_catalog_shape(manifest)
    assert not any(f.key.startswith("etl.") for f in check_conventions(cat, manifest))


@pytest.mark.parametrize(
    "mutate, path_prefix",
    [
        (lambda d: d.update(format="x"), "$.format"),
        (lambda d: d["tables"][0]["columns"][0].update(not_nul=True), "$.tables[0].columns[0]"),
        (lambda d: d["tables"][0]["columns"][0].update(identity="a"), "$.tables[0].columns[0].identity"),
        (lambda d: d["tables"][0].update(expected_rows=True), "$.tables[0].expected_rows"),
        (lambda d: d["tables"][0]["primary_key"].update(columns=["nope"]), "$.tables[0].primary_key.columns"),
        (lambda d: d["tables"][0]["foreign_keys"][0].update(ref_table="etl.nope"),
         "$.tables[0].foreign_keys[0].ref_table"),
        (lambda d: d["tables"].append(d["tables"][0]), "$.tables[14]"),
    ],
)
def test_parse_manifest_rejects_bad_format(mutate, path_prefix) -> None:
    raw = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    mutate(raw)
    with pytest.raises(ManifestFormatError) as exc:
        parse_manifest(json.dumps(raw))
    assert exc.value.json_path.startswith(path_prefix)


def test_parse_manifest_rejects_invalid_json() -> None:
    with pytest.raises(ManifestFormatError) as exc:
        parse_manifest("{")
    assert exc.value.json_path == "$"
