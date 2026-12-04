"""Unit test cho Dashboard_HTML (dwh-html-dashboard, Req 1.5, 2.1, 3.2, 6.1, 7.8, 9.1, 12.3, 15.2).

- KPI_Results_File mẫu dựng trong bộ nhớ, mã và tên sinh lúc chạy; không đọc ``analytics/local/*``.
- Kích thước (Req 12.3 sau khi Data_Engineer nới giới hạn ở task 5.7): ≤ 10 000 000 byte khi mọi tập
  đầy Data_Cap với chuỗi 255 ký tự; ≤ 4 000 000 byte khi mỗi view ≤ 300 dòng.
- Tài sản thật của package (``dwh_analytics/assets``) được nhúng qua ``load_assets``.
- ``write_dashboard`` chỉ ghi vào ``tmp_path``; ``default_open`` được kiểm bằng ``os.startfile`` giả
  (không mở trình duyệt).
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest

from dwh_analytics import dashboard as dashboard_mod
from dwh_analytics.dashboard import DASHBOARD_FILE_NAME, default_open, write_dashboard
from dwh_analytics.dashboard_data import DEFAULT_CAPS, build_dashboard_data
from dwh_analytics.dashboard_html import (
    DATA_BLOCK_ID,
    Assets,
    audit_html,
    extract_data_block,
    load_assets,
    render_dashboard,
    sha256_source,
)
from dwh_analytics.kpi_reference import VIEW_COLUMNS
from dwh_analytics.mockup import COLUMN_SIDE_LABELS, SIDE_LABELS, side_labels

TZ = timezone(timedelta(hours=7))
GENERATED_AT = datetime(2025, 3, 4, 9, 30, 15, tzinfo=TZ)
MAX_HTML_BYTES = 4_000_000          # mục tiêu khi mỗi view ≤ 300 dòng (Req 12.3)
MAX_HTML_BYTES_WORST = 10_000_000   # trường hợp xấu nhất: mọi tập đầy Data_Cap, chuỗi 255 ký tự
TAB_LABELS = ["Tổng quan thị trường", "Phân tích thành viên", "Chi tiết hợp đồng"]


def _token(n: int = 8) -> str:
    """Chuỗi ngẫu nhiên sinh lúc chạy (không phải mã hay tên thật)."""
    return uuid.uuid4().hex[:n].upper()


def _key(d: date) -> int:
    return d.year * 10000 + d.month * 100 + d.day


def _row(view: str, **values: Any) -> dict[str, Any]:
    """Dòng view đủ cột theo View_Manifest; cột không truyền là NULL."""
    return {c: values.get(c) for c in VIEW_COLUMNS[view]}


# ---------------------------------------------------------------------------
# KPI_Results_File mẫu
# ---------------------------------------------------------------------------


def _sample_kpi() -> dict[str, Any]:
    m1, m2 = "M" + _token(4), "M" + _token(4)
    grp = "G" + _token(3)
    ctr, com = "C" + _token(5), "K" + _token(3)
    days = (20250301, 20250303)
    views: dict[str, list[dict[str, Any]]] = {
        "v_powerbi_trading_overview": [
            _row("v_powerbi_trading_overview", date_key=dk, order_count=4, executed_order_count=2,
                 order_qty="10", exec_qty="6", cancel_qty="1", trade_row_count=3, match_qty="1000.5")
            for dk in days
        ] + [_row("v_powerbi_trading_overview", date_key=-1, order_count=1, executed_order_count=0,
                  trade_row_count=1, match_qty="2")],
        "v_member_activity": [
            _row("v_member_activity", date_key=days[0], member_code=m1, member_name="Thành viên " + _token(3),
                 is_unknown_member=False, order_count=3, executed_order_count=1, order_qty="5", exec_qty="4",
                 buy_match_qty="3", sell_match_qty="1"),
            _row("v_member_activity", date_key=days[1], member_code=m2, member_name="<b>" + _token(3) + "</script>",
                 is_unknown_member=False, order_count=1, executed_order_count=1, order_qty="1", exec_qty="2",
                 buy_match_qty="0", sell_match_qty="2"),
        ],
        "v_member_market_share": [
            _row("v_member_market_share", member_code=m1, member_name=None, is_unknown_member=False,
                 exec_qty="4", share_ratio="0.666667", rank_no=1, is_top10=True),
            _row("v_member_market_share", member_code=m2, member_name=None, is_unknown_member=False,
                 exec_qty="2", share_ratio="0.333333", rank_no=2, is_top10=True),
        ],
        "v_commodity_group_activity": [
            _row("v_commodity_group_activity", date_key=days[0], commodity_group_code=grp,
                 order_count=2, executed_order_count=1, exec_qty="4"),
            _row("v_commodity_group_activity", date_key=days[1], commodity_group_code=None,
                 order_count=1, executed_order_count=1, exec_qty="2"),
        ],
        "v_contract_daily_ohlc": [
            _row("v_contract_daily_ohlc", date_key=days[1], contract_key=7, contract_code=ctr,
                 contract_name="Hợp đồng " + _token(3), commodity_code=com, open_price="10.5",
                 close_price="11", high_price="12", low_price="10", match_qty="6", trade_row_count=3),
        ],
    }
    return {"generated_at": "2025-03-04T01:15:00+00:00", "anchor_date_key": days[1], "views": views}


def _recon() -> dict[str, Any]:
    return {"status": "MATCHED", "generated_at": "2025-03-04T01:16:00+00:00", "views": [{"status": "MATCHED"}]}


@pytest.fixture(scope="module")
def assets() -> Assets:
    return load_assets()


@pytest.fixture(scope="module")
def sample_html(assets: Assets) -> str:
    data = build_dashboard_data(_sample_kpi(), SIDE_LABELS, _recon(), None, generated_at=GENERATED_AT)
    return render_dashboard(data, assets)


# ---------------------------------------------------------------------------
# Phân tích HTML bằng html.parser (Req 15.2)
# ---------------------------------------------------------------------------


_VOID = frozenset(("area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param",
                   "source", "track", "wbr"))


class _Collector(HTMLParser):
    """Ghi thẻ, khối script/style, nút tab và radio preset; kiểm thẻ đóng đúng cặp."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[str] = []
        self.balanced = True
        self.scripts: list[tuple[dict[str, str], list[str]]] = []
        self.styles: list[list[str]] = []
        self.tabs: list[list[str]] = []
        self.presets: list[dict[str, str]] = []
        self.csp: list[str] = []
        self.ids: list[str] = []
        self._buf: list[str] | None = None
        self._tab: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: ("" if v is None else v) for k, v in attrs}
        if "id" in a:
            self.ids.append(a["id"])
        if tag == "meta" and a.get("http-equiv", "").lower() == "content-security-policy":
            self.csp.append(a.get("content", ""))
        if tag == "script":
            self._buf = []
            self.scripts.append((a, self._buf))
        elif tag == "style":
            self._buf = []
            self.styles.append(self._buf)
        elif tag == "button" and a.get("role") == "tab":
            self._tab = []
            self.tabs.append(self._tab)
        elif tag == "input" and a.get("name") == "preset":
            self.presets.append(a)
        if tag not in _VOID:
            self.stack.append(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style"):
            self._buf = None
        if tag == "button":
            self._tab = None
        if tag in _VOID:
            return
        if not self.stack or self.stack[-1] != tag:
            self.balanced = False
            return
        self.stack.pop()

    def handle_data(self, data: str) -> None:
        if self._buf is not None:
            self._buf.append(data)
        if self._tab is not None:
            self._tab.append(data)


def _parse(html: str) -> _Collector:
    p = _Collector()
    p.feed(html)
    p.close()
    return p


def _csp_sources(csp: str, directive: str) -> set[str]:
    for part in csp.split(";"):
        tokens = part.split()
        if tokens and tokens[0] == directive:
            return set(tokens[1:])
    return set()


def test_audit_passes_on_sample(sample_html: str) -> None:
    assert audit_html(sample_html) == []


def test_structure_parsed_with_html_parser(sample_html: str) -> None:
    p = _parse(sample_html)
    assert p.balanced and p.stack == []
    data_blocks = [a for a, _ in p.scripts if a.get("id") == DATA_BLOCK_ID]
    assert len(data_blocks) == 1 and data_blocks[0].get("type") == "application/json"
    exec_scripts = ["".join(buf) for a, buf in p.scripts if a.get("type") is None]
    assert len(exec_scripts) == 2 and len(p.scripts) == 3
    assert len(p.styles) == 1
    assert len(p.csp) == 1
    csp = p.csp[0]
    assert _csp_sources(csp, "default-src") == {"'none'"}
    assert _csp_sources(csp, "img-src") == {"data:"}
    assert _csp_sources(csp, "script-src") == {sha256_source(s) for s in exec_scripts}
    assert _csp_sources(csp, "style-src") == {sha256_source("".join(p.styles[0]))}


def test_tabs_and_default_preset(sample_html: str) -> None:
    p = _parse(sample_html)
    assert ["".join(t).strip() for t in p.tabs] == TAB_LABELS
    values = [a.get("value") for a in p.presets]
    assert values == ["7", "30", "90", "all"]
    checked = [a.get("value") for a in p.presets if "checked" in a]
    assert checked == ["30"]


@pytest.mark.parametrize("element_id", ["f-reset", "hdr-env"])
def test_shell_has_exactly_one_new_id(sample_html: str, element_id: str) -> None:
    """Shell mới (dwh-dashboard-ui, Req 3, 4, 17.7): đúng một nút Đặt lại và một Env_Badge."""
    p = _parse(sample_html)
    assert p.ids.count(element_id) == 1
    assert sample_html.count(f'id="{element_id}"') == 1


def test_single_utf8_file_with_inline_assets(sample_html: str, assets: Assets) -> None:
    sample_html.encode("utf-8")
    assert assets.core_js in sample_html and assets.ui_js in sample_html and assets.css in sample_html
    assert "<link" not in sample_html.lower()
    assert " src=" not in sample_html.lower()


def test_data_block_round_trip(sample_html: str) -> None:
    kpi = _sample_kpi()
    data = build_dashboard_data(kpi, SIDE_LABELS, _recon(), None, generated_at=GENERATED_AT)
    assert json.loads(extract_data_block(sample_html))["format"] == data["format"]
    html = render_dashboard(data, load_assets())
    assert json.loads(extract_data_block(html)) == data


@pytest.mark.parametrize("field", ["core_js", "ui_js", "css"])
@pytest.mark.parametrize("bad", ["</script>", "</STYLE>", "<!--"])
def test_render_rejects_unsafe_asset(assets: Assets, field: str, bad: str) -> None:
    values = {"core_js": assets.core_js, "ui_js": assets.ui_js, "css": assets.css}
    values[field] = values[field] + "\n/* " + bad + " */\n"
    data = build_dashboard_data(_sample_kpi(), SIDE_LABELS, _recon(), None, generated_at=GENERATED_AT)
    with pytest.raises(ValueError):
        render_dashboard(data, Assets(**values))


def test_load_assets_rejects_unsafe_file(tmp_path: Path, assets: Assets) -> None:
    (tmp_path / "dashboard_core.js").write_text(assets.core_js, encoding="utf-8")
    (tmp_path / "dashboard_ui.js").write_text(assets.ui_js + "\n/* </script */\n", encoding="utf-8")
    (tmp_path / "dashboard.css").write_text(assets.css, encoding="utf-8")
    with pytest.raises(ValueError):
        load_assets(tmp_path)
    with pytest.raises(ValueError):
        load_assets(tmp_path / "missing")


# ---------------------------------------------------------------------------
# Mã Mua/Bán không đi vào HTML (Req 7.8)
# ---------------------------------------------------------------------------


def test_side_codes_not_in_html(assets: Assets) -> None:
    buy_code, sell_code = "Q" + _token(10), "Q" + _token(10)
    meanings = {"meanings": [{"value": buy_code, "meaning": "buy"}, {"value": sell_code, "meaning": "sell"}]}
    labels = side_labels(meanings, {}, {})
    assert labels in (SIDE_LABELS, COLUMN_SIDE_LABELS)
    data = build_dashboard_data(_sample_kpi(), labels, _recon(), None, generated_at=GENERATED_AT)
    html = render_dashboard(data, assets)
    assert buy_code not in html and sell_code not in html


# ---------------------------------------------------------------------------
# Kích thước ở Data_Cap tối đa (Req 12.3)
# ---------------------------------------------------------------------------


def _text(prefix: str, i: int, length: int) -> str:
    head = f"{prefix}{i:05d}"
    return head + "x" * (length - len(head))


def _big_kpi(text_len: int, *, n_days: int, n_members: int, n_member_dates: int, n_groups: int,
             n_group_dates: int, n_contracts: int) -> dict[str, Any]:
    """KPI_Results_File tổng hợp cỡ lớn; mọi chuỗi mã/tên dài đúng ``text_len`` ký tự."""
    anchor = date(2025, 3, 1)
    dates = [anchor - timedelta(days=i) for i in range(n_days)][::-1]
    keys = [_key(d) for d in dates]
    members = [_text("M", i, text_len) for i in range(n_members)]
    groups = [_text("G", i, text_len) for i in range(n_groups)]
    views: dict[str, list[dict[str, Any]]] = {
        "v_powerbi_trading_overview": [
            _row("v_powerbi_trading_overview", date_key=k, order_count=987654, executed_order_count=65432,
                 order_qty="1234567.987654", exec_qty="234567.654321", cancel_qty="34567.5",
                 trade_row_count=9876, match_qty="123456789.987654")
            for k in keys
        ],
        "v_member_activity": [
            _row("v_member_activity", date_key=k, member_code=code, member_name=_text("N", i, text_len),
                 is_unknown_member=False, order_count=12345, executed_order_count=6789,
                 order_qty="987654.987654", exec_qty="23456.654321",
                 buy_match_qty="3456.5", sell_match_qty="4567.25")
            for k in keys[-n_member_dates:] for i, code in enumerate(members)
        ],
        "v_member_market_share": [
            _row("v_member_market_share", member_code=code, member_name=_text("N", i, text_len),
                 is_unknown_member=False, exec_qty="93826.617284", share_ratio="0.000200",
                 rank_no=i + 1, is_top10=i < 10)
            for i, code in enumerate(members)
        ],
        "v_commodity_group_activity": [
            _row("v_commodity_group_activity", date_key=k, commodity_group_code=g,
                 order_count=12345, executed_order_count=6789, exec_qty="23456.654321")
            for k in keys[-n_group_dates:] for g in groups
        ],
        "v_contract_daily_ohlc": [
            _row("v_contract_daily_ohlc", date_key=keys[-1], contract_key=i + 1,
                 contract_code=_text("C", i, text_len), contract_name=_text("H", i, text_len),
                 commodity_code=_text("K", i, text_len), open_price="12345.678901",
                 close_price="12346.5", high_price="12400.25", low_price="12300.125",
                 match_qty="345678.5", trade_row_count=987)
            for i in range(n_contracts)
        ],
    }
    return {"generated_at": "2025-03-01T01:15:00+00:00", "anchor_date_key": keys[-1], "views": views}


def _size(data: dict[str, Any], assets: Assets) -> int:
    return len(render_dashboard(data, assets).encode("utf-8"))


def test_size_at_max_caps_within_worst_case_limit(assets: Assets) -> None:
    """Mọi tập đầy đúng Data_Cap, chuỗi 255 ký tự → không quá 10 000 000 byte (Req 12.3, PA-HD-11)."""
    caps = DEFAULT_CAPS
    kpi = _big_kpi(255, n_days=caps.days, n_members=caps.members, n_member_dates=caps.member_days // caps.members,
                   n_groups=50, n_group_dates=caps.group_days // 50, n_contracts=caps.ohlc)
    data = build_dashboard_data(kpi, SIDE_LABELS, _recon(), None, generated_at=GENERATED_AT)
    assert data["truncation"] == []
    assert len(data["days"]) == caps.days
    assert len(data["member_days"]) == caps.member_days
    assert len(data["group_days"]) == caps.group_days
    assert len(data["ohlc"]) == caps.ohlc
    assert len(data["members"]) == caps.members
    assert len(data["contracts"]) == caps.contracts
    size = _size(data, assets)
    assert size <= MAX_HTML_BYTES_WORST, f"Dashboard_HTML {size} byte vượt {MAX_HTML_BYTES_WORST}"


def test_size_at_typical_volume_within_target(assets: Assets) -> None:
    """300 dòng mỗi view, chuỗi 255 ký tự → không quá 4 000 000 byte (Req 12.3)."""
    kpi = _big_kpi(255, n_days=300, n_members=300, n_member_dates=1, n_groups=10, n_group_dates=30,
                   n_contracts=300)
    assert all(len(rows) <= 300 for rows in kpi["views"].values())
    data = build_dashboard_data(kpi, SIDE_LABELS, _recon(), None, generated_at=GENERATED_AT)
    size = _size(data, assets)
    assert size <= MAX_HTML_BYTES, f"Dashboard_HTML {size} byte vượt {MAX_HTML_BYTES}"


# ---------------------------------------------------------------------------
# write_dashboard và default_open (Req 1.5, 11.4)
# ---------------------------------------------------------------------------


def test_write_dashboard_only_in_out_dir(tmp_path: Path) -> None:
    out_dir = tmp_path / "nested" / "dashboard"
    path = write_dashboard("<p>một\r\nhai</p>\n", out_dir)
    assert path == out_dir / DASHBOARD_FILE_NAME
    assert sorted(p.name for p in out_dir.iterdir()) == [DASHBOARD_FILE_NAME]
    assert sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file()) == [
        "nested/dashboard/index.html"]
    raw = path.read_bytes()
    assert b"\r\n" not in raw
    assert raw.decode("utf-8") == "<p>một\nhai</p>\n"


def test_write_dashboard_overwrites(tmp_path: Path, sample_html: str) -> None:
    write_dashboard("cũ", tmp_path)
    path = write_dashboard(sample_html, tmp_path)
    assert path.read_text(encoding="utf-8") == sample_html.replace("\r\n", "\n")
    assert sorted(p.name for p in tmp_path.iterdir()) == [DASHBOARD_FILE_NAME]


def test_default_open_uses_startfile_when_available(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[str] = []
    monkeypatch.setattr(dashboard_mod.os, "startfile", calls.append, raising=False)
    target = tmp_path / DASHBOARD_FILE_NAME
    assert default_open(target) is True
    assert calls == [str(target)]


def test_default_open_unsupported_returns_false(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delattr(dashboard_mod.os, "startfile", raising=False)
    assert not hasattr(os, "startfile")
    assert default_open(tmp_path / DASHBOARD_FILE_NAME) is False
