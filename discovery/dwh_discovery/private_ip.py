"""Nhận diện Private_IP_Pattern trong văn bản (Requirement 21.5, Property 28).

Private_IP_Pattern là địa chỉ IPv4 thuộc một trong ba dải riêng (RFC 1918): dải 10/8,
dải 172.16/12 và dải 192.168/16. Ba dải được dựng từ số nguyên trong ``PRIVATE_NETS``
để mã nguồn này không chứa literal địa chỉ IP nào và tự qua được Publication_Check.

Cách quét:

1. Regex ứng viên tìm chuỗi 4 nhóm 1–3 chữ số ASCII ngăn cách bằng dấu chấm, không đứng
   sau chữ số hoặc dấu chấm, và không đứng trước chữ số hoặc "dấu chấm + chữ số". Nhờ vậy
   chuỗi giống IP nằm trong số phiên bản dài hơn (5 nhóm trở lên) không bị nhận nhầm, còn IP
   theo sau bởi ``/prefix``, ``:port`` hoặc dấu chấm cuối câu vẫn được nhận.
2. Mỗi ứng viên được kiểm bằng ``ipaddress.IPv4Address``; ứng viên không hợp lệ (octet > 255,
   octet có số 0 đứng đầu) bị bỏ qua.
3. Địa chỉ hợp lệ thuộc một dải trong ``PRIVATE_NETS`` là finding.

Kết quả chỉ gồm số dòng (đánh từ 1, tách dòng theo ``\\n``) và kind ``PRIVATE_IP``, mỗi
dòng tối đa một finding. Chuỗi IP không bao giờ được trả về hay ghi log (Req 21.8).
"""

from __future__ import annotations

import ipaddress
import re

__all__ = ["PRIVATE_IP_KIND", "PRIVATE_NETS", "find_private_ips", "is_private_ipv4"]

PRIVATE_IP_KIND = "PRIVATE_IP"


def _net(octets: tuple[int, int, int, int], prefix: int) -> ipaddress.IPv4Network:
    value = 0
    for octet in octets:
        value = (value << 8) | octet
    return ipaddress.IPv4Network((value, prefix))


# Dải riêng RFC 1918, dựng từ số nguyên (không có literal IP trong mã nguồn).
PRIVATE_NETS: tuple[ipaddress.IPv4Network, ...] = (
    _net((10, 0, 0, 0), 8),
    _net((172, 16, 0, 0), 12),
    _net((192, 168, 0, 0), 16),
)

_CANDIDATE_RE = re.compile(
    r"(?<![\d.])(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})(?!\.?\d)",
    re.ASCII,
)


def is_private_ipv4(candidate: str) -> bool:
    """``True`` khi ``candidate`` là địa chỉ IPv4 hợp lệ thuộc một dải trong ``PRIVATE_NETS``."""
    try:
        addr = ipaddress.IPv4Address(candidate)
    except ValueError:
        return False
    return any(addr in net for net in PRIVATE_NETS)


def _line_has_private_ip(line: str) -> bool:
    return any(is_private_ipv4(m.group(0)) for m in _CANDIDATE_RE.finditer(line))


def find_private_ips(text: str) -> list[tuple[int, str]]:
    """Trả ``[(số dòng, "PRIVATE_IP"), ...]`` cho mỗi dòng chứa ít nhất một Private_IP_Pattern.

    Số dòng đánh từ 1, tăng dần, mỗi dòng xuất hiện tối đa một lần. Không trả chuỗi IP.
    """
    return [
        (lineno, PRIVATE_IP_KIND)
        for lineno, line in enumerate(text.split("\n"), start=1)
        if _line_has_private_ip(line)
    ]
