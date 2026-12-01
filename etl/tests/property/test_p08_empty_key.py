"""Property 8: Khóa nghiệp vụ và Natural_Key rỗng bị loại đúng cách.

*Với mọi* dòng Dimension nguồn có Natural_Key null hoặc rỗng, ``build_dim_row`` không tạo ``DimRow``
và sinh đúng một sự kiện ``EMPTY_NATURAL_KEY``; *với mọi* dòng Fact nguồn có Business_Key null hoặc
rỗng, ``build_fact_row`` trả ``None`` và sinh đúng một sự kiện ``EMPTY_BUSINESS_KEY``; mọi dòng còn
lại tạo đúng một dòng đích với Natural_Key/Business_Key không rỗng.

Bổ sung theo hợp đồng của hàm: sự kiện có ``table_name`` là bảng đích và ``record_key`` ``None``;
dòng Fact có Fact_Grain_Date khác null và nhỏ hơn Load_Start_Date bị loại trước bước kiểm khóa và
không sinh sự kiện nào.

Dùng Schema_Manifest thật của Phase 2 và Source_Mapping_File tổng hợp với tên bảng/cột nguồn giả
(Req 20.6).

**Validates: Requirements 10.4, 12.6**
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta

from hypothesis import given, settings
from hypothesis import strategies as st

from etl_pipeline.paths import MANIFEST_PATH
from etl_pipeline.transform.lookup import DimIndex
from etl_pipeline.transform.rows import (
    EMPTY_BUSINESS_KEY,
    EMPTY_NATURAL_KEY,
    DimIndexes,
    build_dim_row,
    build_fact_row,
    build_row_mappings,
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
    "load_start_date": LSD.isoformat(),
    "columns": [
        _src("dim_commodity", "commodity_code", "s_cmd", "k", "NATURAL_KEY"),
        _src("dim_commodity", "commodity_name_vn", "s_cmd", "nm"),
        _src("dim_account", "account_no", "s_acc", "acc", "NATURAL_KEY"),
        _src("dim_account", "member_code", "s_acc", "mc"),
        _src("fact_trades", "trade_id", "s_trd", "tid", "SOURCE_KEY"),
        _src("fact_trades", "match_qty", "s_trd", "q"),
        _derived("fact_trades", "trade_date_key", "DATE_KEY", [_in("s_trd", "day")], fact_grain_date=True),
        _derived("fact_trades", "exec_time_key", "TIME_KEY", [_in("s_trd", "ts")]),
        _derived("fact_trades", "account_key", "DIMENSION_LOOKUP", [_in("s_trd", "acc")],
                 lookup={"dimension": "dim_account", "natural_key": "account_no"}),
        _derived("fact_trades", "member_key", "DIMENSION_LOOKUP", [_in("s_trd", "mem")],
                 lookup={"dimension": "dim_member", "natural_key": "member_code"}),
    ],
}

MAPPINGS = build_row_mappings(SOURCE_MAPPING, json.loads(MANIFEST_PATH.read_text(encoding="utf-8-sig")))
INDEXES = DimIndexes(dims={"dim_account": DimIndex({"A1": 31})})
MEMBER_SCD = {"M1": (MemberVersion(41, datetime(2026, 3, 1), None, ("a", None, "A")),)}

DIM_KEY_COLUMN = {"dim_commodity": "k", "dim_account": "acc"}

# Khóa rỗng (null hoặc ""), và khóa không rỗng (chuỗi có ít nhất một ký tự, kể cả khoảng trắng, hoặc số).
EMPTY_KEYS = st.sampled_from([None, ""])
NON_EMPTY_KEYS = st.one_of(
    st.text(min_size=1, max_size=8),
    st.integers(min_value=-(10**9), max_value=10**9),
)
ANY_KEYS = st.one_of(EMPTY_KEYS, NON_EMPTY_KEYS)
TEXT_VALUES = st.one_of(st.none(), st.text(max_size=6))
CODES = st.sampled_from([None, "", "A1", "A404", "M1", "M9"])
IN_SCOPE_DAYS = st.one_of(st.none(), st.dates(min_value=LSD, max_value=date(2099, 12, 31)))
TIMESTAMPS = st.one_of(st.none(), st.datetimes(min_value=datetime(2000, 1, 1), max_value=datetime(2099, 12, 31)))


def _is_empty(key) -> bool:
    return key is None or key == ""


def _dim_row(dwh_table: str, key, other):
    if dwh_table == "dim_commodity":
        return {"k": key, "nm": other, "unmapped_extra": "x"}
    return {"acc": key, "mc": other}


@st.composite
def _fact_rows(draw, keys=ANY_KEYS, days=IN_SCOPE_DAYS):
    return {
        "tid": draw(keys),
        "q": draw(st.one_of(st.none(), st.integers(min_value=0, max_value=10**6))),
        "day": draw(days),
        "ts": draw(TIMESTAMPS),
        "acc": draw(CODES),
        "mem": draw(CODES),
    }


@settings(max_examples=200, deadline=None)
@given(
    dwh_table=st.sampled_from(sorted(DIM_KEY_COLUMN)),
    rows=st.lists(st.tuples(ANY_KEYS, TEXT_VALUES), max_size=12),
)
def test_dim_empty_natural_key_dropped_with_one_event(dwh_table, rows):
    produced = []
    empty_events = 0
    for key, other in rows:
        dim, events = build_dim_row(dwh_table, _dim_row(dwh_table, key, other), INDEXES, mappings=MAPPINGS)
        nk_events = [e for e in events if e.rule_code == EMPTY_NATURAL_KEY]
        if _is_empty(key):
            assert dim is None
            assert [(e.rule_code, e.table_name, e.record_key) for e in events] == [
                (EMPTY_NATURAL_KEY, dwh_table, None)
            ]
            empty_events += 1
        else:
            assert dim is not None
            assert nk_events == []
            assert dim.dwh_table == dwh_table
            assert isinstance(dim.natural_key, str) and dim.natural_key != ""
            assert dim.natural_key == (key if isinstance(key, str) else str(key))
            produced.append(dim)
    assert len(produced) == sum(1 for k, _ in rows if not _is_empty(k))
    assert empty_events == sum(1 for k, _ in rows if _is_empty(k))


@settings(max_examples=200, deadline=None)
@given(rows=st.lists(_fact_rows(), max_size=12))
def test_fact_empty_business_key_dropped_with_one_event(rows):
    produced = []
    empty_events = 0
    for row in rows:
        fact, events = build_fact_row("fact_trades", row, INDEXES, MEMBER_SCD, LSD, mappings=MAPPINGS)
        bk_events = [e for e in events if e.rule_code == EMPTY_BUSINESS_KEY]
        if _is_empty(row["tid"]):
            assert fact is None
            assert [(e.rule_code, e.table_name, e.record_key) for e in events] == [
                (EMPTY_BUSINESS_KEY, "fact_trades", None)
            ]
            empty_events += 1
        else:
            assert fact is not None
            assert bk_events == []
            assert fact.fact_table == "fact_trades"
            key = row["tid"]
            assert isinstance(fact.business_key, str) and fact.business_key != ""
            assert fact.business_key == (key if isinstance(key, str) else str(key))
            produced.append(fact)
    assert len(produced) == sum(1 for r in rows if not _is_empty(r["tid"]))
    assert empty_events == sum(1 for r in rows if _is_empty(r["tid"]))


@settings(max_examples=100, deadline=None)
@given(
    row=_fact_rows(
        days=st.dates(min_value=date(2000, 1, 1), max_value=LSD - timedelta(days=1)),
    )
)
def test_fact_before_load_start_excluded_before_key_check(row):
    assert build_fact_row("fact_trades", row, INDEXES, MEMBER_SCD, LSD, mappings=MAPPINGS) == (None, [])
