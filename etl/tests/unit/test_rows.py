"""Unit test cho ``transform/rows.py`` (task 8.1).

Dùng Schema_Manifest thật của Phase 2 (kiểu cột ``dwh``) và một Source_Mapping_File tổng hợp với
tên bảng/cột nguồn giả, để file test không chứa tên nguồn thật (Req 20.6).
"""

from __future__ import annotations

import itertools
import json
from datetime import date, datetime
from decimal import Decimal

import pytest

from etl_pipeline.extract_plan import TablePlan
from etl_pipeline.paths import MANIFEST_PATH
from etl_pipeline.transform.lookup import DimIndex
from etl_pipeline.transform.rows import (
    DATE_KEY,
    LOOKUP,
    MEMBER_DIRECT,
    MEMBER_VIA_ACCOUNT,
    TIME_KEY,
    VIA_DIM_ATTRIBUTE,
    DimIndexes,
    RowMappingError,
    build_dim_row,
    build_fact_row,
    build_row_mappings,
    dedup_commodity,
)
from etl_pipeline.transform.scd2 import MemberVersion

LSD = date(2026, 1, 1)


def _src(dwh_table, dwh_column, table, column, role=None):
    e = {"dwh_table": dwh_table, "dwh_column": dwh_column, "classification": "SOURCE_COLUMN",
         "source": {"table": table, "column": column}}
    if role:
        e["role"] = role
    return e


def _derived(dwh_table, dwh_column, derivation, inputs, **extra):
    return {"dwh_table": dwh_table, "dwh_column": dwh_column, "classification": "DERIVED_COLUMN",
            "derivation": derivation, "inputs": inputs, **extra}


def _in(table, column):
    return {"source_table": table, "source_column": column}


SOURCE_MAPPING = {
    "load_start_date": "2026-01-01",
    "columns": [
        {"dwh_table": "dim_commodity", "dwh_column": "commodity_key", "classification": "TECHNICAL_COLUMN"},
        _src("dim_commodity", "commodity_code", "s_cmd", "k", "NATURAL_KEY"),
        _src("dim_commodity", "commodity_name_vn", "s_cmd", "nm"),
        _src("dim_commodity", "trade_lot", "s_cmd", "lot"),
        _src("dim_commodity", "source_last_change", "s_cmd", "chg"),
        _src("dim_contract", "contract_code", "s_ins", "sym", "NATURAL_KEY"),
        _derived("dim_contract", "commodity_key", "DIMENSION_LOOKUP", [_in("s_ins", "ck")],
                 lookup={"dimension": "dim_commodity", "natural_key": "commodity_code"}),
        _src("dim_account", "account_no", "s_acc", "acc", "NATURAL_KEY"),
        _src("dim_account", "member_code", "s_acc", "mc"),
        _src("fact_trades", "trade_id", "s_trd", "tid", "SOURCE_KEY"),
        _src("fact_trades", "match_qty", "s_trd", "q"),
        _derived("fact_trades", "trade_date_key", "DATE_KEY", [_in("s_trd", "day")], fact_grain_date=True),
        _derived("fact_trades", "exec_time_key", "TIME_KEY", [_in("s_trd", "ts")]),
        _derived("fact_trades", "contract_key", "DIMENSION_LOOKUP", [_in("s_trd", "sym")],
                 lookup={"dimension": "dim_contract", "natural_key": "contract_code"}),
        _derived("fact_trades", "commodity_key", "DIMENSION_LOOKUP",
                 [{"dwh_table": "fact_trades", "dwh_column": "contract_key"},
                  {"dwh_table": "dim_contract", "dwh_column": "commodity_key"}]),
        _derived("fact_trades", "account_key", "DIMENSION_LOOKUP", [_in("s_trd", "acc")],
                 lookup={"dimension": "dim_account", "natural_key": "account_no"}),
        _derived("fact_trades", "member_key", "DIMENSION_LOOKUP", [_in("s_trd", "mem")],
                 lookup={"dimension": "dim_member", "natural_key": "member_code"}),
        _src("fact_orders", "order_id", "s_ord", "oid", "SOURCE_KEY"),
        _src("fact_orders", "order_qty", "s_ord", "q"),
        _derived("fact_orders", "trade_date_key", "DATE_KEY", [_in("s_ord", "day")], fact_grain_date=True),
        _derived("fact_orders", "created_date_key", "DATE_KEY", [_in("s_ord", "created")]),
        _derived("fact_orders", "created_time_key", "TIME_KEY", [_in("s_ord", "created")]),
        _derived("fact_orders", "account_key", "DIMENSION_LOOKUP", [_in("s_ord", "acc")],
                 lookup={"dimension": "dim_account", "natural_key": "account_no"}),
        _derived("fact_orders", "member_key", "DIMENSION_LOOKUP",
                 [_in("s_ord", "acc"), _in("s_acc", "acc"), _in("s_acc", "mc")],
                 lookup={"dimension": "dim_member", "natural_key": "member_code"}),
    ],
}


@pytest.fixture(scope="module")
def manifest():
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8-sig"))


@pytest.fixture(scope="module")
def mappings(manifest):
    return build_row_mappings(SOURCE_MAPPING, manifest)


@pytest.fixture
def indexes():
    return DimIndexes(
        dims={
            "dim_commodity": DimIndex({"C1": 11}),
            "dim_contract": DimIndex({"K1": 21}),
            "dim_account": DimIndex({"A1": 31}),
        },
        account_member={"A1": "M1"},
        dim_attributes={("dim_contract", "commodity_key"): {21: 11}},
    )


MEMBER_SCD = {
    "M1": (
        MemberVersion(41, datetime(2026, 3, 1), datetime(2026, 6, 1), ("a", None, "A")),
        MemberVersion(42, datetime(2026, 6, 1), None, ("b", None, "A")),
    )
}


def test_compile_kinds_and_event_ts(mappings):
    trades = mappings.target("fact_trades")
    kinds = {r.dwh_column: r.kind for r in trades.rules}
    assert kinds["trade_date_key"] == DATE_KEY and kinds["exec_time_key"] == TIME_KEY
    assert kinds["contract_key"] == LOOKUP and kinds["commodity_key"] == VIA_DIM_ATTRIBUTE
    assert kinds["member_key"] == MEMBER_DIRECT
    assert trades.grain_column == "day" and trades.event_ts_column == "day"
    fo = mappings.target("fact_orders")
    assert fo.rule("member_key").kind == MEMBER_VIA_ACCOUNT
    assert fo.event_ts_column == "created"  # cột vừa tạo Date_Key vừa tạo Time_Key (D12)
    # thứ tự cột theo Schema_Manifest
    assert fo.dwh_columns.index("order_id") < fo.dwh_columns.index("member_key")


def test_compile_rejects_unknown_dwh_column(manifest):
    bad = {"columns": [_src("dim_account", "account_no", "s", "a", "NATURAL_KEY"), _src("dim_account", "nope", "s", "b")]}
    with pytest.raises(RowMappingError):
        build_row_mappings(bad, manifest)


def test_dim_row_casts_and_drops_unmapped(mappings, indexes):
    row = {"k": "C1", "nm": "Ten", "lot": "10", "chg": datetime(2026, 2, 1), "secret_extra": "x"}
    dim, events = build_dim_row("dim_commodity", row, indexes, mappings=mappings)
    assert events == []
    assert dim.natural_key == "C1"
    assert dim.values == {"commodity_code": "C1", "commodity_name_vn": "Ten", "trade_lot": Decimal("10"),
                          "source_last_change": datetime(2026, 2, 1)}


@pytest.mark.parametrize("nk", [None, ""])
def test_dim_row_empty_natural_key(mappings, nk):
    dim, events = build_dim_row("dim_account", {"acc": nk, "mc": "M1"}, mappings=mappings)
    assert dim is None
    assert [(e.rule_code, e.table_name, e.record_key) for e in events] == [("EMPTY_NATURAL_KEY", "dim_account", None)]


def test_dim_row_from_table_plan_and_orphan_lookup(mappings, indexes):
    tp = TablePlan(logical="s_ins", schema="x", table="s_ins", columns=(), watermark_column="w",
                   watermark_type="TIMESTAMP", fact_grain_date=None, business_key=("sym",), targets=("dim_contract",))
    dim, events = build_dim_row(tp, {"sym": "K9", "ck": "C404"}, indexes, mappings=mappings)
    assert dim.values["commodity_key"] == -1
    assert [(e.rule_code, e.table_name, e.record_key) for e in events] == [("ORPHAN_LOOKUP", "dim_contract", "K9")]


def _trade(**kw):
    row = {"tid": "T1", "q": 5, "day": date(2026, 7, 1), "ts": datetime(2026, 7, 1, 9, 5, 7),
           "sym": "K1", "acc": "A1", "mem": "M1"}
    row.update(kw)
    return row


def test_fact_row_full_keys(mappings, indexes):
    fact, events = build_fact_row("fact_trades", _trade(), indexes, MEMBER_SCD, LSD, mappings=mappings)
    assert events == []
    assert fact.business_key == "T1"
    v = fact.values
    assert (v["trade_date_key"], v["exec_time_key"]) == (20260701, 90507)
    assert (v["contract_key"], v["commodity_key"], v["account_key"], v["member_key"]) == (21, 11, 31, 42)
    assert v["match_qty"] == Decimal(5)


def test_fact_row_unknowns_and_orphans(mappings, indexes):
    row = _trade(day=None, ts=None, sym="", acc="A404", mem=None)
    fact, events = build_fact_row("fact_trades", row, indexes, MEMBER_SCD, LSD, mappings=mappings)
    v = fact.values
    for col in ("trade_date_key", "exec_time_key", "contract_key", "commodity_key", "account_key", "member_key"):
        assert v[col] == -1, col
    assert [(e.rule_code, e.table_name, e.record_key) for e in events] == [("ORPHAN_LOOKUP", "fact_trades", "T1")]


def test_fact_row_before_load_start_is_excluded_silently(mappings, indexes):
    assert build_fact_row("fact_trades", _trade(day=date(2025, 12, 31), tid=None), indexes, MEMBER_SCD, LSD,
                          mappings=mappings) == (None, [])


@pytest.mark.parametrize("bk", [None, ""])
def test_fact_row_empty_business_key(mappings, indexes, bk):
    fact, events = build_fact_row("fact_trades", _trade(tid=bk), indexes, MEMBER_SCD, LSD, mappings=mappings)
    assert fact is None
    assert [(e.rule_code, e.record_key) for e in events] == [("EMPTY_BUSINESS_KEY", None)]


def test_fact_row_member_via_account_and_dq(mappings, indexes):
    row = {"oid": "O1", "q": 1, "day": date(2026, 2, 1), "created": datetime(2025, 12, 30, 1, 2, 3), "acc": "A1"}
    fact, events = build_fact_row("fact_orders", row, indexes, MEMBER_SCD, LSD, mappings=mappings)
    v = fact.values
    assert v["trade_date_key"] == 20260201
    assert v["created_date_key"] == -1 and v["created_time_key"] == 10203
    assert v["member_key"] == 41  # trước phiên bản sớm nhất -> phiên bản sớm nhất
    assert sorted((e.rule_code, e.table_name, e.record_key) for e in events) == [
        ("DATE_OUT_OF_RANGE", "fact_orders", "O1"),
        ("MEMBER_BEFORE_FIRST_VERSION", "fact_orders", "O1"),
    ]


def test_dedup_commodity_tie_breaks_and_order_independent(mappings):
    tp = TablePlan(logical="s_cmd", schema="x", table="s_cmd", columns=(), watermark_column="chg",
                   watermark_type="TIMESTAMP", fact_grain_date=None, business_key=("k",),
                   watermark_fallback="lt", targets=("dim_commodity",))
    t1, t2 = datetime(2026, 1, 1), datetime(2026, 2, 1)
    rows = [
        {"k": "A", "chg": t1, "lt": t2, "nm": "x", "lot": 1},
        {"k": "A", "chg": t2, "lt": t1, "nm": "y", "lot": 1},   # lastchange lớn nhất -> giữ
        {"k": "B", "chg": t1, "lt": t1, "nm": "b", "lot": 1},
        {"k": "B", "chg": t1, "lt": t2, "nm": "z", "lot": 1},   # logtime lớn hơn -> giữ
        {"k": "C", "chg": t1, "lt": None, "nm": None, "lot": 1},
        {"k": "C", "chg": t1, "lt": None, "nm": "m", "lot": 1},  # giá trị nhỏ hơn, null sau -> giữ
        {"k": "", "chg": t1, "lt": None, "nm": "e", "lot": 1},   # khóa rỗng: không nhóm
    ]
    results = set()
    for perm in itertools.permutations(rows):
        kept, events = dedup_commodity(perm, tp, mappings=mappings)
        assert [e.record_key for e in events] == ["A", "B", "C"]
        assert {e.rule_code for e in events} == {"DUPLICATE_SOURCE_KEY"}
        results.add(json.dumps(kept, default=str))
    assert len(results) == 1
    kept = json.loads(results.pop())
    assert [(r["k"], r["nm"]) for r in kept] == [("A", "y"), ("B", "z"), ("C", "m"), ("", "e")]
