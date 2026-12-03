"""Differential test lõi JS ``assets/dashboard_core.js`` với Dashboard_Model (design Property 13).

Một tiến trình ``node tests/property/node_harness.js <dashboard_core.js>`` cho cả module (fixture
scope module, đóng khi teardown). Mỗi ví dụ Hypothesis gửi một loạt yêu cầu JSON mỗi dòng qua stdin
(không qua dòng lệnh) rồi đọc đúng số dòng kết quả; kết quả hai bên được so bằng nhau tuyệt đối sau
khi chuẩn hóa qua JSON (tuple -> mảng, ``Range`` -> ``{lo, hi, include_unknown}``). Lỗi được so theo
sự có mặt (cả hai bên cùng ném lỗi).

Đầu vào lấy từ ``strategies_hd``: ``dashboard_data()``, ``filter_states(data)``, ``csv_cells()``,
``finite_floats()``, ``search_text()``. Không có ``node`` trên PATH thì skip có lý do.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable, Iterator

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from dwh_analytics import dashboard_model as dm
from dwh_analytics.paths import ASSETS_DIR
from tests.property.strategies_hd import (
    csv_cells,
    dashboard_data,
    filter_states,
    finite_floats,
    search_text,
)

pytestmark = pytest.mark.node

HARNESS = Path(__file__).resolve().parent / "node_harness.js"
CORE_JS = ASSETS_DIR / "dashboard_core.js"

#: Điểm hòa của ``toFixed(6)`` và ``Math.floor(x * 1e6 + 0.5)`` luôn được kiểm cùng số sinh ngẫu nhiên.
_TIE_POINTS = (0.0078125, -0.0078125, 0.0000005, -0.0000005, 1.0000005, 2.5e-7, 0.5, -0.5, 1e14 + 0.5, -0.0)


class NodeCore:
    """Tiến trình ``node`` chạy harness; ``call_many`` gửi nhiều yêu cầu rồi đọc đủ kết quả."""

    def __init__(self, node: str) -> None:
        self.proc = subprocess.Popen(
            [node, str(HARNESS), str(CORE_JS)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    def call_many(self, requests: list[tuple[str, list[Any]]]) -> list[dict[str, Any]]:
        assert self.proc.stdin is not None and self.proc.stdout is not None
        payload = "".join(json.dumps({"fn": fn, "args": args}, ensure_ascii=True) + "\n" for fn, args in requests)
        self.proc.stdin.write(payload.encode("ascii"))
        self.proc.stdin.flush()
        out = []
        for _ in requests:
            line = self.proc.stdout.readline()
            if not line:
                err = self.proc.stderr.read().decode("utf-8", "replace") if self.proc.stderr else ""
                raise AssertionError(f"node_harness dừng bất ngờ: {err[-2000:]}")
            out.append(json.loads(line.decode("utf-8")))
        return out

    def close(self) -> None:
        if self.proc.stdin:
            self.proc.stdin.close()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover
            self.proc.kill()
            self.proc.wait()
        for stream in (self.proc.stdout, self.proc.stderr):
            if stream:
                stream.close()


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


# ---------------------------------------------------------------------------
# Chuẩn hóa kết quả Python về dạng JSON
# ---------------------------------------------------------------------------


def _range_json(r: dm.Range) -> dict[str, Any]:
    return {"lo": r.lo, "hi": r.hi, "include_unknown": r.include_unknown}


def _to_json(v: Any) -> Any:
    if isinstance(v, dm.Range):
        return _range_json(v)
    return json.loads(json.dumps(v, default=lambda o: _range_json(o) if isinstance(o, dm.Range) else str(o)))


def _py(fn: Callable[..., Any], *args: Any) -> dict[str, Any]:
    try:
        return {"ok": _to_json(fn(*args))}
    except Exception as exc:  # noqa: BLE001 - so sự có mặt của lỗi với JS
        return {"error": type(exc).__name__}


def _same(js: dict[str, Any], py: dict[str, Any]) -> bool:
    if "error" in py or "error" in js:
        return ("error" in py) == ("error" in js)
    return js == py


# ---------------------------------------------------------------------------
# Generator riêng của file (ghép từ strategies_hd)
# ---------------------------------------------------------------------------


@st.composite
def _tables(draw: st.DrawFn) -> tuple[list[list[Any]], int, bool]:
    ncols = draw(st.integers(min_value=1, max_value=4))
    rows = draw(st.lists(st.lists(csv_cells(), min_size=ncols, max_size=ncols), max_size=10))
    return rows, draw(st.integers(min_value=0, max_value=ncols - 1)), draw(st.booleans())


_numbers = st.one_of(finite_floats(), st.floats(min_value=-1e15, max_value=1e15, allow_nan=False))
_nullable = st.one_of(st.none(), search_text(12))


@st.composite
def _cases(draw: st.DrawFn) -> dict[str, Any]:
    data = draw(dashboard_data())
    fs = draw(filter_states(data))
    member_text = [(m[0], m[1]) for m in data["members"]]
    return {
        "data": data,
        "fs": fs,
        "bad_preset": draw(st.sampled_from(("", "1", "ALL", "week"))),
        "table": draw(_tables()),
        "csv": draw(st.tuples(
            st.lists(csv_cells().map(lambda v: v if isinstance(v, str) else ""), min_size=1, max_size=4),
            st.lists(st.lists(csv_cells(), min_size=1, max_size=4), max_size=6),
        )),
        "numbers": draw(st.lists(st.one_of(st.none(), _numbers), max_size=8)) + list(_TIE_POINTS),
        "searches": draw(st.lists(
            st.tuples(_nullable, _nullable, search_text()), max_size=6,
        )) + [(c, n, fs["search"]) for c, n in member_text],
    }


# Feature: dwh-html-dashboard, Property 13: Lõi JS bằng Dashboard_Model (differential)
@settings(max_examples=100, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(_cases())
def test_js_core_matches_dashboard_model(node_core: NodeCore, case: dict[str, Any]) -> None:
    """**Validates: Requirements 15.3, 15.4, 9.2, 6.2, 7.2, 7.7, 10.1, 10.3, 10.8**"""
    data, fs = case["data"], case["fs"]
    anchor = data["anchor_date_key"]
    resolved = dm.resolve_range(anchor, fs["preset"], fs["start"], fs["end"])
    r = resolved if isinstance(resolved, dm.Range) else dm.Range(None, None, True)
    rj = _range_json(r)
    base_rows = dm.member_rows(data["member_days"], data["members"], r, "")
    base_rows_json = _to_json(base_rows)
    rows, col, desc = case["table"]
    headers, csv_rows = case["csv"]

    calls: list[tuple[str, list[Any], dict[str, Any]]] = [
        ("resolveRange", [anchor, fs["preset"], fs["start"], fs["end"]],
         _py(dm.resolve_range, anchor, fs["preset"], fs["start"], fs["end"])),
        ("resolveRange", [anchor, case["bad_preset"], None, None],
         _py(dm.resolve_range, anchor, case["bad_preset"], None, None)),
        ("overview", [data["days"], rj], _py(dm.overview, data["days"], r)),
        ("dailySeries", [data["days"], rj], _py(dm.daily_series, data["days"], r)),
        ("groupSlices", [data["group_days"], data["groups"], rj, None],
         _py(dm.group_slices, data["group_days"], data["groups"], r, None)),
        ("groupSlices", [data["group_days"], data["groups"], rj, fs["groups"]],
         _py(dm.group_slices, data["group_days"], data["groups"], r, fs["groups"])),
        ("memberRows", [data["member_days"], data["members"], rj, ""], {"ok": base_rows_json}),
        ("memberRows", [data["member_days"], data["members"], rj, fs["search"]],
         _py(dm.member_rows, data["member_days"], data["members"], r, fs["search"])),
        ("top10", [base_rows_json], _py(dm.top10, base_rows)),
        ("scatter", [base_rows_json], _py(dm.scatter, base_rows)),
        ("ohlcRows", [data["ohlc"], data["contracts"], rj, None, None],
         _py(dm.ohlc_rows, data["ohlc"], data["contracts"], r, None, None)),
        ("ohlcRows", [data["ohlc"], data["contracts"], rj, fs["contract"], fs["commodity"]],
         _py(dm.ohlc_rows, data["ohlc"], data["contracts"], r, fs["contract"], fs["commodity"])),
        ("sortRows", [rows, col, desc], _py(dm.sort_rows, rows, col, desc)),
        ("sortRows", [rows, col, not desc], _py(dm.sort_rows, rows, col, not desc)),
        ("toCsv", [headers, csv_rows], _py(dm.to_csv, headers, csv_rows)),
    ]
    for x in case["numbers"]:
        calls.append(("fmtNumber", [x], _py(dm.fmt_number, x)))
        calls.append(("csvNumber", [x], _py(dm.csv_number, x)))
        if x is not None:
            calls.append(("round6", [x], _py(dm.round6, x)))
    for code, name, needle in case["searches"]:
        calls.append(("matchesSearch", [code, name, needle], _py(dm.matches_search, code, name, needle)))

    results = node_core.call_many([(fn, args) for fn, args, _ in calls])
    mismatches = [
        {"fn": fn, "args": args, "js": js, "py": py}
        for (fn, args, py), js in zip(calls, results)
        if not _same(js, py)
    ]
    assert not mismatches, json.dumps(mismatches[:3], ensure_ascii=False)[:4000]
