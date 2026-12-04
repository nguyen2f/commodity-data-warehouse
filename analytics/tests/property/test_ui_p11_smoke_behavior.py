"""Property 11: Giao diện dựng đúng cấu trúc và hành vi trên DOM_Stub.

**Validates: Requirements 3.4, 3.5, 4.4, 4.5, 4.6, 4.7, 4.8, 5.3, 5.5, 6.1, 6.5, 13.1, 15.2, 17.5**

Mỗi ví dụ: Dashboard_Data từ ``marked_dashboard_data()`` gắn khóa ``environment`` từ ``environments()``
(gồm không có khóa), sinh Dashboard_HTML bằng ``render_dashboard``, chạy UI_Smoke_Harness một lần với
``STANDARD_ACTIONS`` rồi kiểm mọi snapshot:

- đúng một panel không có ``hidden``; đúng nút tab tương ứng có ``aria-selected="true"`` và
  ``tabindex="0"``, hai nút còn lại ``"false"``/``"-1"``; mỗi tab đã mở có panel không rỗng;
- mỗi ``svg`` có ``role="img"``, ``aria-label`` và con đầu là ``title`` cùng nội dung;
- mỗi banner có class ``banner`` và đúng một class mức ``info``/``warn``/``error``;
- Context_Controls theo tab: chip ``aria-pressed`` (Tổng quan), ô ``type="search"`` (Thành viên),
  2 ``select`` (Hợp đồng);
- tab Tổng quan có 5 KPI_Card; class và chữ dòng phụ khớp ``dashboard_model.pct_change`` trên cùng
  Range (Range tính độc lập bằng ``resolve_range`` theo chuỗi thao tác);
- Filter_Summary chứa chuỗi tìm đã nhập (đến trước "Đặt lại");
- Env_Badge_Slot rỗng khi ``environment`` không phải chuỗi khác rỗng, ngược lại bằng 16 ký tự đầu viết
  hoa với class ``env-*`` đúng;
- snapshot sau "Đặt lại" bằng snapshot ngay sau lần mở tab đang mở đầu tiên (preset mặc định), trừ nội
  dung hai panel đang ẩn (dựng lười: chúng chỉ được vẽ lại khi mở).
"""
from __future__ import annotations

import copy
import unicodedata
from typing import Any

import pytest
from hypothesis import given, settings

from dwh_analytics import dashboard_model as dm
from dwh_analytics.dashboard_html import Assets, load_assets, render_dashboard
from tests.property.strategies_ui import environments, marked_dashboard_data, with_environment
from tests.property.ui_smoke import (
    STANDARD_ACTIONS,
    classes,
    find_all,
    find_by_id,
    has_class,
    node_or_skip,
    run_smoke,
    text_of,
)

pytestmark = pytest.mark.node

_TABS = (("overview", "tabbtn-overview", "tab-overview"),
         ("members", "tabbtn-members", "tab-members"),
         ("contracts", "tabbtn-contracts", "tab-contracts"))
_PANEL_OF_BUTTON = {b: p for _, b, p in _TABS}
_LEVELS = ("info", "warn", "error")
_KPI_KEYS = ("match_qty", "trade_row_count", "order_count", "executed_order_count", "ratio")
_ALL_DATA = "Toàn bộ dữ liệu"
_NO_PREV = "Kỳ trước: không có dữ liệu"
_VS_PREV = "so với kỳ trước: "
_SEARCH = "Tìm: \u201c"


@pytest.fixture(scope="module")
def assets() -> Assets:
    return load_assets()


@pytest.fixture(scope="module")
def node() -> str:
    return node_or_skip()


# ---------------------------------------------------------------------------
# Mô phỏng Filter_State theo STANDARD_ACTIONS (độc lập với Dashboard_UI)
# ---------------------------------------------------------------------------


def _iso(k: int | None) -> str:
    d = dm.key_to_date(k) if k is not None else None
    return "" if d is None else d.isoformat()


class _Sim:
    """Filter_State ngày, chuỗi tìm và tab đang mở sau từng action (ngữ nghĩa design mục 5)."""

    def __init__(self, anchor: Any) -> None:
        self.anchor = anchor if isinstance(anchor, int) and not isinstance(anchor, bool) else None
        self.default = "all" if self.anchor is None or self.anchor == -1 else "30"
        self.active = "overview"
        self.search = ""
        self._set_preset(self.default)

    def _set_preset(self, preset: str) -> None:
        self.preset = preset
        self.range = dm.resolve_range(self.anchor, preset)
        self._sync_inputs()

    def _sync_inputs(self) -> None:
        r = self.range
        self.start = "" if not isinstance(r, dm.Range) else _iso(r.lo)
        self.end = "" if not isinstance(r, dm.Range) else _iso(r.hi)

    def step(self, act: dict[str, Any]) -> None:
        tgt = act.get("target") or {}
        do = act["do"]
        if do == "click" and tgt.get("id") in _PANEL_OF_BUTTON:
            self.active = tgt["id"][len("tabbtn-"):]
        elif do == "click" and tgt.get("name") == "preset":
            self._set_preset(str(tgt["value"]))
        elif do == "change" and tgt.get("id") == "f-start":
            self.start = act["value"]
        elif do == "change" and tgt.get("id") == "f-end":
            self.end = act["value"]
        elif do == "click" and tgt.get("id") == "f-apply":
            if self.start or self.end:
                self.preset = "custom"
                self.range = dm.resolve_range(self.anchor, "custom", self.start, self.end)
        elif do == "input":
            self.pending = act["value"]
        elif do == "flush" and hasattr(self, "pending"):
            self.search = self.pending
            del self.pending
        elif do == "click" and tgt.get("id") == "f-reset":
            self.search = ""
            self._set_preset(self.default)

    def is_all(self) -> bool:
        r = self.range
        return self.preset == "all" or (
            self.preset != "custom" and isinstance(r, dm.Range) and r.lo is None and r.hi is None)


# ---------------------------------------------------------------------------
# Kỳ vọng KPI và Env_Badge
# ---------------------------------------------------------------------------


def _expected_deltas(data: dict[str, Any], sim: _Sim) -> list[tuple[str, str]]:
    """``(class, chữ)`` dòng phụ của 5 KPI_Card theo Dashboard_Model."""
    all_block = data.get("all")
    if sim.is_all() and isinstance(all_block, dict) and all_block.get("cards") is not None:
        return [("delta-neutral", _ALL_DATA)] * len(_KPI_KEYS)
    cur = dm.overview(data["days"], sim.range)
    pr = dm.prev_range(sim.range)
    prev = None if pr is None else dm.overview(data["days"], pr)
    out = []
    for i, k in enumerate(_KPI_KEYS):
        p = None if prev is None else dm.pct_change(cur[k], prev[k])
        if p is None:
            out.append(("delta-neutral", _NO_PREV))
            continue
        arrow = "\u25b2 " if p > 0 else ("\u25bc " if p < 0 else "")
        cls = "delta-neutral" if i == len(_KPI_KEYS) - 1 or p == 0 else ("delta-up" if p > 0 else "delta-down")
        out.append((cls, arrow + _VS_PREV + dm.fmt_percent(p)))
    return out


def _check_env(tree: dict[str, Any], env: Any, where: str) -> None:
    slot = find_by_id(tree, "hdr-env")
    assert slot is not None, where
    if not isinstance(env, str) or env == "":
        assert text_of(slot) == "" and not slot["children"], f"{where}: Env_Badge phải rỗng"
        assert classes(slot) == ["env-badge"], f"{where}: {classes(slot)}"
        return
    low = env.lower()
    kind = low if low in ("dev", "stg", "uat") else "other"
    assert classes(slot) == ["env-badge", "env-" + kind], f"{where}: {classes(slot)}"
    head = env[:16]
    got = text_of(slot)
    # Ký tự chưa gán trong Unicode của Python có thể có chữ hoa trong Unicode mới hơn của node.
    if not any(unicodedata.category(c) == "Cn" for c in head):
        assert got == head.upper(), f"{where}: Env_Badge {got!r} != {head.upper()!r}"
    else:
        assert len(got) > 0, where


# ---------------------------------------------------------------------------
# Kiểm một snapshot
# ---------------------------------------------------------------------------


def _check_structure(tree: dict[str, Any], sim: _Sim, opened: set[str], where: str) -> None:
    # Req 5.3: đúng một panel hiện; nút tab tương ứng chọn, roving tabindex.
    visible = []
    for name, btn_id, panel_id in _TABS:
        panel = find_by_id(tree, panel_id)
        btn = find_by_id(tree, btn_id)
        assert panel is not None and btn is not None, where
        on = "hidden" not in panel["attrs"]
        if on:
            visible.append(name)
        sel = btn["attrs"].get("aria-selected")
        tab_idx = btn["attrs"].get("tabindex")
        assert (sel, tab_idx) == (("true", "0") if on else ("false", "-1")), f"{where}: {btn_id} {sel} {tab_idx}"
        # Req 17.5, 5.5: tab đã mở có panel không rỗng.
        if name in opened:
            assert panel["children"], f"{where}: panel {panel_id} rỗng"
    assert visible == [sim.active], f"{where}: panel hiện {visible}, kỳ vọng {sim.active}"

    # Req 15.2: svg có role, aria-label, con đầu title cùng nội dung.
    for svg in find_all(tree, "svg"):
        label = svg["attrs"].get("aria-label")
        assert svg["attrs"].get("role") == "img", where
        assert label, f"{where}: svg thiếu aria-label"
        kids = [c for c in svg["children"] if "tag" in c]
        assert kids and kids[0]["tag"] == "title", f"{where}: con đầu svg không phải title"
        assert text_of(kids[0]) == label, where

    # Req 13.1: banner có đúng một class mức.
    banners = find_by_id(tree, "banners")
    assert banners is not None, where
    items = [c for c in banners["children"] if "tag" in c]
    assert items, f"{where}: không có banner"
    for b in items:
        assert has_class(b, "banner"), where
        assert sum(1 for lv in _LEVELS if has_class(b, lv)) == 1, f"{where}: {classes(b)}"


def _check_context(tree: dict[str, Any], data: dict[str, Any], sim: _Sim, where: str) -> None:
    ctx = find_by_id(tree, "f-context")
    assert ctx is not None, where
    if sim.active == "overview":
        # Req 4.4: một chip aria-pressed mỗi nhóm, ghi chú phạm vi.
        chips = find_all(ctx, "button", "chip-toggle")
        assert len(chips) == len(data["groups"]), where
        assert all(c["attrs"].get("aria-pressed") in ("true", "false") for c in chips), where
        assert find_all(ctx, "p", "note"), where
        assert not find_all(ctx, "select") and not find_all(ctx, "input"), where
    elif sim.active == "members":
        # Req 4.5: ô type="search" có nhãn "Tìm thành viên".
        inputs = find_all(ctx, "input")
        assert len(inputs) == 1 and inputs[0]["attrs"].get("type") == "search", where
        assert any(text_of(s) == "Tìm thành viên" for s in find_all(ctx, "span", "field-label")), where
        assert not find_all(ctx, "select") and not find_all(ctx, "button"), where
    else:
        # Req 4.6: ô chọn hợp đồng và ô chọn mã hàng hóa.
        assert len(find_all(ctx, "select")) == 2, where
        assert not find_all(ctx, "input") and not find_all(ctx, "button"), where


def _check_kpis(tree: dict[str, Any], data: dict[str, Any], sim: _Sim, where: str) -> None:
    panel = find_by_id(tree, "tab-overview")
    assert panel is not None, where
    cards = find_all(panel, "div", "kpi")
    if not isinstance(sim.range, dm.Range):
        assert not cards and find_all(panel, "div", "invalid"), f"{where}: khoảng sai phải hiện trạng thái lỗi"
        return
    # Req 6.1: 5 KPI_Card có nhãn, giá trị, dòng phụ. Req 6.5: class dòng phụ theo pct_change.
    assert len(cards) == len(_KPI_KEYS), f"{where}: {len(cards)} KPI_Card"
    want = _expected_deltas(data, sim)
    for i, (c, (cls, text)) in enumerate(zip(cards, want)):
        assert len(find_all(c, "div", "kpi-label")) == 1 and len(find_all(c, "div", "kpi-value")) == 1, where
        deltas = find_all(c, "div", "kpi-delta")
        assert len(deltas) == 1, where
        d = deltas[0]
        got = [x for x in classes(d) if x.startswith("delta-")]
        assert got == [cls], f"{where}: KPI {i} class {got}, kỳ vọng {cls}"
        assert text_of(d) == text, f"{where}: KPI {i} {text_of(d)!r} != {text!r}"


def _strip_hidden_panels(tree: dict[str, Any], keep: str) -> dict[str, Any]:
    out = copy.deepcopy(tree)
    for _, _, panel_id in _TABS:
        if panel_id == keep:
            continue
        panel = find_by_id(out, panel_id)
        assert panel is not None
        panel["children"] = []
        panel["text"] = None
    return out


# Feature: dwh-dashboard-ui, Property 11: Giao diện dựng đúng cấu trúc và hành vi trên DOM_Stub
@settings(max_examples=30, deadline=None)
@given(data=marked_dashboard_data(), env=environments())
def test_ui_structure_and_behaviour_on_dom_stub(assets: Assets, node: str, data: dict[str, Any], env: Any) -> None:
    full = with_environment(data, env)
    result = run_smoke(render_dashboard(full, assets), STANDARD_ACTIONS, node=node)
    assert result["error"] is None, result["error"]
    snapshots = result["snapshots"]
    assert [s["action"] for s in snapshots] == list(range(-1, len(STANDARD_ACTIONS)))

    sim = _Sim(full.get("anchor_date_key"))
    opened = {"overview"}
    first_open: dict[str, dict[str, Any]] = {}
    searched = False
    for snap in snapshots:
        i = snap["action"]
        tree = snap["tree"]
        where = f"action {i}"
        if i >= 0:
            act = STANDARD_ACTIONS[i]
            if snap.get("skipped"):
                assert act.get("optional"), f"{where}: action bắt buộc bị bỏ qua"
            else:
                sim.step(act)
            if act["do"] == "flush":
                searched = True
            if act["do"] == "click" and (act.get("target") or {}).get("id") == "f-reset":
                searched = False
        opened.add(sim.active)
        if sim.active not in first_open and sim.preset == sim.default and not sim.search:
            first_open[sim.active] = tree

        _check_structure(tree, sim, opened, where)
        _check_context(tree, full, sim, where)
        _check_env(tree, env, where)
        if sim.active == "overview":
            _check_kpis(tree, full, sim, where)

        # Req 4.8: Filter_Summary chứa chuỗi tìm đã nhập (sau flush, trước "Đặt lại").
        summary = text_of(find_by_id(tree, "f-summary") or {})
        if searched:
            assert _SEARCH + sim.search + "\u201d" in summary, f"{where}: {summary!r}"
        else:
            assert _SEARCH not in summary, f"{where}: {summary!r}"

    # Req 4.7: sau "Đặt lại" bằng snapshot ngay sau lần mở đầu tiên của tab đang mở với preset mặc định.
    last = STANDARD_ACTIONS[-1]
    assert last["target"] == {"id": "f-reset"}
    active_panel = dict((n, p) for n, _, p in _TABS)[sim.active]
    assert sim.active in first_open
    after_reset = _strip_hidden_panels(snapshots[-1]["tree"], active_panel)
    baseline = _strip_hidden_panels(first_open[sim.active], active_panel)
    assert after_reset == baseline, "snapshot sau Đặt lại khác snapshot lần mở đầu"
