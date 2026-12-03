"""Property 1: Data_Block round-trip và không có ký tự nguy hiểm.

**Validates: Requirements 3.1, 3.2**
"""
from __future__ import annotations

import json
from typing import Any

import pytest
from hypothesis import example, given, settings

from dwh_analytics.dashboard_html import Assets, embed_json, extract_data_block, load_assets, render_dashboard
from tests.property.strategies_hd import dashboard_data, hostile_text

_RAW_CHARS = ("<", ">", "&", "\u2028", "\u2029")


@pytest.fixture(scope="module")
def assets() -> Assets:
    return load_assets()


def _minimal(name: Any) -> dict[str, Any]:
    """Dashboard_Data nhỏ nhất có một tên thành viên do test chọn (dùng cho ``@example``)."""
    return {
        "format": "dwh-dashboard-data", "version": 1,
        "generated_at": "2026-12-01T06:12:05+07:00", "generated_local": "2026-12-01 06:12",
        "kpi_generated_at": None, "kpi_generated_local": None, "anchor_date_key": None,
        "side_labels": ["Mua", "Bán"],
        "members": [["", name, True]], "groups": [None], "contracts": [[-1, "", name, None]],
        "days": [], "member_days": [], "group_days": [], "ohlc": [],
        "all": {"cards": {}, "members": [], "groups": []},
        "status": {"view_recon": {"state": "UNAVAILABLE", "mismatched_views": 0, "generated_at": None},
                   "source_recon": None},
        "truncation": [], "warnings": [],
    }


# Feature: dwh-html-dashboard, Property 1: Data_Block round-trip và không có ký tự nguy hiểm
@settings(max_examples=100, deadline=None)
@given(data=dashboard_data(text=hostile_text()))
@example(data=_minimal("</script><!--<script>&amp;\u2028\u2029\x00\"'\\/"))
@example(data=_minimal("</SCRIPT >-->"))
def test_data_block_roundtrip_and_safe(assets: Assets, data: dict[str, Any]) -> None:
    html = render_dashboard(data, assets)
    block = extract_data_block(html)

    for ch in _RAW_CHARS:
        assert ch not in block
    assert block == embed_json(data)
    assert json.loads(block) == data
