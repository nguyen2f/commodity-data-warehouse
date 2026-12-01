"""Property 13: Append ``.gitignore`` và ``README.md`` là idempotent và giữ nội dung cũ.

**Validates: Requirements 15.3**
"""

from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_ops.hygiene_p5 import GITIGNORE_PATTERN, README_HEADING, append_missing

_BOM = "\ufeff"
_BARE = GITIGNORE_PATTERN.rstrip("/")

# Dòng tương đương mẫu ignore (tính là "đã có") và các biến thể không tương đương.
_GITIGNORE_EQUIVALENTS = frozenset({GITIGNORE_PATTERN, _BARE, "/" + GITIGNORE_PATTERN, "/" + _BARE})
_GITIGNORE_LINE_POOL = (
    GITIGNORE_PATTERN,
    "/" + GITIGNORE_PATTERN,
    "/" + _BARE,
    _BARE,
    "  " + GITIGNORE_PATTERN + " ",
    "# " + GITIGNORE_PATTERN,
    "#" + GITIGNORE_PATTERN,
    GITIGNORE_PATTERN + "*",
    "!" + GITIGNORE_PATTERN,
    GITIGNORE_PATTERN[:-3],
    "analytics/local/",
    "docs/*.md",
    "warehouse/local/",
    "*.pyc",
    "",
)
_README_LINE_POOL = (
    README_HEADING,
    "  " + README_HEADING,
    "# " + README_HEADING.lstrip("# "),
    "### " + README_HEADING.lstrip("# "),
    README_HEADING + " mở rộng",
    "## Vận hành (Phase 4)",
    "## Phase 3",
    "Nội dung tiếng Việt có dấu.",
    "```powershell",
    "",
)


def _line_text(pool: tuple[str, ...]) -> st.SearchStrategy[str]:
    """Văn bản ghép từ dòng mẫu và dòng ngẫu nhiên, LF hoặc CRLF, có/không BOM, có/không xuống dòng cuối."""
    line = st.one_of(st.sampled_from(pool), st.text(st.characters(blacklist_categories=("Cs",)), max_size=20))
    return st.builds(
        lambda bom, lines, nl, trailing: (_BOM if bom else "") + nl.join(lines) + (nl if trailing and lines else ""),
        st.booleans(),
        st.lists(line, max_size=8),
        st.sampled_from(("\n", "\r\n")),
        st.booleans(),
    )


def _any_text(pool: tuple[str, ...]) -> st.SearchStrategy[str]:
    return st.one_of(_line_text(pool), st.text(max_size=200))


def _lines(text: str) -> list[str]:
    body = text[1:] if text.startswith(_BOM) else text
    return [ln.strip() for ln in body.splitlines()]


def _uses_crlf(text: str) -> bool:
    idx = text.find("\n")
    return idx > 0 and text[idx - 1] == "\r"


# Feature: dwh-phase5-operations, Property 13: Append .gitignore và README.md là idempotent và giữ nội dung cũ
@settings(max_examples=100, deadline=None)
@given(gitignore=_any_text(_GITIGNORE_LINE_POOL), readme=_any_text(_README_LINE_POOL))
def test_append_missing_prefix_contains_idempotent(gitignore: str, readme: str) -> None:
    new_g, new_r = append_missing(gitignore, readme)

    # None khi và chỉ khi file đã có mẫu tương đương / đã có heading Phase 5.
    had_pattern = any(ln in _GITIGNORE_EQUIVALENTS for ln in _lines(gitignore))
    had_heading = README_HEADING in _lines(readme)
    assert (new_g is None) == had_pattern
    assert (new_r is None) == had_heading

    # Nội dung cũ (kể cả BOM) là tiền tố; phần append chứa đúng dòng mẫu và heading.
    if new_g is not None:
        assert new_g.startswith(gitignore) and len(new_g) > len(gitignore)
        assert GITIGNORE_PATTERN in _lines(new_g[len(gitignore):])
        assert _BOM not in new_g[len(gitignore):]
    if new_r is not None:
        assert new_r.startswith(readme) and len(new_r) > len(readme)
        assert README_HEADING in _lines(new_r[len(readme):])
        assert _BOM not in new_r[len(readme):]

    # Kết quả hiệu lực chứa dòng ops/local/ (hoặc mẫu tương đương có sẵn) và mục Phase 5.
    final_g = gitignore if new_g is None else new_g
    final_r = readme if new_r is None else new_r
    assert any(ln in _GITIGNORE_EQUIVALENTS for ln in _lines(final_g))
    assert README_HEADING in _lines(final_r)

    # Kiểu xuống dòng CRLF của file cũ được giữ cho phần append.
    for old, new in ((gitignore, new_g), (readme, new_r)):
        if new is not None and _uses_crlf(old):
            assert "\n" not in new[len(old):].replace("\r\n", "")

    # Áp dụng lần nữa không đổi gì.
    assert append_missing(final_g, final_r) == (None, None)
