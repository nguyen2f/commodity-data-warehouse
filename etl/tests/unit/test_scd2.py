"""Unit test cho ``etl_pipeline.transform.scd2`` (Req 11.1–11.7)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from etl_pipeline.transform.scd2 import (
    MEMBER_BEFORE_FIRST_VERSION,
    NEW_MEMBER,
    NEW_VERSION,
    NO_CHANGE,
    TRACKED_ATTRIBUTES,
    MemberVersion,
    apply_scd2_decision,
    current_version,
    decide_scd2,
    resolve_member_key,
    tracked_tuple,
)

T0 = datetime(2026, 1, 1, 8, 0, 0)
T1 = datetime(2026, 2, 1, 8, 0, 0)
T2 = datetime(2026, 3, 1, 8, 0, 0)


def test_tracked_attributes_are_req_11_1():
    assert TRACKED_ATTRIBUTES == ("member_name", "company_name", "status_code")


def test_tracked_tuple_reads_in_order_and_normalizes():
    row = {"status_code": "A", "member_name": "M1", "company_name": None, "other": 1}
    assert tracked_tuple(row) == ("M1", None, "A")
    assert tracked_tuple({"a": 1, "b": "x", "c": None}, ("a", "b", "c")) == ("1", "x", None)


def test_tracked_tuple_missing_column_raises():
    with pytest.raises(KeyError):
        tracked_tuple({"member_name": "M1"})


def test_decide_new_member_defaults_to_now():
    d = decide_scd2(None, ("M1", "C1", "A"), T0)
    assert d.action == NEW_MEMBER
    assert d.new_effective_from == T0
    assert d.close_member_key is None


def test_decide_new_member_uses_first_effective_from():
    d = decide_scd2(None, ("M1", "C1", "A"), T1, first_effective_from=T0)
    assert d.new_effective_from == T0


def test_decide_no_change_when_same_tracked():
    cur = MemberVersion(10, T0, None, ("M1", "C1", "A"))
    d = decide_scd2(cur, ("M1", "C1", "A"), T1)
    assert d.action == NO_CHANGE
    assert d.close_member_key is None and d.new_effective_from is None


def test_decide_new_version_when_attribute_changes():
    cur = MemberVersion(10, T0, None, ("M1", "C1", "A"))
    d = decide_scd2(cur, ("M1", "C1", "I"), T1)
    assert d.action == NEW_VERSION
    assert d.close_member_key == 10
    assert d.close_effective_to == T1 == d.new_effective_from


def test_decide_null_vs_value_is_a_change():
    cur = MemberVersion(10, T0, None, ("M1", None, "A"))
    assert decide_scd2(cur, ("M1", "", "A"), T1).action == NEW_VERSION


def test_decide_rejects_closed_current_and_non_increasing_now():
    closed = MemberVersion(10, T0, T1, ("M1", "C1", "A"))
    with pytest.raises(ValueError):
        decide_scd2(closed, ("M1", "C1", "A"), T2)
    cur = MemberVersion(10, T1, None, ("M1", "C1", "A"))
    with pytest.raises(ValueError):
        decide_scd2(cur, ("M1", "C1", "I"), T1)


def test_decide_aware_now_converted_to_naive_utc():
    aware = datetime(2026, 1, 1, 15, 0, 0, tzinfo=timezone(timedelta(hours=7)))
    d = decide_scd2(None, ("M1", "C1", "A"), aware)
    assert d.new_effective_from == datetime(2026, 1, 1, 8, 0, 0)
    assert d.new_effective_from.tzinfo is None


def test_apply_sequence_keeps_one_current_and_is_idempotent():
    versions: tuple[MemberVersion, ...] = ()
    next_key = 1
    for now, tracked in [(T0, ("M1", "C1", "A")), (T1, ("M1", "C1", "I")), (T2, ("M1", "C1", "I"))]:
        d = decide_scd2(current_version(versions), tracked, now)
        versions = apply_scd2_decision(versions, d, next_key)
        next_key += 1
    assert [v.member_key for v in versions] == [1, 2]
    assert sum(v.is_current for v in versions) == 1
    assert versions[0].effective_to == T1 == versions[1].effective_from
    # nạp lại cùng nguồn không thêm phiên bản (Req 11.6)
    again = decide_scd2(current_version(versions), ("M1", "C1", "I"), T2 + timedelta(days=1))
    assert again.action == NO_CHANGE
    assert apply_scd2_decision(versions, again) == versions


def test_resolve_picks_covering_version():
    versions = [
        MemberVersion(2, T1, T2, ("M1", "C1", "I")),
        MemberVersion(1, T0, T1, ("M1", "C1", "A")),
        MemberVersion(3, T2, None, ("M1", "C2", "I")),
    ]
    assert resolve_member_key(versions, T0) == (1, None)
    assert resolve_member_key(versions, T1 - timedelta(seconds=1)) == (1, None)
    assert resolve_member_key(versions, T1) == (2, None)
    assert resolve_member_key(versions, T2 + timedelta(days=400)) == (3, None)


def test_resolve_before_first_version_logs_dq():
    versions = [MemberVersion(5, T1, None, ("M1", "C1", "A"))]
    key, event = resolve_member_key(versions, T0, business_key="ORD-1", table_name="fact_orders")
    assert key == 5
    assert event is not None
    assert event.rule_code == MEMBER_BEFORE_FIRST_VERSION
    assert event.record_key == "ORD-1"
    assert event.table_name == "fact_orders"


def test_resolve_empty_and_null_event_time():
    assert resolve_member_key([], T0) == (-1, None)
    versions = [MemberVersion(1, T0, T1, ("a", "b", "c")), MemberVersion(2, T1, None, ("a", "b", "d"))]
    assert resolve_member_key(versions, None) == (2, None)
