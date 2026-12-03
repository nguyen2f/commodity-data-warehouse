"""Property 6: Chọn dòng theo khoảng ngày và bộ lọc hợp đồng.

**Validates: Requirements 9.2, 9.3, 9.4, 9.5, 9.6, 8.2**
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_analytics.dashboard_model import INVALID, Range, in_range, ohlc_rows, resolve_range
from tests.property.strategies_hd import dashboard_data, date_key_of, filter_states

_PRESET_N = {"7": 7, "30": 30, "90": 90}
_DIGITS = "0123456789"
_EXTRA_BAD = ("２０２６-０１-０１", " 2026-01-01", "2026-01-01 ", "2026/01/01", "0000-01-01", "2026-02-29")


def _strict_iso(s: Any) -> date | None:
    """Oracle độc lập: đúng dạng ``YYYY-MM-DD`` chữ số ASCII và là ngày lịch có thật."""
    if not isinstance(s, str) or len(s) != 10 or s[4] != "-" or s[7] != "-":
        return None
    if any(ch not in _DIGITS for ch in s[:4] + s[5:7] + s[8:]):
        return None
    try:
        return date(int(s[:4]), int(s[5:7]), int(s[8:]))
    except ValueError:
        return None


def _key_date(k: int) -> date:
    return date(k // 10000, k // 100 % 100, k % 100)


@st.composite
def _cases(draw: st.DrawFn) -> dict[str, Any]:
    data = draw(dashboard_data())
    fs = draw(filter_states(data))
    anchor = draw(st.one_of(
        st.just(data["anchor_date_key"]),
        st.none(),
        st.dates(min_value=date(2025, 1, 1), max_value=date(2035, 12, 31)).map(date_key_of),
    ))
    start, end = fs["start"], fs["end"]
    if fs["preset"] == "custom":
        # Thêm ngày rỗng/None, ngày bằng nhau và chuỗi sai khác.
        start = draw(st.one_of(st.just(start), st.none(), st.sampled_from(_EXTRA_BAD)))
        end = draw(st.one_of(st.just(end), st.none(), st.just(start), st.sampled_from(_EXTRA_BAD)))
    return {"data": data, "anchor": anchor, "preset": fs["preset"], "start": start, "end": end,
            "contract": fs["contract"], "commodity": fs["commodity"]}


def _probe_keys(data: dict[str, Any], bounds: list[date]) -> list[int]:
    """``date_key`` của mọi dòng dữ liệu, ``-1`` và các ngày quanh đầu mút của khoảng."""
    keys = {r[0] for name in ("days", "member_days", "group_days", "ohlc") for r in data[name]}
    keys.add(-1)
    for b in bounds:
        for off in (-1, 0, 1):
            keys.add(date_key_of(b + timedelta(days=off)))
    return sorted(keys)


# Feature: dwh-html-dashboard, Property 6: Chọn dòng theo khoảng ngày và bộ lọc hợp đồng
@settings(max_examples=300, deadline=None)
@given(case=_cases())
def test_range_selection_and_contract_filter(case: dict[str, Any]) -> None:
    data, anchor, preset = case["data"], case["anchor"], case["preset"]
    start, end = case["start"], case["end"]
    r = resolve_range(anchor, preset, start, end)

    bounds: list[date] = []
    if preset == "custom":
        s, e = _strict_iso(start), _strict_iso(end)
        if s is None or e is None or s > e:
            assert r == INVALID
            return
        bounds = [s, e]

        def expected(k: int) -> bool:
            return k != -1 and s <= _key_date(k) <= e
    elif preset == "all" or anchor is None:
        def expected(k: int) -> bool:
            return True
    else:
        a = _key_date(anchor)
        lo = a - timedelta(days=_PRESET_N[preset] - 1)
        bounds = [lo, a]

        def expected(k: int) -> bool:
            return k != -1 and lo <= _key_date(k) <= a

    assert r != INVALID and isinstance(r, Range)
    for k in _probe_keys(data, bounds):
        assert in_range(k, r) == expected(k), (k, r)

    # Bộ lọc OHLC: giữ dòng khi và chỉ khi thuộc khoảng, khớp hợp đồng và mã hàng hóa (nếu có chọn).
    contract, commodity, contracts = case["contract"], case["commodity"], data["contracts"]
    want = sorted(
        (row[0], row[1]) for row in data["ohlc"]
        if expected(row[0])
        and (contract is None or row[1] == contract)
        and (commodity is None or contracts[row[1]][3] == commodity)
    )
    got = ohlc_rows(data["ohlc"], contracts, r, contract, commodity)
    assert sorted((row[0], row[1]) for row in got) == want
    assert len(got) == len(want)
