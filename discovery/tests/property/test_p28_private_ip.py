"""Property test cho ``dwh_discovery.private_ip.find_private_ips``.

Văn bản được ghép từ đoạn chữ ngẫu nhiên và địa chỉ IPv4 ngẫu nhiên ở dòng ngẫu nhiên.
Mô hình tham chiếu: một dòng là finding khi và chỉ khi nó chứa ít nhất một địa chỉ độc lập
mà ``ipaddress.IPv4Address(x)`` hợp lệ và thuộc một trong ba dải riêng RFC 1918.

Mọi chuỗi IP được dựng lúc chạy từ số nguyên, nên file này không chứa literal IPv4 dạng
dấu chấm và tự qua được Publication_Check của Git_Repo.
"""

from __future__ import annotations

import ipaddress

from hypothesis import example, given, settings
from hypothesis import strategies as st

from dwh_discovery.private_ip import PRIVATE_IP_KIND, find_private_ips

# Ba dải riêng dựng độc lập với mã nguồn (từ số nguyên), dùng làm mô hình tham chiếu.
REF_NETS = (
    ipaddress.IPv4Network((10 << 24, 8)),
    ipaddress.IPv4Network(((172 << 24) | (16 << 16), 12)),
    ipaddress.IPv4Network(((192 << 24) | (168 << 16), 16)),
)

# Biên mỗi dải: địa chỉ ngay trước, đầu, cuối, ngay sau.
BOUNDARY_INTS = sorted(
    {
        v
        for net in REF_NETS
        for v in (
            int(net.network_address) - 1,
            int(net.network_address),
            int(net.broadcast_address),
            int(net.broadcast_address) + 1,
        )
    }
)


def _octets(value: int) -> list[int]:
    return [(value >> shift) & 0xFF for shift in (24, 16, 8, 0)]


def _dotted(parts: list[str]) -> str:
    return ".".join(parts)


def _ref_is_private(candidate: str) -> bool:
    try:
        addr = ipaddress.IPv4Address(candidate)
    except ValueError:
        return False
    return any(addr in net for net in REF_NETS)


address_int = st.one_of(
    st.sampled_from(BOUNDARY_INTS),
    st.sampled_from(REF_NETS).flatmap(
        lambda n: st.integers(int(n.network_address), int(n.broadcast_address))
    ),
    st.integers(0, 2**32 - 1),
)


@st.composite
def octet_strings(draw) -> list[str]:
    """4 octet dạng chuỗi; đôi khi làm hỏng một octet (> 255, số 0 đầu, 4 chữ số)."""
    parts = [str(o) for o in _octets(draw(address_int))]
    if draw(st.integers(0, 4)) == 0:
        idx = draw(st.integers(0, 3))
        kind = draw(st.sampled_from(["over255", "leading_zero", "four_digits"]))
        if kind == "over255":
            parts[idx] = str(draw(st.integers(256, 999)))
        elif kind == "leading_zero":
            parts[idx] = "0" + str(draw(st.integers(0, 99)))
        else:
            parts[idx] = str(draw(st.integers(1000, 9999)))
    return parts


# Ký tự đệm không phải chữ số ASCII, dấu chấm hay xuống dòng, để không dính vào địa chỉ.
filler = st.text(
    alphabet=st.characters(exclude_characters="0123456789.\n", codec="utf-8"),
    max_size=8,
)

ip_prefix = st.sampled_from(["", "=", "(", "@", "//", "host:"])


@st.composite
def ip_suffix(draw) -> str:
    kind = draw(st.sampled_from(["none", "cidr", "port", "dot", "comma"]))
    if kind == "cidr":
        return "/" + str(draw(st.integers(0, 32)))
    if kind == "port":
        return ":" + str(draw(st.integers(1, 65535)))
    if kind == "dot":
        return "."  # dấu chấm cuối câu
    if kind == "comma":
        return ","
    return ""


@st.composite
def ip_token(draw) -> tuple[str, bool]:
    parts = draw(octet_strings())
    candidate = _dotted(parts)
    text = draw(ip_prefix) + candidate + draw(ip_suffix())
    return text, _ref_is_private(candidate)


@st.composite
def version_token(draw) -> tuple[str, bool]:
    """Chuỗi giống IP nằm trong số phiên bản dài hơn (5–6 nhóm): không bao giờ là finding."""
    n = draw(st.integers(5, 6))
    groups = [str(draw(st.integers(0, 255))) for _ in range(n)]
    # Đôi khi đặt 4 nhóm đầu hoặc 4 nhóm cuối là một địa chỉ riêng để thử nhận nhầm.
    if draw(st.booleans()):
        private = _octets(draw(st.sampled_from(REF_NETS).flatmap(
            lambda net: st.integers(int(net.network_address), int(net.broadcast_address))
        )))
        start = draw(st.sampled_from([0, n - 4]))
        for i, o in enumerate(private):
            groups[start + i] = str(o)
    return "v" + _dotted(groups), False


filler_token = filler.map(lambda s: (s, False))

line_tokens = st.lists(st.one_of(ip_token(), version_token(), filler_token), max_size=5)


def _render(lines: list[list[tuple[str, bool]]]) -> tuple[str, list[int]]:
    rendered = []
    expected = []
    for lineno, tokens in enumerate(lines, start=1):
        rendered.append(" ".join(t for t, _ in tokens))
        if any(flag for _, flag in tokens):
            expected.append(lineno)
    return "\n".join(rendered), expected


def _private_token(value: int, prefix: str = "", suffix: str = "") -> tuple[str, bool]:
    candidate = _dotted([str(o) for o in _octets(value)])
    return prefix + candidate + suffix, _ref_is_private(candidate)


_FIRST_10 = int(REF_NETS[0].network_address)
_LAST_172 = int(REF_NETS[1].broadcast_address)
_AFTER_192 = int(REF_NETS[2].broadcast_address) + 1


# Feature: dwh-phase1-database-discovery, Property 28: Nhận diện Private_IP_Pattern khớp mô hình ipaddress
@settings(max_examples=100, deadline=None)
@given(lines=st.lists(line_tokens, max_size=8))
@example(lines=[])
@example(lines=[[_private_token(_FIRST_10, suffix=".")], [("plain text", False)]])
@example(lines=[[("x", False)], [_private_token(_LAST_172, prefix="=", suffix="/24")]])
@example(lines=[[_private_token(_AFTER_192, suffix=":5432")]])
@example(lines=[[("v" + _dotted([str(o) for o in _octets(_FIRST_10)] + ["7"]), False)]])
def test_p28_find_private_ips_matches_ipaddress_model(
    lines: list[list[tuple[str, bool]]],
) -> None:
    """**Validates: Requirements 21.5**"""
    text, expected_lines = _render(lines)

    result = find_private_ips(text)

    # Đúng tập số dòng theo mô hình ipaddress, tăng dần, mỗi dòng tối đa một lần.
    assert [lineno for lineno, _ in result] == expected_lines
    # Kết quả chỉ gồm (số dòng, kind), không chứa chuỗi IP.
    for item in result:
        assert isinstance(item, tuple) and len(item) == 2
        lineno, kind = item
        assert type(lineno) is int
        assert kind == PRIVATE_IP_KIND == "PRIVATE_IP"
