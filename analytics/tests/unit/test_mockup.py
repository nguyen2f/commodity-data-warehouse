"""Unit test cho Mockup_Generator: ``build_pages``, ``side_labels``, ``write_mockup`` (Req 12.1–12.4, 12.6, 12.7).

- KPI_Results_File mẫu (dữ liệu tổng hợp, dựng trong bộ nhớ) → HTML gồm 3 trang đúng tiêu đề, thẻ KPI,
  biểu đồ đường 30 ngày tại Anchor_Date, donut nhóm hàng hóa, cột Top 10, phân tán, bảng OHLC.
- Dữ liệu rỗng → mọi biểu đồ và bảng hiển thị "Không có dữ liệu".
- ``side_labels`` với Confirmed_Meanings_File, Source_Mapping_File và Schema_Manifest **giả** dựng
  trong bộ nhớ: tên bảng/cột nguồn và mã Mua/Bán sinh ngẫu nhiên lúc chạy, không đọc file local thật.
- ``write_mockup`` chỉ ghi trong thư mục ``tmp_path`` được truyền.

Mã thành viên, hợp đồng và nhóm hàng hóa cũng sinh lúc chạy (không phải giá trị thật).
"""

from __future__ import annotations

import uuid
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import pytest

from dwh_analytics import mockup
from dwh_analytics.mockup import (
    COLUMN_SIDE_LABELS,
    EMPTY_TEXT,
    MOCKUP_FILE_NAME,
    PAGE_TITLES,
    SIDE_LABELS,
    build_pages,
    side_labels,
    write_mockup,
)
from dwh_analytics.paths import MOCKUP_DIR

SVG_NS = "{http://www.w3.org/2000/svg}"
UNKNOWN_TEXT = "(không xác định)"
NULL_GROUP_TEXT = "(chưa phân loại)"

LINE_TITLE = "Khối lượng khớp 30 ngày đến Anchor_Date"
DONUT_TITLE = "Phân bổ khối lượng khớp của lệnh theo nhóm hàng hóa"
BARS_TITLE = "Top 10 thành viên theo khối lượng khớp của lệnh"
SCATTER_TITLE = "Số lệnh so với Số lệnh khớp theo thành viên"
OHLC_HEADERS = ["Ngày", "Mã hợp đồng", "Tên hợp đồng", "Mã hàng hóa", "Giá mở cửa", "Giá cao nhất",
                "Giá thấp nhất", "Giá đóng cửa", "Khối lượng khớp", "Số dòng khớp"]


def _token(prefix_len: int = 6) -> str:
    """Chuỗi chữ hoa/số ngẫu nhiên sinh lúc chạy (không phải tên hay mã thật)."""
    return uuid.uuid4().hex[:prefix_len].upper()


# ---------------------------------------------------------------------------
# KPI_Results_File mẫu
# ---------------------------------------------------------------------------


def _overview_row(date_key: int, full_date: str | None, orders: int, executed: int, match_qty: str) -> dict[str, Any]:
    return {
        "date_key": date_key, "full_date": full_date, "year": None, "quarter": None, "month": None,
        "order_count": orders, "executed_order_count": executed, "order_qty": "0", "exec_qty": "0",
        "cancel_qty": "0", "trade_row_count": 1, "match_qty": match_qty, "order_to_trade_ratio": None,
    }


@pytest.fixture(scope="module")
def sample() -> dict[str, Any]:
    """KPI_Results_File tổng hợp kèm các mã đã sinh để test so sánh."""
    member_prefix = "M" + _token()
    members = [f"{member_prefix}{i:02d}" for i in range(1, 13)]  # 12 thành viên đã biết
    unknown_code = "U" + _token()
    groups = ["G" + _token() + "A", "G" + _token() + "B"]
    groups.sort(key=lambda s: s.encode("utf-8"))
    contracts = ["C" + _token() + "1", "C" + _token() + "2"]

    overview = [
        _overview_row(20280817, "2028-08-17", 5, 2, "7"),      # Anchor_Date
        _overview_row(20280801, "2028-08-01", 3, 1, "3"),
        _overview_row(20280601, "2028-06-01", 0, 0, "1000"),   # ngoài cửa sổ 30 ngày
        _overview_row(-1, None, 1, 0, "0"),                    # ngày không xác định
    ]
    group_rows = [
        {"date_key": 20280817, "commodity_group_code": groups[0], "order_count": 2, "executed_order_count": 1,
         "exec_qty": "4"},
        {"date_key": 20280801, "commodity_group_code": groups[0], "order_count": 1, "executed_order_count": 1,
         "exec_qty": "2"},
        {"date_key": 20280817, "commodity_group_code": groups[1], "order_count": 1, "executed_order_count": 1,
         "exec_qty": "2"},
        {"date_key": 20280817, "commodity_group_code": None, "order_count": 1, "executed_order_count": 1,
         "exec_qty": "2"},
    ]
    activity = []
    for i, code in enumerate(members, start=1):
        activity.append({
            "date_key": 20280817, "member_code": code, "member_name": f"Thành viên {i}", "is_unknown_member": False,
            "order_count": 20 - i, "executed_order_count": 13 - i, "order_qty": "0", "exec_qty": str(100 - i),
            "buy_match_qty": str(i), "sell_match_qty": str(2 * i), "order_to_trade_ratio": None,
        })
    activity.append({
        "date_key": 20280817, "member_code": unknown_code, "member_name": None, "is_unknown_member": True,
        "order_count": 0, "executed_order_count": 0, "order_qty": "0", "exec_qty": "0",
        "buy_match_qty": "5", "sell_match_qty": "6", "order_to_trade_ratio": None,
    })
    share = [
        {"member_code": code, "member_name": f"Thành viên {i}", "is_unknown_member": False,
         "exec_qty": str(100 - i), "share_ratio": "0.083333", "rank_no": i, "is_top10": i <= 10}
        for i, code in enumerate(members, start=1)
    ]
    share.append({"member_code": unknown_code, "member_name": None, "is_unknown_member": True, "exec_qty": "0",
                  "share_ratio": "0", "rank_no": None, "is_top10": False})
    ohlc = [
        {"date_key": 20280801, "contract_key": 1, "contract_code": contracts[0], "contract_name": "Hợp đồng một",
         "commodity_code": "H" + _token(), "open_price": "1234.5", "close_price": "1300", "high_price": "1310.25",
         "low_price": "1200", "match_qty": "3", "trade_row_count": 2, "first_exec_time": None,
         "last_exec_time": None},
        {"date_key": 20280817, "contract_key": 2, "contract_code": contracts[1], "contract_name": "Hợp đồng hai",
         "commodity_code": "H" + _token(), "open_price": None, "close_price": None, "high_price": None,
         "low_price": None, "match_qty": "7", "trade_row_count": 1, "first_exec_time": None,
         "last_exec_time": None},
    ]
    return {
        "kpi_results": {
            "generated_at": "2028-08-18T00:00:00+00:00",
            "views": {
                "v_powerbi_trading_overview": overview,
                "v_member_activity": activity,
                "v_member_market_share": share,
                "v_commodity_group_activity": group_rows,
                "v_contract_daily_ohlc": ohlc,
            },
        },
        "members": members,
        "unknown_code": unknown_code,
        "groups": groups,
        "contracts": contracts,
    }


# ---------------------------------------------------------------------------
# Tiện ích đọc HTML/SVG
# ---------------------------------------------------------------------------


def _parse(html: str) -> ET.Element:
    return ET.fromstring(html)


def _section(root: ET.Element, page_id: str) -> ET.Element:
    found = [s for s in root.iter("section") if s.get("id") == page_id]
    assert len(found) == 1, page_id
    return found[0]


def _svg_texts(svg: ET.Element, cls: str) -> list[str]:
    return ["".join(t.itertext()) for t in svg.iter(f"{SVG_NS}text") if t.get("class") == cls]


def _svgs(section: ET.Element) -> dict[str, ET.Element]:
    out: dict[str, ET.Element] = {}
    for svg in section.iter(f"{SVG_NS}svg"):
        titles = _svg_texts(svg, "title")
        assert len(titles) == 1
        out[titles[0]] = svg
    return out


def _kpi_cards(section: ET.Element) -> dict[str, str]:
    cards: dict[str, str] = {}
    for div in section.iter("div"):
        if div.get("class") == "kpi-card":
            parts = {d.get("class"): "".join(d.itertext()) for d in div if d.tag == "div"}
            cards[parts["kpi-title"]] = parts["kpi-value"]
    return cards


def _tables(section: ET.Element) -> list[tuple[list[str], list[list[str]]]]:
    out = []
    for table in section.iter("table"):
        headers = ["".join(th.itertext()) for th in table.iter("th")]
        rows = [["".join(td.itertext()) for td in tr.iter("td")] for tr in table.find("tbody").iter("tr")]
        out.append((headers, rows))
    return out


# ---------------------------------------------------------------------------
# build_pages: KPI_Results_File mẫu
# ---------------------------------------------------------------------------


def test_build_pages_has_three_pages_with_titles_in_order(sample: dict[str, Any]) -> None:
    html = build_pages(sample["kpi_results"], SIDE_LABELS)
    root = _parse(html)
    sections = [s for s in root.iter("section") if s.get("class") == "page"]
    assert [(s.get("id"), "".join(s.find("h2").itertext())) for s in sections] == list(PAGE_TITLES)
    assert [t for _, t in PAGE_TITLES] == ["Tổng quan thị trường", "Phân tích thành viên", "Chi tiết hợp đồng"]
    nav_links = [(a.get("href"), "".join(a.itertext())) for a in root.iter("a")]
    assert nav_links == [("#" + pid, t) for pid, t in PAGE_TITLES]


def test_overview_kpi_cards(sample: dict[str, Any]) -> None:
    root = _parse(build_pages(sample["kpi_results"], SIDE_LABELS))
    cards = _kpi_cards(_section(root, "page-overview"))
    # match_qty: 7 + 3 + 1000 + 0; lệnh: 5 + 3 + 0 + 1; lệnh khớp: 2 + 1; tỷ lệ 9 / 3.
    assert cards == {
        "Tổng khối lượng khớp": "1.010",
        "Số lệnh": "9",
        "Số lệnh khớp": "3",
        "Order-to-Trade Ratio": "3",
    }


def test_overview_line_chart_covers_30_days_ending_at_anchor(sample: dict[str, Any]) -> None:
    section = _section(_parse(build_pages(sample["kpi_results"], SIDE_LABELS)), "page-overview")
    assert "Anchor_Date: 2028-08-17" in "".join(section.itertext())
    line = _svgs(section)[LINE_TITLE]
    labels = _svg_texts(line, "label")
    assert len(labels) == 30
    assert labels[0] == "2028-07-19" and labels[-1] == "2028-08-17"
    assert "2028-06-01" not in labels  # ngoài cửa sổ
    assert len(line.findall(f"{SVG_NS}polyline")) == 1
    assert len(line.findall(f"{SVG_NS}circle")) == 30
    assert _svg_texts(line, "empty") == []


def test_overview_line_chart_uses_explicit_anchor_key(sample: dict[str, Any]) -> None:
    kpi = dict(sample["kpi_results"], anchor_date_key=20280801)
    line = _svgs(_section(_parse(build_pages(kpi, SIDE_LABELS)), "page-overview"))[LINE_TITLE]
    labels = _svg_texts(line, "label")
    assert labels[0] == "2028-07-03" and labels[-1] == "2028-08-01"


def test_overview_donut_groups_exec_qty(sample: dict[str, Any]) -> None:
    section = _section(_parse(build_pages(sample["kpi_results"], SIDE_LABELS)), "page-overview")
    donut = _svgs(section)[DONUT_TITLE]
    g0, g1 = sample["groups"]
    # g0: 4 + 2 = 6, g1: 2, NULL: 2 → tổng 10; NULL là nhóm riêng, xếp cuối.
    assert _svg_texts(donut, "label") == [g0, g1, NULL_GROUP_TEXT]
    assert _svg_texts(donut, "value") == ["60,0%", "20,0%", "20,0%"]
    arcs = [c for c in donut.iter(f"{SVG_NS}circle") if c.get("stroke-dasharray")]
    assert len(arcs) == 3


def test_members_top10_bars_with_buy_sell(sample: dict[str, Any]) -> None:
    section = _section(_parse(build_pages(sample["kpi_results"], SIDE_LABELS)), "page-members")
    bars = _svgs(section)[BARS_TITLE]
    members = sample["members"]
    assert _svg_texts(bars, "label") == members[:10]
    assert _svg_texts(bars, "series") == ["Khối lượng khớp của lệnh", "Khối lượng khớp Mua", "Khối lượng khớp Bán"]
    # Cột dữ liệu: bỏ nền (có viền) và ô chú giải (rộng 12) → 10 nhóm × 3 chuỗi.
    data_rects = [r for r in bars.iter(f"{SVG_NS}rect") if r.get("stroke") is None and r.get("width") != "12"]
    assert len(data_rects) == 30

    tables = _tables(section)
    assert len(tables) == 1
    headers, rows = tables[0]
    assert headers[-2:] == ["Khối lượng khớp Mua", "Khối lượng khớp Bán"]
    assert [r[1] for r in rows] == members[:10]
    assert [r[0] for r in rows] == [str(i) for i in range(1, 11)]
    # Thành viên hạng 3: exec 97, Mua 3, Bán 6; thị phần 0,083333.
    assert rows[2][3:] == ["97", "0,083333", "3", "6"]
    assert all(r[1] not in (sample["unknown_code"], UNKNOWN_TEXT) for r in rows)


def test_members_scatter_orders_vs_executed(sample: dict[str, Any]) -> None:
    section = _section(_parse(build_pages(sample["kpi_results"], SIDE_LABELS)), "page-members")
    scatter = _svgs(section)[SCATTER_TITLE]
    # Unknown_Member có 0 lệnh nên không vẽ; 12 thành viên đã biết theo thứ tự byte của mã.
    assert _svg_texts(scatter, "label") == sorted(sample["members"], key=lambda s: s.encode("utf-8"))
    assert _svg_texts(scatter, "axis") == ["Số lệnh", "Số lệnh khớp"]
    assert len(list(scatter.iter(f"{SVG_NS}circle"))) == 12


def test_members_scatter_labels_unknown_member(sample: dict[str, Any]) -> None:
    kpi = dict(sample["kpi_results"])
    views = dict(kpi["views"])
    activity = [dict(r) for r in views["v_member_activity"]]
    activity[-1]["order_count"] = 4  # Unknown_Member có lệnh → hiện với nhãn không xác định
    views["v_member_activity"] = activity
    kpi["views"] = views
    scatter = _svgs(_section(_parse(build_pages(kpi, SIDE_LABELS)), "page-members"))[SCATTER_TITLE]
    labels = _svg_texts(scatter, "label")
    assert UNKNOWN_TEXT in labels
    assert sample["unknown_code"] not in labels


def test_members_page_uses_column_labels_when_side_unknown(sample: dict[str, Any]) -> None:
    section = _section(_parse(build_pages(sample["kpi_results"], COLUMN_SIDE_LABELS)), "page-members")
    bars = _svgs(section)[BARS_TITLE]
    assert _svg_texts(bars, "series") == ["Khối lượng khớp của lệnh", "Khối lượng khớp buy_match_qty",
                                          "Khối lượng khớp sell_match_qty"]
    text = "".join(section.itertext())
    assert "Mua" not in text and "Bán" not in text


def test_contracts_ohlc_table(sample: dict[str, Any]) -> None:
    section = _section(_parse(build_pages(sample["kpi_results"], SIDE_LABELS)), "page-contracts")
    tables = _tables(section)
    assert len(tables) == 1
    headers, rows = tables[0]
    assert headers == OHLC_HEADERS
    c0, c1 = sample["contracts"]
    # Ngày giảm dần; NULL giá hiển thị "—"; định dạng số kiểu Việt Nam.
    assert [r[:2] for r in rows] == [["2028-08-17", c1], ["2028-08-01", c0]]
    assert rows[0][4:] == ["—", "—", "—", "—", "7", "1"]
    assert rows[1][2] == "Hợp đồng một"
    assert rows[1][4:] == ["1.234,5", "1.310,25", "1.200", "1.300", "3", "2"]
    assert list(section.iter(f"{SVG_NS}svg")) == []


# ---------------------------------------------------------------------------
# build_pages: dữ liệu rỗng
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kpi_results", [{"views": {}}, {}, {"views": {name: [] for name in (
    "v_powerbi_trading_overview", "v_member_activity", "v_member_market_share", "v_commodity_group_activity",
    "v_contract_daily_ohlc")}}])
def test_empty_data_shows_no_data_everywhere(kpi_results: dict[str, Any]) -> None:
    root = _parse(build_pages(kpi_results, COLUMN_SIDE_LABELS))
    assert [s.get("id") for s in root.iter("section")] == [pid for pid, _ in PAGE_TITLES]

    overview = _section(root, "page-overview")
    svgs = _svgs(overview)
    assert set(svgs) == {LINE_TITLE, DONUT_TITLE}
    for svg in svgs.values():
        assert _svg_texts(svg, "empty") == [EMPTY_TEXT]
        assert _svg_texts(svg, "label") == []
    assert _kpi_cards(overview) == {
        "Tổng khối lượng khớp": "0", "Số lệnh": "0", "Số lệnh khớp": "0", "Order-to-Trade Ratio": "—",
    }
    assert "Anchor_Date: —" in "".join(overview.itertext())

    members = _section(root, "page-members")
    svgs = _svgs(members)
    assert set(svgs) == {BARS_TITLE, SCATTER_TITLE}
    for svg in svgs.values():
        assert _svg_texts(svg, "empty") == [EMPTY_TEXT]
    ((_, rows),) = _tables(members)
    assert rows == [[EMPTY_TEXT]]

    contracts = _section(root, "page-contracts")
    ((headers, rows),) = _tables(contracts)
    assert headers == OHLC_HEADERS
    assert rows == [[EMPTY_TEXT]]


# ---------------------------------------------------------------------------
# side_labels với Confirmed_Meanings_File / Source_Mapping_File / Schema_Manifest giả
# ---------------------------------------------------------------------------


def _fake_inputs(meaning_text: str | None) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """(meanings, source_mapping, manifest) tối thiểu cho ``fact_trades.side_code``; tên nguồn sinh lúc chạy."""
    source_table = "t" + uuid.uuid4().hex[:10]
    key_column = "k" + uuid.uuid4().hex[:10]
    side_column = "s" + uuid.uuid4().hex[:10]
    source_mapping = {
        "columns": [
            {"dwh_table": "fact_trades", "dwh_column": "trade_id", "classification": "SOURCE_COLUMN",
             "role": "SOURCE_KEY", "source": {"table": source_table, "column": key_column}},
            {"dwh_table": "fact_trades", "dwh_column": "side_code", "classification": "SOURCE_COLUMN",
             "source": {"table": source_table, "column": side_column}},
        ]
    }
    manifest = {
        "tables": [
            {"schema": "dwh", "name": "fact_trades",
             "columns": [{"name": "trade_id", "type": "text"}, {"name": "side_code", "type": "text"}]},
        ]
    }
    columns: dict[str, Any] = {}
    if meaning_text is not None:
        columns["".join((source_table, ".", side_column))] = {"meaning": meaning_text}
    return {"columns": columns}, source_mapping, manifest


def _codes() -> tuple[str, str]:
    buy = "B" + _token(4)
    sell = "S" + _token(4)
    return buy, sell


def test_side_labels_valid_meanings_gives_buy_sell_words() -> None:
    buy, sell = _codes()
    text = f"{buy} - {SIDE_LABELS[0]}; {sell} - {SIDE_LABELS[1]}"
    meanings, source_mapping, manifest = _fake_inputs(text)
    labels = side_labels(meanings, source_mapping, manifest)
    assert labels == ("Mua", "Bán")
    assert buy not in labels and sell not in labels


def test_side_labels_valid_meanings_match_phase3(reused: Any) -> None:
    buy, sell = _codes()
    meanings, source_mapping, manifest = _fake_inputs(f"{buy} - {SIDE_LABELS[0]}, {sell} - {SIDE_LABELS[1]}")
    assert reused.side_codes_from_meanings(meanings, reused.build_row_mappings(source_mapping, manifest)) == (
        buy, sell)
    assert side_labels(meanings, source_mapping, manifest) == SIDE_LABELS


@pytest.mark.parametrize("case", ["missing_entry", "only_buy", "same_code", "two_buy_codes", "blank"])
def test_side_labels_falls_back_to_column_names(case: str) -> None:
    buy, sell = _codes()
    other = "X" + _token(4)
    texts = {
        "missing_entry": None,
        "only_buy": f"{buy} - {SIDE_LABELS[0]}",
        "same_code": f"{buy} - {SIDE_LABELS[0]}; {buy} - {SIDE_LABELS[1]}",
        "two_buy_codes": f"{buy} - {SIDE_LABELS[0]}; {other} - {SIDE_LABELS[0]}; {sell} - {SIDE_LABELS[1]}",
        "blank": "   ",
    }
    meanings, source_mapping, manifest = _fake_inputs(texts[case])
    assert side_labels(meanings, source_mapping, manifest) == ("buy_match_qty", "sell_match_qty")


def test_side_labels_invalid_mapping_or_inputs_fall_back() -> None:
    buy, sell = _codes()
    meanings, source_mapping, manifest = _fake_inputs(f"{buy} - {SIDE_LABELS[0]}; {sell} - {SIDE_LABELS[1]}")
    # Cột DWH không có trong Schema_Manifest → build_row_mappings raise → tên cột.
    broken_manifest = {"tables": [{"schema": "dwh", "name": "fact_trades",
                                   "columns": [{"name": "trade_id", "type": "text"}]}]}
    assert side_labels(meanings, source_mapping, broken_manifest) == COLUMN_SIDE_LABELS
    # Không có fact_trades trong ánh xạ → tên cột.
    assert side_labels(meanings, {"columns": []}, manifest) == COLUMN_SIDE_LABELS
    # Đầu vào không phải mapping (thiếu file) → tên cột.
    assert side_labels(None, source_mapping, manifest) == COLUMN_SIDE_LABELS
    assert side_labels(meanings, None, manifest) == COLUMN_SIDE_LABELS
    assert side_labels(meanings, source_mapping, None) == COLUMN_SIDE_LABELS


# ---------------------------------------------------------------------------
# write_mockup
# ---------------------------------------------------------------------------


def _snapshot(directory: Path) -> dict[str, tuple[int, int]] | None:
    if not directory.exists():
        return None
    return {str(p.relative_to(directory)): (p.stat().st_size, p.stat().st_mtime_ns)
            for p in directory.rglob("*") if p.is_file()}


def test_write_mockup_writes_only_inside_given_directory(tmp_path: Path, sample: dict[str, Any]) -> None:
    html = build_pages(sample["kpi_results"], SIDE_LABELS)
    out_dir = tmp_path / "nested" / "mockup"
    sibling = tmp_path / "sibling.txt"
    sibling.write_text("giữ nguyên", encoding="utf-8")
    before_default = _snapshot(MOCKUP_DIR)

    path = write_mockup(html, out_dir)

    assert path == out_dir / MOCKUP_FILE_NAME
    assert MOCKUP_FILE_NAME == "index.html"
    assert path.read_text(encoding="utf-8") == html
    assert b"\r\n" not in path.read_bytes()
    files = sorted(str(p.relative_to(tmp_path)).replace("\\", "/") for p in tmp_path.rglob("*") if p.is_file())
    assert files == ["nested/mockup/index.html", "sibling.txt"]
    assert sibling.read_text(encoding="utf-8") == "giữ nguyên"
    assert _snapshot(MOCKUP_DIR) == before_default  # thư mục mặc định không bị chạm


def test_write_mockup_overwrites_existing_index(tmp_path: Path) -> None:
    first = write_mockup("<html>cũ</html>", tmp_path)
    second = write_mockup("<html>mới</html>", tmp_path)
    assert first == second == tmp_path / MOCKUP_FILE_NAME
    assert second.read_text(encoding="utf-8") == "<html>mới</html>"
    assert [p.name for p in tmp_path.iterdir()] == [MOCKUP_FILE_NAME]


def test_write_mockup_default_directory_is_local_only() -> None:
    assert mockup.write_mockup.__defaults__ == (MOCKUP_DIR,)
    parts = [p.lower() for p in MOCKUP_DIR.parts[-3:]]
    assert parts == ["analytics", "local", "mockup"]
