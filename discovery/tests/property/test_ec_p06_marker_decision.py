"""Property test cho ``dwh_discovery.environment.marker_decision`` (Property 6: Quyết định Env_Marker).

Hàm thuần: trạng thái root (``RootState``/``MarkerFile``) được sinh ngẫu nhiên trong bộ nhớ,
không chạm file thật, không DB, không đọc giá trị ``.env*`` nào.
"""

from __future__ import annotations

import json
from dataclasses import fields

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_discovery.environment import (
    ENV_MARKER_INVALID,
    ENV_MARKER_MISMATCH,
    ENV_MARKER_MISSING,
    MARKER_ADOPT,
    MARKER_FORMAT,
    MARKER_MAX_BYTES,
    MARKER_OK,
    MARKER_REFUSE,
    MARKER_VERSION,
    MARKER_WRITE,
    VALID_ENVS,
    MarkerAction,
    MarkerFile,
    RootState,
    build_marker,
    marker_decision,
    parse_marker,
)

# ---------------------------------------------------------------------------
# Generators
# ---------------------------------------------------------------------------

_KINDS = frozenset({MARKER_WRITE, MARKER_ADOPT, MARKER_OK, MARKER_REFUSE})

envs = st.sampled_from(VALID_ENVS)
created_ats = st.text(alphabet="0123456789-:TZ.", min_size=1, max_size=30)


def _file(content: bytes, *, regular: bool = True, size: int | None = None) -> MarkerFile:
    return MarkerFile(is_regular_file=regular, size=len(content) if size is None else size, content=content)


@st.composite
def valid_markers(draw):
    """Marker hợp lệ của một env bất kỳ (có thể trùng hoặc khác Active_Environment)."""
    owner = draw(envs)
    return ("valid", owner), _file(build_marker(owner, draw(created_ats)).encode("utf-8"))


def _doc(owner: str, created: str) -> dict:
    return {"format": MARKER_FORMAT, "version": MARKER_VERSION, "environment": owner, "created_at": created}


@st.composite
def broken_contents(draw):
    """Nội dung sai: rác, JSON không phải object, thiếu/thừa khóa, sai format/version/env/created_at."""
    owner = draw(envs)
    created = draw(created_ats)
    choice = draw(st.integers(min_value=0, max_value=9))
    if choice == 0:
        return draw(st.binary(max_size=64).filter(lambda b: parse_marker(b) is None))
    if choice == 1:
        return json.dumps([owner]).encode()
    doc = _doc(owner, created)
    if choice == 2:
        doc.pop(draw(st.sampled_from(sorted(doc))))
    elif choice == 3:
        doc["extra"] = 1
    elif choice == 4:
        doc["format"] = "dwh-environments"
    elif choice == 5:
        doc["version"] = draw(st.sampled_from([0, 2, "1", 1.5, True, None]))
    elif choice == 6:
        doc["environment"] = draw(st.sampled_from(["prod", "DEV", "", "feature", None, 1]))
    elif choice == 7:
        doc["created_at"] = draw(st.sampled_from(["", None, 0]))
    elif choice == 8:
        return b"\xff\xfe" + json.dumps(doc).encode()
    else:
        return json.dumps(doc).encode()[:-1]  # cắt cụt
    return json.dumps(doc).encode()


@st.composite
def invalid_markers(draw):
    """Marker hỏng: nội dung sai, quá lớn, không phải file thường, hoặc size báo quá giới hạn."""
    owner = draw(envs)
    good = build_marker(owner, draw(created_ats)).encode("utf-8")
    choice = draw(st.integers(min_value=0, max_value=4))
    if choice == 0:
        return ("invalid", None), _file(draw(broken_contents()))
    if choice == 1:  # JSON hợp lệ nhưng đệm khoảng trắng vượt MARKER_MAX_BYTES
        pad = draw(st.integers(min_value=1, max_value=64))
        content = good + b" " * (MARKER_MAX_BYTES - len(good) + pad)
        return ("invalid", None), _file(content)
    if choice == 2:  # không phải file thường (thư mục/symlink...), nội dung có thể hợp lệ hoặc không đọc
        content = draw(st.sampled_from([good, None]))
        return ("invalid", None), MarkerFile(is_regular_file=False, size=len(good), content=content)
    if choice == 3:  # size từ stat vượt giới hạn dù nội dung đọc được hợp lệ
        size = draw(st.integers(min_value=MARKER_MAX_BYTES + 1, max_value=10 * MARKER_MAX_BYTES))
        return ("invalid", None), _file(good, size=size)
    return ("invalid", None), MarkerFile(is_regular_file=True, size=0, content=None)  # không đọc được


markers = st.one_of(st.just((("none", None), None)), valid_markers(), invalid_markers())


@st.composite
def root_states(draw):
    """(nhãn marker, RootState): vắng / rỗng / không rỗng × không marker / hợp lệ / hỏng."""
    presence = draw(st.sampled_from(["absent", "empty", "nonempty"]))
    label, marker = draw(markers)
    exists = presence != "absent"
    empty = presence != "nonempty"
    return presence, label, RootState(exists=exists, empty=empty, marker=marker)


# ---------------------------------------------------------------------------
# Property 6
# ---------------------------------------------------------------------------


def _expected(presence: str, label: tuple, env: str, legacy: bool) -> tuple[str, str | None]:
    kind, owner = label
    if kind == "invalid":
        return MARKER_REFUSE, ENV_MARKER_INVALID  # Req 5.5
    if kind == "valid":
        if owner == env:
            return MARKER_OK, None
        return MARKER_REFUSE, ENV_MARKER_MISMATCH  # Req 5.4
    if presence in ("absent", "empty"):
        return MARKER_WRITE, None  # Req 5.1
    if legacy and env == "dev":
        return MARKER_ADOPT, None  # Req 5.2
    return MARKER_REFUSE, ENV_MARKER_MISSING  # Req 5.3


@settings(max_examples=300, deadline=None)
@given(root_states(), envs, st.booleans())
def test_marker_decision_rules(case, env: str, legacy: bool) -> None:
    """**Validates: Requirements 5.1, 5.2, 5.3, 5.4, 5.5**"""
    presence, label, state = case
    action = marker_decision(state, env, legacy)

    assert isinstance(action, MarkerAction)
    assert (action.kind, action.code) == _expected(presence, label, env, legacy)
    assert action.refused == (action.kind == MARKER_REFUSE)

    # ADOPT chỉ cho Legacy_Layout + dev.
    if action.kind == MARKER_ADOPT:
        assert legacy and env == "dev"
    # Mismatch nêu cả hai Environment_Name (Req 5.4).
    if action.code == ENV_MARKER_MISMATCH:
        assert label[1] in action.detail and env in action.detail

    # Không nhánh nào yêu cầu xóa file hay dừng tiến trình: chỉ bốn loại, không trường hành động khác.
    assert action.kind in _KINDS
    assert {f.name for f in fields(MarkerAction)} == {"kind", "code", "detail"}


@settings(max_examples=200, deadline=None)
@given(envs, created_ats)
def test_build_marker_round_trips(env: str, created: str) -> None:
    """**Validates: Requirements 5.1, 5.5**"""
    content = build_marker(env, created).encode("utf-8")
    assert len(content) <= MARKER_MAX_BYTES
    assert parse_marker(content) == env
    # Marker vừa ghi của chính env được chấp nhận ở mọi trạng thái root.
    for exists, empty in ((True, True), (True, False)):
        state = RootState(exists=exists, empty=empty, marker=_file(content))
        assert marker_decision(state, env, False).kind == MARKER_OK
