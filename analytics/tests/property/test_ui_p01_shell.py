"""Property 1: Shell mới hằng số, đủ landmark và audit sạch.

**Validates: Requirements 1.4, 1.5, 3.1, 3.2, 4.1, 4.2, 5.1, 5.2**

Cấu trúc Shell được đọc bằng một ``HTMLParser`` riêng của test (không dùng bộ quét của
``dashboard_html``).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any

import pytest
from hypothesis import given, settings

from dwh_analytics.dashboard_html import Assets, audit_html, load_assets, render_dashboard, shell_of
from tests.property.strategies_hd import dashboard_data, hostile_text

_REQUIRED_IDS = (
    "hdr-env", "hdr-anchor", "hdr-updated", "hdr-generated",
    "filters", "f-start", "f-end", "f-apply", "f-reset", "f-context", "f-summary",
    "tabs", "main", "tab-overview", "tab-members", "tab-contracts",
)
_TABS = (
    ("Tổng quan thị trường", "tab-overview"),
    ("Phân tích thành viên", "tab-members"),
    ("Chi tiết hợp đồng", "tab-contracts"),
)
_VOID = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
                   "source", "track", "wbr"})


@dataclass
class _Node:
    tag: str
    attrs: dict[str, str | None]
    text: list[str] = field(default_factory=list)
    children: int = 0


class _ShellParser(HTMLParser):
    """Thu thập mọi phần tử (thẻ, thuộc tính, văn bản trực tiếp và gián tiếp, số phần tử con)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.nodes: list[_Node] = []
        self._stack: list[_Node] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = _Node(tag, {k.lower(): v for k, v in attrs})
        self.nodes.append(node)
        for parent in self._stack:
            parent.children += 1
        if tag not in _VOID:
            self._stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in _VOID and self._stack and self._stack[-1].tag == tag:
            self._stack.pop()

    def handle_endtag(self, tag: str) -> None:
        for i in range(len(self._stack) - 1, -1, -1):
            if self._stack[i].tag == tag:
                del self._stack[i:]
                return

    def handle_data(self, data: str) -> None:
        for node in self._stack:
            node.text.append(data)


def _parse(html: str) -> list[_Node]:
    p = _ShellParser()
    p.feed(html)
    p.close()
    return p.nodes


def _classes(node: _Node) -> list[str]:
    return (node.attrs.get("class") or "").split()


@pytest.fixture(scope="module")
def assets() -> Assets:
    return load_assets()


# Feature: dwh-dashboard-ui, Property 1: Shell mới hằng số, đủ landmark và audit sạch
@settings(max_examples=100, deadline=None)
@given(a=dashboard_data(text=hostile_text()), b=dashboard_data(text=hostile_text()))
def test_shell_constant_landmarks_and_clean_audit(assets: Assets, a: dict[str, Any], b: dict[str, Any]) -> None:
    html_a = render_dashboard(a, assets)
    html_b = render_dashboard(b, assets)

    # Req 1.4: Shell giống nhau từng byte. Req 1.5: audit sạch.
    shell = shell_of(html_a)
    assert shell.encode("utf-8") == shell_of(html_b).encode("utf-8")
    assert audit_html(html_a) == []
    assert audit_html(html_b) == []

    nodes = _parse(shell)
    by_id: dict[str, list[_Node]] = {}
    for n in nodes:
        nid = n.attrs.get("id")
        if nid is not None:
            by_id.setdefault(nid, []).append(n)

    # Đúng một phần tử cho mỗi id bắt buộc.
    for rid in _REQUIRED_IDS:
        assert len(by_id.get(rid, [])) == 1, rid

    # Req 3.2: hdr-env rỗng, có class env-badge.
    env = by_id["hdr-env"][0]
    assert "env-badge" in _classes(env)
    assert env.children == 0 and "".join(env.text) == ""

    # Req 4.1: 4 radio preset theo thứ tự 7, 30, 90, all; chỉ 30 checked.
    radios = [n for n in nodes
              if n.tag == "input" and (n.attrs.get("type") or "").lower() == "radio"
              and n.attrs.get("name") == "preset"]
    assert [r.attrs.get("value") for r in radios] == ["7", "30", "90", "all"]
    assert [r.attrs.get("value") for r in radios if "checked" in r.attrs] == ["30"]

    # Req 4.2: ô ngày và nút của thanh công cụ.
    assert by_id["f-start"][0].tag == "input" and by_id["f-start"][0].attrs.get("name") == "start"
    assert by_id["f-end"][0].tag == "input" and by_id["f-end"][0].attrs.get("name") == "end"
    assert "".join(by_id["f-apply"][0].text).strip() == "Áp dụng"
    assert "".join(by_id["f-reset"][0].text).strip() == "Đặt lại"
    assert by_id["f-summary"][0].attrs.get("aria-live") == "polite"

    # Req 5.1, 5.2: 3 nút tab đúng nhãn, thứ tự; aria-controls ↔ aria-labelledby.
    assert by_id["tabs"][0].attrs.get("role") == "tablist"
    tabs = [n for n in nodes if n.attrs.get("role") == "tab"]
    assert [("".join(t.text).strip(), t.attrs.get("aria-controls")) for t in tabs] == list(_TABS)
    for t in tabs:
        assert t.tag == "button"
        assert "aria-selected" in t.attrs
        btn_id = t.attrs.get("id")
        assert btn_id and len(by_id.get(btn_id, [])) == 1
        panel = by_id[t.attrs["aria-controls"] or ""][0]
        assert panel.tag == "section" and panel.attrs.get("role") == "tabpanel"
        assert panel.attrs.get("aria-labelledby") == btn_id
