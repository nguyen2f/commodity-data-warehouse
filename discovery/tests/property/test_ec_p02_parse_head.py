"""Property test cho parse_head (nội dung ``.git/HEAD``).

# Feature: dwh-env-config, Property 2: Parse `.git/HEAD`
**Validates: Requirements 2.1, 2.3**

Với mọi chuỗi HEAD sinh ngẫu nhiên, ``parse_head`` trả ``BRANCH X`` khi và chỉ khi chuỗi (sau khi
bỏ đúng một ``\\n`` hoặc ``\\r\\n`` cuối) là ``ref: refs/heads/X`` với ``X`` không rỗng, không
khoảng trắng/ký tự điều khiển; ``DETACHED`` khi là commit id hex 40/64 ký tự; còn lại ``INVALID``.
Oracle viết độc lập bằng thao tác chuỗi, không dùng regex của module.
"""

from __future__ import annotations

import string

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_discovery.environment import (
    ENV_BRANCH_DETACHED,
    ENV_HEAD_INVALID,
    HEAD_BRANCH,
    HEAD_DETACHED,
    HEAD_INVALID,
    parse_head,
)

PREFIX = "ref: refs/heads/"
HEX = "0123456789abcdefABCDEF"


def _bad_char(ch: str) -> bool:
    return ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F


def oracle(text: str) -> tuple[str, str | None]:
    if text.endswith("\r\n"):
        body = text[:-2]
    elif text.endswith("\n"):
        body = text[:-1]
    else:
        body = text
    if body.startswith(PREFIX):
        name = body[len(PREFIX):]
        if name and not any(_bad_char(c) for c in name):
            return HEAD_BRANCH, name
        return HEAD_INVALID, None
    if len(body) in (40, 64) and all(c in HEX for c in body):
        return HEAD_DETACHED, None
    return HEAD_INVALID, None


# --------------------------------------------------------------------------- generator

_good_name_chars = st.characters(
    blacklist_categories=("Cs", "Cc", "Zs", "Zl", "Zp"),
).filter(lambda c: not _bad_char(c))
_good_name = st.one_of(
    st.from_regex(r"[A-Za-z0-9._\-]+(/[A-Za-z0-9._\-]+){0,3}", fullmatch=True),
    st.text(_good_name_chars, min_size=1, max_size=30),
)
_noise = st.sampled_from([" ", "\t", "\n", "\r", "\x00", "\x1f", "\x7f", "\u00a0", "\u2028"])
_bad_name = st.one_of(
    st.just(""),
    st.tuples(_good_name, _noise, st.text(max_size=5)).map("".join),
    st.tuples(_noise, _good_name).map("".join),
)
_hex = st.one_of(
    st.text(st.sampled_from(HEX), min_size=40, max_size=40),
    st.text(st.sampled_from(HEX), min_size=64, max_size=64),
    st.text(st.sampled_from(HEX), min_size=0, max_size=70),  # độ dài lệch
    st.tuples(st.text(st.sampled_from(HEX), min_size=39, max_size=39), st.sampled_from("gGzZ-")).map(
        "".join
    ),
)
_prefix_like = st.sampled_from(
    [PREFIX, "ref: refs/heads", "ref:refs/heads/", "REF: refs/heads/", " ref: refs/heads/",
     "ref: refs/tags/", "ref: refs/remotes/origin/"]
)
_body = st.one_of(
    st.tuples(st.just(PREFIX), _good_name).map("".join),
    st.tuples(st.just(PREFIX), _bad_name).map("".join),
    st.tuples(_prefix_like, _good_name).map("".join),
    _hex,
    st.text(max_size=80),
    st.text(st.sampled_from(string.printable), max_size=80),
)
_suffix = st.sampled_from(["", "\n", "\r\n", "\n\n", "\r", "\r\n\n", " ", " \n", "\n\r\n"])
head_text = st.tuples(_body, _suffix).map("".join)


# --------------------------------------------------------------------------- property


@settings(max_examples=500, deadline=None)
@given(head_text)
def test_parse_head_matches_oracle(text: str) -> None:
    kind, branch = oracle(text)
    result = parse_head(text)
    assert result.kind == kind
    assert result.branch == branch
    expected_error = {HEAD_BRANCH: None, HEAD_DETACHED: ENV_BRANCH_DETACHED}.get(kind, ENV_HEAD_INVALID)
    assert result.error == expected_error


@settings(max_examples=200, deadline=None)
@given(_good_name, st.sampled_from(["", "\n", "\r\n"]))
def test_valid_ref_returns_exact_name(name: str, suffix: str) -> None:
    result = parse_head(PREFIX + name + suffix)
    assert result.kind == HEAD_BRANCH
    assert result.branch == name
    assert result.error is None


@settings(max_examples=200, deadline=None)
@given(st.sampled_from([40, 64]), st.data(), st.sampled_from(["", "\n", "\r\n"]))
def test_commit_id_is_detached(length: int, data: st.DataObject, suffix: str) -> None:
    commit = data.draw(st.text(st.sampled_from(HEX), min_size=length, max_size=length))
    result = parse_head(commit + suffix)
    assert result.kind == HEAD_DETACHED
    assert result.branch is None


def test_examples() -> None:
    assert parse_head("ref: refs/heads/feature/x\n").branch == "feature/x"
    assert parse_head("ref: refs/heads/stg\r\n").branch == "stg"
    assert parse_head("ref: refs/heads/\n").kind == HEAD_INVALID
    assert parse_head("ref: refs/heads/a b\n").kind == HEAD_INVALID
    assert parse_head("ref: refs/heads/main\n\n").kind == HEAD_INVALID  # chỉ bỏ một newline
    assert parse_head("a" * 40 + "\n").kind == HEAD_DETACHED
    assert parse_head("a" * 41).kind == HEAD_INVALID
    assert parse_head("").kind == HEAD_INVALID
