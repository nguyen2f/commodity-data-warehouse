"""Unit test cho sản phẩm Power BI và Local_Power_BI_Guide (Req 2.4, 5.4, 11.1, 11.3, 11.4, 11.5, 11.6).

- Template_Checker trên 3 file thật trong ``analytics/powerbi/``: không có finding; tham số
  ``DwhServer``/``DwhDatabase`` đạt ``check_parameters``; một query cho mỗi view của View_Manifest.
- ``measures.dax`` định nghĩa Order_To_Trade_Ratio bằng ``DIVIDE``.
- ``README.md`` (Power_BI_Guide) có mục cơ sở tính, Dropped_KPI và đặc tả 3 trang.
- ``render_local_guide`` chứa ``DwhServer`` dạng ``<loopback>:<cổng>``, ``DwhDatabase``, user và bảng KPI.

Host loopback, cổng, tên database, user và mã thành viên/nhóm hàng đều dựng lúc chạy; file test không
chứa IP literal hay giá trị thật.
"""

from __future__ import annotations

import ipaddress
import random
import re
import uuid
from decimal import Decimal
from typing import Any

import pytest

from dwh_analytics.guide import POWER_BI_README, dwh_server_value, render_local_guide, summarize_kpis
from dwh_analytics.models import Endpoint
from dwh_analytics.paths import POWERBI_DIR, SNAPSHOT_PATH
from dwh_analytics.template_check import (
    check_parameters,
    check_queries,
    check_templates,
    dax_refs,
    m_refs,
)
from dwh_analytics.view_manifest import load_view_manifest

M_PATH = POWERBI_DIR / "connection_template.pq"
DAX_PATH = POWERBI_DIR / "measures.dax"
README_PATH = POWERBI_DIR / "README.md"


@pytest.fixture(scope="module")
def vm():
    return load_view_manifest()


@pytest.fixture(scope="module")
def m_text() -> str:
    return M_PATH.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def dax_text() -> str:
    return DAX_PATH.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def readme_text() -> str:
    return README_PATH.read_text(encoding="utf-8")


def _token(n: int = 8) -> str:
    return uuid.uuid4().hex[:n]


def _loopback_v4() -> str:
    """Một địa chỉ trong dải loopback IPv4, dựng từ số nguyên lúc chạy."""
    return str(ipaddress.IPv4Address((127 << 24) | random.randint(1, 254)))


def _loopback_v6() -> str:
    return str(ipaddress.IPv6Address(1))


def _endpoint(host: str | None = None, port: int | None = None) -> Endpoint:
    return Endpoint(
        host=host if host is not None else _loopback_v4(),
        port=port if port is not None else random.randint(1024, 65535),
        dbname="db_" + _token(),
        user="usr_" + _token(),
    )


# ---------------------------------------------------------------------------
# Template_Checker trên file thật
# ---------------------------------------------------------------------------


def test_real_templates_have_no_findings(vm, m_text, dax_text):
    findings = check_templates(m_text, dax_text, vm)
    assert findings == [], "\n".join(str(f) for f in findings)


def test_real_template_parameters_pass(m_text):
    assert check_parameters(m_text) == []


def test_real_template_has_one_query_per_view_on_mart(vm, m_text):
    assert check_queries(m_text, vm) == []
    refs = m_refs(m_text)
    items = [r.table for r in refs if r.kind == "view"]
    schemas = {r.table for r in refs if r.kind == "schema"}
    assert sorted(items) == sorted(vm.names)
    assert schemas == {vm.schema}
    assert m_text.count("PostgreSQL.Database(DwhServer, DwhDatabase)") == len(vm.names)


def test_real_dax_references_only_manifest_columns(vm, dax_text):
    columns = {v.name: set(v.column_names) for v in vm.views}
    refs = dax_refs(dax_text)
    defined = {(r.table, r.column) for r in refs if r.kind == "measure"}
    assert refs, "measures.dax không có tham chiếu nào"
    for r in refs:
        assert r.table in columns, f"dòng {r.line}: bảng {r.table}"
        if r.kind == "column":
            assert r.column in columns[r.table] or (r.table, r.column) in defined, f"dòng {r.line}: {r.column}"


def test_dax_order_to_trade_ratio_uses_divide(dax_text):
    m = re.search(r"MEASURE\s+v_powerbi_trading_overview\[Order-to-Trade Ratio\]\s*=\s*(.+?)\n\s*\n", dax_text, re.S)
    assert m is not None, "thiếu measure [Order-to-Trade Ratio]"
    body = m.group(1)
    assert re.search(r"\bDIVIDE\s*\(\s*\[Số lệnh\]\s*,\s*\[Số lệnh khớp\]\s*\)", body), body
    assert "/" not in body


@pytest.mark.skipif(not SNAPSHOT_PATH.is_file(), reason="thiếu Phase1_Snapshot (Local_Only_Artifact)")
def test_templates_have_no_code_value_strings(m_text, dax_text):
    from dwh_analytics.hygiene_p4 import find_quoted_code_values, load_snapshot
    from dwh_analytics.reuse import reused

    snapshot = load_snapshot()
    assert snapshot is not None
    names = reused().source_names_from_snapshot(snapshot)
    assert find_quoted_code_values(m_text, names.code_values) == []
    assert find_quoted_code_values(dax_text, names.code_values) == []


# ---------------------------------------------------------------------------
# Power_BI_Guide (README.md)
# ---------------------------------------------------------------------------


def _section(text: str, heading_re: str) -> str:
    m = re.search(rf"^##+ [^\n]*{heading_re}[^\n]*\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    assert m is not None, f"thiếu mục {heading_re}"
    return m.group(1)


def test_readme_has_basis_section_for_every_kpi(readme_text):
    basis = _section(readme_text, "Cơ sở tính KPI")
    for kpi in ("Tổng khối lượng khớp", "Số dòng khớp", "Số lệnh", "Số lệnh khớp", "Khối lượng đặt",
                "Khối lượng khớp của lệnh", "Khối lượng hủy", "Order_To_Trade_Ratio",
                "Thị phần và xếp hạng thành viên", "Mua/Bán", "Phân bổ nhóm hàng hóa", "OHLC"):
        assert kpi in basis, kpi
    for b in ("Trade_Basis", "Order_Basis"):
        assert b in basis


def test_readme_lists_dropped_kpis(readme_text):
    dropped = _section(readme_text, "Dropped_KPI")
    for item in ("VND/USD", "nhóm hàng hóa", "Phân loại thành viên", "ngày giao dịch"):
        assert item in dropped, item
    assert "LOẠI" in dropped and "THAY THẾ" in dropped


def test_readme_specifies_three_pages(vm, readme_text):
    pages = _section(readme_text, "3 trang")
    for title in ("Tổng quan thị trường", "Phân tích thành viên", "Chi tiết hợp đồng"):
        assert re.search(rf"^### Trang \d: {title}", pages, re.M), title
    for name in vm.names:
        if name != "v_calendar":
            assert name in pages, name


def test_readme_covers_setup_parameters_import_and_relationships(readme_text):
    for needle in ("Persistent_DWH", "cùng máy", "DwhServer", "DwhDatabase", "connection_template.pq",
                   "Import", "v_calendar[date_key]", "Encrypt connections"):
        assert needle in readme_text, needle


# ---------------------------------------------------------------------------
# Local_Power_BI_Guide
# ---------------------------------------------------------------------------


def _kpi_results(codes: list[str], group: str) -> dict[str, Any]:
    overview = [
        {"date_key": 20270101, "full_date": "2027-01-01", "order_count": 4, "executed_order_count": 3,
         "trade_row_count": 2, "match_qty": "5.5"},
        {"date_key": 20270105, "full_date": "2027-01-05", "order_count": 3, "executed_order_count": 0,
         "trade_row_count": 1, "match_qty": "2"},
        {"date_key": -1, "full_date": None, "order_count": 0, "executed_order_count": 0,
         "trade_row_count": 1, "match_qty": "1"},
    ]
    share = [
        {"member_code": codes[1], "member_name": "Tên | B", "is_unknown_member": False, "exec_qty": "4",
         "share_ratio": "0.4", "rank_no": 2, "is_top10": True},
        {"member_code": codes[0], "member_name": "Tên A", "is_unknown_member": False, "exec_qty": "6",
         "share_ratio": "0.6", "rank_no": 1, "is_top10": True},
        {"member_code": "", "member_name": None, "is_unknown_member": True, "exec_qty": "0",
         "share_ratio": "0", "rank_no": None, "is_top10": False},
    ]
    groups = [
        {"date_key": 20270101, "commodity_group_code": group, "exec_qty": "3"},
        {"date_key": 20270105, "commodity_group_code": group, "exec_qty": "4"},
        {"date_key": 20270105, "commodity_group_code": None, "exec_qty": "3"},
    ]
    return {"anchor_date_key": 20270105, "views": {
        "v_powerbi_trading_overview": overview, "v_member_market_share": share,
        "v_commodity_group_activity": groups}}


def test_summarize_kpis_totals_ratio_top10_and_groups():
    codes = ["M" + _token(4).upper(), "N" + _token(4).upper()]
    group = "G" + _token(3).upper()
    s = summarize_kpis(_kpi_results(codes, group))
    assert s["anchor_date_key"] == 20270105
    assert s["match_qty"] == Decimal("8.5")
    assert s["trade_row_count"] == 4
    assert s["order_count"] == 7 and s["executed_order_count"] == 3
    assert s["order_to_trade_ratio"] == Decimal("2.333333")
    assert [r["member_code"] for r in s["top10"]] == codes
    assert [(g["commodity_group_code"], g["exec_qty"]) for g in s["commodity_groups"]] == [
        (group, Decimal(7)), (None, Decimal(3))]


def test_summarize_kpis_empty_results():
    s = summarize_kpis({"views": {}})
    assert s["anchor_date_key"] is None
    assert s["order_to_trade_ratio"] is None
    assert s["top10"] == [] and s["commodity_groups"] == []


def test_render_local_guide_contains_connection_values_and_kpi_table(vm):
    ep = _endpoint()
    codes = ["M" + _token(4).upper(), "N" + _token(4).upper()]
    group = "G" + _token(3).upper()
    text = render_local_guide(ep, summarize_kpis(_kpi_results(codes, group)), vm)

    server = f"{ep.host}:{ep.port}"
    assert re.search(rf"\|\s*`DwhServer`\s*\|\s*`{re.escape(server)}`\s*\|", text)
    assert re.search(rf"\|\s*`DwhDatabase`\s*\|\s*`{re.escape(ep.dbname)}`\s*\|", text)
    assert f"`{ep.user}`" in text
    assert POWER_BI_README in text
    assert "password" not in text.lower()

    # Bảng KPI tóm tắt
    assert "| KPI | Cơ sở | Giá trị |" in text
    assert re.search(r"\| Anchor_Date \|[^\n]*2027-01-05", text)
    assert re.search(r"\| Tổng khối lượng khớp \| Trade_Basis \| 8\.5 \|", text)
    assert re.search(r"\| Số lệnh \| Order_Basis \| 7 \|", text)
    assert re.search(r"\| Số lệnh khớp \| Order_Basis \| 3 \|", text)
    assert re.search(r"\| Order-to-Trade Ratio \| Order_Basis \| 2\.333333 \|", text)
    # Top 10 theo hạng, ký tự | trong tên được escape; nhóm NULL hiển thị riêng
    assert text.index(codes[0]) < text.index(codes[1])
    assert "Tên \\| B" in text
    assert re.search(rf"\| {group} \| 7 \|", text)
    assert "(chưa phân loại) | 3 |" in text
    # Mọi view của View_Manifest
    for name in vm.names:
        assert f"{vm.schema}.{name}" in text


def test_render_local_guide_empty_summary(vm):
    text = render_local_guide(_endpoint(), summarize_kpis({"views": {}}), vm)
    assert text.count("Không có dữ liệu.") == 2
    assert "không có lệnh khớp" in text


def test_dwh_server_value_ipv6_loopback_in_brackets():
    port = random.randint(1024, 65535)
    assert dwh_server_value(_endpoint(_loopback_v6(), port)) == f"[{_loopback_v6()}]:{port}"


def test_render_local_guide_refuses_non_loopback_without_leaking_host(vm):
    host = str(ipaddress.IPv4Address((203 << 24) | (0 << 16) | (113 << 8) | random.randint(1, 254)))
    port = random.randint(1024, 65535)
    with pytest.raises(ValueError) as exc:
        render_local_guide(_endpoint(host, port), summarize_kpis({"views": {}}), vm)
    assert host not in str(exc.value) and str(port) not in str(exc.value)
    with pytest.raises(ValueError):
        render_local_guide(_endpoint("name" + _token(), port), {}, vm)
    with pytest.raises(ValueError):
        render_local_guide(_endpoint(_loopback_v4(), 0), {}, vm)
