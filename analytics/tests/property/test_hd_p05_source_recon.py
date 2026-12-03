"""Property 5: Tóm tắt đối soát nguồn chỉ có số đếm đúng.

**Validates: Requirements 5.4, 5.6**
"""
from __future__ import annotations

import json
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_analytics.dashboard_data import summarize_source_recon

_PASS = "PASS"
_DELETED = "SOURCE_DELETED"
_STATUSES = (_PASS, _DELETED, "FAIL", "DRIFT", "NOT_LOADED")
_RESULT_KEYS = {
    "state",
    "generated_at",
    "overall",
    "source_deleted_tables",
    "source_deleted_keys",
    "non_pass_tables",
}

# Tên bảng sinh lúc chạy: tiền tố chữ thường + phần ngẫu nhiên, không trùng chuỗi con của trạng thái,
# thời điểm hay số đếm trong kết quả.
_PREFIX = "".join(("z", "q", "t", "_"))
_table_names = st.text(alphabet="abcdefghijklmnop", min_size=4, max_size=10).map(lambda s: _PREFIX + s)

_keys_values = st.one_of(
    st.integers(min_value=0, max_value=10**6),
    st.integers(min_value=-1000, max_value=-1),
    st.none(),
    st.booleans(),
    st.floats(allow_nan=False, allow_infinity=False, min_value=0, max_value=1e6),
    st.text(alphabet="0123456789", min_size=1, max_size=4),
)

_measures = st.dictionaries(
    st.sampled_from(("match_qty", "exec_qty", "order_qty")),
    st.decimals(min_value=-10**9, max_value=10**9, places=4, allow_nan=False).map(str),
    max_size=3,
)


@st.composite
def _table(draw: st.DrawFn) -> Any:
    """Một phần tử ``tables[]`` theo ``TableRecon.as_dict`` của Phase 5, hoặc phần tử không phải object."""
    if draw(st.integers(min_value=0, max_value=9)) == 0:
        return draw(st.one_of(st.none(), st.integers(), st.text(max_size=5), st.lists(st.integers(), max_size=2)))
    entry: dict[str, Any] = {
        "dwh_table": draw(_table_names),
        "logical": draw(_table_names),
        "status": draw(st.one_of(st.sampled_from(_STATUSES), st.just("SKIPPED"), st.none())),
        "expected_rows": draw(st.one_of(st.none(), st.integers(min_value=0, max_value=10**6))),
        "dwh_rows": draw(st.integers(min_value=0, max_value=10**6)),
        "measures": {draw(_table_names): draw(_measures)},
        "reason": draw(st.sampled_from(("", "SOURCE_KEYS_MISSING_IN_DWH", "DELETED_COUNT_MISMATCH"))),
    }
    if draw(st.booleans()):
        entry["source_deleted_keys"] = draw(_keys_values)
    if draw(st.integers(min_value=0, max_value=5)) == 0:
        del entry["status"]
    return entry


@st.composite
def _documents(draw: st.DrawFn) -> dict[str, Any]:
    return {
        "generated_at": draw(st.one_of(st.none(), st.just("2026-12-01T06:12:05+07:00"))),
        "overall": draw(st.one_of(st.none(), st.sampled_from(_STATUSES))),
        "warnings": draw(st.lists(st.sampled_from(("W_LATE_ROWS", "W_DQ")), max_size=2)),
        "tables": draw(st.lists(_table(), max_size=12)),
    }


def _table_strings(doc: dict[str, Any]) -> set[str]:
    names: set[str] = set()
    for t in doc["tables"]:
        if isinstance(t, dict):
            names.add(t["dwh_table"])
            names.add(t["logical"])
            names.update(t["measures"].keys())
    return names


# Feature: dwh-html-dashboard, Property 5: Tóm tắt đối soát nguồn chỉ có số đếm đúng
@settings(max_examples=100, deadline=None)
@given(doc=_documents())
def test_source_recon_summary_counts_only(doc: dict[str, Any]) -> None:
    result = summarize_source_recon(doc)
    assert result is not None
    assert set(result) == _RESULT_KEYS
    assert result["state"] == "OK"

    statuses = [t.get("status") if isinstance(t, dict) else None for t in doc["tables"]]
    assert result["source_deleted_tables"] == sum(1 for s in statuses if s == _DELETED)
    assert result["non_pass_tables"] == sum(1 for s in statuses if s not in (_PASS, _DELETED))

    expected_keys = 0
    for t in doc["tables"]:
        v = t.get("source_deleted_keys") if isinstance(t, dict) else None
        if type(v) is int and v >= 0:
            expected_keys += v
    assert result["source_deleted_keys"] == expected_keys

    assert result["generated_at"] == doc["generated_at"]
    assert result["overall"] == doc["overall"]

    text = json.dumps(result, ensure_ascii=False)
    for name in _table_strings(doc):
        assert name not in text
