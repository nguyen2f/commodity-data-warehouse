"""Unit test cho quy tắc thuần của ``hygiene_p4``: ``find_quoted_code_values`` và ``find_host_literals``.

Giá trị mã, địa chỉ IP, tên loopback và IPv6 loopback đều được ghép lúc chạy, nên file này không
chứa literal nào trong số đó (Req 14.5).

**Validates: Requirements 13.1, 13.5, 14.5**
"""

from __future__ import annotations

import secrets

from dwh_analytics.hygiene_p4 import find_host_literals, find_quoted_code_values

# ---------------------------------------------------------------------------
# Giá trị ghép lúc chạy
# ---------------------------------------------------------------------------


def _code() -> str:
    return "CDX" + secrets.token_hex(3).upper()


def _ip(*octets: int) -> str:
    return ".".join(str(o) for o in octets)


LOOPBACK_NAME = "local" + "host"
IPV6_LOOPBACK = ":" * 2 + "1"
PUBLIC_IP = _ip(198, 51, 100, 7)  # TEST-NET-2, không thuộc dải private
PRIVATE_IP = _ip(10, 1, 2, 3)
LOOPBACK_V4 = _ip(127, 0, 0, 1)


# ---------------------------------------------------------------------------
# find_quoted_code_values
# ---------------------------------------------------------------------------


def test_quoted_code_value_reported_with_line() -> None:
    code = _code()
    text = "\n".join(
        [
            "let",
            f'    Filtered = Table.SelectRows(Source, each [side_code] = "{code}")',
            "in Filtered",
        ]
    )
    assert find_quoted_code_values(text, {code}) == [2]


def test_quoted_code_value_dax_multiple_lines_sorted_unique() -> None:
    a, b = _code(), _code()
    text = "\n".join(
        [
            f'M1 = CALCULATE([X], t[k] = "{b}", t[j] = "{b}")',
            "M2 = SUM(t[c])",
            f'M3 = CALCULATE([X], t[k] = "{a}")',
        ]
    )
    assert find_quoted_code_values(text, {a, b}) == [1, 3]


def test_quoted_code_value_inside_comments_reported() -> None:
    code = _code()
    text = "\n".join(
        [
            f'// ví dụ "{code}"',
            "/* khối comment",
            f'   giá trị "{code}" */',
            "M = SUM(t[c])",
        ]
    )
    assert find_quoted_code_values(text, {code}) == [1, 3]


def test_lone_quote_in_comment_does_not_shift_pairing() -> None:
    code = _code()
    text = "\n".join(['// dấu nháy lẻ " trong comment', f'X = "{code}"', 'Y = "khác"'])
    assert find_quoted_code_values(text, {code}) == [2]


def test_multiline_string_reports_start_line() -> None:
    code = _code()
    text = "\n".join(["A = 1", f'B = "{code}', '"', "C = 2"])
    # Chuỗi kéo dài hai dòng có giá trị khác mã; mã đứng riêng ở dòng sau vẫn được đánh số đúng.
    assert find_quoted_code_values(text, {code}) == []
    text2 = "\n".join(['B = "dòng một', 'dòng hai"', f'C = "{code}"'])
    assert find_quoted_code_values(text2, {code}) == [3]


def test_quoted_code_value_negatives() -> None:
    code = _code()
    text = "\n".join(
        [
            f'X = "{code}X"',  # khác giá trị (chuỗi dài hơn)
            f'Y = "x{code}"',
            f'Z = "pre""{code}"',  # "" là dấu nháy kép: giá trị là pre"<mã>
            f"W = t[{code}]",  # không phải chuỗi
            f"V = '{code}'",  # nháy đơn là định danh trong DAX, không phải chuỗi
            f'U = "{code.lower()}"',  # so sánh nguyên văn, phân biệt hoa thường
        ]
    )
    assert find_quoted_code_values(text, {code}) == []


def test_quoted_code_value_empty_inputs() -> None:
    code = _code()
    assert find_quoted_code_values(f'X = "{code}"', set()) == []
    assert find_quoted_code_values('X = ""', {""}) == []
    assert find_quoted_code_values("", {code}) == []


def test_escaped_quote_value_matches_unescaped_code() -> None:
    inner = "Q" + secrets.token_hex(2)
    code = inner + '"' + inner
    text = f'X = "{inner}""{inner}"'
    assert find_quoted_code_values(text, {code}) == [1]


# ---------------------------------------------------------------------------
# find_host_literals
# ---------------------------------------------------------------------------


def test_host_literals_positive_cases() -> None:
    lines = [
        "let",
        f'    Source = PostgreSQL.Database("{PUBLIC_IP}", DwhDatabase)',
        f"    // máy nội bộ {PRIVATE_IP}:5432",
        f'    S2 = "{LOOPBACK_NAME.upper()}"',
        f'    S3 = "{LOOPBACK_NAME}:5432"',
        f'    S4 = "[{IPV6_LOOPBACK}]:5432"',
        f"    S5 = {LOOPBACK_V4}",
        "in Source",
    ]
    assert find_host_literals("\n".join(lines)) == [2, 3, 4, 5, 6, 7]


def test_host_literal_end_of_sentence_and_cidr() -> None:
    assert find_host_literals(f"Địa chỉ {PUBLIC_IP}.") == [1]
    assert find_host_literals(f"Dải {PRIVATE_IP}/8") == [1]


def test_host_literals_negative_cases() -> None:
    lines = [
        "pgserver==0.1.4",  # phiên bản 3 nhóm
        "version " + _ip(1, 2, 3, 4, 5),  # 5 nhóm
        "invalid " + _ip(256, 1, 1, 1),  # octet > 255
        "padded " + _ip(1, 2, 3) + ".04",  # octet có số 0 đứng đầu
        "link-local " + "fe80" + IPV6_LOOPBACK,  # IPv6 không phải loopback
        "name my" + LOOPBACK_NAME,  # tên chứa chuỗi loopback
        "name " + LOOPBACK_NAME + "name",
        "name " + LOOPBACK_NAME + "-x",
        "Source = PostgreSQL.Database(DwhServer, DwhDatabase)",
        'Source{[Schema = "mart", Item = "v_calendar"]}[Data]',
        "time 12:30:45",
        "",
    ]
    assert find_host_literals("\n".join(lines)) == []


def test_host_literals_line_numbers_follow_lf() -> None:
    text = "\r\n".join(["a", "b", f"c {PUBLIC_IP}", "d"])
    assert find_host_literals(text) == [3]
    assert find_host_literals("") == []
