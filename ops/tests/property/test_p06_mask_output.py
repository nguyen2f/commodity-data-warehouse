"""Property test cho ``dwh_ops.masking_ops.mask_output`` (task 1.3).

Văn bản nền là Unicode nhiều dòng dựng từ bảng chữ cái **tách rời** với bảng chữ cái của Secret và
IPv4 literal (không chữ/số ASCII, không chữ số Unicode, không ``.``, ``:``, ``[``, ``]``, ``*``,
``<``, ``>``, ``%``, ``/`` hay ký tự đặc biệt của Secret). Nhờ vậy mọi khoảng bị che chỉ nằm trong
phần được chèn, và phần văn bản nền phải còn nguyên theo đúng thứ tự.

Secret, IPv4 literal và tên biến môi trường đều sinh lúc chạy; file không chứa giá trị thật nào.
"""

from __future__ import annotations

import string
from urllib.parse import quote, quote_plus

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_ops.masking_ops import mask_output, secrets_from_env

# Ký tự đặc biệt có thể có trong Secret; bản URL-encoded của chúng khác bản nguyên văn.
_SECRET_SPECIALS = "@#&!$"
_SECRET_ALPHABET = string.ascii_letters + string.digits + _SECRET_SPECIALS

_BASE_EXCLUDED = (
    string.ascii_letters
    + string.digits
    + _SECRET_SPECIALS
    + ".:[]*<>%/+"
)

_base_chars = st.characters(
    blacklist_categories=("Cs", "Nd"),
    blacklist_characters=_BASE_EXCLUDED,
)
# Văn bản nền: nhiều dòng, có khoảng trắng ASCII và ký tự Unicode bất kỳ (trừ bảng loại trừ).
_base_fragment = st.text(alphabet=st.one_of(_base_chars, st.sampled_from(" \n\t,;-_=")), max_size=20)

_secret = st.text(alphabet=_SECRET_ALPHABET, min_size=4, max_size=16)

_ipv4 = st.tuples(*[st.integers(0, 255)] * 4).map(lambda t: ".".join(str(o) for o in t))


@st.composite
def _secret_set(draw: st.DrawFn) -> list[str]:
    """1–3 Secret độc lập, có thể thêm một Secret chồng lấn (hậu tố của Secret khác + đuôi mới)."""
    secrets = draw(st.lists(_secret, min_size=1, max_size=3, unique=True))
    if draw(st.booleans()):
        src = draw(st.sampled_from(secrets))
        cut = draw(st.integers(1, len(src) - 1))
        tail = draw(st.text(alphabet=_SECRET_ALPHABET, min_size=max(0, 4 - (len(src) - cut)), max_size=6))
        overlap = src[cut:] + tail
        if len(overlap) >= 4 and overlap not in secrets:
            secrets.append(overlap)
    return secrets


def _encodings(secret: str) -> list[str]:
    return [secret, quote(secret, safe=""), quote_plus(secret)]


@st.composite
def _scenario(draw: st.DrawFn) -> tuple[str, list[str], list[str], list[str], list[str]]:
    """(văn bản, Secret, các mảnh nền theo thứ tự, mảnh Secret đã chèn, IPv4 đã chèn)."""
    secrets = draw(_secret_set())
    n_items = draw(st.integers(0, 8))
    items: list[tuple[str, str]] = []
    for _ in range(n_items):
        kind = draw(st.sampled_from(("secret", "secret", "ip", "overlap")))
        if kind == "ip":
            items.append(("ip", draw(_ipv4)))
        elif kind == "secret":
            s = draw(st.sampled_from(secrets))
            items.append(("secret", draw(st.sampled_from(_encodings(s)))))
        else:
            # Hai lần xuất hiện chồng lấn: s1 + phần còn lại của s2 khi s2 bắt đầu bằng hậu tố của s1.
            s1 = draw(st.sampled_from(secrets))
            joined = s1
            for s2 in secrets:
                for cut in range(1, len(s1)):
                    if s2 != s1 and s2.startswith(s1[cut:]):
                        joined = s1[:cut] + s2
                        break
                if joined != s1:
                    break
            items.append(("secret", joined))
    fragments = [draw(_base_fragment) for _ in range(n_items + 1)]
    parts: list[str] = [fragments[0]]
    for (_kind, value), frag in zip(items, fragments[1:]):
        parts.append(value)
        parts.append(frag)
    text = "".join(parts)
    inserted_secrets = [v for k, v in items if k == "secret"]
    inserted_ips = [v for k, v in items if k == "ip"]
    return text, secrets, fragments, inserted_secrets, inserted_ips


# Feature: dwh-phase5-operations, Property 6: Che output không để lộ Secret hay IP literal
@settings(max_examples=100, deadline=None)
@given(data=_scenario(), via_env=st.booleans(), extra_none=st.booleans())
def test_mask_output_hides_secrets_and_ips(data, via_env: bool, extra_none: bool) -> None:
    """**Validates: Requirements 3.7, 6.5, 13.4, 1.9**"""
    text, secrets, fragments, inserted_secrets, inserted_ips = data

    if via_env:
        # Tên biến ghép lúc chạy; chỉ hậu tố quyết định giá trị nào là Secret.
        suffixes = ("_PASS" + "WORD", "_HO" + "ST")
        env = {f"S{i}{suffixes[i % 2]}": s for i, s in enumerate(secrets)}
        env["S_OTHER_NAME"] = "không phải secret"
        used: list[str | None] = list(secrets_from_env(env))
        assert set(secrets) <= set(used)
    else:
        used = list(secrets)
    if extra_none:
        used = [None, "", *used]

    out = mask_output(text, used)

    for s in secrets:
        assert s not in out
    for piece in inserted_secrets:
        assert piece not in out
    for ip in inserted_ips:
        assert ip not in out

    # Phần văn bản nền còn nguyên và đúng thứ tự.
    pos = 0
    for frag in fragments:
        if not frag:
            continue
        idx = out.find(frag, pos)
        assert idx != -1, (frag, out)
        pos = idx + len(frag)
