"""Ghép Dashboard_HTML: nhúng JSON an toàn, Content-Security-Policy theo băm và Shell cố định.

dwh-html-dashboard, design mục 4 (Req 2, 3). Mọi hàm trừ ``load_assets`` là hàm thuần.

- Shell là hằng số (D1): mọi chữ phụ thuộc dữ liệu do Dashboard_Script đặt bằng ``textContent``; hai
  Dashboard_HTML chỉ khác nhau ở nội dung Data_Block.
- Data_Block là ``<script type="application/json">`` (D2); JSON ghi ``ensure_ascii=False`` rồi thay
  ``<``, ``>``, ``&``, U+2028, U+2029 (và surrogate lẻ) bằng escape ``\\uXXXX``.
- CSP ``default-src 'none'`` với ``script-src``/``style-src`` theo băm ``sha256`` của đúng nội dung
  mỗi khối nội tuyến (D3). Data_Block không thực thi nên không cần băm.
- ``audit_html`` là bộ kiểm tĩnh dùng chung cho test và task chạy thật.

dwh-dashboard-ui, design mục 3 (Req 3, 4, 5): ``_BODY`` là Shell mới gồm skip link tới ``#main``,
header ``.appbar`` (Env_Badge_Slot ``#hdr-env`` rỗng, meta chip ``#hdr-anchor``, ``#hdr-updated``,
``#hdr-generated``), ``#banners``, Filter_Toolbar ``form#filters.toolbar`` (4 radio ``preset``,
``#f-start``, ``#f-end``, ``#f-apply``, ``#f-reset``, ``#f-context``, ``#f-summary``) và ``main#main``
chứa ``nav#tabs`` (3 nút ``#tabbtn-*`` có ``aria-controls``, roving ``tabindex``) cùng 3 panel
``#tab-*`` có ``aria-labelledby``. ``_HEAD``, ``render_dashboard``, ``audit_html`` và CSP không đổi.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from .paths import ASSETS_DIR

__all__ = [
    "ALLOWED_URLS",
    "AUDIT_CODES",
    "Assets",
    "CORE_JS_NAME",
    "CSS_NAME",
    "DATA_BLOCK_ID",
    "UI_JS_NAME",
    "audit_html",
    "csp_value",
    "embed_json",
    "extract_data_block",
    "load_assets",
    "render_dashboard",
    "sha256_source",
    "shell_of",
]

DATA_BLOCK_ID = "dashboard-data"
ALLOWED_URLS: tuple[str, ...] = ("http://www.w3.org/2000/svg",)
CORE_JS_NAME = "dashboard_core.js"
UI_JS_NAME = "dashboard_ui.js"
CSS_NAME = "dashboard.css"

A_HTML_UNBALANCED = "HTML_UNBALANCED"
A_DATA_BLOCK_COUNT = "DATA_BLOCK_COUNT"
A_DATA_BLOCK_RAW_CHAR = "DATA_BLOCK_RAW_CHAR"
A_CSP_MISSING = "CSP_MISSING"
A_CSP_DIRECTIVE = "CSP_DIRECTIVE"
A_CSP_HASH_MISMATCH = "CSP_HASH_MISMATCH"
A_EXTERNAL_REF = "EXTERNAL_REF"
A_EXTERNAL_URL = "EXTERNAL_URL"
AUDIT_CODES: tuple[str, ...] = (
    A_HTML_UNBALANCED,
    A_DATA_BLOCK_COUNT,
    A_DATA_BLOCK_RAW_CHAR,
    A_CSP_MISSING,
    A_CSP_DIRECTIVE,
    A_CSP_HASH_MISMATCH,
    A_EXTERNAL_REF,
    A_EXTERNAL_URL,
)

# Chuỗi không được có trong tài sản nhúng nội tuyến (so không phân biệt hoa thường).
_FORBIDDEN_IN_ASSETS: tuple[str, ...] = ("</script", "</style", "<!--")

# Ký tự phải escape trong Data_Block (D2) và surrogate lẻ (không mã hóa UTF-8 được).
_JSON_ESCAPE = re.compile("[<>&\u2028\u2029\ud800-\udfff]")
_DATA_RAW_CHARS = ("<", ">", "&", "\u2028", "\u2029")

_VOID_ELEMENTS = frozenset(
    ("area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr")
)
_REF_ATTRS = frozenset(("src", "href", "action", "srcset", "formaction", "xlink:href", "poster", "data"))
_JS_TYPES = frozenset(("", "text/javascript", "application/javascript", "module"))
_URL_TEXT = re.compile(r"https?:|//", re.IGNORECASE)
_CSS_URL = re.compile(r"\burl\(\s*['\"]?(?!#|data:)", re.IGNORECASE)
_CSS_IMPORT = re.compile(r"@import\b", re.IGNORECASE)
_SHA256_SOURCE = re.compile(r"^'sha256-[A-Za-z0-9+/]{43}='$")


# ---------------------------------------------------------------------------
# Tài sản
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Assets:
    """Nội dung 3 file tài sản (UTF-8, LF) nhúng nội tuyến."""

    core_js: str
    ui_js: str
    css: str


def _check_asset(name: str, text: str) -> None:
    low = text.lower()
    for bad in _FORBIDDEN_IN_ASSETS:
        if bad in low:
            raise ValueError(f"tài sản {name} chứa chuỗi không được phép nhúng nội tuyến ({bad})")


def _read_asset(assets_dir: Path, name: str) -> str:
    path = Path(assets_dir) / name
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ValueError(f"thiếu hoặc không đọc được tài sản {name} ({type(exc).__name__})") from None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError(f"tài sản {name} không phải UTF-8") from None
    text = text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    _check_asset(name, text)
    return text


def load_assets(assets_dir: Path = ASSETS_DIR) -> Assets:
    """Đọc ``dashboard_core.js``, ``dashboard_ui.js``, ``dashboard.css``; thiếu hoặc vi phạm → ``ValueError``."""
    return Assets(
        core_js=_read_asset(assets_dir, CORE_JS_NAME),
        ui_js=_read_asset(assets_dir, UI_JS_NAME),
        css=_read_asset(assets_dir, CSS_NAME),
    )


# ---------------------------------------------------------------------------
# Data_Block và CSP
# ---------------------------------------------------------------------------

def _escape_char(m: re.Match[str]) -> str:
    return f"\\u{ord(m.group(0)):04x}"


def embed_json(data: Mapping[str, Any]) -> str:
    """JSON của Dashboard_Data an toàn để đặt trong Data_Block (D2). Thuần.

    Số không hữu hạn bị từ chối (``ValueError``); Dashboard_Data hợp lệ chỉ có số hữu hạn (Req 4.5).
    """
    text = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    # Các ký tự này chỉ có thể nằm trong chuỗi JSON, nên escape \\uXXXX giữ nguyên giá trị.
    return _JSON_ESCAPE.sub(_escape_char, text)


def sha256_source(content: str) -> str:
    """Nguồn băm CSP ``'sha256-<base64>'`` của đúng chuỗi ``content`` (UTF-8). Thuần."""
    digest = hashlib.sha256(content.encode("utf-8")).digest()
    return "'sha256-" + base64.b64encode(digest).decode("ascii") + "'"


def _source_list(blocks: Sequence[str]) -> str:
    sources: list[str] = []
    for block in blocks:
        src = sha256_source(block)
        if src not in sources:
            sources.append(src)
    return " ".join(sources) if sources else "'none'"


def csp_value(scripts: Sequence[str], styles: Sequence[str]) -> str:
    """Giá trị Content-Security-Policy cho các khối ``<script>`` thực thi và ``<style>`` nội tuyến (D3). Thuần."""
    return (
        "default-src 'none'; "
        f"script-src {_source_list(scripts)}; "
        f"style-src {_source_list(styles)}; "
        "img-src data:; base-uri 'none'; form-action 'none'"
    )


# ---------------------------------------------------------------------------
# Shell
# ---------------------------------------------------------------------------

_HEAD = (
    "<!DOCTYPE html>\n"
    '<html lang="vi"><head><meta charset="utf-8">\n'
    '<meta http-equiv="Content-Security-Policy" content="{csp}">\n'
    '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
    "<title>Dashboard DWH – Commodity Exchange &amp; CCP</title>\n"
    "<style>"
)

_BODY = (
    "</style></head>\n"
    "<body>\n"
    '<a class="skip-link" href="#main">Bỏ qua tới nội dung</a>\n'
    '<header id="hdr" class="appbar">\n'
    '<div class="brand"><h1>Dashboard DWH</h1><span class="subtitle">Commodity Exchange &amp; CCP</span>'
    '<span id="hdr-env" class="env-badge"></span></div>\n'
    '<ul class="meta" aria-label="Thông tin dữ liệu">\n'
    '<li class="chip"><span class="chip-label">Dữ liệu đến ngày</span> '
    '<span id="hdr-anchor" class="chip-value"></span></li>\n'
    '<li class="chip"><span class="chip-label">Cập nhật lúc</span> '
    '<span id="hdr-updated" class="chip-value"></span></li>\n'
    '<li class="chip"><span class="chip-label">Dashboard sinh lúc</span> '
    '<span id="hdr-generated" class="chip-value"></span></li>\n'
    "</ul></header>\n"
    '<div id="banners" class="banners" role="status"></div>\n'
    '<form id="filters" class="toolbar" aria-label="Bộ lọc">\n'
    '<div class="toolbar-row">\n'
    '<fieldset id="f-preset" class="segmented"><legend class="sr-only">Khoảng ngày</legend>\n'
    '<label class="seg"><input type="radio" name="preset" value="7"><span>7 ngày</span></label>\n'
    '<label class="seg"><input type="radio" name="preset" value="30" checked><span>30 ngày</span></label>\n'
    '<label class="seg"><input type="radio" name="preset" value="90"><span>90 ngày</span></label>\n'
    '<label class="seg"><input type="radio" name="preset" value="all"><span>Tất cả</span></label>\n'
    "</fieldset>\n"
    '<label class="field"><span class="field-label">Từ ngày</span>'
    '<input type="date" id="f-start" name="start"></label>\n'
    '<label class="field"><span class="field-label">Đến ngày</span>'
    '<input type="date" id="f-end" name="end"></label>\n'
    '<button type="button" id="f-apply" class="btn btn-primary">Áp dụng</button>\n'
    '<button type="button" id="f-reset" class="btn btn-ghost">Đặt lại</button>\n'
    "</div>\n"
    '<div id="f-context" class="toolbar-row context"></div>\n'
    '<p id="f-summary" class="summary" aria-live="polite"></p>\n'
    "</form>\n"
    '<main id="main">\n'
    '<nav id="tabs" class="tabs" role="tablist" aria-label="Trang báo cáo">'
    '<button type="button" role="tab" id="tabbtn-overview" aria-controls="tab-overview" '
    'aria-selected="true" tabindex="0">Tổng quan thị trường</button>'
    '<button type="button" role="tab" id="tabbtn-members" aria-controls="tab-members" '
    'aria-selected="false" tabindex="-1">Phân tích thành viên</button>'
    '<button type="button" role="tab" id="tabbtn-contracts" aria-controls="tab-contracts" '
    'aria-selected="false" tabindex="-1">Chi tiết hợp đồng</button>'
    "</nav>\n"
    '<section id="tab-overview" role="tabpanel" aria-labelledby="tabbtn-overview"></section>\n'
    '<section id="tab-members" role="tabpanel" aria-labelledby="tabbtn-members" hidden></section>\n'
    '<section id="tab-contracts" role="tabpanel" aria-labelledby="tabbtn-contracts" hidden></section>\n'
    "</main>\n"
    "<noscript>Cần bật JavaScript để xem dashboard.</noscript>\n"
    f'<script type="application/json" id="{DATA_BLOCK_ID}">'
)

_TAIL_CORE = "</script>\n<script>"
_TAIL_UI = "</script>\n<script>"
_END = "</script>\n</body></html>\n"


def render_dashboard(data: Mapping[str, Any], assets: Assets) -> str:
    """Dashboard_HTML đầy đủ: Shell cố định + Data_Block của ``data``. Thuần khi ``assets`` đã đọc.

    Tài sản chứa ``</script``, ``</style`` hoặc ``<!--`` (không phân biệt hoa thường) → ``ValueError``.
    """
    _check_asset(CORE_JS_NAME, assets.core_js)
    _check_asset(UI_JS_NAME, assets.ui_js)
    _check_asset(CSS_NAME, assets.css)
    csp = csp_value([assets.core_js, assets.ui_js], [assets.css])
    return "".join(
        (
            _HEAD.replace("{csp}", csp),
            assets.css,
            _BODY,
            embed_json(data),
            _TAIL_CORE,
            assets.core_js,
            _TAIL_UI,
            assets.ui_js,
            _END,
        )
    )


# ---------------------------------------------------------------------------
# Phân tích HTML (html.parser)
# ---------------------------------------------------------------------------

@dataclass
class _Block:
    tag: str
    attrs: dict[str, str]
    content_start: int
    content_end: int = -1
    parts: list[str] | None = None

    @property
    def text(self) -> str:
        return "".join(self.parts or ())


class _Scanner(HTMLParser):
    """Thu thập thẻ, thuộc tính, khối ``<script>``/``<style>`` (vị trí ký tự) và lỗi cân bằng thẻ."""

    def __init__(self, source: str) -> None:
        super().__init__(convert_charrefs=True)
        self._source = source
        self._line_starts = [0] + [m.end() for m in re.finditer("\n", source)]
        self.stack: list[str] = []
        self.unbalanced = False
        self.tags: list[tuple[str, dict[str, str]]] = []
        self.blocks: list[_Block] = []
        self._open: _Block | None = None
        self.order: list[str] = []  # "csp", "script", "style" theo thứ tự xuất hiện

    def _offset(self) -> int:
        line, col = self.getpos()
        return self._line_starts[line - 1] + col

    def _attrs(self, attrs: list[tuple[str, str | None]]) -> dict[str, str]:
        out: dict[str, str] = {}
        for k, v in attrs:
            out.setdefault(k.lower(), "" if v is None else v)
        return out

    def _record(self, tag: str, attrs: dict[str, str]) -> None:
        self.tags.append((tag, attrs))
        if tag == "meta" and attrs.get("http-equiv", "").lower() == "content-security-policy":
            self.order.append("csp")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = self._attrs(attrs)
        self._record(tag, a)
        if tag in ("script", "style"):
            self.order.append(tag)
            start_text = self.get_starttag_text() or ""
            self._open = _Block(tag, a, self._offset() + len(start_text), parts=[])
        if tag not in _VOID_ELEMENTS:
            self.stack.append(tag)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = self._attrs(attrs)
        self._record(tag, a)
        if tag in ("script", "style"):
            self.order.append(tag)
            self.blocks.append(_Block(tag, a, -1, -1, []))

    def handle_endtag(self, tag: str) -> None:
        if self._open is not None and tag == self._open.tag:
            self._open.content_end = self._offset()
            self.blocks.append(self._open)
            self._open = None
        if tag in _VOID_ELEMENTS:
            return
        if not self.stack or self.stack[-1] != tag:
            self.unbalanced = True
            if tag in self.stack:
                while self.stack and self.stack.pop() != tag:
                    pass
            return
        self.stack.pop()

    def handle_data(self, data: str) -> None:
        if self._open is not None and self._open.parts is not None:
            self._open.parts.append(data)

    def finish(self) -> _Scanner:
        self.feed(self._source)
        self.close()
        if self._open is not None:  # khối không đóng: vẫn ghi nhận phần đã đọc
            self.unbalanced = True
            self._open.content_end = len(self._source)
            self.blocks.append(self._open)
            self._open = None
        if self.stack:
            self.unbalanced = True
        return self


def _scan(html: str) -> _Scanner:
    return _Scanner(html).finish()


def _is_data_block(b: _Block) -> bool:
    return b.tag == "script" and (
        b.attrs.get("id") == DATA_BLOCK_ID or b.attrs.get("type", "").strip().lower() == "application/json"
    )


def _is_exec_script(b: _Block) -> bool:
    return b.tag == "script" and not _is_data_block(b) and b.attrs.get("type", "").strip().lower() in _JS_TYPES


def extract_data_block(html: str) -> str:
    """Nội dung thô của Data_Block duy nhất; không có hoặc có nhiều hơn một → ``ValueError``. Thuần."""
    blocks = [b for b in _scan(html).blocks if _is_data_block(b)]
    if len(blocks) != 1:
        raise ValueError(f"cần đúng một Data_Block, thấy {len(blocks)}")
    return blocks[0].text


def _blank_ranges(html: str, ranges: Sequence[tuple[int, int]]) -> str:
    out: list[str] = []
    pos = 0
    for start, end in sorted(ranges):
        if start < pos or start < 0:
            continue
        out.append(html[pos:start])
        pos = end
    out.append(html[pos:])
    return "".join(out)


def shell_of(html: str) -> str:
    """``html`` với nội dung mọi Data_Block thay bằng chuỗi rỗng (Shell, Req 3.3). Thuần."""
    ranges = [(b.content_start, b.content_end) for b in _scan(html).blocks
              if _is_data_block(b) and b.content_start >= 0]
    return _blank_ranges(html, ranges)


def _csp_directives(value: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for part in value.split(";"):
        tokens = part.split()
        if tokens:
            out.setdefault(tokens[0].lower(), tokens[1:])
    return out


def _external_ref(value: str) -> bool:
    v = value.strip()
    return v != "" and not v.startswith("#")


def _external_url_in(text: str) -> bool:
    for allowed in ALLOWED_URLS:
        text = text.replace(allowed, "")
    return _URL_TEXT.search(text) is not None


def audit_html(html: str) -> list[str]:
    """Mã vi phạm của Req 2.2–2.4, 3.1, 15.2 theo thứ tự ``AUDIT_CODES``; danh sách rỗng là đạt. Thuần."""
    found: set[str] = set()
    sc = _scan(html)
    if sc.unbalanced:
        found.add(A_HTML_UNBALANCED)

    # Data_Block
    data_blocks = [b for b in sc.blocks if _is_data_block(b)]
    if len(data_blocks) != 1 or not all(
        b.attrs.get("id") == DATA_BLOCK_ID and b.attrs.get("type", "").strip().lower() == "application/json"
        for b in data_blocks
    ):
        found.add(A_DATA_BLOCK_COUNT)
    for b in data_blocks:
        if any(ch in b.text for ch in _DATA_RAW_CHARS):
            found.add(A_DATA_BLOCK_RAW_CHAR)

    # CSP
    csp_tags = [a for t, a in sc.tags
                if t == "meta" and a.get("http-equiv", "").lower() == "content-security-policy"]
    csp_text = csp_tags[0].get("content", "") if len(csp_tags) == 1 else ""
    if len(csp_tags) != 1 or not csp_text.strip():
        found.add(A_CSP_MISSING)
    else:
        d = _csp_directives(csp_text)
        if (
            d.get("default-src") != ["'none'"]
            or d.get("img-src") != ["data:"]
            or not sc.order
            or sc.order[0] != "csp"
            or any(not _SHA256_SOURCE.match(s) for s in d.get("script-src", []) if s != "'none'")
            or any(not _SHA256_SOURCE.match(s) for s in d.get("style-src", []) if s != "'none'")
        ):
            found.add(A_CSP_DIRECTIVE)
        exec_scripts = [b for b in sc.blocks if _is_exec_script(b)]
        styles = [b for b in sc.blocks if b.tag == "style"]
        want_script = {sha256_source(b.text) for b in exec_scripts}
        want_style = {sha256_source(b.text) for b in styles}
        have_script = {s for s in d.get("script-src", []) if s != "'none'"}
        have_style = {s for s in d.get("style-src", []) if s != "'none'"}
        if want_script != have_script or want_style != have_style:
            found.add(A_CSP_HASH_MISMATCH)
    # Khối script không phải JS cũng không phải Data_Block: không được phép
    if any(b.tag == "script" and not _is_data_block(b) and not _is_exec_script(b) for b in sc.blocks):
        found.add(A_CSP_HASH_MISMATCH)

    # Tham chiếu ngoài trong thuộc tính và CSS
    shell = shell_of(html)
    for tag, attrs in sc.tags:
        for name, value in attrs.items():
            if name in _REF_ATTRS and _external_ref(value):
                found.add(A_EXTERNAL_REF)
    if _CSS_URL.search(shell) or _CSS_IMPORT.search(shell):
        found.add(A_EXTERNAL_REF)

    # URL trong Shell (giá trị CSP chứa base64 có thể có "//" nên được bỏ qua khi quét)
    shell_text = shell
    for a in csp_tags:
        content = a.get("content", "")
        if content:
            shell_text = shell_text.replace(content, "")
    if _external_url_in(shell_text):
        found.add(A_EXTERNAL_URL)

    return [c for c in AUDIT_CODES if c in found]
