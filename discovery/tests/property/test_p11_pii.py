"""Property test cho ``dwh_discovery.pii.classify`` (Property 11).

Danh sách token/từ khóa dùng để sinh dữ liệu được chép từ design (component 8), độc lập
với hằng số trong module, để test đóng vai trò mô hình tham chiếu.
"""

from __future__ import annotations

import string
import unicodedata

from hypothesis import assume, given, settings
from hypothesis import strategies as st

from dwh_discovery.pii import NAME_TOKEN_EXCLUSIONS, PII_NAME_TOKENS, classify, normalize_name

# Design, component 8: token tên cột (lower-case, bỏ "_").
DESIGN_NAME_TOKENS = (
    "cmnd", "cccd", "idcode", "idno", "identity", "passport", "hochieu",
    "phone", "mobile", "tel", "telephone", "fax",
    "email", "mail",
    "address", "addr", "diachi",
    "birthday", "birthdate", "dob", "ngaysinh",
)

# Design, component 8: từ khóa comment, dạng có dấu và dạng không dấu (viết tay).
DESIGN_COMMENT_KEYWORDS = (
    "CMND", "CCCD", "hộ chiếu", "điện thoại", "di động", "email", "địa chỉ", "ngày sinh",
)
UNACCENTED_COMMENT_KEYWORDS = ("ho chieu", "dien thoai", "di dong", "dia chi", "ngay sinh")

# Design, component 8: tên cột (đã chuẩn hóa) được loại trừ khỏi quy tắc token tên.
DESIGN_NAME_EXCLUSIONS = ("datelog",)

# Token số tài khoản / mã nghiệp vụ (loại trừ theo design) và mảnh tên nghiệp vụ trung tính.
ACCOUNT_TOKENS = ("acct", "account", "accountno", "custodycd")
BUSINESS_PIECES = (
    "no", "id", "code", "member", "order", "symbol", "type", "status", "fcm",
    "trade", "cust", "sub", "acno", "ref", "seq", "qtty", "price",
)

# Comment trung tính (không chứa từ khóa PII).
NEUTRAL_COMMENTS = (
    "Số tài khoản", "Mã thành viên", "Mã hợp đồng", "Trạng thái lệnh", "Account number",
    "Mã lưu ký", "Loại tài khoản", "Ngày giao dịch",
)

NAME_AFFIX_ALPHABET = string.ascii_letters + string.digits + "_"


def _ref_is_name_excluded(name: str) -> bool:
    return name.lower().replace("_", "") in DESIGN_NAME_EXCLUSIONS


def _ref_has_pii_token(name: str) -> bool:
    norm = name.lower().replace("_", "")
    return not _ref_is_name_excluded(name) and any(tok in norm for tok in DESIGN_NAME_TOKENS)


def _ref_has_pii_keyword_ascii(comment: str) -> bool:
    # Chỉ dùng cho comment ASCII: so khớp lower-case với dạng không dấu của từ khóa.
    text = " ".join(comment.lower().split())
    keys = [k.lower() for k in DESIGN_COMMENT_KEYWORDS if k.isascii()] + list(UNACCENTED_COMMENT_KEYWORDS)
    return any(k in text for k in keys)


@st.composite
def random_case(draw, text: str) -> str:
    flags = draw(st.lists(st.booleans(), min_size=len(text), max_size=len(text)))
    return "".join(ch.upper() if up else ch.lower() for ch, up in zip(text, flags))


@st.composite
def with_underscores(draw, text: str) -> str:
    """Chèn ``_`` ở các vị trí ngẫu nhiên (bị bỏ khi chuẩn hóa tên)."""
    out: list[str] = []
    for ch in text:
        out.append("_" * draw(st.integers(0, 2)))
        out.append(ch)
    out.append("_" * draw(st.integers(0, 2)))
    return "".join(out)


@st.composite
def pii_names(draw) -> str:
    token = draw(st.sampled_from(DESIGN_NAME_TOKENS))
    token = draw(random_case(token))
    token = draw(with_underscores(token))
    prefix = draw(st.text(alphabet=NAME_AFFIX_ALPHABET, max_size=8))
    suffix = draw(st.text(alphabet=NAME_AFFIX_ALPHABET, max_size=8))
    name = prefix + token + suffix
    # Ví dụ "da" + "tel" + "og" = "datelog": tên loại trừ, không còn là PII theo tên.
    assume(not _ref_is_name_excluded(name))
    return name


@st.composite
def excluded_names(draw) -> str:
    return draw(with_underscores(draw(random_case(draw(st.sampled_from(DESIGN_NAME_EXCLUSIONS))))))


@st.composite
def keyword_variants(draw) -> str:
    kw = draw(st.sampled_from(DESIGN_COMMENT_KEYWORDS + UNACCENTED_COMMENT_KEYWORDS))
    kw = draw(random_case(kw))
    # Khoảng trắng giữa các từ có thể nhiều ký tự (gộp khi chuẩn hóa).
    parts = kw.split(" ")
    seps = [draw(st.sampled_from([" ", "  ", "\t", " \n "])) for _ in parts[1:]]
    kw = parts[0] + "".join(sep + p for sep, p in zip(seps, parts[1:]))
    form = draw(st.sampled_from(["NFC", "NFD"]))
    return unicodedata.normalize(form, kw)


@st.composite
def pii_comments(draw) -> str:
    kw = draw(keyword_variants())
    filler = st.text(alphabet=string.ascii_letters + string.digits + " ,.:-()", max_size=12)
    prefix = draw(st.one_of(filler, st.sampled_from(NEUTRAL_COMMENTS).map(lambda s: s + " ")))
    suffix = draw(filler)
    return prefix + kw + suffix


@st.composite
def non_pii_names(draw) -> str:
    pieces = [draw(st.sampled_from(ACCOUNT_TOKENS))]
    pieces += draw(st.lists(st.sampled_from(ACCOUNT_TOKENS + BUSINESS_PIECES), max_size=3))
    pieces = draw(st.permutations(pieces))
    cased = [draw(random_case(p)) for p in pieces]
    sep = draw(st.sampled_from(["", "_"]))
    # Ghép mảnh có thể vô tình tạo token PII (ví dụ "id" + "no"); scenarios() lọc lại.
    return sep.join(cased)


@st.composite
def non_pii_comments(draw) -> str | None:
    return draw(
        st.one_of(
            st.none(),
            st.just(""),
            st.sampled_from(NEUTRAL_COMMENTS),
            st.text(alphabet=string.ascii_letters + string.digits + " ,.:-", max_size=20).filter(
                lambda c: not _ref_has_pii_keyword_ascii(c)
            ),
        )
    )


@st.composite
def scenarios(draw):
    kind = draw(st.sampled_from(["NAME", "COMMENT", "NEGATIVE", "EXCLUDED"]))
    if kind == "NAME":
        name = draw(pii_names())
        comment = draw(st.one_of(st.none(), st.text(max_size=20)))
    elif kind == "COMMENT":
        # Tên có thể là số tài khoản hoặc tên loại trừ: từ khóa comment vẫn làm cột thành PII.
        name = draw(
            st.one_of(
                non_pii_names(),
                excluded_names(),
                st.text(alphabet=NAME_AFFIX_ALPHABET, min_size=1, max_size=12),
            )
        )
        comment = draw(pii_comments())
    elif kind == "EXCLUDED":
        name = draw(excluded_names())
        comment = draw(non_pii_comments())
    else:
        name = draw(non_pii_names().filter(lambda n: not _ref_has_pii_token(n)))
        comment = draw(non_pii_comments())
    return kind, name, comment


# Feature: dwh-phase1-database-discovery, Property 11: Phân loại PII theo token
@settings(max_examples=100, deadline=None)
@given(scenarios())
def test_p11_pii_classification_by_token(scenario) -> None:
    """**Validates: Requirements 13.1**"""
    assert set(PII_NAME_TOKENS) == set(DESIGN_NAME_TOKENS)
    assert set(NAME_TOKEN_EXCLUSIONS) == set(DESIGN_NAME_EXCLUSIONS)

    kind, name, comment = scenario
    result = classify(name, comment)

    if kind == "NAME":
        assert result.is_pii is True, (name, comment)
        assert result.reason
        # Lý do nêu một token PII có thật trong tên đã chuẩn hóa.
        matched = [t for t in DESIGN_NAME_TOKENS if f"'{t}'" in result.reason]
        assert matched and any(t in normalize_name(name) for t in matched), result.reason
    elif kind == "COMMENT":
        assert result.is_pii is True, (name, comment)
        assert result.reason
    elif kind == "EXCLUDED":
        assert result.is_pii is False, (name, comment)
        assert result.reason is None
        assert result.excluded_by in DESIGN_NAME_EXCLUSIONS
    else:
        assert result.is_pii is False, (name, comment)
        assert result.reason is None
        # Tên luôn có ít nhất một token số tài khoản: được ghi là loại trừ.
        assert result.excluded_by in ACCOUNT_TOKENS
