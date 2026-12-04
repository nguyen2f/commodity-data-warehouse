"""Trình gọi Python của UI_Smoke_Harness (dwh-dashboard-ui, design mục 6).

- ``shell_tree(html)``: cây phần tử JSON của ``body`` trong Dashboard_HTML (định dạng của
  ``dom_stub.serialize``), dựng bằng ``html.parser``. Nội dung ``<script>`` thực thi và ``<style>`` bị bỏ
  (phần tử ``script`` vẫn còn, không con); Data_Block giữ văn bản JSON nguyên dạng.
- ``run_smoke(html, actions)``: chạy ``node ui_smoke_harness.js <dashboard_core.js> <dashboard_ui.js>``
  đúng một lần (timeout 60 s) với cây của ``html``; trả ``{"error", "snapshots", "downloads"}``.
  Hai asset được đọc từ ``ASSETS_DIR`` (cùng bản đã nhúng khi Dashboard_HTML vừa được sinh).
- ``node_or_skip()``: đường dẫn ``node`` hoặc ``pytest.skip("node không có trên PATH")``.
- ``STANDARD_ACTIONS``: chuỗi thao tác chuẩn của Property 10/11.
- Hàm duyệt cây: ``iter_elements``, ``find_by_id``, ``find_all``, ``text_of``, ``has_class``, ``classes``.

Không đọc DB, không mở mạng; chỉ gọi ``node`` có sẵn trên PATH.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Iterator
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest

from dwh_analytics.dashboard_html import CORE_JS_NAME, DATA_BLOCK_ID, UI_JS_NAME
from dwh_analytics.paths import ASSETS_DIR

__all__ = [
    "HARNESS",
    "STANDARD_ACTIONS",
    "TIMEOUT_S",
    "classes",
    "find_all",
    "find_by_id",
    "has_class",
    "iter_elements",
    "node_or_skip",
    "run_smoke",
    "shell_tree",
    "text_of",
]

HARNESS = Path(__file__).resolve().parent / "ui_smoke_harness.js"
CORE_JS = ASSETS_DIR / CORE_JS_NAME
UI_JS = ASSETS_DIR / UI_JS_NAME
TIMEOUT_S = 60

Tree = dict[str, Any]

# ---------------------------------------------------------------------------
# Cây phần tử của Shell
# ---------------------------------------------------------------------------

_VOID = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr",
})


def _element(tag: str, attrs: list[tuple[str, str | None]], ns: str) -> Tree:
    out: dict[str, str] = {}
    for k, v in attrs:
        out.setdefault(k, "" if v is None else v)
    return {"tag": tag, "ns": ns, "attrs": out, "children": [], "text": None}


class _TreeBuilder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.body: Tree | None = None
        self.stack: list[Tree] = []
        self._skip = 0  # đang ở trong <script> thực thi hoặc <style>

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "body" and self.body is None:
            self.body = _element(tag, attrs, "html")
            self.stack = [self.body]
            return
        if not self.stack:
            return
        parent = self.stack[-1]
        ns = "svg" if tag == "svg" or parent["ns"] == "svg" else "html"
        node = _element(tag, attrs, ns)
        parent["children"].append(node)
        if tag in ("script", "style"):
            data_block = tag == "script" and node["attrs"].get("id") == DATA_BLOCK_ID
            if not data_block:
                self._skip += 1
        if tag not in _VOID:
            self.stack.append(node)

    def handle_endtag(self, tag: str) -> None:
        if tag == "body":
            self.stack = []
            return
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i]["tag"] == tag:
                for node in self.stack[i:]:
                    if node["tag"] in ("script", "style") and node["attrs"].get("id") != DATA_BLOCK_ID:
                        self._skip -= 1
                del self.stack[i:]
                return

    def handle_data(self, data: str) -> None:
        if not self.stack or self._skip or not data:
            return
        kids = self.stack[-1]["children"]
        if kids and "tag" not in kids[-1]:
            kids[-1]["text"] += data  # nút văn bản liền kề gộp làm một, như trình duyệt
        else:
            kids.append({"text": data})


def _fill_text(node: Tree) -> None:
    kids = node.get("children")
    if kids is None:
        return
    for c in kids:
        _fill_text(c)
    if all("tag" not in c for c in kids):
        node["text"] = "".join(c["text"] for c in kids)


def shell_tree(html: str) -> Tree:
    """Cây JSON của phần tử ``body`` trong ``html`` (định dạng của ``dom_stub.serialize``, không có ``props``)."""
    b = _TreeBuilder()
    b.feed(html)
    b.close()
    if b.body is None:
        raise ValueError("Dashboard_HTML không có <body>")
    _fill_text(b.body)
    return b.body


# ---------------------------------------------------------------------------
# Gọi harness
# ---------------------------------------------------------------------------


def node_or_skip() -> str:
    """Đường dẫn ``node`` trên PATH; không có thì skip test với lý do cố định (Req 17.6)."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node không có trên PATH")
    return node


def run_smoke(html: str, actions: list[dict[str, Any]] | tuple[dict[str, Any], ...], *, node: str | None = None,
              timeout: float = TIMEOUT_S) -> dict[str, Any]:
    """Chạy UI_Smoke_Harness một lần trên ``html`` với ``actions``; trả JSON kết quả của harness.

    Quá ``timeout`` giây: test thất bại (tiến trình bị kết thúc). Harness thoát mã khác 0 hoặc stdout không
    phải JSON: ``AssertionError`` kèm đuôi stderr.
    """
    exe = node if node is not None else node_or_skip()
    payload = json.dumps({"tree": shell_tree(html), "actions": list(actions)}, ensure_ascii=True)
    try:
        proc = subprocess.run(
            [exe, str(HARNESS), str(CORE_JS), str(UI_JS)],
            input=payload.encode("ascii"),
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        pytest.fail(f"UI_Smoke_Harness quá {timeout:g} s; tiến trình đã bị kết thúc")
    err = proc.stderr.decode("utf-8", "replace")
    if proc.returncode != 0:
        raise AssertionError(f"UI_Smoke_Harness thoát mã {proc.returncode}: {err[-2000:]}")
    try:
        result = json.loads(proc.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AssertionError(f"UI_Smoke_Harness trả kết quả không phải JSON: {exc}; {err[-2000:]}") from exc
    return result


def _ctx(tag: str, nth: int = 0, **kw: Any) -> dict[str, Any]:
    return {"within": "f-context", "tag": tag, "nth": nth, **kw}


#: Thao tác chuẩn (design mục 6): mở 3 tab, preset 7, preset all, khoảng sai, khoảng hợp lệ, gõ tìm + flush
#: (tab Thành viên), chọn hợp đồng chỉ số 0 nếu có (tab Hợp đồng), bấm tiêu đề cột đầu của bảng đầu tiên hai
#: lần, bấm "Xuất CSV" đầu tiên, rồi "Đặt lại". Đích có thể không tồn tại (dữ liệu rỗng) mang ``optional``.
STANDARD_ACTIONS: tuple[dict[str, Any], ...] = (
    {"do": "click", "target": {"id": "tabbtn-members"}},
    {"do": "click", "target": {"id": "tabbtn-contracts"}},
    {"do": "click", "target": {"id": "tabbtn-overview"}},
    {"do": "click", "target": {"name": "preset", "value": "7"}},
    {"do": "click", "target": {"name": "preset", "value": "all"}},
    {"do": "change", "target": {"id": "f-start"}, "value": "2024-12-31"},
    {"do": "change", "target": {"id": "f-end"}, "value": "2024-01-01"},
    {"do": "click", "target": {"id": "f-apply"}},
    {"do": "change", "target": {"id": "f-start"}, "value": "1900-01-01"},
    {"do": "change", "target": {"id": "f-end"}, "value": "2100-12-31"},
    {"do": "click", "target": {"id": "f-apply"}},
    {"do": "click", "target": {"id": "tabbtn-members"}},
    {"do": "input", "target": _ctx("input"), "value": "a"},
    {"do": "flush"},
    {"do": "click", "target": {"id": "tabbtn-contracts"}},
    {"do": "change", "target": _ctx("select"), "value": "0", "optional": True},
    {"do": "click", "target": {"within": "tab-contracts", "tag": "button", "cls": "sort", "nth": 0}, "optional": True},
    {"do": "click", "target": {"within": "tab-contracts", "tag": "button", "cls": "sort", "nth": 0}, "optional": True},
    {"do": "click", "target": {"within": "tab-contracts", "tag": "button", "text": "Xuất CSV", "nth": 0},
     "optional": True},
    {"do": "click", "target": {"id": "f-reset"}},
)

# ---------------------------------------------------------------------------
# Duyệt cây
# ---------------------------------------------------------------------------


def iter_elements(tree: Tree) -> Iterator[Tree]:
    """Mọi phần tử của ``tree`` (gồm gốc) theo thứ tự tiền tự; bỏ nút văn bản."""
    stack = [tree]
    while stack:
        node = stack.pop()
        if "tag" not in node:
            continue
        yield node
        stack.extend(reversed(node.get("children", [])))


def classes(node: Tree) -> list[str]:
    return node.get("attrs", {}).get("class", "").split()


def has_class(node: Tree, cls: str) -> bool:
    return cls in classes(node)


def text_of(node: Tree) -> str:
    """``textContent`` của nút (nối mọi nút văn bản hậu duệ)."""
    if "tag" not in node:
        return node.get("text", "")
    return "".join(text_of(c) for c in node.get("children", []))


def find_by_id(tree: Tree, id_: str) -> Tree | None:
    for node in iter_elements(tree):
        if node.get("attrs", {}).get("id") == id_:
            return node
    return None


def find_all(tree: Tree, tag: str | None = None, cls: str | None = None, **attrs: str) -> list[Tree]:
    """Phần tử khớp ``tag``, class ``cls`` và từng thuộc tính ``attrs`` (tên có ``_`` đổi thành ``-``)."""
    want = {k.replace("_", "-"): v for k, v in attrs.items()}
    out = []
    for node in iter_elements(tree):
        if tag is not None and node["tag"] != tag:
            continue
        if cls is not None and not has_class(node, cls):
            continue
        a = node.get("attrs", {})
        if all(a.get(k) == v for k, v in want.items()):
            out.append(node)
    return out
