"""Property 7: Chọn phiên bản thành viên theo thời điểm sự kiện.

*Với mọi* chuỗi phiên bản liên tục của một ``member_code`` và mọi thời điểm sự kiện,
``resolve_member_key`` trả phiên bản phủ thời điểm đó
(``effective_from <= ts < coalesce(effective_to, +∞)``); với thời điểm nhỏ hơn ``effective_from`` của
phiên bản sớm nhất, trả ``member_key`` của phiên bản sớm nhất kèm đúng một sự kiện
``MEMBER_BEFORE_FIRST_VERSION``.

Bổ sung theo hợp đồng của hàm: ``versions`` rỗng → ``(-1, None)``; ``event_ts`` null → phiên bản hiện
hành, không kèm sự kiện; thời điểm có múi giờ được so như thời điểm UTC naive tương ứng.

**Validates: Requirements 11.7, 9.4**
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from hypothesis import assume, given, settings
from hypothesis import strategies as st

from etl_pipeline.models import DqEvent
from etl_pipeline.transform.scd2 import (
    MEMBER_BEFORE_FIRST_VERSION,
    UNKNOWN_MEMBER_KEY,
    MemberVersion,
    resolve_member_key,
)

_MIN = datetime(2000, 1, 1)
_MAX = datetime(2090, 1, 1)
_TRACKED = st.tuples(
    st.one_of(st.none(), st.text(max_size=5)),
    st.one_of(st.none(), st.text(max_size=5)),
    st.one_of(st.none(), st.sampled_from(["A", "S", "C"])),
)
_OFFSETS = st.integers(min_value=-14 * 60, max_value=14 * 60).map(
    lambda m: timezone(timedelta(minutes=m))
)
_GAPS = st.one_of(
    st.integers(min_value=1, max_value=1000).map(lambda us: timedelta(microseconds=us)),
    st.integers(min_value=1, max_value=30 * 86400).map(lambda s: timedelta(seconds=s)),
)


@st.composite
def version_chains(draw: st.DrawFn) -> list[MemberVersion]:
    """Chuỗi phiên bản liên tục (``effective_to`` = ``effective_from`` kế tiếp, cuối cùng mở).

    ``member_key`` phân biệt; trả theo thứ tự xáo trộn (hàm phải tự sắp theo ``effective_from``).
    """
    n = draw(st.integers(min_value=1, max_value=6))
    start = draw(st.datetimes(min_value=_MIN, max_value=datetime(2050, 1, 1)))
    bounds = [start]
    for _ in range(n - 1):
        bounds.append(bounds[-1] + draw(_GAPS))
    keys = draw(st.lists(st.integers(min_value=1, max_value=10**9), min_size=n, max_size=n, unique=True))
    versions = [
        MemberVersion(
            member_key=keys[i],
            effective_from=bounds[i],
            effective_to=bounds[i + 1] if i + 1 < n else None,
            tracked=draw(_TRACKED),
        )
        for i in range(n)
    ]
    return draw(st.permutations(versions))


@st.composite
def chain_and_ts(draw: st.DrawFn) -> tuple[list[MemberVersion], datetime]:
    """Chuỗi phiên bản và thời điểm sự kiện naive: tùy ý, đúng biên, sát trước biên, hoặc trước sớm nhất."""
    versions = draw(version_chains())
    starts = sorted(v.effective_from for v in versions)
    one_us = timedelta(microseconds=1)
    ts = draw(
        st.one_of(
            st.datetimes(min_value=_MIN, max_value=_MAX),
            st.sampled_from(starts),
            st.sampled_from(starts).map(lambda b: b - one_us),
            st.sampled_from(starts).map(lambda b: b + one_us),
            st.datetimes(min_value=_MIN, max_value=starts[0] - one_us)
            if starts[0] > _MIN
            else st.just(starts[0] - one_us),
        )
    )
    return versions, ts


def _covering(versions: list[MemberVersion], ts: datetime) -> list[MemberVersion]:
    """Oracle: mọi phiên bản có ``effective_from <= ts < coalesce(effective_to, +∞)``."""
    return [
        v for v in versions
        if v.effective_from <= ts and (v.effective_to is None or ts < v.effective_to)
    ]


@settings(max_examples=300, deadline=None)
@given(data=chain_and_ts(), business_key=st.one_of(st.none(), st.text(min_size=1, max_size=12)))
def test_resolve_member_key_picks_covering_version_or_earliest(
    data: tuple[list[MemberVersion], datetime], business_key: str | None
) -> None:
    versions, ts = data
    earliest = min(versions, key=lambda v: v.effective_from)

    key, event = resolve_member_key(versions, ts, business_key=business_key, table_name="fact_orders")

    if ts < earliest.effective_from:
        assert _covering(versions, ts) == []
        assert key == earliest.member_key
        assert isinstance(event, DqEvent)
        assert event.rule_code == MEMBER_BEFORE_FIRST_VERSION
        assert event.record_key == business_key
        assert event.table_name == "fact_orders"
    else:
        covering = _covering(versions, ts)
        assert len(covering) == 1
        assert key == covering[0].member_key
        assert event is None


@settings(max_examples=200, deadline=None)
@given(data=chain_and_ts(), tz=_OFFSETS)
def test_resolve_member_key_tz_aware_event_ts_equals_naive_utc(
    data: tuple[list[MemberVersion], datetime], tz: timezone
) -> None:
    """``event_ts`` có múi giờ được so như thời điểm UTC naive tương ứng."""
    versions, ts_naive_utc = data
    aware = ts_naive_utc.replace(tzinfo=timezone.utc).astimezone(tz)

    assert resolve_member_key(versions, aware, business_key="BK") == resolve_member_key(
        versions, ts_naive_utc, business_key="BK"
    )


@settings(max_examples=200, deadline=None)
@given(data=chain_and_ts(), tz=_OFFSETS)
def test_resolve_member_key_tz_aware_versions_equal_naive_utc(
    data: tuple[list[MemberVersion], datetime], tz: timezone
) -> None:
    """Phiên bản có múi giờ cho cùng kết quả với phiên bản UTC naive tương ứng."""
    versions, ts = data

    def to_aware(dt: datetime | None) -> datetime | None:
        return None if dt is None else dt.replace(tzinfo=timezone.utc).astimezone(tz)

    aware_versions = [
        MemberVersion(v.member_key, to_aware(v.effective_from), to_aware(v.effective_to), v.tracked)
        for v in versions
    ]
    assert resolve_member_key(aware_versions, ts, business_key="BK") == resolve_member_key(
        versions, ts, business_key="BK"
    )


@settings(max_examples=100, deadline=None)
@given(versions=version_chains())
def test_resolve_member_key_null_ts_returns_current_without_event(versions: list[MemberVersion]) -> None:
    current = [v for v in versions if v.effective_to is None]
    assume(len(current) == 1)

    assert resolve_member_key(versions, None, business_key="BK") == (current[0].member_key, None)


@given(ts=st.one_of(st.none(), st.datetimes(min_value=_MIN, max_value=_MAX)))
def test_resolve_member_key_empty_versions_is_unknown(ts: datetime | None) -> None:
    assert resolve_member_key([], ts, business_key="BK") == (UNKNOWN_MEMBER_KEY, None)
