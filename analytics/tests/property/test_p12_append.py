"""Property 12: Append ``.gitignore`` và ``README.md`` là idempotent và giữ nội dung cũ.

**Validates: Requirements 13.3**
"""

from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_analytics.hygiene_p4 import GITIGNORE_PATTERN, README_HEADING, append_missing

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


# Feature: dwh-phase4-analytics, Property 12: Append .gitignore và README.md là idempotent và giữ nội dung cũ
@settings(max_examples=100, deadline=None)
@given(gitignore=_any_text(_GITIGNORE_LINE_POOL), readme=_any_text(_README_LINE_POOL))
def test_append_missing_prefix_contains_idempotent(gitignore: str, readme: str) -> None:
    new_g, new_r = append_missing(gitignore, readme)

    # None khi và chỉ khi file đã có mẫu (dòng comment không tính) / đã có heading Phase 4.
    had_pattern = any(ln in _GITIGNORE_EQUIVALENTS for ln in _lines(gitignore))
    had_heading = README_HEADING in _lines(readme)
    assert (new_g is None) == had_pattern
    assert (new_r is None) == had_heading

    # Nội dung cũ là tiền tố; phần append chứa đúng dòng mẫu và heading.
    if new_g is not None:
        assert new_g.startswith(gitignore) and len(new_g) > len(gitignore)
        assert GITIGNORE_PATTERN in _lines(new_g)
        assert GITIGNORE_PATTERN in _lines(new_g[len(gitignore):])
    if new_r is not None:
        assert new_r.startswith(readme) and len(new_r) > len(readme)
        assert README_HEADING in _lines(new_r)
        assert README_HEADING in _lines(new_r[len(readme):])

    # Kết quả hiệu lực chứa mẫu ignore và mục Phase 4.
    final_g = gitignore if new_g is None else new_g
    final_r = readme if new_r is None else new_r
    assert any(ln in _GITIGNORE_EQUIVALENTS for ln in _lines(final_g))
    assert README_HEADING in _lines(final_r)

    # Kiểu xuống dòng CRLF của file cũ được giữ cho phần append.
    if "\r\n" in gitignore and new_g is not None and gitignore.find("\n") > 0 and gitignore[gitignore.find("\n") - 1] == "\r":
        appended = new_g[len(gitignore):]
        assert "\n" not in appended.replace("\r\n", "")

    # Áp dụng lần nữa không đổi gì.
    assert append_missing(final_g, final_r) == (None, None)
