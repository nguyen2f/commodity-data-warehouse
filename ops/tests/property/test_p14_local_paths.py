"""Property 14: Phát hiện đường dẫn tuyệt đối của máy.

**Validates: Requirements 15.1**

Mọi chuỗi giống đường dẫn được ghép lúc chạy (gạch chéo ngược qua ``chr(92)``, ký tự ổ đĩa qua
``chr``) để chính file này sạch dưới hygiene Phase 5.
"""

# Feature: dwh-phase5-operations, Property 14: Phát hiện đường dẫn tuyệt đối của máy

from __future__ import annotations

import re

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_ops.hygiene_p5 import find_local_paths

BS = chr(92)
SLASH = "/"
COLON = chr(58)
HOME_SEG = SLASH + "ho" + "me" + SLASH
USERS_SEG = BS + "Us" + "ers" + BS

_NAME_CHARS = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
_names = st.text(alphabet=_NAME_CHARS, min_size=1, max_size=10).filter(lambda s: s[0].isalpha())

# Văn bản sạch: chữ, số, khoảng trắng, dấu câu, có cả ':', '/' và một gạch chéo ngược đơn lẻ;
# loại mọi dòng có dạng ổ đĩa + ':' + gạch chéo, hai gạch chéo ngược liền nhau, hoặc đoạn thư mục người dùng.
_CLEAN_ALPHABET = _NAME_CHARS + " .,-_=()[]{}#*+;" + COLON + SLASH + BS
_DRIVE_LIKE = re.compile("[A-Za-z]" + COLON + "[" + re.escape(BS + SLASH) + "]")


def _is_clean(line: str) -> bool:
    return not (
        _DRIVE_LIKE.search(line)
        or (BS * 2) in line
        or USERS_SEG.rstrip(BS) in line
        or HOME_SEG in line
    )


# Mẫu sạch cố định: đường dẫn tương đối, URL, ổ đĩa đứng một mình, giờ.
_FIXED_CLEAN = (
    "ops" + SLASH + "local" + SLASH + "run.log",
    "." + BS + "ops" + BS + "jobs",
    "https" + COLON + SLASH + SLASH + "example" + ".org" + SLASH + "a",
    "chạy lúc 06" + COLON + "00 mỗi ngày",
    "ổ " + chr(67) + COLON + " đứng một mình",
    "docs" + SLASH + "*.md",
)

_clean_line = st.one_of(
    st.text(alphabet=_CLEAN_ALPHABET, max_size=40).filter(_is_clean),
    st.sampled_from(_FIXED_CLEAN),
)
_clean_lines = st.lists(_clean_line, min_size=1, max_size=15)


@st.composite
def _abs_path(draw) -> str:
    kind = draw(st.sampled_from(("drive", "unc", "users", "home")))
    name = draw(_names)
    rest = draw(_names)
    if kind == "drive":
        drive = chr(draw(st.integers(ord("A"), ord("Z"))))
        sep = draw(st.sampled_from((BS, SLASH)))
        return drive + COLON + sep + name + sep + rest
    if kind == "unc":
        return BS * 2 + name + BS + rest
    if kind == "users":
        return USERS_SEG + name + BS + rest
    return HOME_SEG + name + SLASH + rest


# Ký tự đứng trước đường dẫn: đầu dòng, khoảng trắng, dấu nháy hoặc '('.
_lead = st.sampled_from(("", " ", '"', "'", "("))


@st.composite
def _text_with_paths(draw):
    lines = list(draw(_clean_lines))
    n = len(lines)
    chosen = draw(st.sets(st.integers(0, n - 1), max_size=n))
    for idx in chosen:
        lead = draw(_lead)
        path = draw(_abs_path())
        prefix = lines[idx] + " " if lead == "" and draw(st.booleans()) else ""
        suffix = draw(st.sampled_from(("", " ", " " + lines[idx])))
        lines[idx] = prefix + lead + path + suffix
    return "\n".join(lines), sorted(i + 1 for i in chosen)


@settings(max_examples=100, deadline=None)
@given(_clean_lines)
def test_clean_text_has_no_findings(lines):
    assert find_local_paths("\n".join(lines)) == []


@settings(max_examples=100, deadline=None)
@given(_text_with_paths())
def test_inserted_paths_reported_on_exact_lines(case):
    text, expected = case
    assert find_local_paths(text) == expected
