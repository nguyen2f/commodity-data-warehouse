"""Unit test cho View_Manifest thật (``analytics/view_manifest.json``) và ``parse_view_manifest``.

- ``check_manifest`` trên file thật (so với Schema_Manifest thật) không có lỗi.
- Đủ 6 Analytics_View theo đúng thứ tự, grain và cơ sở tính của design.
- Mọi cột KPI của Req 2.1 có mặt trong view tương ứng.
- ``parse_view_manifest`` báo ``ValueError`` với JSON sai định dạng.

Không kết nối database; chỉ đọc hai file manifest.
"""

from __future__ import annotations

import copy
import json

import pytest

from dwh_analytics.paths import MANIFEST_PATH, VIEW_MANIFEST_PATH, VIEW_MIGRATION_NAME
from dwh_analytics.view_manifest import (
    RATIO_COLUMNS,
    ViewManifest,
    check_manifest,
    load_view_manifest,
    parse_view_manifest,
)

EXPECTED_VIEWS: tuple[tuple[str, tuple[str, ...], str], ...] = (
    ("v_calendar", ("date_key",), "DIM"),
    ("v_powerbi_trading_overview", ("date_key",), "ORDER+TRADE"),
    ("v_member_activity", ("date_key", "member_code"), "ORDER+SUMMARY"),
    ("v_member_market_share", ("member_code",), "ORDER"),
    ("v_commodity_group_activity", ("date_key", "commodity_group_code"), "ORDER"),
    ("v_contract_daily_ohlc", ("date_key", "contract_key"), "TRADE"),
)

# KPI của Req 2.1 -> (view, cột bắt buộc có mặt)
KPI_COLUMNS: dict[str, tuple[str, tuple[str, ...]]] = {
    "Tổng khối lượng khớp (Trade_Basis)": ("v_powerbi_trading_overview", ("match_qty",)),
    "Số dòng khớp (Trade_Basis)": ("v_powerbi_trading_overview", ("trade_row_count",)),
    "Số lệnh": ("v_powerbi_trading_overview", ("order_count",)),
    "Số lệnh khớp": ("v_powerbi_trading_overview", ("executed_order_count",)),
    "Khối lượng đặt": ("v_powerbi_trading_overview", ("order_qty",)),
    "Khối lượng khớp của lệnh": ("v_powerbi_trading_overview", ("exec_qty",)),
    "Khối lượng hủy": ("v_powerbi_trading_overview", ("cancel_qty",)),
    "Order_To_Trade_Ratio (ngày)": ("v_powerbi_trading_overview", ("order_to_trade_ratio",)),
    "Order_To_Trade_Ratio (thành viên)": ("v_member_activity", ("order_to_trade_ratio",)),
    "Thị phần và xếp hạng thành viên": (
        "v_member_market_share",
        ("member_code", "member_name", "exec_qty", "share_ratio", "rank_no", "is_top10"),
    ),
    "Phân bổ nhóm hàng hóa": ("v_commodity_group_activity", ("commodity_group_code", "exec_qty")),
    "Khối lượng khớp Mua/Bán theo thành viên": (
        "v_member_activity",
        ("member_code", "buy_match_qty", "sell_match_qty"),
    ),
    "OHLC theo hợp đồng và ngày": (
        "v_contract_daily_ohlc",
        ("date_key", "contract_key", "open_price", "close_price", "high_price", "low_price", "match_qty"),
    ),
}


@pytest.fixture(scope="module")
def real_vm() -> ViewManifest:
    return load_view_manifest(VIEW_MANIFEST_PATH)


@pytest.fixture(scope="module")
def schema_manifest() -> dict:
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def raw_manifest() -> dict:
    return json.loads(VIEW_MANIFEST_PATH.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# File thật
# ---------------------------------------------------------------------------


def test_real_manifest_has_no_check_errors(real_vm: ViewManifest, schema_manifest: dict) -> None:
    assert check_manifest(real_vm, schema_manifest) == []


def test_real_manifest_header(real_vm: ViewManifest) -> None:
    assert real_vm.schema == "mart"
    assert real_vm.migration == VIEW_MIGRATION_NAME


def test_real_manifest_has_six_views_in_order(real_vm: ViewManifest) -> None:
    assert real_vm.names == tuple(name for name, _, _ in EXPECTED_VIEWS)
    for name, grain, basis in EXPECTED_VIEWS:
        spec = real_vm.view(name)
        assert spec.grain == grain, name
        assert spec.basis == basis, name
        assert real_vm.full_name(name) == f"mart.{name}"


@pytest.mark.parametrize("kpi", sorted(KPI_COLUMNS))
def test_kpi_columns_present(real_vm: ViewManifest, kpi: str) -> None:
    view, columns = KPI_COLUMNS[kpi]
    missing = [c for c in columns if c not in real_vm.view(view).column_names]
    assert missing == [], f"{kpi}: {view} thiếu {missing}"


def test_calendar_columns_match_requirement_4_4(real_vm: ViewManifest) -> None:
    assert real_vm.view("v_calendar").column_names == (
        "date_key", "full_date", "year", "quarter", "month", "day_of_month", "day_of_week", "is_weekend",
    )


def test_ratio_columns_are_numeric(real_vm: ViewManifest) -> None:
    found = set()
    for spec in real_vm.views:
        for name in spec.ratio_columns:
            found.add(name)
            assert spec.column(name).type == "numeric", f"{spec.name}.{name}"
    assert found == set(RATIO_COLUMNS)


def test_check_manifest_detects_defect(raw_manifest: dict, schema_manifest: dict) -> None:
    broken = copy.deepcopy(raw_manifest)
    broken["views"][1]["columns"][0]["description"] = "  "
    broken["views"][2]["basis"] = "UNKNOWN"
    errors = check_manifest(parse_view_manifest(json.dumps(broken)), schema_manifest)
    assert any("mô tả cột rỗng" in e for e in errors)
    assert any("basis" in e for e in errors)


# ---------------------------------------------------------------------------
# parse_view_manifest với JSON sai định dạng
# ---------------------------------------------------------------------------


def _mutate(raw: dict, how: str) -> str:
    data = copy.deepcopy(raw)
    if how == "syntax":
        return json.dumps(data)[:-1]
    if how == "not_object":
        return json.dumps([data])
    if how == "wrong_format":
        data["format"] = "other"
    elif how == "wrong_version":
        data["version"] = 2
    elif how == "version_bool":
        data["version"] = True
    elif how == "missing_views":
        del data["views"]
    elif how == "extra_key":
        data["extra"] = 1
    elif how == "empty_views":
        data["views"] = []
    elif how == "bad_migration_name":
        data["migration"] = "views.sql"
    elif how == "bad_view_name":
        data["views"][0]["name"] = "V Calendar"
    elif how == "grain_not_list":
        data["views"][0]["grain"] = "date_key"
    elif how == "empty_columns":
        data["views"][0]["columns"] = []
    elif how == "column_missing_type":
        del data["views"][0]["columns"][0]["type"]
    elif how == "column_type_not_str":
        data["views"][0]["columns"][0]["type"] = 5
    else:  # pragma: no cover
        raise AssertionError(how)
    return json.dumps(data)


@pytest.mark.parametrize(
    "how",
    [
        "syntax",
        "not_object",
        "wrong_format",
        "wrong_version",
        "version_bool",
        "missing_views",
        "extra_key",
        "empty_views",
        "bad_migration_name",
        "bad_view_name",
        "grain_not_list",
        "empty_columns",
        "column_missing_type",
        "column_type_not_str",
    ],
)
def test_parse_rejects_malformed(raw_manifest: dict, how: str) -> None:
    with pytest.raises(ValueError):
        parse_view_manifest(_mutate(raw_manifest, how))


def test_parse_rejects_empty_text() -> None:
    with pytest.raises(ValueError):
        parse_view_manifest("")
