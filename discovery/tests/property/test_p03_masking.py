"""Property test cho ``dwh_discovery.masking``.

Mọi giá trị Secret trong test được sinh lúc chạy bởi hypothesis; file không chứa
password, connection string hay địa chỉ IP nào.
"""

from __future__ import annotations

import logging
import string
import sys
from urllib.parse import quote, quote_plus

from hypothesis import example, given, settings
from hypothesis import strategies as st

from dwh_discovery.masking import MASK, MaskingFilter, mask

# Ký tự có thể xuất hiện trong Secret (gồm ``*``, ``%``, ``+``, ``/`` và Unicode).
SECRET_ALPHABET = string.ascii_letters + string.digits + "!@#$%^&*()_-+=/.~" + "éđạ"
# Ký tự filler rời với SECRET_ALPHABET và với mọi ký tự do URL-encoding sinh ra
# ([A-Za-z0-9%+_.-~/]), nên filler không thể tạo hay ghép thành một Secret.
FILLER_ALPHABET = " \t\n|:;,<>[]{}\"'`?日本語"

ENCODERS = (
    lambda s: s,
    lambda s: quote(s, safe=""),
    lambda s: quote_plus(s),
)


def _usable(s: str | None) -> bool:
    # Secret rỗng hoặc là chuỗi con của "***" bị bỏ qua theo thiết kế.
    return bool(s) and s not in MASK


def _forms(s: str) -> set[str]:
    return {enc(s) for enc in ENCODERS}


secret_text = st.text(alphabet=SECRET_ALPHABET, min_size=1, max_size=16).filter(_usable)


@st.composite
def secret_pairs(draw) -> tuple[str, str | None]:
    """(CCP_DB_PASSWORD, EXCHANGE_DB_PASSWORD tùy chọn), có trường hợp chuỗi con của nhau."""
    ccp = draw(secret_text)
    mode = draw(st.sampled_from(["none", "empty", "independent", "sub", "super"]))
    if mode == "none":
        return ccp, None
    if mode == "empty":
        return ccp, ""
    if mode == "independent":
        return ccp, draw(secret_text)
    if mode == "sub":
        i = draw(st.integers(0, len(ccp) - 1))
        j = draw(st.integers(i + 1, len(ccp)))
        cand = ccp[i:j]
        return ccp, (cand if _usable(cand) else None)
    prefix = draw(st.text(alphabet=SECRET_ALPHABET, max_size=4))
    suffix = draw(st.text(alphabet=SECRET_ALPHABET, min_size=1 if not prefix else 0, max_size=4))
    return ccp, prefix + ccp + suffix


@st.composite
def scenarios(draw):
    ccp, exchange = draw(secret_pairs())
    active = [s for s in (ccp, exchange) if _usable(s)]

    secret_occurrence = st.tuples(
        st.just("S"),
        st.sampled_from(active).flatmap(
            lambda s: st.sampled_from(ENCODERS).map(lambda enc: enc(s))
        ),
    )
    clean_filler = st.tuples(st.just("F"), st.text(alphabet=FILLER_ALPHABET, max_size=8))
    segments = draw(
        st.lists(st.one_of(secret_occurrence, clean_filler), min_size=1, max_size=12).filter(
            lambda segs: any(kind == "S" for kind, _ in segs)
        )
    )

    # Filler tùy ý (có thể chứa ký tự của Secret, ``*``, chuỗi lặp lại tiền tố/hậu tố
    # của Secret) chỉ dùng để kiểm tra Secret không còn sót lại.
    def affix_runs(s: str):
        return st.tuples(
            st.integers(0, len(s)), st.integers(1, 12)
        ).map(lambda t: (s[: t[0]] or s[t[0]:]) * t[1])

    noisy_filler = st.one_of(
        st.text(max_size=8),
        st.text(alphabet=SECRET_ALPHABET + "*", max_size=8),
        st.sampled_from(active).flatmap(affix_runs),
    )
    noisy = draw(
        st.lists(st.one_of(secret_occurrence, st.tuples(st.just("F"), noisy_filler)), min_size=1, max_size=12)
    )
    return ccp, exchange, active, segments, noisy


def _expected_masked(segments: list[tuple[str, str]]) -> str:
    """Mỗi dãy Secret liền nhau (không có filler khác rỗng xen giữa) thành một ``***``."""
    out: list[str] = []
    last_was_mask = False
    for kind, text in segments:
        if kind == "F":
            if text:
                out.append(text)
                last_was_mask = False
        elif not last_was_mask:
            out.append(MASK)
            last_was_mask = True
    return "".join(out)


def _assert_no_secret(text: str, active: list[str]) -> None:
    for s in active:
        for form in _forms(s):
            assert form not in text, (s, form, text)


# Feature: dwh-phase1-database-discovery, Property 3: Masking xóa mọi lần xuất hiện của Secret
@settings(max_examples=100, deadline=None)
@given(scenarios())
# Secret chứa "*": mỗi lượt che chỉ "ăn" thêm một ký tự lặp phía trước, nên cần nhiều lượt
# hơn một giới hạn cố định. Secret được ghép lúc chạy.
@example(
    (
        "a" + "*",
        None,
        ["a" + "*"],
        [("S", "a" + "*")],
        [("F", "a" * 12), ("S", "a" + "*")],
    )
)
def test_p03_masking_removes_every_secret_occurrence(scenario) -> None:
    """**Validates: Requirements 1.7**"""
    ccp, exchange, active, segments, noisy = scenario
    secrets = [ccp, exchange]

    # 1. Văn bản với filler rời: Secret bị che hết, phần không thuộc Secret giữ nguyên.
    text = "".join(t for _, t in segments)
    masked = mask(text, secrets)
    _assert_no_secret(masked, active)
    assert masked == _expected_masked(segments)

    # 2. Văn bản với filler tùy ý: không còn Secret nào (nguyên văn hay URL-encoded).
    noisy_text = "".join(t for _, t in noisy)
    _assert_no_secret(mask(noisy_text, secrets), active)

    # 3. MaskingFilter che msg, args và exception text.
    try:
        raise RuntimeError(noisy_text)
    except RuntimeError:
        exc_info = sys.exc_info()
    record = logging.LogRecord(
        name="dwh_discovery.test",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg=text.replace("%", "%%") + " | %s",
        args=(noisy_text,),
        exc_info=exc_info,
    )
    assert MaskingFilter(secrets).filter(record) is True
    _assert_no_secret(record.getMessage(), active)
    assert record.getMessage() == mask(text + " | " + noisy_text, secrets)
    assert record.exc_text is not None
    _assert_no_secret(record.exc_text, active)
    rendered = logging.Formatter("%(message)s").format(record)
    _assert_no_secret(rendered, active)
