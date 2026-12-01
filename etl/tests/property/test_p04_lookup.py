"""Property 4: Tra Surrogate_Key luôn hợp lệ, orphan được ghi nhận.

*Với mọi* chỉ mục Dimension (ánh xạ Natural_Key → Surrogate_Key, luôn có ``""`` → ``-1``) và mọi giá
trị khóa nguồn, khóa trả về luôn thuộc tập các Surrogate_Key có trong Dimension hoặc bằng ``-1``; khóa
nguồn null hoặc rỗng trả ``-1`` không kèm sự kiện; khóa nguồn khác rỗng không có trong chỉ mục trả
``-1`` kèm đúng một sự kiện ``ORPHAN_LOOKUP`` với ``record_key`` là khóa nghiệp vụ của dòng Fact.

**Validates: Requirements 9.2, 9.3, 12.2**
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from hypothesis import assume, given, settings
from hypothesis import strategies as st

from etl_pipeline.models import DqEvent
from etl_pipeline.transform.lookup import (
    ORPHAN_LOOKUP,
    UNKNOWN_KEY,
    DimIndex,
    lookup_commodity_via_contract,
    lookup_key,
    lookup_member_via_account,
    normalize_natural_key,
)
from etl_pipeline.transform.scd2 import MEMBER_BEFORE_FIRST_VERSION, MemberVersion

FACT_TABLES = ("fact_orders", "fact_order_events", "fact_trades")
DIM_NAMES = ("dim_commodity", "dim_contract", "dim_account", "dim_member")

# Ký tự "§" không xuất hiện trong message cố định của lookup.py, nên kiểm được message không chứa
# giá trị nguồn mà không bị trùng ngẫu nhiên với chữ trong câu thông báo.
_MARK = "§"
natural_keys = st.text(min_size=1, max_size=12).map(lambda s: _MARK + s)
surrogate_keys = st.integers(min_value=1, max_value=10**9)
dim_mappings = st.dictionaries(natural_keys, surrogate_keys, max_size=20)
business_keys = st.one_of(
    st.text(min_size=1, max_size=20),
    st.integers(min_value=0, max_value=10**12),
)
missing_values = st.sampled_from([None, ""])


@st.composite
def dim_and_value(draw: st.DrawFn) -> tuple[dict[str, int], Any]:
    """Chỉ mục Dimension và một giá trị nguồn: thiếu khóa, có trong chỉ mục, hoặc orphan."""
    mapping = draw(dim_mappings)
    choices = [missing_values, natural_keys, st.integers(min_value=-5, max_value=10**6)]
    if mapping:
        choices.append(st.sampled_from(sorted(mapping)))
    value = draw(st.one_of(*choices))
    return mapping, value


# ---------------------------------------------------------------------------
# lookup_key
# ---------------------------------------------------------------------------


@settings(max_examples=300)
@given(
    case=dim_and_value(),
    business_key=business_keys,
    dim_name=st.sampled_from(DIM_NAMES),
    table=st.sampled_from(FACT_TABLES),
)
def test_lookup_key_always_valid_and_orphans_recorded(
    case: tuple[dict[str, int], Any], business_key: Any, dim_name: str, table: str
) -> None:
    mapping, value = case
    dim = DimIndex(mapping)
    # Unknown_Member luôn có trong chỉ mục.
    assert dim.by_natural_key[""] == UNKNOWN_KEY
    assert UNKNOWN_KEY in dim.surrogate_keys

    key, event = lookup_key(
        dim, value, business_key=business_key, dim_name=dim_name, table_name=table, key_name="k"
    )

    # Khóa trả về luôn hợp lệ: thuộc Dimension hoặc -1.
    assert key in dim.surrogate_keys or key == UNKNOWN_KEY

    nk = normalize_natural_key(value)
    if nk is None or nk == "":
        assert (key, event) == (UNKNOWN_KEY, None)
    elif nk in mapping:
        assert (key, event) == (mapping[nk], None)
    else:
        assert key == UNKNOWN_KEY
        assert isinstance(event, DqEvent)
        assert event.rule_code == ORPHAN_LOOKUP
        assert event.table_name == table
        assert event.record_key == normalize_natural_key(business_key)
        # L9: message không chứa giá trị cột nguồn.
        if nk.startswith(_MARK):
            assert nk not in event.message


@settings(max_examples=100)
@given(mapping=dim_mappings, value=missing_values, business_key=business_keys)
def test_missing_key_gives_unknown_without_event(
    mapping: dict[str, int], value: str | None, business_key: Any
) -> None:
    assert lookup_key(
        DimIndex(mapping), value, business_key=business_key, dim_name="dim_contract", table_name="fact_trades"
    ) == (UNKNOWN_KEY, None)


@settings(max_examples=100)
@given(mapping=dim_mappings, value=natural_keys, business_key=business_keys)
def test_table_name_defaults_to_dim_name(mapping: dict[str, int], value: str, business_key: Any) -> None:
    assume(value not in mapping)
    key, event = lookup_key(DimIndex(mapping), value, business_key=business_key, dim_name="dim_account")
    assert key == UNKNOWN_KEY
    assert event is not None and event.table_name == "dim_account"


def test_empty_natural_key_in_source_mapping_is_overridden_to_unknown() -> None:
    dim = DimIndex({"": 7, "A": 3})
    assert dim.by_natural_key[""] == UNKNOWN_KEY
    assert lookup_key(dim, "", business_key="x", dim_name="d") == (UNKNOWN_KEY, None)
    assert lookup_key(dim, "A", business_key="x", dim_name="d") == (3, None)


# ---------------------------------------------------------------------------
# lookup_member_via_account
# ---------------------------------------------------------------------------

_BASE = datetime(2026, 1, 1)


@st.composite
def member_versions(draw: st.DrawFn) -> tuple[MemberVersion, ...]:
    """Chuỗi phiên bản liên tục của một ``member_code``; phiên bản cuối là hiện hành."""
    n = draw(st.integers(min_value=1, max_value=4))
    gaps = draw(st.lists(st.integers(min_value=1, max_value=10_000), min_size=n, max_size=n))
    keys = draw(st.lists(surrogate_keys, min_size=n, max_size=n, unique=True))
    starts = []
    t = _BASE
    for g in gaps:
        t = t + timedelta(minutes=g)
        starts.append(t)
    out = []
    for i in range(n):
        end = starts[i + 1] if i + 1 < n else None
        out.append(MemberVersion(keys[i], starts[i], end, ("n", "c", "s")))
    return tuple(out)


@st.composite
def member_case(draw: st.DrawFn) -> dict[str, Any]:
    scd = draw(st.dictionaries(natural_keys, member_versions(), max_size=5))
    member_code_choices = [missing_values, natural_keys]
    if scd:
        member_code_choices.append(st.sampled_from(sorted(scd)))
    acct_index = draw(
        st.dictionaries(natural_keys, st.one_of(*member_code_choices), max_size=8)
    )
    acct_choices = [missing_values, natural_keys]
    if acct_index:
        acct_choices.append(st.sampled_from(sorted(acct_index)))
    acctno = draw(st.one_of(*acct_choices))
    event_ts = draw(
        st.one_of(
            st.none(),
            st.datetimes(min_value=datetime(2025, 1, 1), max_value=datetime(2027, 12, 31)),
        )
    )
    return {"scd": scd, "acct_index": acct_index, "acctno": acctno, "event_ts": event_ts}


@settings(max_examples=300)
@given(case=member_case(), business_key=business_keys, table=st.sampled_from(FACT_TABLES[:2]))
def test_member_via_account_valid_and_orphans_recorded(
    case: dict[str, Any], business_key: Any, table: str
) -> None:
    scd, acct_index, acctno, event_ts = case["scd"], case["acct_index"], case["acctno"], case["event_ts"]
    key, event = lookup_member_via_account(
        acct_index, scd, acctno, event_ts, business_key, table_name=table
    )
    all_keys = {v.member_key for versions in scd.values() for v in versions}
    assert key in all_keys or key == UNKNOWN_KEY

    acct = normalize_natural_key(acctno)
    if acct is None or acct == "" or acct not in acct_index:
        # Tài khoản thiếu hoặc orphan đã được ghi ở lần tra account_key.
        assert (key, event) == (UNKNOWN_KEY, None)
        return
    member_code = acct_index[acct]
    if member_code is None or member_code == "":
        assert (key, event) == (UNKNOWN_KEY, None)
        return
    if member_code not in scd:
        assert key == UNKNOWN_KEY
        assert event is not None
        assert event.rule_code == ORPHAN_LOOKUP
        assert event.table_name == table
        assert event.record_key == normalize_natural_key(business_key)
        assert member_code not in event.message
        return

    versions = scd[member_code]
    assert key in {v.member_key for v in versions}
    if event_ts is None:
        assert key == versions[-1].member_key
        assert event is None
    elif event_ts < versions[0].effective_from:
        assert key == versions[0].member_key
        assert event is not None
        assert event.rule_code == MEMBER_BEFORE_FIRST_VERSION
        assert event.table_name == table
        assert event.record_key == normalize_natural_key(business_key)
    else:
        covering = [
            v
            for v in versions
            if v.effective_from <= event_ts and (v.effective_to is None or event_ts < v.effective_to)
        ]
        assert len(covering) == 1
        assert (key, event) == (covering[0].member_key, None)


# ---------------------------------------------------------------------------
# lookup_commodity_via_contract
# ---------------------------------------------------------------------------


@settings(max_examples=200)
@given(
    index=st.dictionaries(surrogate_keys, surrogate_keys, max_size=10),
    contract_key=st.one_of(st.just(UNKNOWN_KEY), surrogate_keys),
)
def test_commodity_via_contract_valid(index: dict[int, int], contract_key: int) -> None:
    result = lookup_commodity_via_contract(index, contract_key)
    assert result in set(index.values()) | {UNKNOWN_KEY}
    if contract_key == UNKNOWN_KEY or contract_key not in index:
        assert result == UNKNOWN_KEY
    else:
        assert result == index[contract_key]
