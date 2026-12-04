"""Kiểm tĩnh giao diện mới (dwh-dashboard-ui): Design_Token, tương phản WCAG, CSS, Asset_Budget.

Req 1.7, 1.8, 1.10, 2.1–2.8, 4.3, 12.1, 12.2, 13.2, 14.2, 14.4, 15.1, 16.1, 17.1, 17.2.
Bảng màu và bảng tương phản chép từ design mục 1; test đọc token trong Dashboard_CSS rồi tính tỷ lệ.
Các kiểm tra API cấm và ``setAttribute`` chung nằm ở ``test_dashboard_static.py``.
"""

from __future__ import annotations

import re

import pytest

from dwh_analytics import dashboard_model
from dwh_analytics.dashboard_html import CORE_JS_NAME, CSS_NAME, UI_JS_NAME
from dwh_analytics.paths import ASSETS_DIR

CSS = (ASSETS_DIR / CSS_NAME).read_text(encoding="utf-8")
CORE_JS = (ASSETS_DIR / CORE_JS_NAME).read_text(encoding="utf-8")
UI_JS = (ASSETS_DIR / UI_JS_NAME).read_text(encoding="utf-8")

# ---------------------------------------------------------------------------
# Bảng của design mục 1
# ---------------------------------------------------------------------------

#: token → (sáng, tối)
PALETTE: dict[str, tuple[str, str]] = {
    "bg": ("#f4f6f9", "#0f141b"),
    "surface": ("#ffffff", "#171e27"),
    "surface-2": ("#f1f4f8", "#1e2732"),
    "border": ("#dde3ea", "#2c3846"),
    "grid": ("#e7ebf0", "#253041"),
    "text": ("#1b2430", "#e6ebf1"),
    "muted": ("#5a6676", "#9aa7b6"),
    "accent": ("#1f5fbf", "#6ea8ff"),
    "accent-soft": ("#e8f0fc", "#1a2740"),
    "on-accent": ("#ffffff", "#0f141b"),
    "buy": ("#1a6e46", "#4cc38a"),
    "sell": ("#b83232", "#f07a7a"),
    "info": ("#1f5fbf", "#6ea8ff"),
    "info-soft": ("#e8f0fc", "#1a2740"),
    "warn": ("#8a5a00", "#f2b84b"),
    "warn-soft": ("#fff5e0", "#2a2414"),
    "error": ("#b42318", "#ff8a80"),
    "error-soft": ("#fdecea", "#2d1a1a"),
    "focus": ("#1f5fbf", "#6ea8ff"),
    "env-dev": ("#1a6e46", "#4cc38a"),
    "env-stg": ("#8a5a00", "#f2b84b"),
    "env-uat": ("#b83232", "#f07a7a"),
    "env-other": ("#5a6676", "#9aa7b6"),
    "c0": ("#1f5fbf", "#6ea8ff"),
    "c1": ("#1a7f5a", "#4cc38a"),
    "c2": ("#b45309", "#f2b84b"),
    "c3": ("#b83280", "#f472b6"),
    "c4": ("#6b46c1", "#a78bfa"),
    "c5": ("#0e7490", "#22d3ee"),
    "c6": ("#8d5a2b", "#d6a36b"),
    "c7": ("#4b5563", "#9aa7b6"),
}

TEXT_PAIRS = (
    ("text", "surface"), ("text", "bg"), ("text", "surface-2"), ("muted", "surface"),
    ("muted", "surface-2"), ("muted", "bg"), ("accent", "surface"), ("on-accent", "accent"),
    ("buy", "surface"), ("sell", "surface"), ("info", "info-soft"), ("text", "info-soft"),
    ("warn", "warn-soft"), ("text", "warn-soft"), ("error", "error-soft"), ("text", "error-soft"),
    ("on-accent", "env-dev"), ("on-accent", "env-stg"), ("on-accent", "env-uat"), ("on-accent", "env-other"),
)
GRAPHIC_PAIRS = (
    ("accent", "surface"), ("buy", "surface"), ("sell", "surface"), ("focus", "surface"), ("focus", "bg"),
    *((f"c{i}", "surface") for i in range(8)),
)

FONT_STACK = 'system-ui, "Segoe UI", Roboto, "Helvetica Neue", Arial, "Noto Sans", sans-serif'

#: Allowed_Attribute của design mục 5 (32 tên).
DESIGN_ATTRS = frozenset((
    "class", "viewBox", "role", "aria-label", "aria-selected", "aria-sort", "type", "x", "y", "x1", "y1",
    "x2", "y2", "cx", "cy", "r", "width", "height", "points", "transform", "stroke-dasharray",
    "stroke-dashoffset", "text-anchor", "tabindex", "aria-controls", "aria-pressed", "aria-live",
    "aria-hidden", "aria-labelledby", "id", "rx", "preserveAspectRatio",
))

DISPLAY_FUNCTIONS = {
    "prevRange": "prev_range", "pctChange": "pct_change", "fmtPercent": "fmt_percent",
    "niceTicks": "nice_ticks", "tickIndices": "tick_indices", "closeSeries": "close_series",
    "ohlcDirection": "ohlc_direction", "shares": "shares",
}

ASSET_BUDGET = 150_000

# ---------------------------------------------------------------------------
# Đọc CSS
# ---------------------------------------------------------------------------

_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)
_TOKEN = re.compile(r"--([a-z0-9-]+):\s*(#[0-9a-fA-F]{6})\s*;")
_LEAF = re.compile(r"([^{}]*)\{([^{}]*)\}")
_HEX = re.compile(r"#[0-9a-fA-F]{3,8}\b")
_COLOR_FN = re.compile(r"\b(?:rgba?|hsla?|hwb|lab|lch|oklab|oklch|color)\(", re.IGNORECASE)
_ALLOWED_COLOR_VALUE = re.compile(
    r"(?:var\(--[a-z0-9-]+\)|transparent|inherit|none|currentColor)(?:\s*!important)?")

CSS_NC = _COMMENT.sub("", CSS)


def _leaf_rules() -> list[tuple[str, list[tuple[str, str]]]]:
    """Mọi khối lá ``prelude { decl; ... }`` (khối trong @media cũng là lá)."""
    rules = []
    for m in _LEAF.finditer(CSS_NC):
        decls = []
        for part in m.group(2).split(";"):
            if ":" in part:
                prop, value = part.split(":", 1)
                decls.append((prop.strip().lower(), value.strip()))
        rules.append((m.group(1).strip(), decls))
    return rules


LEAF_RULES = _leaf_rules()


def _light_root() -> str:
    m = re.match(r"\s*:root\s*\{([^{}]*)\}", CSS_NC)
    assert m is not None, "Dashboard_CSS phải mở đầu bằng khối :root sáng"
    return m.group(1)


def _dark_root() -> str:
    m = re.search(r"@media\s*\(prefers-color-scheme:\s*dark\)\s*\{\s*:root\s*\{([^{}]*)\}\s*\}", CSS_NC)
    assert m is not None, "thiếu @media (prefers-color-scheme: dark) { :root { … } }"
    return m.group(1)


def _tokens(body: str) -> dict[str, str]:
    found = _TOKEN.findall(body)
    names = [n for n, _ in found]
    assert len(names) == len(set(names)), "token màu khai báo trùng trong một khối"
    return {n: v.lower() for n, v in found}


LIGHT = _tokens(_light_root())
DARK = _tokens(_dark_root())


def _luminance(hex_color: str) -> float:
    def ch(i: int) -> float:
        c = int(hex_color[i:i + 2], 16) / 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    return 0.2126 * ch(1) + 0.7152 * ch(3) + 0.0722 * ch(5)


def contrast(fg: str, bg: str) -> float:
    a, b = sorted((_luminance(fg), _luminance(bg)), reverse=True)
    return (a + 0.05) / (b + 0.05)


# ---------------------------------------------------------------------------
# Design_Token và tương phản (Req 2.1, 2.3–2.6, 17.2)
# ---------------------------------------------------------------------------


def test_wcag_formula_reference_values() -> None:
    assert contrast("#000000", "#ffffff") == pytest.approx(21.0)
    assert contrast("#777777", "#777777") == pytest.approx(1.0)


@pytest.mark.parametrize("mode", ["light", "dark"])
def test_color_tokens_match_design(mode: str) -> None:
    tokens = LIGHT if mode == "light" else DARK
    idx = 0 if mode == "light" else 1
    assert tokens == {k: v[idx] for k, v in PALETTE.items()}


def test_every_color_token_defined_in_both_modes() -> None:
    assert set(LIGHT) == set(DARK)
    assert set(LIGHT) >= set(PALETTE)


@pytest.mark.parametrize("mode", ["light", "dark"])
@pytest.mark.parametrize("pair", TEXT_PAIRS, ids=lambda p: f"{p[0]}/{p[1]}")
def test_text_contrast_at_least_4_5(mode: str, pair: tuple[str, str]) -> None:
    tokens = LIGHT if mode == "light" else DARK
    ratio = contrast(tokens[pair[0]], tokens[pair[1]])
    assert ratio >= 4.5, f"{mode} {pair[0]}/{pair[1]} = {ratio:.2f}"


@pytest.mark.parametrize("mode", ["light", "dark"])
@pytest.mark.parametrize("pair", GRAPHIC_PAIRS, ids=lambda p: f"{p[0]}/{p[1]}")
def test_graphic_contrast_at_least_3(mode: str, pair: tuple[str, str]) -> None:
    tokens = LIGHT if mode == "light" else DARK
    ratio = contrast(tokens[pair[0]], tokens[pair[1]])
    assert ratio >= 3.0, f"{mode} {pair[0]}/{pair[1]} = {ratio:.2f}"


@pytest.mark.parametrize("body", [_light_root(), _dark_root()], ids=["light", "dark"])
def test_single_accent_and_semantic_tokens(body: str) -> None:
    assert len(re.findall(r"--accent:", body)) == 1
    for name in ("buy", "sell", "warn", "error", "info"):
        assert re.search(rf"--{name}:\s*#[0-9a-fA-F]{{6}}\s*;", body), f"thiếu --{name}"


def test_no_color_literal_outside_root() -> None:
    bad = []
    for prelude, decls in LEAF_RULES:
        if prelude == ":root":
            continue
        for prop, value in decls:
            if _HEX.search(value) or _COLOR_FN.search(value):
                bad.append(f"{prelude} {{ {prop}: {value} }}")
    assert bad == [], f"màu literal ngoài :root: {bad}"


def test_color_properties_use_tokens() -> None:
    bad = []
    for prelude, decls in LEAF_RULES:
        if prelude == ":root":
            continue
        for prop, value in decls:
            if prop in ("color", "background", "fill", "stroke") or prop.endswith("-color"):
                if not _ALLOWED_COLOR_VALUE.fullmatch(value):
                    bad.append(f"{prelude} {{ {prop}: {value} }}")
    assert bad == [], f"thuộc tính màu không dùng var(--…): {bad}"


# ---------------------------------------------------------------------------
# Font, khối bắt buộc, chuyển động (Req 2.2, 2.7, 2.8, 4.3, 12.1, 12.2, 13.2, 14.2, 14.4, 15.1)
# ---------------------------------------------------------------------------


def test_font_stack_and_tabular_nums() -> None:
    assert f"--font: {FONT_STACK};" in _light_root()
    assert re.search(r"body\s*\{[^}]*font-family:\s*var\(--font\)", CSS_NC)
    tabular = [p for p, d in LEAF_RULES if ("font-variant-numeric", "tabular-nums") in d]
    for sel in (".kpi-value", ".tick", "td.num"):
        assert any(sel in p for p in tabular), f"{sel} thiếu tabular-nums"


@pytest.mark.parametrize("needle", [
    "@media (prefers-color-scheme: dark)",
    "@media (prefers-reduced-motion: reduce)",
    "@media print",
    "@media (max-width: 1280px)",
    "@media (max-width: 1100px)",
    "@media (max-width: 900px)",
    "position: sticky",
    r'content: "\2139"',
    r'content: "\26A0"',
    r'content: "\26D4"',
])
def test_required_css_blocks(needle: str) -> None:
    assert needle in CSS_NC


def test_required_css_rules() -> None:
    assert re.search(r"\.env-badge:empty\s*\{\s*display:\s*none;\s*\}", CSS_NC)
    assert re.search(r"(?m)^\.is-hidden\s*\{\s*display:\s*none;\s*\}", CSS_NC)
    assert re.search(r"(?m)^:focus-visible\s*\{\s*outline:\s*2px solid var\(--focus\);", CSS_NC)
    assert re.search(r"\.toolbar\s*\{[^}]*position:\s*sticky;", CSS_NC)
    assert re.search(r"svg\.chart\s*\{[^}]*width:\s*100%;", CSS_NC)


@pytest.mark.parametrize("token", ["//", "url(", "@import", "@font-face", "@keyframes", "expression(",
                                   "</style", "<!--", "http"])
def test_css_forbidden_tokens(token: str) -> None:
    assert token not in CSS.lower()


def test_transitions_use_dur_within_150ms() -> None:
    m = re.search(r"--dur:\s*(\d+)ms;", _light_root())
    assert m is not None and int(m.group(1)) <= 150
    reduce = re.search(r"@media \(prefers-reduced-motion: reduce\)\s*\{(.*?)\n\}", CSS_NC, re.DOTALL)
    assert reduce is not None
    assert re.search(r"--dur:\s*0m?s;", reduce.group(1))
    assert re.search(r"transition:\s*none", reduce.group(1))
    found = 0
    for prelude, decls in LEAF_RULES:
        for prop, value in decls:
            if prop not in ("transition", "transition-duration"):
                continue
            if re.fullmatch(r"none(?:\s*!important)?", value):
                continue
            found += 1
            for part in value.split(","):
                assert "var(--dur)" in part, f"{prelude}: transition không dùng var(--dur): {value}"
                assert re.search(r"\d+(?:\.\d+)?m?s\b", part) is None, f"{prelude}: thời lượng literal {value}"
    assert found > 0


# ---------------------------------------------------------------------------
# Asset_Budget, Display_Function, Allowed_Attribute (Req 1.6, 1.10, 8.2, 16.1)
# ---------------------------------------------------------------------------


def test_asset_budget() -> None:
    total = sum(len(t.encode("utf-8")) for t in (CORE_JS, UI_JS, CSS))
    assert total <= ASSET_BUDGET, f"Asset_Budget {total} > {ASSET_BUDGET}"


@pytest.mark.parametrize("js_name", sorted(DISPLAY_FUNCTIONS))
def test_display_function_in_core(js_name: str) -> None:
    assert re.search(rf"\bfunction {js_name}\(", CORE_JS), f"dashboard_core.js thiếu {js_name}"
    assert re.search(rf"\b{js_name}:\s*{js_name}\b", CORE_JS), f"DashCore không xuất {js_name}"


@pytest.mark.parametrize("py_name", sorted(DISPLAY_FUNCTIONS.values()))
def test_display_function_in_model(py_name: str) -> None:
    assert py_name in dashboard_model.__all__
    assert callable(getattr(dashboard_model, py_name))


def test_ui_header_lists_design_attributes() -> None:
    m = re.search(r"Tên thuộc tính dùng với setAttribute:(.*?)\.\s*\n\s*\*/", UI_JS, re.DOTALL)
    assert m is not None
    listed = {t.strip(" *\n") for t in m.group(1).replace("\n", " ").replace("*", " ").split(",")}
    assert listed == DESIGN_ATTRS


def test_donut_share_drops_plus_sign_kpi_keeps_it() -> None:
    m = re.search(r"function sharePercent\(x\)\s*\{(.*?)\n  \}", UI_JS, re.DOTALL)
    assert m is not None, "thiếu sharePercent"
    assert "Core.fmtPercent(x)" in m.group(1) and '"+"' in m.group(1)
    donut = re.search(r"function donutChart\(.*?\n  \}", UI_JS, re.DOTALL)
    assert donut is not None
    assert "sharePercent(pct[i])" in donut.group(0) and "Core.fmtPercent" not in donut.group(0)
    assert "TXT_VS_PREV + Core.fmtPercent(p)" in UI_JS
