"""Differential test Display_Function của lõi JS với Dashboard_Model (design Property 9).

Dùng lại ``NodeCore`` (và ``node_harness.js``) của ``test_hd_p13_js_differential.py``: một tiến trình
``node`` cho cả module (fixture scope module). Mỗi ví dụ Hypothesis gửi một loạt yêu cầu JSON mỗi dòng
cho 8 hàm ``prevRange``, ``pctChange``, ``fmtPercent``, ``niceTicks``, ``tickIndices``, ``closeSeries``,
``ohlcDirection``, ``shares`` rồi so kết quả (qua JSON) bằng tuyệt đối với hàm Python tương ứng.

Đầu vào từ ``strategies_ui`` (``ranges``, ``valid_ranges``, ``num_or_none``, ``tick_max``,
``ohlc_sets``, ``contract_indices``) cộng các điểm cố định: điểm hòa ``toFixed(1)`` của ``fmt_percent``
và các cặp làm tràn ``round6`` của ``pct_change``. Không có ``node`` trên PATH thì skip có lý do.
"""

from __future__ import annotations

import json
import shutil
from typing import Any, Iterator

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from dwh_analytics import dashboard_model as dm
from tests.property.strategies_hd import finite_floats
from tests.property.strategies_ui import (
    contract_indices,
    num_or_none,
    ohlc_sets,
    ranges,
    tick_max,
    valid_ranges,
)
from tests.property.test_hd_p13_js_differential import NodeCore, _py, _range_json, _same

pytestmark = pytest.mark.node

#: Điểm hòa của ``Math.abs(x * 100).toFixed(1)`` và biên ``|x · 100| ≥ 1e15``.
_PERCENT_POINTS = (
    0.00125, 0.00375, -0.00125, -0.00375, 0.00025, 0.0005, -0.0005, 0.0, -0.0,
    0.000499, 1.0, -1.0, 12.345, 1e13, -1e13, 9.999999999999e12, 1e12,
)

#: Cặp ``(cur, prev)`` biên của ``pct_change``: tràn ``round6``, ``prev`` rất nhỏ, ``prev = 0``.
_PCT_PAIRS = (
    (1e300, 1e-300), (-1e300, 1e-300), (1e308, -1e308), (1e302, 1.0), (-1e302, 1.0),
    (1.5e302, 1.0), (9.9e301, 1.0), (1e300, 5e-324), (1.0, 5e-324), (0.0, 0.0), (5.0, 0.0),
    (1.0, 1.0), (-3.0, -3.0), (0.0, 1e-6), (1e12, -1e12),
    (1e12, 3e-06),  # JS in 333333333333333300 (số nguyên JSON > 2^53), Python ra float
)


def _align_numbers(js: Any, py: Any) -> Any:
    """Đổi số nguyên JSON của ``js`` thành ``float`` ở đúng vị trí mà ``py`` là ``float``.

    JS in số thực nguyên lớn (ví dụ ``333333333333333300``) không có phần thập phân nên ``json.loads``
    đọc thành ``int`` chính xác; so ``int == float`` với ``int`` > 2^53 sai dù cùng một double. Phép đổi
    ``float(int)`` lấy đúng double JS đã in (chuỗi in là dạng ngắn nhất của double đó), nên không nới lỏng
    so sánh: giá trị khác nhau vẫn khác nhau. Không đụng ``bool`` và vị trí mà ``py`` là ``int``.
    """
    if isinstance(py, float) and isinstance(js, int) and not isinstance(js, bool):
        return float(js)
    if isinstance(py, list) and isinstance(js, list) and len(py) == len(js):
        return [_align_numbers(j, p) for j, p in zip(js, py)]
    if isinstance(py, dict) and isinstance(js, dict):
        return {k: _align_numbers(v, py[k]) if k in py else v for k, v in js.items()}
    return js


def _same_p09(js: dict[str, Any], py: dict[str, Any]) -> bool:
    return _same(_align_numbers(js, py), py)


@pytest.fixture(scope="module")
def node_core() -> Iterator[NodeCore]:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node không có trên PATH")
    core = NodeCore(node)
    try:
        yield core
    finally:
        core.close()


def _rjson(r: Any) -> Any:
    return _range_json(r) if isinstance(r, dm.Range) else r


_price = st.one_of(st.none(), st.sampled_from((0.0, 1.0, -1.0, 1e7)), finite_floats(-10**7, 10**7))
_share_value = st.one_of(
    st.none(), st.booleans(), num_or_none(),
    st.sampled_from((0.0, -0.0, 1.0, -1.0, 0.5, 1e-6, 1e12, -1e12)),
    st.integers(min_value=-10**9, max_value=10**9),
)
_percent_input = st.one_of(
    num_or_none(),
    st.floats(min_value=-1e14, max_value=1e14, allow_nan=False, allow_infinity=False),
    st.integers(min_value=-100000, max_value=100000).map(lambda i: i / 4000),  # bội của 0,00025
)


@st.composite
def _cases(draw: st.DrawFn) -> dict[str, Any]:
    return {
        "ranges": draw(st.lists(ranges(), min_size=1, max_size=6)),
        "pct": draw(st.lists(st.tuples(num_or_none(), num_or_none()), max_size=8)),
        "percent": draw(st.lists(_percent_input, max_size=8)),
        "ticks": draw(st.lists(st.tuples(tick_max(), st.integers(min_value=-2, max_value=25)), max_size=6)),
        "indices": draw(st.lists(st.tuples(
            st.one_of(st.integers(min_value=-2, max_value=30), st.integers(min_value=0, max_value=5000)),
            st.integers(min_value=-1, max_value=12),
        ), max_size=6)),
        "ohlc": draw(ohlc_sets()),
        "series": draw(st.lists(st.tuples(valid_ranges(), contract_indices()), min_size=1, max_size=4)),
        "dirs": draw(st.lists(st.tuples(_price, _price), max_size=8)),
        "shares": draw(st.lists(st.lists(_share_value, max_size=12), min_size=1, max_size=3)),
    }


# Feature: dwh-dashboard-ui, Property 9: Display_Function của lõi JS bằng Dashboard_Model (differential)
@settings(max_examples=100, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(_cases())
def test_display_functions_match_dashboard_model(node_core: NodeCore, case: dict[str, Any]) -> None:
    """**Validates: Requirements 16.1, 16.10**"""
    calls: list[tuple[str, list[Any], dict[str, Any]]] = []
    for r in case["ranges"]:
        calls.append(("prevRange", [_rjson(r)], _py(dm.prev_range, r)))
    calls.append(("prevRange", [None], _py(dm.prev_range, None)))
    for cur, prev in list(case["pct"]) + list(_PCT_PAIRS):
        calls.append(("pctChange", [cur, prev], _py(dm.pct_change, cur, prev)))
    for x in list(case["percent"]) + list(_PERCENT_POINTS):
        calls.append(("fmtPercent", [x], _py(dm.fmt_percent, x)))
    for m, count in case["ticks"]:
        calls.append(("niceTicks", [m, count], _py(dm.nice_ticks, m, count)))
        calls.append(("niceTicks", [m], _py(dm.nice_ticks, m)))
    for n, k in case["indices"]:
        calls.append(("tickIndices", [n, k], _py(dm.tick_indices, n, k)))
    for r, idx in case["series"]:
        calls.append(("closeSeries", [case["ohlc"], _rjson(r), idx], _py(dm.close_series, case["ohlc"], r, idx)))
    for row in case["ohlc"]:
        calls.append(("ohlcDirection", [row[2], row[5]], _py(dm.ohlc_direction, row[2], row[5])))
    for o, c in case["dirs"]:
        calls.append(("ohlcDirection", [o, c], _py(dm.ohlc_direction, o, c)))
    for values in case["shares"]:
        calls.append(("shares", [values], _py(dm.shares, values)))

    results = node_core.call_many([(fn, args) for fn, args, _ in calls])
    mismatches = [
        {"fn": fn, "args": args, "js": js, "py": py}
        for (fn, args, py), js in zip(calls, results)
        if not _same_p09(js, py)
    ]
    assert not mismatches, json.dumps(mismatches[:3], ensure_ascii=False)[:4000]


def test_pct_change_overflow_is_none() -> None:
    """Lỗi cũ: ``pct_change(1e300, 1e-300)`` ném ``OverflowError``; nay ``None`` như JS."""
    for cur, prev in ((1e300, 1e-300), (-1e300, 1e-300), (1e308, -1e308), (1e302, 1.0), (1.0, 5e-324)):
        assert dm.pct_change(cur, prev) is None
    assert dm.pct_change(9.9e301, 1.0) is not None


def test_pct_change_large_integer_output_matches(node_core: NodeCore) -> None:
    """``pctChange(1e12, 3e-06)``: JS in số nguyên > 2^53, vẫn bằng float của Python; giá trị lệch vẫn sai."""
    py = _py(dm.pct_change, 1e12, 3e-06)
    [js] = node_core.call_many([("pctChange", [1e12, 3e-06])])
    assert isinstance(py["ok"], float) and py["ok"] > 2**53
    assert _same_p09(js, py), (js, py)
    assert not _same_p09({"ok": int(py["ok"]) + 64}, py)  # double kế tiếp (ULP = 64) vẫn bị phát hiện
