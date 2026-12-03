"""Property 4: Data_Cap giữ dòng mới nhất và báo đúng (design D9, Req 12.1, 12.2, 5.7).

Hai phần:

- ``cap_rows`` trên tập dòng sinh ngẫu nhiên (``date_key`` từ một tập nhỏ có ``-1`` để có nhiều giá trị
  trùng) với Data_Cap 1..20.
- ``build_dashboard_data`` trên ``strategies_hd.kpi_results`` với ``Caps`` nhỏ, so với bản dựng không cắt
  (``DEFAULT_CAPS``). Khi từ điển thành viên/hợp đồng vượt cap: Unknown_Member và hợp đồng ``-1`` luôn
  được giữ, phần còn lại theo ``date_key`` gần nhất; dòng trỏ tới phần tử bị bỏ bị loại và chỉ số được
  đánh lại. Tập dòng so sau khi giải mã chỉ số qua từ điển, nên việc đánh lại chỉ số không ảnh hưởng.
  ``truncation`` có đúng một mục cho mỗi tập bị cắt; ``TRUNCATED`` có mặt khi và chỉ khi ``truncation``
  khác rỗng.

**Validates: Requirements 12.1, 12.2, 5.7**
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from hypothesis import example, given, settings
from hypothesis import strategies as st

from dwh_analytics.dashboard_data import DEFAULT_CAPS, Caps, build_dashboard_data, cap_rows
from dwh_analytics.kpi_reference import UNKNOWN_KEY
from dwh_analytics.mockup import SIDE_LABELS
from tests.property.strategies_hd import kpi_results

_GENERATED_AT = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone(timedelta(hours=7)))
_ROW_SETS = ("days", "member_days", "group_days", "ohlc")


# ---------------------------------------------------------------------------
# Kiểm tra chung cho một tập dòng đã cắt
# ---------------------------------------------------------------------------


def _is_subsequence(kept: list[Any], full: list[Any]) -> bool:
    it = iter(full)
    return all(any(k == f for f in it) for k in kept)


def _check_capped(full: list[list[Any]], kept: list[list[Any]], cap: int) -> None:
    """``kept`` là kết quả cắt ``full`` (cột 0 là ``date_key``) theo ``cap``."""
    unknown_full = [r for r in full if r[0] == UNKNOWN_KEY]
    known_full = [r for r in full if r[0] != UNKNOWN_KEY]
    unknown_kept = [r for r in kept if r[0] == UNKNOWN_KEY]
    known_kept = [r for r in kept if r[0] != UNKNOWN_KEY]

    # Thứ tự tương đối giữ nguyên; mọi dòng -1 được giữ.
    assert _is_subsequence(kept, full)
    assert unknown_kept == unknown_full
    # Không quá cap dòng khác -1; không bỏ dòng khi chưa vượt cap.
    assert len(known_kept) == min(cap, len(known_full))
    assert len(kept) <= cap + len(unknown_full)
    # Dòng giữ lại mới hơn hoặc bằng mọi dòng bị bỏ.
    dropped = list(known_full)
    for r in known_kept:
        dropped.remove(r)
    if known_kept and dropped:
        assert min(r[0] for r in known_kept) >= max(r[0] for r in dropped)


# ---------------------------------------------------------------------------
# cap_rows
# ---------------------------------------------------------------------------


@st.composite
def _rows_and_cap(draw: st.DrawFn) -> tuple[list[list[Any]], int]:
    pool = draw(st.lists(st.integers(min_value=20260101, max_value=20341231), min_size=1, max_size=6, unique=True))
    keys = st.sampled_from(pool + [UNKNOWN_KEY])
    n = draw(st.integers(min_value=0, max_value=40))
    # Cột 1 là số thứ tự ban đầu để mọi dòng phân biệt được.
    rows = [[draw(keys), i, draw(st.integers(min_value=0, max_value=3))] for i in range(n)]
    return rows, draw(st.integers(min_value=1, max_value=20))


# Feature: dwh-html-dashboard, Property 4: Data_Cap giữ dòng mới nhất và báo đúng
@settings(max_examples=100, deadline=None)
@given(_rows_and_cap())
@example(([[20260105, 0, 0], [UNKNOWN_KEY, 1, 0], [20260101, 2, 0], [20260105, 3, 0]], 1))
@example(([[UNKNOWN_KEY, 0, 0], [UNKNOWN_KEY, 1, 0]], 1))
def test_cap_rows_keeps_newest_and_unknown(case: tuple[list[list[Any]], int]) -> None:
    """**Validates: Requirements 12.1, 12.2**"""
    rows, cap = case
    before = [list(r) for r in rows]
    kept, total = cap_rows(rows, cap)
    assert rows == before  # thuần: không đổi đầu vào
    assert total == len(rows)
    _check_capped(rows, kept, cap)


# ---------------------------------------------------------------------------
# build_dashboard_data với Caps nhỏ
# ---------------------------------------------------------------------------


_small_caps = st.builds(
    Caps,
    days=st.integers(min_value=1, max_value=20),
    member_days=st.integers(min_value=1, max_value=20),
    group_days=st.integers(min_value=1, max_value=20),
    ohlc=st.integers(min_value=1, max_value=20),
    members=st.integers(min_value=1, max_value=8),
    contracts=st.integers(min_value=1, max_value=6),
)


def _build(kpi: dict[str, Any], caps: Caps) -> dict[str, Any]:
    return build_dashboard_data(kpi, SIDE_LABELS, None, None, generated_at=_GENERATED_AT, caps=caps)


def _decode(data: dict[str, Any]) -> dict[str, list[list[Any]]]:
    """Tập dòng với chỉ số thay bằng khóa tự nhiên (mã thành viên, mã nhóm, ``contract_key``)."""
    members, groups, contracts = data["members"], data["groups"], data["contracts"]

    def sub(rows: list[list[Any]], lookup: Any) -> list[list[Any]]:
        for r in rows:
            assert 0 <= r[1] < len(lookup)
        return [[r[0], lookup[r[1]], *r[2:]] for r in rows]

    return {
        "days": [list(r) for r in data["days"]],
        "member_days": sub(data["member_days"], [m[0] for m in members]),
        "group_days": sub(data["group_days"], groups),
        "ohlc": sub(data["ohlc"], [c[0] for c in contracts]),
        "all_members": [[r[0], members[r[1]][0], *r[2:]] for r in data["all"]["members"]],
    }


def _latest(rows: list[list[Any]]) -> dict[Any, int]:
    out: dict[Any, int] = {}
    for r in rows:
        out[r[1]] = max(out.get(r[1], UNKNOWN_KEY), r[0])
    return out


def _check_dictionary(full: list[Any], kept: list[Any], cap: int, key: Any, always: Any,
                      latest: dict[Any, int]) -> None:
    """Từ điển cắt: giữ thứ tự, giữ phần tử bắt buộc, phần còn lại có ngày gần nhất."""
    assert _is_subsequence(kept, full)
    mandatory = [e for e in full if always(e)]
    assert all(e in kept for e in mandatory)
    if len(full) <= cap:
        assert kept == full
        return
    assert len(kept) == max(cap, len(mandatory))
    rest_kept = [key(e) for e in kept if not always(e)]
    rest_dropped = [key(e) for e in full if not always(e) and e not in kept]
    if rest_kept and rest_dropped:
        assert min(latest.get(k, UNKNOWN_KEY) for k in rest_kept) >= max(
            latest.get(k, UNKNOWN_KEY) for k in rest_dropped
        )


# Feature: dwh-html-dashboard, Property 4: Data_Cap giữ dòng mới nhất và báo đúng
@settings(max_examples=100, deadline=None)
@given(kpi_results(max_rows=20), _small_caps)
def test_build_dashboard_data_caps_and_truncation(kpi: dict[str, Any], caps: Caps) -> None:
    """**Validates: Requirements 12.1, 12.2, 5.7**"""
    full = _build(kpi, DEFAULT_CAPS)
    data = _build(kpi, caps)
    assert full["truncation"] == []  # dữ liệu sinh nhỏ hơn nhiều so với Data_Cap mặc định

    full_rows, rows = _decode(full), _decode(data)
    expected: dict[str, tuple[int, int]] = {}

    # Từ điển thành viên: Unknown_Member luôn giữ, còn lại theo date_key gần nhất của member_days.
    _check_dictionary(full["members"], data["members"], caps.members, key=lambda m: m[0],
                      always=lambda m: m[2], latest=_latest(full_rows["member_days"]))
    expected["members"] = (len(data["members"]), len(full["members"]))
    # Từ điển hợp đồng: hợp đồng -1 luôn giữ, còn lại theo date_key gần nhất của ohlc.
    _check_dictionary(full["contracts"], data["contracts"], caps.contracts, key=lambda c: c[0],
                      always=lambda c: c[0] == UNKNOWN_KEY, latest=_latest(full_rows["ohlc"]))
    expected["contracts"] = (len(data["contracts"]), len(full["contracts"]))
    # Từ điển nhóm không bị cắt.
    assert data["groups"] == full["groups"]

    kept_members = {m[0] for m in data["members"]}
    kept_contracts = {c[0] for c in data["contracts"]}
    remaining = {
        "days": full_rows["days"],
        "member_days": [r for r in full_rows["member_days"] if r[1] in kept_members],
        "group_days": full_rows["group_days"],
        "ohlc": [r for r in full_rows["ohlc"] if r[1] in kept_contracts],
    }
    for name in _ROW_SETS:
        _check_capped(remaining[name], rows[name], getattr(caps, name))
        expected[name] = (len(rows[name]), len(remaining[name]))

    # all.members: dòng của thành viên bị bỏ bị loại, phần còn lại giữ nguyên.
    assert rows["all_members"] == [r for r in full_rows["all_members"] if r[1] in kept_members]

    # truncation: một mục cho mỗi tập bị cắt, embedded/total đúng, không có mục cho tập không bị cắt.
    datasets = [t["dataset"] for t in data["truncation"]]
    assert len(datasets) == len(set(datasets))
    got = {t["dataset"]: (t["embedded"], t["total"]) for t in data["truncation"]}
    assert got == {k: v for k, v in expected.items() if v[0] < v[1]}
    assert ("TRUNCATED" in data["warnings"]) == bool(data["truncation"])
    # Cắt không đổi giá trị "Tất cả" của thẻ KPI và nhóm.
    assert data["all"]["cards"] == full["all"]["cards"]
    assert data["all"]["groups"] == full["all"]["groups"]
