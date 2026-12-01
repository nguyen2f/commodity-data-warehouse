"""Property 6: Quyết định SCD_Type_2 và bất biến một phiên bản hiện hành.

*Với mọi* phiên bản hiện hành (hoặc không có) và mọi bộ thuộc tính theo dõi của nguồn,
``decide_scd2`` trả ``NEW_MEMBER`` khi chưa có phiên bản, ``NO_CHANGE`` khi bộ thuộc tính trùng phiên
bản hiện hành, và ``NEW_VERSION`` khi khác; sau khi áp dụng một chuỗi cập nhật bất kỳ, mỗi
``member_code`` có đúng một phiên bản ``is_current = true``; và áp dụng lại cùng nguồn khi đã ở trạng
thái cuối không tạo thêm phiên bản.

**Validates: Requirements 11.2, 11.3, 11.4, 11.5, 11.6**
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from etl_pipeline.transform.scd2 import (
    NEW_MEMBER,
    NEW_VERSION,
    NO_CHANGE,
    MemberVersion,
    apply_scd2_decision,
    current_version,
    decide_scd2,
)

# Bảng chữ nhỏ (kèm None và chuỗi rỗng) để thường xuyên sinh bộ trùng lẫn bộ khác nhau.
_values = st.sampled_from([None, "", "A", "B", "Công ty Á"])
tracked_tuples = st.tuples(_values, _values, _values)

_base_times = st.datetimes(min_value=datetime(2020, 1, 1), max_value=datetime(2030, 1, 1))
# Bước thời gian dương (tới micro giây) giữa các lần nạp.
_steps = st.timedeltas(min_value=timedelta(microseconds=1), max_value=timedelta(days=400))
_member_keys = st.integers(min_value=1, max_value=2**31 - 1)


@settings(max_examples=300)
@given(source=tracked_tuples, now=_base_times)
def test_no_current_version_gives_new_member(source, now):
    d = decide_scd2(None, source, now)
    assert d.action == NEW_MEMBER
    assert d.tracked == source
    assert d.new_effective_from == now
    assert d.close_member_key is None and d.close_effective_to is None


@settings(max_examples=300)
@given(
    key=_member_keys,
    current_tracked=tracked_tuples,
    source=tracked_tuples,
    effective_from=_base_times,
    step=_steps,
)
def test_decision_matches_tracked_comparison(key, current_tracked, source, effective_from, step):
    current = MemberVersion(key, effective_from, None, current_tracked)
    now = effective_from + step
    d = decide_scd2(current, source, now)
    assert d.tracked == source
    if source == current_tracked:
        assert d.action == NO_CHANGE
        assert d.close_member_key is None
        assert d.close_effective_to is None and d.new_effective_from is None
    else:
        assert d.action == NEW_VERSION
        assert d.close_member_key == key
        # đóng phiên bản cũ tại now, mở phiên bản mới từ now (liên tục, không khe hở)
        assert d.close_effective_to == now == d.new_effective_from
        assert d.close_effective_to > current.effective_from


@settings(max_examples=200)
@given(
    current_tracked=tracked_tuples,
    source=tracked_tuples,
    effective_from=_base_times,
    back=st.timedeltas(min_value=timedelta(0), max_value=timedelta(days=400)),
)
def test_change_with_non_increasing_now_is_rejected(current_tracked, source, effective_from, back):
    current = MemberVersion(1, effective_from, None, current_tracked)
    now = effective_from - back
    if source == current_tracked:
        assert decide_scd2(current, source, now).action == NO_CHANGE
    else:
        with pytest.raises(ValueError):
            decide_scd2(current, source, now)


@settings(max_examples=200)
@given(current_tracked=tracked_tuples, source=tracked_tuples, effective_from=_base_times, step=_steps)
def test_closed_version_as_current_is_rejected(current_tracked, source, effective_from, step):
    closed = MemberVersion(1, effective_from, effective_from + step, current_tracked)
    with pytest.raises(ValueError):
        decide_scd2(closed, source, effective_from + step + step)


@settings(max_examples=300)
@given(
    start=_base_times,
    updates=st.lists(st.tuples(tracked_tuples, _steps), min_size=1, max_size=12),
    rerun_step=_steps,
)
def test_sequence_keeps_exactly_one_current_and_rerun_is_idempotent(start, updates, rerun_step):
    versions: tuple[MemberVersion, ...] = ()
    next_key = 1
    now = start
    expected_versions = 0
    previous_source = None
    for source, step in updates:
        now = now + step
        d = decide_scd2(current_version(versions), source, now)
        if d.action != NO_CHANGE:
            expected_versions += 1
        versions = apply_scd2_decision(versions, d, next_key)
        next_key += 1

        # đúng một phiên bản hiện hành, và nó mang bộ thuộc tính nguồn vừa nạp
        current = [v for v in versions if v.is_current]
        assert len(current) == 1
        assert current[0].tracked == source
        assert current_version(versions) == current[0]

        # số phiên bản = 1 (NEW_MEMBER) + số lần thuộc tính đổi so với lần nạp trước
        if previous_source is None:
            assert d.action == NEW_MEMBER
        else:
            assert d.action == (NO_CHANGE if source == previous_source else NEW_VERSION)
        previous_source = source
        assert len(versions) == expected_versions

        # chuỗi phiên bản liên tục, effective_to > effective_from, effective_from duy nhất
        for older, newer in zip(versions, versions[1:]):
            assert older.effective_to is not None
            assert older.effective_to == newer.effective_from
            assert older.effective_to > older.effective_from
        assert len({v.effective_from for v in versions}) == len(versions)

    # nạp lại cùng nguồn khi đã ở trạng thái cuối → NO_CHANGE, không thêm phiên bản (Req 11.6)
    final_source = updates[-1][0]
    for rerun_now in (now, now + rerun_step):
        again = decide_scd2(current_version(versions), final_source, rerun_now)
        assert again.action == NO_CHANGE
        assert apply_scd2_decision(versions, again) == versions
