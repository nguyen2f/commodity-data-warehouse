"""Property test cho ``dwh_discovery.environment.check_label`` (Property 7: So khớp nhãn môi
trường không lộ bí mật).

Giá trị ``ENV_LABEL`` đều sinh ngẫu nhiên trong bộ nhớ; không đọc file ``.env*`` nào.
"""

from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_discovery.environment import ENV_LABEL_MISMATCH, VALID_ENVS, check_label

# ---------------------------------------------------------------------------
# Generators
# ---------------------------------------------------------------------------

_LABELS = tuple(e.upper() for e in VALID_ENVS)
_WS = st.text(alphabet=" \t\r\n", max_size=3)


@st.composite
def case_variants(draw, word: str) -> str:
    """``word`` với hoa thường ngẫu nhiên từng ký tự."""
    flags = draw(st.lists(st.booleans(), min_size=len(word), max_size=len(word)))
    return "".join(c.upper() if f else c.lower() for c, f in zip(word, flags))


@st.composite
def padded(draw, inner: st.SearchStrategy[str]) -> str:
    return draw(_WS) + draw(inner) + draw(_WS)


# Vắng (None, rỗng, chỉ khoảng trắng), đúng/sai hoa thường của mọi nhãn, nhãn lệch một
# ký tự, và chuỗi bất kỳ.
label_values = st.one_of(
    st.none(),
    _WS,
    padded(st.sampled_from(_LABELS).flatmap(case_variants)),
    padded(st.sampled_from(_LABELS).map(lambda s: s + "X")),
    padded(st.sampled_from(_LABELS).map(lambda s: s[:-1])),
    st.text(max_size=12),
)


def _expected_ok(env: str, value: str | None) -> bool:
    v = (value or "").strip()
    if not v:
        return env == "dev"
    return v.casefold() == env.upper().casefold()


# ---------------------------------------------------------------------------
# Property 7
# ---------------------------------------------------------------------------


@settings(max_examples=300, deadline=None)
@given(st.sampled_from(VALID_ENVS), label_values)
def test_check_label_rules(env: str, value: str | None) -> None:
    """**Validates: Requirements 6.1, 6.2**"""
    result = check_label(env, value)

    if _expected_ok(env, value):
        assert result is None
    else:
        assert result == ENV_LABEL_MISMATCH

    # Không lộ bí mật: kết quả chỉ là hằng mã. Bỏ qua giá trị là chuỗi con của mã
    # (vd "E", "LABEL") vì khi đó chứa là trùng hợp, không phải rò rỉ.
    if result is not None and value is not None:
        v = value.strip()
        if v and v not in ENV_LABEL_MISMATCH:
            assert v not in result
            assert value not in result
