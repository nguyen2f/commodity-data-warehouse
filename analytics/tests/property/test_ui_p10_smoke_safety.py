"""Property 10: Giao diện dựng an toàn trên DOM_Stub.

**Validates: Requirements 1.6, 15.4, 15.5, 17.3, 17.4**

Mỗi ví dụ: Dashboard_Data từ ``marked_dashboard_data()`` (mọi chuỗi dữ liệu khác rỗng có tiền tố
``ZQ`` + 6 chữ số hex rồi chuỗi hiểm), sinh Dashboard_HTML bằng ``render_dashboard``, chạy
UI_Smoke_Harness một lần với ``STANDARD_ACTIONS`` rồi kiểm mọi snapshot (gồm snapshot đầu
``action = -1``):

- ``error`` là ``null`` và không action bắt buộc nào bị bỏ qua;
- không phần tử nào có thuộc tính ``style`` hay thuộc tính bắt đầu bằng ``on``;
- mọi tên thuộc tính thuộc Allowed_Attribute (design mục 5) hoặc có trong Shell;
- không giá trị thuộc tính nào chứa chuỗi đánh dấu (chuỗi dữ liệu chỉ nằm trong nút văn bản);
- ``aria-label`` thuộc tập nhãn cố định của Dashboard_UI hoặc nhãn có sẵn trong Shell.
"""
from __future__ import annotations

import re
from typing import Any

import pytest
from hypothesis import given, settings

from dwh_analytics.dashboard_html import Assets, load_assets, render_dashboard
from tests.property.strategies_ui import MARK_PREFIX, marked_dashboard_data
from tests.property.ui_smoke import (
    STANDARD_ACTIONS,
    UI_JS,
    iter_elements,
    node_or_skip,
    run_smoke,
    shell_tree,
)

pytestmark = pytest.mark.node

#: Allowed_Attribute của design mục 5 (chú thích đầu file Dashboard_UI).
ALLOWED_ATTRS = frozenset((
    "class", "viewBox", "role", "aria-label", "aria-selected", "aria-sort", "type", "x", "y", "x1", "y1",
    "x2", "y2", "cx", "cy", "r", "width", "height", "points", "transform", "stroke-dasharray",
    "stroke-dashoffset", "text-anchor", "tabindex", "aria-controls", "aria-pressed", "aria-live",
    "aria-hidden", "aria-labelledby", "id", "rx", "preserveAspectRatio",
))

#: Nhãn ``aria-label`` cố định do Dashboard_UI đặt (5 nhãn biểu đồ của design mục 5 và ô tìm thành viên).
UI_ARIA_LABELS = frozenset((
    "Khối lượng khớp theo ngày",
    "Phân bổ khối lượng khớp lệnh theo nhóm hàng hóa",
    "Top 10 thành viên theo khối lượng khớp lệnh",
    "Số lệnh so với Số lệnh khớp theo thành viên",
    "Giá đóng cửa theo ngày",
    "Tìm thành viên theo mã hoặc tên",
))

_MARK = re.compile(re.escape(MARK_PREFIX) + "[0-9a-f]{6}")


@pytest.fixture(scope="module")
def assets() -> Assets:
    return load_assets()


@pytest.fixture(scope="module")
def node() -> str:
    return node_or_skip()


def test_fixed_labels_are_literals_of_dashboard_ui() -> None:
    """Tập nhãn cố định của test là chuỗi literal trong Dashboard_UI (tránh lệch khi asset đổi)."""
    src = UI_JS.read_text(encoding="utf-8")
    for label in UI_ARIA_LABELS:
        assert f'"{label}"' in src, label


def _check_snapshot(tree: dict[str, Any], shell_attrs: frozenset[str], shell_labels: frozenset[str],
                    where: str) -> None:
    for el in iter_elements(tree):
        attrs: dict[str, str] = el.get("attrs", {})
        for name, value in attrs.items():
            ctx = f"{where}: <{el['tag']}> {name}={value!r}"
            # Req 1.6, 17.4: không style, không on*, chỉ Allowed_Attribute hoặc thuộc tính có trong Shell.
            assert name.lower() != "style", ctx
            assert not name.lower().startswith("on"), ctx
            assert name in ALLOWED_ATTRS or name in shell_attrs, ctx
            # Req 1.6, 15.5, 17.4: chuỗi dữ liệu chỉ nằm trong nút văn bản.
            assert not _MARK.search(value), ctx
        # Req 15.4, 15.5: aria-label là chuỗi cố định.
        if "aria-label" in attrs:
            label = attrs["aria-label"]
            assert label in UI_ARIA_LABELS or label in shell_labels, f"{where}: aria-label={label!r}"


# Feature: dwh-dashboard-ui, Property 10: Giao diện dựng an toàn trên DOM_Stub
@settings(max_examples=30, deadline=None)
@given(data=marked_dashboard_data())
def test_ui_builds_safely_on_dom_stub(assets: Assets, node: str, data: dict[str, Any]) -> None:
    html = render_dashboard(data, assets)
    shell = shell_tree(html)
    shell_attrs = frozenset(k for el in iter_elements(shell) for k in el.get("attrs", {}))
    shell_labels = frozenset(el["attrs"]["aria-label"] for el in iter_elements(shell)
                             if "aria-label" in el.get("attrs", {}))

    result = run_smoke(html, STANDARD_ACTIONS, node=node)

    # Req 17.3: hoàn tất không ngoại lệ.
    assert result["error"] is None, result["error"]
    snapshots = result["snapshots"]
    assert snapshots, "harness không trả snapshot"
    for snap in snapshots:
        i = snap["action"]
        if snap.get("skipped"):
            assert 0 <= i < len(STANDARD_ACTIONS) and STANDARD_ACTIONS[i].get("optional"), \
                f"action bắt buộc {i} bị bỏ qua"
        _check_snapshot(snap["tree"], shell_attrs, shell_labels, f"action {i}")
