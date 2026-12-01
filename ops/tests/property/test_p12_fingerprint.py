# Feature: dwh-phase5-operations, Property 12: Committable_Fingerprint xác định và nhạy với thay đổi
"""Property test cho ``dwh_ops.fingerprint.fingerprint``.

Với mọi tập (đường dẫn, nội dung) có đường dẫn không trùng, ``fingerprint`` không đổi khi hoán vị
thứ tự đầu vào; đổi khi thay nội dung một file, đổi tên một file, thêm hoặc bớt một file.

**Validates: Requirements 13.3, 12.3**
"""

from __future__ import annotations

import hashlib
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_ops.fingerprint import fingerprint

_SEGMENT = st.text(
    alphabet=st.characters(
        whitelist_categories=("Ll", "Lu", "Nd"),
        whitelist_characters="._- ",
        max_codepoint=0x1EFF,
    ),
    min_size=1,
    max_size=12,
).filter(lambda s: s not in (".", ".."))

_PATH = st.lists(_SEGMENT, min_size=1, max_size=4).map("/".join)
_CONTENT = st.binary(max_size=256)


@st.composite
def entry_sets(draw: Any, min_size: int = 0) -> list[tuple[str, bytes]]:
    paths = draw(st.lists(_PATH, min_size=min_size, max_size=12, unique=True))
    return [(p, draw(_CONTENT)) for p in paths]


def _model(entries: list[tuple[str, bytes]]) -> str:
    """Mô hình tham chiếu: nối toàn bộ các dòng rồi băm một lần."""
    lines = b"".join(
        p.encode("utf-8") + b"\x00" + hashlib.sha256(c).hexdigest().encode("ascii") + b"\n"
        for p, c in sorted(entries, key=lambda e: e[0])
    )
    return hashlib.sha256(lines).hexdigest()


@settings(max_examples=100, deadline=None)
@given(entries=entry_sets(), data=st.data())
def test_fingerprint_deterministic_and_order_independent(entries: list[tuple[str, bytes]], data: Any) -> None:
    fp = fingerprint(entries)
    assert len(fp) == 64 and all(ch in "0123456789abcdef" for ch in fp)
    assert fp == _model(entries)
    shuffled = data.draw(st.permutations(entries))
    assert fingerprint(shuffled) == fp
    assert fingerprint(iter(entries)) == fp


@settings(max_examples=100, deadline=None)
@given(entries=entry_sets(min_size=1), data=st.data())
def test_fingerprint_changes_on_content_change(entries: list[tuple[str, bytes]], data: Any) -> None:
    idx = data.draw(st.integers(min_value=0, max_value=len(entries) - 1))
    path, content = entries[idx]
    new_content = data.draw(_CONTENT.filter(lambda c: c != content))
    mutated = list(entries)
    mutated[idx] = (path, new_content)
    assert fingerprint(mutated) != fingerprint(entries)


@settings(max_examples=100, deadline=None)
@given(entries=entry_sets(min_size=1), data=st.data())
def test_fingerprint_changes_on_rename(entries: list[tuple[str, bytes]], data: Any) -> None:
    idx = data.draw(st.integers(min_value=0, max_value=len(entries) - 1))
    existing = {p for p, _ in entries}
    new_path = data.draw(_PATH.filter(lambda p: p not in existing))
    mutated = list(entries)
    mutated[idx] = (new_path, entries[idx][1])
    assert fingerprint(mutated) != fingerprint(entries)


@settings(max_examples=100, deadline=None)
@given(entries=entry_sets(), data=st.data())
def test_fingerprint_changes_on_add_or_remove(entries: list[tuple[str, bytes]], data: Any) -> None:
    base = fingerprint(entries)
    existing = {p for p, _ in entries}
    new_path = data.draw(_PATH.filter(lambda p: p not in existing))
    added = entries + [(new_path, data.draw(_CONTENT))]
    assert fingerprint(added) != base
    if entries:
        idx = data.draw(st.integers(min_value=0, max_value=len(entries) - 1))
        removed = entries[:idx] + entries[idx + 1 :]
        assert fingerprint(removed) != base
