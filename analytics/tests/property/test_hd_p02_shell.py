"""Property 2: Shell cố định, offline và khớp CSP.

**Validates: Requirements 3.3, 2.2, 2.3, 2.4**

Băm CSP được tính lại độc lập bằng ``hashlib``/``base64`` trên nội dung khối do một ``HTMLParser``
riêng của test thu thập (không dùng ``sha256_source`` hay bộ quét của ``dashboard_html``).
"""
from __future__ import annotations

import base64
import hashlib
import re
from html.parser import HTMLParser
from typing import Any

import pytest
from hypothesis import given, settings

from dwh_analytics.dashboard_html import ALLOWED_URLS, Assets, audit_html, load_assets, render_dashboard, shell_of
from tests.property.strategies_hd import dashboard_data, hostile_text

_REF_ATTRS = ("src", "href", "action")
_URL_PATTERN = re.compile(r"https?:|//", re.IGNORECASE)
_CSS_URL = re.compile(r"url\(", re.IGNORECASE)


class _Collector(HTMLParser):
    """Thu thập thẻ (tên, thuộc tính) và nội dung thô của mỗi khối ``<script>``/``<style>``."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: list[tuple[str, dict[str, str]]] = []
        self.blocks: list[tuple[str, dict[str, str], str]] = []
        self._open: tuple[str, dict[str, str], list[str]] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k.lower(): ("" if v is None else v) for k, v in attrs}
        self.tags.append((tag, a))
        if tag in ("script", "style"):
            self._open = (tag, a, [])

    def handle_data(self, data: str) -> None:
        if self._open is not None:
            self._open[2].append(data)

    def handle_endtag(self, tag: str) -> None:
        if self._open is not None and tag == self._open[0]:
            self.blocks.append((self._open[0], self._open[1], "".join(self._open[2])))
            self._open = None


def _collect(html: str) -> _Collector:
    c = _Collector()
    c.feed(html)
    c.close()
    return c


def _sha(text: str) -> str:
    return "'sha256-" + base64.b64encode(hashlib.sha256(text.encode("utf-8")).digest()).decode("ascii") + "'"


def _directives(value: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for part in value.split(";"):
        tokens = part.split()
        if tokens:
            out[tokens[0].lower()] = tokens[1:]
    return out


def _allowed_spans(text: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for url in ALLOWED_URLS:
        start = text.find(url)
        while start >= 0:
            spans.append((start, start + len(url)))
            start = text.find(url, start + 1)
    return spans


@pytest.fixture(scope="module")
def assets() -> Assets:
    return load_assets()


# Feature: dwh-html-dashboard, Property 2: Shell cố định, offline và khớp CSP
@settings(max_examples=100, deadline=None)
@given(a=dashboard_data(text=hostile_text()), b=dashboard_data(text=hostile_text()))
def test_shell_fixed_offline_and_csp(assets: Assets, a: dict[str, Any], b: dict[str, Any]) -> None:
    html_a = render_dashboard(a, assets)
    html_b = render_dashboard(b, assets)

    # Shell giống nhau từng byte, không phụ thuộc dữ liệu.
    shell = shell_of(html_a)
    assert shell.encode("utf-8") == shell_of(html_b).encode("utf-8")

    for html in (html_a, html_b):
        assert audit_html(html) == []

    parsed = _collect(shell)

    # Đúng một meta CSP với default-src 'none' và img-src data:.
    csp_tags = [attrs for tag, attrs in parsed.tags
                if tag == "meta" and attrs.get("http-equiv", "").lower() == "content-security-policy"]
    assert len(csp_tags) == 1
    csp = csp_tags[0].get("content", "")
    d = _directives(csp)
    assert d.get("default-src") == ["'none'"]
    assert d.get("img-src") == ["data:"]

    # Băm sha256 của mỗi khối thực thi và style khớp CSP, không thừa.
    exec_scripts = [text for tag, attrs, text in parsed.blocks
                    if tag == "script" and attrs.get("type", "").lower() != "application/json"]
    styles = [text for tag, _attrs, text in parsed.blocks if tag == "style"]
    assert len(exec_scripts) == 2 and len(styles) == 1
    assert exec_scripts == [assets.core_js, assets.ui_js]
    assert styles == [assets.css]
    assert set(d.get("script-src", [])) == {_sha(t) for t in exec_scripts}
    assert set(d.get("style-src", [])) == {_sha(t) for t in styles}

    # Không có tham chiếu tài nguyên ngoài.
    for _tag, attrs in parsed.tags:
        for name in _REF_ATTRS:
            value = attrs.get(name)
            assert value is None or value.strip() == "" or value.strip().startswith("#")
    assert _CSS_URL.search(shell) is None

    # Mọi http:, https:, // trong Shell (ngoài giá trị CSP chứa base64) thuộc một Allowed_URL.
    text = shell.replace(csp, "")
    spans = _allowed_spans(text)
    for m in _URL_PATTERN.finditer(text):
        assert any(s <= m.start() and m.end() <= e for s, e in spans), text[max(0, m.start() - 20):m.end() + 20]
