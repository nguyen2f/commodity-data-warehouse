"""Kiểm tĩnh Dashboard_Script, CSS và import của Dashboard_Generator (dwh-html-dashboard).

Req 1.3, 2.5, 2.6, 3.4, 3.5, 10.2, 10.5, 15.5. Phần DOM của ``dashboard_ui.js`` không chạy được trong
test (PA-HD-14) nên được kiểm bằng quét văn bản; lõi ``dashboard_core.js`` còn được so khác biệt với
Dashboard_Model bằng ``node`` (Property 13).

Chuỗi giống host hay IP được ghép lúc chạy (Req 15.6).
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from dwh_analytics.dashboard_html import ALLOWED_URLS, CORE_JS_NAME, CSS_NAME, UI_JS_NAME
from dwh_analytics.paths import ASSETS_DIR

PACKAGE_DIR = Path(__file__).resolve().parents[2] / "dwh_analytics"
CORE_JS = (ASSETS_DIR / CORE_JS_NAME).read_text(encoding="utf-8")
UI_JS = (ASSETS_DIR / UI_JS_NAME).read_text(encoding="utf-8")
CSS = (ASSETS_DIR / CSS_NAME).read_text(encoding="utf-8")
SCRIPTS = {CORE_JS_NAME: CORE_JS, UI_JS_NAME: UI_JS}
ASSETS = {**SCRIPTS, CSS_NAME: CSS}

#: API cấm của design mục 5 (Req 2.5, 3.5).
FORBIDDEN_JS = (
    "innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function",
    "fetch(", "XMLHttpRequest", "WebSocket", "import(", 'setTimeout("', "setInterval(\"",
    "setAttributeNS", "srcdoc", "javascript:",
)

#: Tên thuộc tính được phép truyền literal cho setAttribute (khớp chú thích đầu ``dashboard_ui.js``).
ALLOWED_ATTRS = frozenset((
    "class", "viewBox", "role", "aria-label", "aria-selected", "aria-sort", "type",
    "x", "y", "x1", "y1", "x2", "y2", "cx", "cy", "r", "width", "height", "points", "transform",
    "stroke-dasharray", "stroke-dashoffset", "text-anchor",
    # dwh-dashboard-ui (PA-UI-14, design mục 5)
    "tabindex", "aria-controls", "aria-pressed", "aria-live", "aria-hidden", "aria-labelledby", "id", "rx",
    "preserveAspectRatio",
))

CORE_FUNCTIONS = (
    "keyToDate", "dateToKey", "resolveRange", "inRange", "overview", "dailySeries", "groupSlices",
    "memberRows", "top10", "scatter", "ohlcRows", "sortRows", "round6", "fmtNumber", "csvNumber",
    "toCsv", "matchesSearch", "compareUtf16",
    # dwh-dashboard-ui: Display_Function (Req 16.1)
    "prevRange", "pctChange", "fmtPercent", "niceTicks", "tickIndices", "closeSeries", "ohlcDirection",
    "shares",
)

_SET_ATTR = re.compile(r"\.setAttribute\s*\(\s*([^,)]*)")
_STRING_LITERAL = re.compile(r'^"([A-Za-z][A-Za-z0-9-]*)"$|^\'([A-Za-z][A-Za-z0-9-]*)\'$')
_URL_TEXT = re.compile(r"https?:|//", re.IGNORECASE)
_IPV4 = re.compile(r"(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?![\d.])")
LOCAL_HOST_NAME = "local" + "host"


# ---------------------------------------------------------------------------
# API cấm, URL ngoài, host
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_no_forbidden_api(name: str) -> None:
    text = SCRIPTS[name]
    found = [tok for tok in FORBIDDEN_JS if tok in text]
    assert found == [], f"{name} dùng API cấm: {found}"


@pytest.mark.parametrize("name", sorted(ASSETS))
def test_no_url_outside_allowed(name: str) -> None:
    text = ASSETS[name]
    for allowed in ALLOWED_URLS:
        text = text.replace(allowed, "")
    assert _URL_TEXT.search(text) is None, f"{name} có URL hoặc '//' ngoài Allowed_URL"


@pytest.mark.parametrize("name", sorted(ASSETS))
def test_no_host_or_ip_literal(name: str) -> None:
    text = ASSETS[name]
    assert LOCAL_HOST_NAME not in text.lower()
    assert _IPV4.search(text) is None


def test_css_has_no_external_resource() -> None:
    low = CSS.lower()
    for tok in ("url(", "@import", "@font-face", "expression("):
        assert tok not in low


# ---------------------------------------------------------------------------
# setAttribute chỉ với tên literal cho phép (Req 3.4)
# ---------------------------------------------------------------------------


def _set_attr_names(text: str) -> list[str]:
    names = []
    for m in _SET_ATTR.finditer(text):
        arg = m.group(1).strip()
        lit = _STRING_LITERAL.match(arg)
        assert lit is not None, f"setAttribute với tên không phải literal: {arg!r}"
        names.append(lit.group(1) or lit.group(2))
    return names


@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_set_attribute_literal_allow_list(name: str) -> None:
    names = _set_attr_names(SCRIPTS[name])
    bad = sorted(set(names) - ALLOWED_ATTRS)
    assert bad == [], f"{name} dùng setAttribute với tên ngoài danh sách cho phép: {bad}"
    for n in names:
        assert not n.lower().startswith("on") and n.lower() not in ("href", "src", "style", "action")


def test_ui_header_lists_allowed_attributes() -> None:
    m = re.search(r"Tên thuộc tính dùng với setAttribute:(.*?)\.\s*\n\s*\*/", UI_JS, re.DOTALL)
    assert m is not None
    listed = {t.strip(" *\n") for t in m.group(1).replace("\n", " ").replace("*", " ").split(",")}
    assert listed == ALLOWED_ATTRS
    assert set(_set_attr_names(UI_JS)) <= listed


# ---------------------------------------------------------------------------
# Lõi không DOM; giao diện dùng DOM chuẩn, SVG, Blob, title (Req 2.6, 10.2, 10.5)
# ---------------------------------------------------------------------------


def test_core_has_no_dom_or_clock() -> None:
    for tok in ("document", "window", "Date.now", "new Date", "performance.", "globalThis"):
        assert tok not in CORE_JS, f"dashboard_core.js không được dùng {tok}"
    assert 'module.exports = DashCore' in CORE_JS
    for fn in CORE_FUNCTIONS:
        assert re.search(rf"\b{fn}\b", CORE_JS), f"DashCore thiếu {fn}"


def test_ui_uses_safe_dom_and_svg() -> None:
    assert re.search(r'SVG_NS\s*=\s*"' + re.escape(ALLOWED_URLS[0]) + '"', UI_JS)
    assert "document.createElementNS(SVG_NS" in UI_JS
    assert 'createElementNS(SVG_NS, "title")' in UI_JS
    assert ".textContent" in UI_JS
    assert "JSON.parse(" in UI_JS
    assert "new Blob(" in UI_JS
    assert "URL.createObjectURL" in UI_JS and "URL.revokeObjectURL" in UI_JS
    assert ".download" in UI_JS
    assert ".style" not in UI_JS
    assert re.search(r"\.on[a-z]+\s*=", UI_JS) is None, "không gán trình xử lý sự kiện kiểu thuộc tính"


@pytest.mark.parametrize("text", ["Không có dữ liệu", "Khoảng ngày không hợp lệ",
                                  "Chưa có kết quả đối soát nguồn", "Xuất CSV"])
def test_ui_fixed_labels(text: str) -> None:
    assert text in UI_JS


# ---------------------------------------------------------------------------
# Dashboard_Generator không import kết nối DB, mạng hay dwh_ops (Req 1.3, 15.5)
# ---------------------------------------------------------------------------

FORBIDDEN_MODULE_PREFIXES = (
    "dwh_ops", "socket", "urllib", "http", "psycopg2", "pgserver", "requests", "ssl", "subprocess",
    "webbrowser", "dwh_discovery", "etl_pipeline", "source_reader", "extractor",
)
ALLOWED_RELATIVE = frozenset(("paths", "kpi_reference", "mockup", "dashboard", "dashboard_data",
                              "dashboard_html", "dashboard_model"))
GENERATOR_FILES = sorted(PACKAGE_DIR.glob("dashboard*.py"))


def test_generator_files_present() -> None:
    names = {p.name for p in GENERATOR_FILES}
    assert {"dashboard.py", "dashboard_data.py", "dashboard_html.py", "dashboard_model.py"} <= names


@pytest.mark.parametrize("path", GENERATOR_FILES, ids=lambda p: p.name)
def test_generator_imports(path: Path) -> None:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                mod = node.module or ""
                assert mod.split(".")[0] in ALLOWED_RELATIVE, f"{path.name}: import tương đối .{mod}"
                continue
            mods = [node.module or ""]
        else:
            continue
        for mod in mods:
            low = mod.lower()
            assert not any(low == p or low.startswith(p + ".") for p in FORBIDDEN_MODULE_PREFIXES), (
                f"{path.name}: import {mod}")
            assert "connection" not in low, f"{path.name}: import {mod}"
