"""Unit test cho ``dwh_discovery.private_ip`` (Req 21.5).

Địa chỉ IP được ghép lúc chạy để file test không chứa literal IP (Publication_Check).
"""

from __future__ import annotations

from dwh_discovery.private_ip import PRIVATE_NETS, find_private_ips, is_private_ipv4


def ip(*octets: int) -> str:
    return ".".join(str(o) for o in octets)


def test_private_nets_are_rfc1918():
    assert [n.prefixlen for n in PRIVATE_NETS] == [8, 12, 16]
    assert all(n.is_private for n in PRIVATE_NETS)


def test_range_boundaries():
    assert is_private_ipv4(ip(10, 0, 0, 0))
    assert is_private_ipv4(ip(10, 255, 255, 255))
    assert is_private_ipv4(ip(172, 16, 0, 0))
    assert is_private_ipv4(ip(172, 31, 255, 255))
    assert not is_private_ipv4(ip(172, 15, 255, 255))
    assert not is_private_ipv4(ip(172, 32, 0, 0))
    assert is_private_ipv4(ip(192, 168, 0, 0))
    assert is_private_ipv4(ip(192, 168, 255, 255))
    assert not is_private_ipv4(ip(192, 169, 0, 1))
    assert not is_private_ipv4(ip(11, 0, 0, 1))


def test_invalid_octets_ignored():
    assert not is_private_ipv4(ip(10, 0, 0, 256))
    assert find_private_ips("host " + ip(10, 300, 0, 1)) == []


def test_line_numbers_and_no_ip_in_result():
    addr = ip(192, 168, 26, 212)
    text = "\n".join([
        "first line",
        "host=" + addr,
        "public " + ip(8, 8, 8, 8),
        "two " + ip(10, 1, 2, 3) + " and " + ip(172, 20, 0, 1),
        "cidr " + ip(10, 0, 0, 0) + "/8",
        "end of sentence " + ip(172, 16, 5, 4) + ".",
        "with port " + ip(192, 168, 1, 1) + ":5432",
    ])
    result = find_private_ips(text)
    assert result == [(2, "PRIVATE_IP"), (4, "PRIVATE_IP"), (5, "PRIVATE_IP"),
                      (6, "PRIVATE_IP"), (7, "PRIVATE_IP")]
    assert addr not in repr(result)


def test_longer_version_strings_not_matched():
    assert find_private_ips("version " + ip(10, 0, 0, 1, 5)) == []
    assert find_private_ips("version " + ip(1, 10, 0, 0, 1)) == []
    assert find_private_ips("v" + ip(10, 0, 0, 1) + "x") == [(1, "PRIVATE_IP")]


def test_crlf_and_empty():
    assert find_private_ips("") == []
    assert find_private_ips("a\r\n" + ip(10, 0, 0, 1) + "\r\n") == [(2, "PRIVATE_IP")]


def test_source_file_has_no_private_ip():
    from pathlib import Path

    import dwh_discovery.private_ip as mod

    text = Path(mod.__file__).read_text(encoding="utf-8")
    assert find_private_ips(text) == []
