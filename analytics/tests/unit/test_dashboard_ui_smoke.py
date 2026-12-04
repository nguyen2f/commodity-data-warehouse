"""Unit test ví dụ smoke của Dashboard_UI trên DOM_Stub (dwh-dashboard-ui, task 5.4).

Chạy ``dashboard_ui.js`` thật trong ``node`` qua UI_Smoke_Harness (``tests/property/ui_smoke.py``) trên
Dashboard_HTML dựng từ KPI_Results_File mẫu trong bộ nhớ (mã và tên sinh lúc chạy). Không DB, không mạng,
không trình duyệt. ``node`` không có trên PATH thì skip.

Requirements: 5.4, 6.2, 7.3, 7.4, 7.5, 8.1, 9.2, 9.3, 10.2, 11.4, 11.5, 12.3, 12.4.
"""

from __future__ import annotations

import csv
import io
import re
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any

import pytest

from dwh_analytics import dashboard_model as dm
from dwh_analytics.dashboard_data import build_dashboard_data
from dwh_analytics.dashboard_html import DATA_BLOCK_ID, load_assets, render_dashboard
from dwh_analytics.kpi_reference import VIEW_COLUMNS
from dwh_analytics.mockup import SIDE_LABELS
from tests.property.ui_smoke import (
    classes,
    find_all,
    find_by_id,
    has_class,
    node_or_skip,
    run_smoke,
    text_of,
)

pytestmark = pytest.mark.node

TZ = timezone(timedelta(hours=7))
GENERATED_AT = datetime(2025, 4, 1, 8, 0, 0, tzinfo=TZ)
FIRST_DAY = date(2025, 1, 1)
N_DAYS = 90                      # 2025-01-01 .. 2025-03-31
ANCHOR = 20250331
TAB_IDS = ("overview", "members", "contracts")
TXT_PICK_CONTRACT = "Chọn một hợp đồng để xem biểu đồ giá đóng cửa"
TXT_DATA_ERROR = "Không đọc được dữ liệu dashboard; chạy lại lệnh dashboard"


def _token(n: int = 6) -> str:
    return uuid.uuid4().hex[:n].upper()


def _key(d: date) -> int:
    return d.year * 10000 + d.month * 100 + d.day


def _row(view: str, **values: Any) -> dict[str, Any]:
    return {c: values.get(c) for c in VIEW_COLUMNS[view]}


def _day_value(k: int) -> int:
    """Khối lượng khớp của ngày ``k`` trong mẫu: số thứ tự ngày tính từ 1."""
    d = date(k // 10000, k // 100 % 100, k % 100)
    return (d - FIRST_DAY).days + 1


# Hợp đồng chính: 4 dòng OHLC có chiều tăng, giảm, đứng, không xác định.
OHLC_MAIN = (
    (20250325, "10", "11", "up"),
    (20250326, "11", "10.5", "down"),
    (20250327, "5", "5", "flat"),
    (20250328, None, "3", ""),
)


def _kpi() -> dict[str, Any]:
    m1, m2 = "M" + _token(4), "M" + _token(4)
    grp = "G" + _token(3)
    ctr, ctr2, com = "C" + _token(5), "C" + _token(5), "K" + _token(3)
    day_keys = [_key(FIRST_DAY + timedelta(days=i)) for i in range(N_DAYS)]
    ohlc = [
        _row("v_contract_daily_ohlc", date_key=dk, contract_key=7, contract_code=ctr,
             contract_name="Hợp đồng " + _token(3), commodity_code=com, open_price=o, close_price=c,
             high_price="12", low_price="1", match_qty="6", trade_row_count=3)
        for dk, o, c, _ in OHLC_MAIN
    ] + [
        _row("v_contract_daily_ohlc", date_key=20250329, contract_key=9, contract_code=ctr2,
             contract_name=None, commodity_code=com, open_price="1", close_price="2",
             high_price="2", low_price="1", match_qty="1", trade_row_count=1),
    ]
    views: dict[str, list[dict[str, Any]]] = {
        "v_powerbi_trading_overview": [
            _row("v_powerbi_trading_overview", date_key=dk, order_count=4, executed_order_count=2,
                 order_qty="10", exec_qty="6", cancel_qty="1", trade_row_count=3,
                 match_qty=str(_day_value(dk)))
            for dk in day_keys
        ],
        "v_member_activity": [
            # m1: Mua 3, Bán 1 -> thanh xếp chồng Mua/Bán; m2: Mua 0, Bán 0 -> thanh trung tính.
            _row("v_member_activity", date_key=20250320, member_code=m1, member_name="Thành viên " + _token(3),
                 is_unknown_member=False, order_count=3, executed_order_count=1, order_qty="5", exec_qty="4",
                 buy_match_qty="3", sell_match_qty="1"),
            _row("v_member_activity", date_key=20250321, member_code=m2, member_name="Thành viên " + _token(3),
                 is_unknown_member=False, order_count=2, executed_order_count=1, order_qty="2", exec_qty="2",
                 buy_match_qty="0", sell_match_qty="0"),
        ],
        "v_member_market_share": [
            _row("v_member_market_share", member_code=m1, member_name=None, is_unknown_member=False,
                 exec_qty="4", share_ratio="0.666667", rank_no=1, is_top10=True),
            _row("v_member_market_share", member_code=m2, member_name=None, is_unknown_member=False,
                 exec_qty="2", share_ratio="0.333333", rank_no=2, is_top10=True),
        ],
        "v_commodity_group_activity": [
            _row("v_commodity_group_activity", date_key=20250310, commodity_group_code=grp,
                 order_count=2, executed_order_count=1, exec_qty="4"),
            _row("v_commodity_group_activity", date_key=20250320, commodity_group_code=None,
                 order_count=1, executed_order_count=1, exec_qty="2"),
        ],
        "v_contract_daily_ohlc": ohlc,
    }
    return {"generated_at": "2025-04-01T00:30:00+00:00", "anchor_date_key": ANCHOR, "views": views}


def _recon() -> dict[str, Any]:
    return {"status": "MATCHED", "generated_at": "2025-04-01T00:31:00+00:00", "views": [{"status": "MATCHED"}]}


@pytest.fixture(scope="module")
def node() -> str:
    return node_or_skip()


@pytest.fixture(scope="module")
def html() -> str:
    data = build_dashboard_data(_kpi(), SIDE_LABELS, _recon(), None, generated_at=GENERATED_AT)
    return render_dashboard(data, load_assets())


def _run(html: str, node: str, actions: list[dict[str, Any]]) -> dict[str, Any]:
    res = run_smoke(html, actions, node=node)
    assert res["error"] is None, res["error"]
    assert len(res["snapshots"]) == len(actions) + 1
    return res


def _snap(res: dict[str, Any], i: int) -> dict[str, Any]:
    for s in res["snapshots"]:
        if s["action"] == i:
            assert not s.get("skipped"), f"action {i} bị bỏ qua"
            return s["tree"]
    raise AssertionError(f"không có snapshot cho action {i}")


def _one(nodes: list[dict[str, Any]]) -> dict[str, Any]:
    assert len(nodes) == 1, len(nodes)
    return nodes[0]


def _panel(tree: dict[str, Any], name: str) -> dict[str, Any]:
    node = find_by_id(tree, "tab-" + name)
    assert node is not None
    return node


def _charts(scope: dict[str, Any], label: str | None = None) -> list[dict[str, Any]]:
    out = find_all(scope, "svg", "chart")
    return [s for s in out if label is None or s["attrs"].get("aria-label") == label]


def _iso(k: int) -> str:
    return f"{k // 10000:04d}-{k // 100 % 100:02d}-{k % 100:02d}"


def _full(k: int) -> str:
    return f"{k % 100:02d}/{k // 100 % 100:02d}/{k // 10000:04d}"


# ---------------------------------------------------------------------------
# Tab: phím ArrowRight/ArrowLeft/Home/End (Req 5.4)
# ---------------------------------------------------------------------------


def _assert_selected(tree: dict[str, Any], name: str) -> None:
    for t in TAB_IDS:
        btn = find_by_id(tree, "tabbtn-" + t)
        panel = _panel(tree, t)
        on = t == name
        assert btn["attrs"].get("aria-selected") == ("true" if on else "false"), (name, t)
        assert btn["attrs"].get("tabindex") == ("0" if on else "-1"), (name, t)
        assert ("hidden" in panel["attrs"]) is (not on), (name, t)


def test_tab_keyboard_navigation(html: str, node: str) -> None:
    steps = [
        ("overview", "ArrowRight", "members"),
        ("members", "ArrowRight", "contracts"),
        ("contracts", "ArrowRight", "overview"),   # vòng
        ("overview", "ArrowLeft", "contracts"),    # vòng
        ("contracts", "ArrowLeft", "members"),
        ("members", "Home", "overview"),
        ("overview", "End", "contracts"),
    ]
    actions = [{"do": "key", "target": {"id": "tabbtn-" + src}, "key": key} for src, key, _ in steps]
    res = _run(html, node, actions)
    _assert_selected(_snap(res, -1), "overview")
    for i, (_, _, dst) in enumerate(steps):
        tree = _snap(res, i)
        _assert_selected(tree, dst)
        assert list(_panel(tree, dst)["children"]), dst


# ---------------------------------------------------------------------------
# Biểu đồ đường: tooltip và chấm theo ngưỡng 60 (Req 7.3, 7.4, 7.5)
# ---------------------------------------------------------------------------


def _tip_state(chart: dict[str, Any]) -> tuple[bool, str, str]:
    tip = _one(find_all(chart, "g", "tip"))
    dot = _one(find_all(chart, "circle", "focus-dot"))
    hidden = has_class(tip, "is-hidden")
    assert has_class(dot, "is-hidden") is hidden
    title = text_of(_one(find_all(tip, "text", "tip-title")))
    value = text_of(_one(find_all(tip, "text", "tip-value")))
    return hidden, title, value


def test_line_chart_tooltip_mouse_and_keyboard(html: str, node: str) -> None:
    hit = {"within": "tab-overview", "tag": "rect", "cls": "hit", "nth": 0}
    chart = {"within": "tab-overview", "tag": "svg", "cls": "chart", "nth": 0}
    actions = [
        {"do": "mousemove", "target": hit, "clientX": 64, "clientY": 100},       # điểm đầu
        {"do": "mousemove", "target": hit, "clientX": 944, "clientY": 100},      # điểm cuối
        {"do": "mouseleave", "target": hit},
        {"do": "focus", "target": chart},
        {"do": "key", "target": chart, "key": "End"},
        {"do": "key", "target": chart, "key": "Home"},
        {"do": "blur", "target": chart},
    ]
    res = _run(html, node, actions)
    first, last = 20250302, ANCHOR      # preset mặc định 30 ngày đến Anchor_Date

    def state(i: int) -> tuple[bool, str, str]:
        overview = _panel(_snap(res, i), "overview")
        return _tip_state(_one(_charts(overview, "Khối lượng khớp theo ngày")))

    assert state(-1)[0] is True
    assert state(0) == (False, _full(first), dm.fmt_number(_day_value(first)))
    assert state(1) == (False, _full(last), dm.fmt_number(_day_value(last)))
    assert state(2)[0] is True
    assert state(4) == (False, _full(last), dm.fmt_number(_day_value(last)))
    assert re.fullmatch(r"\d{2}/\d{2}/\d{4}", state(4)[1])
    assert state(5) == (False, _full(first), dm.fmt_number(_day_value(first)))
    assert state(6)[0] is True


@pytest.mark.parametrize(("start", "n_points", "n_dots"), [
    ("2025-01-31", 60, 60),
    ("2025-01-30", 61, 0),
])
def test_line_chart_dots_threshold(html: str, node: str, start: str, n_points: int, n_dots: int) -> None:
    actions = [
        {"do": "change", "target": {"id": "f-start"}, "value": start},
        {"do": "change", "target": {"id": "f-end"}, "value": _iso(ANCHOR)},
        {"do": "click", "target": {"id": "f-apply"}},
    ]
    res = _run(html, node, actions)
    chart = _one(_charts(_panel(_snap(res, 2), "overview"), "Khối lượng khớp theo ngày"))
    assert len(find_all(chart, "circle", "dot")) == n_dots
    assert len(find_all(chart, "rect", "hit")) == 1
    poly = _one(find_all(chart, "polyline", "line"))
    assert len(poly["attrs"]["points"].split()) == n_points


# ---------------------------------------------------------------------------
# Preset "Tất cả": dòng phụ KPI và tổng donut (Req 6.2, 8.1)
# ---------------------------------------------------------------------------


def test_preset_all_kpi_and_donut_total(html: str, node: str) -> None:
    res = _run(html, node, [{"do": "click", "target": {"name": "preset", "value": "all"}}])
    overview = _panel(_snap(res, 0), "overview")
    deltas = find_all(overview, "div", "kpi-delta")
    assert len(deltas) == 5
    assert all(text_of(d) == "Toàn bộ dữ liệu" for d in deltas)
    assert all(has_class(d, "delta-neutral") for d in deltas)
    donut = _one(_charts(overview, "Phân bổ khối lượng khớp lệnh theo nhóm hàng hóa"))
    assert text_of(_one(find_all(donut, "text", "donut-total"))) == dm.fmt_number(6)
    assert text_of(_one(find_all(donut, "text", "donut-label"))) == "Tổng"


# ---------------------------------------------------------------------------
# Tab Thành viên: Top 10 Mua/Bán và đường chéo phân tán (Req 9.2, 9.3, 10.2)
# ---------------------------------------------------------------------------


def test_members_top10_bars_and_scatter_diag(html: str, node: str) -> None:
    res = _run(html, node, [{"do": "click", "target": {"id": "tabbtn-members"}}])
    members = _panel(_snap(res, 0), "members")
    top = _one(_charts(members, "Top 10 thành viên theo khối lượng khớp lệnh"))
    assert len(find_all(top, "rect", "bar-exec")) == 2
    assert len(find_all(top, "rect", "bar-buy")) == 1
    assert len(find_all(top, "rect", "bar-sell")) == 1
    assert len(find_all(top, "rect", "bar-none")) == 1
    # Thành viên đầu: Mua 3, Bán 1 -> phần Mua dài 3/4 thanh khối lượng.
    exec_w = float(find_all(top, "rect", "bar-exec")[0]["attrs"]["width"])
    buy_w = float(_one(find_all(top, "rect", "bar-buy"))["attrs"]["width"])
    assert buy_w == pytest.approx(exec_w * 0.75, abs=0.2)
    scatter = _one(_charts(members, "Số lệnh so với Số lệnh khớp theo thành viên"))
    diag = _one(find_all(scatter, "line", "diag"))
    assert diag["attrs"]["x1"] != diag["attrs"]["x2"]


# ---------------------------------------------------------------------------
# Tab Hợp đồng: ghi chú, biểu đồ giá đóng cửa, cột "Chiều", CSV (Req 11.4, 11.5)
# ---------------------------------------------------------------------------


def test_contracts_note_then_close_chart(html: str, node: str) -> None:
    actions = [
        {"do": "click", "target": {"id": "tabbtn-contracts"}},
        {"do": "change", "target": {"within": "f-context", "tag": "select", "nth": 0}, "value": "0"},
    ]
    res = _run(html, node, actions)
    before = _panel(_snap(res, 0), "contracts")
    assert TXT_PICK_CONTRACT in [text_of(p) for p in find_all(before, "p", "note")]
    assert not _charts(before)
    after = _panel(_snap(res, 1), "contracts")
    assert TXT_PICK_CONTRACT not in [text_of(p) for p in find_all(after, "p", "note")]
    chart = _one(_charts(after, "Giá đóng cửa theo ngày"))
    assert len(find_all(chart, "circle", "dot")) == len(OHLC_MAIN)   # dòng open NULL vẫn có close


def test_ohlc_direction_column_and_csv(html: str, node: str) -> None:
    actions = [
        {"do": "click", "target": {"id": "tabbtn-contracts"}},
        {"do": "click", "target": {"within": "tab-contracts", "tag": "button", "text": "Xuất CSV", "nth": 0}},
    ]
    res = _run(html, node, actions)
    contracts = _panel(_snap(res, 0), "contracts")
    headers = [text_of(th) for th in find_all(contracts, "th")]
    assert "Chiều" in headers
    i_dir, i_close, i_day = headers.index("Chiều"), headers.index("Giá đóng cửa"), headers.index("Ngày")
    expect_sym = {"up": "▲", "down": "▼", "flat": "■", "": "—"}
    by_day = {_iso(dk): d for dk, _, _, d in OHLC_MAIN}
    seen = 0
    for tr in find_all(contracts, "tr"):
        tds = [c for c in tr["children"] if c.get("tag") == "td"]
        if not tds or text_of(tds[i_day]) not in by_day:
            continue
        d = by_day[text_of(tds[i_day])]
        seen += 1
        assert text_of(tds[i_dir]) == expect_sym[d]
        want = [d] if d in ("up", "down") else []
        assert [c for c in ("up", "down") if c in classes(tds[i_dir])] == want
        assert [c for c in ("up", "down") if c in classes(tds[i_close])] == want
    assert seen == len(OHLC_MAIN)

    assert len(res["downloads"]) == 1
    dl = res["downloads"][0]
    assert dl["name"].startswith("hop_dong_ohlc_") and dl["name"].endswith(".csv")
    assert dl["text"].startswith("\ufeff")
    rows = list(csv.reader(io.StringIO(dl["text"][1:], newline="")))
    assert rows[0] == headers
    got = {r[i_day]: r[i_dir] for r in rows[1:]}
    for day, d in by_day.items():
        assert got[day] == d
    assert set(got.values()) <= {"up", "down", "flat", ""}


# ---------------------------------------------------------------------------
# Bảng: aria-sort, "▲"/"▼", count-chip, btn-secondary (Req 12.3, 12.4)
# ---------------------------------------------------------------------------


def test_table_sort_indicator_and_toolbar(html: str, node: str) -> None:
    sort_btn = {"within": "tab-contracts", "tag": "button", "cls": "sort", "nth": 0}
    actions = [
        {"do": "click", "target": {"id": "tabbtn-contracts"}},
        {"do": "click", "target": sort_btn},
        {"do": "click", "target": sort_btn},
    ]
    res = _run(html, node, actions)
    for i, aria, sym in ((1, "ascending", "▲"), (2, "descending", "▼")):
        contracts = _panel(_snap(res, i), "contracts")
        ths = find_all(contracts, "th")
        assert ths[0]["attrs"].get("aria-sort") == aria
        assert all("aria-sort" not in th["attrs"] for th in ths[1:])
        ind = _one(find_all(ths[0], "span", "sort-ind"))
        assert text_of(ind) == sym
        assert ind["attrs"].get("aria-hidden") == "true"
        assert not find_all(contracts, "span", "sort-ind")[1:]
    plain = _panel(_snap(res, 0), "contracts")
    assert all("aria-sort" not in th["attrs"] for th in find_all(plain, "th"))
    assert not find_all(plain, "span", "sort-ind")
    chip = _one(find_all(plain, "span", "count-chip"))
    assert text_of(chip) == dm.fmt_number(len(OHLC_MAIN) + 1) + " dòng"
    btn = _one(find_all(plain, "button", "btn-secondary"))
    assert text_of(btn) == "Xuất CSV"
    assert btn["attrs"].get("type") == "button"


# ---------------------------------------------------------------------------
# Data_Block hỏng: chỉ banner error, không ngoại lệ (U6)
# ---------------------------------------------------------------------------


def test_broken_data_block_shows_error_banner(html: str, node: str) -> None:
    pattern = re.compile(r'(<script[^>]*id="' + DATA_BLOCK_ID + r'"[^>]*>)(.*?)(</script>)', re.S)
    assert len(pattern.findall(html)) == 1
    broken = pattern.sub(lambda m: m.group(1) + '{"days": [' + m.group(3), html)
    res = _run(broken, node, [{"do": "click", "target": {"id": "tabbtn-members"}}])
    for i in (-1, 0):
        tree = _snap(res, i)
        banners = find_by_id(tree, "banners")
        kids = [c for c in banners["children"] if "tag" in c]
        assert len(kids) == 1
        assert classes(kids[0]) == ["banner", "error"]
        assert text_of(kids[0]) == TXT_DATA_ERROR
        assert len(find_all(tree, cls="banner")) == 1
        for t in TAB_IDS:
            assert not [c for c in _panel(tree, t)["children"] if "tag" in c], t
