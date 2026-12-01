"""PII classifier (Req 13.1).

Đánh dấu một cột là PII_Column khi tên cột hoặc comment cột cho thấy cột chứa số
CMND/CCCD/hộ chiếu, số điện thoại, email cá nhân, địa chỉ cá nhân hoặc ngày sinh.

Quy tắc (design, component 8):
- Tên cột được chuẩn hóa: lower-case (casefold), bỏ ``_``. Cột là PII khi tên đã chuẩn hóa
  chứa một token trong ``PII_NAME_TOKENS`` (so khớp chuỗi con, nên tiền tố/hậu tố bất kỳ
  vẫn bị bắt).
- Comment được chuẩn hóa: casefold, bỏ dấu tiếng Việt (``đ`` -> ``d``), gộp khoảng trắng.
  Cột là PII khi comment chứa một từ khóa trong ``PII_COMMENT_KEYWORDS`` (so khớp cả dạng
  có dấu lẫn không dấu, vì từ khóa cũng được chuẩn hóa cùng cách).
- Loại trừ: tên cột chứa token số tài khoản/mã nghiệp vụ (``ACCOUNT_EXCLUSION_TOKENS``) mà
  không chứa token PII và comment không có từ khóa PII thì không phải PII. Số tài khoản và
  mã định danh nghiệp vụ không thuộc PII_Column.
- Loại trừ theo tên (``NAME_TOKEN_EXCLUSIONS``): tên cột đã chuẩn hóa **bằng** một tên
  trong danh sách (ví dụ ``datelog`` chứa ``tel`` ngẫu nhiên) thì bỏ qua quy tắc token tên.
  Comment có từ khóa PII vẫn làm cột thành PII.
- Thiên về an toàn: comment có từ khóa PII luôn làm cột thành PII, kể cả khi tên cột là số
  tài khoản. Dương tính giả được chấp nhận; lý do được ghi để Data_Engineer rà soát.

Module thuần, không truy cập DB. Lý do chỉ chứa token/từ khóa cố định của module, không
chứa giá trị dữ liệu.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from .models import TableInfo

# Token tên cột (đã lower-case, không có "_"). Sắp xếp dài trước để lý do cụ thể nhất
# (ví dụ "telephone" thay vì "tel", "email" thay vì "mail").
PII_NAME_TOKENS: tuple[str, ...] = tuple(
    sorted(
        (
            "cmnd", "cccd", "idcode", "idno", "identity", "passport", "hochieu",
            "phone", "mobile", "tel", "telephone", "fax",
            "email", "mail",
            "address", "addr", "diachi",
            "birthday", "birthdate", "dob", "ngaysinh",
        ),
        key=lambda t: (-len(t), t),
    )
)

# Từ khóa comment (dạng gốc có dấu; so khớp sau khi chuẩn hóa nên dạng không dấu cũng khớp).
PII_COMMENT_KEYWORDS: tuple[str, ...] = (
    "CMND", "CCCD", "hộ chiếu", "điện thoại", "di động", "email", "địa chỉ", "ngày sinh",
)

# Token số tài khoản / mã nghiệp vụ được loại trừ khi không có token PII.
ACCOUNT_EXCLUSION_TOKENS: tuple[str, ...] = ("accountno", "account", "custodycd", "acct")

# Tên cột (đã chuẩn hóa) không phải PII nhưng tình cờ chứa token PII ngắn. So khớp bằng
# nhau, không phải chuỗi con. Chỉ bỏ qua quy tắc token tên; comment PII vẫn thắng.
# - "datelog": timestamp ghi log, chứa "tel" ngẫu nhiên (Data_Engineer xác nhận).
NAME_TOKEN_EXCLUSIONS: frozenset[str] = frozenset({"datelog"})

_WS_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class PiiResult:
    """Kết quả phân loại một cột.

    ``reason`` chỉ có khi ``is_pii``; ``excluded_by`` ghi token loại trừ khi cột được xác
    định là số tài khoản/mã nghiệp vụ không phải PII, hoặc tên trong
    ``NAME_TOKEN_EXCLUSIONS`` khi cột được loại trừ theo tên.
    """

    is_pii: bool
    reason: str | None
    excluded_by: str | None = None


def normalize_name(column_name: str) -> str:
    """Tên cột lower-case (casefold), bỏ ``_``."""
    return column_name.casefold().replace("_", "")


def normalize_text(text: str) -> str:
    """Casefold, bỏ dấu tiếng Việt (``đ`` -> ``d``), gộp khoảng trắng thành một dấu cách."""
    folded = text.casefold().replace("đ", "d")
    decomposed = unicodedata.normalize("NFD", folded)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    stripped = unicodedata.normalize("NFC", stripped)
    return _WS_RE.sub(" ", stripped).strip()


_NORMALIZED_COMMENT_KEYWORDS: tuple[tuple[str, str], ...] = tuple(
    (kw, normalize_text(kw)) for kw in PII_COMMENT_KEYWORDS
)


def find_name_token(column_name: str) -> str | None:
    """Token PII đầu tiên (dài nhất) có trong tên cột đã chuẩn hóa, hoặc ``None``."""
    name = normalize_name(column_name)
    for token in PII_NAME_TOKENS:
        if token in name:
            return token
    return None


def find_comment_keyword(comment: str | None) -> str | None:
    """Từ khóa PII (dạng gốc) đầu tiên có trong comment đã chuẩn hóa, hoặc ``None``."""
    if not comment:
        return None
    text = normalize_text(comment)
    for original, normalized in _NORMALIZED_COMMENT_KEYWORDS:
        if normalized in text:
            return original
    return None


def find_exclusion_token(column_name: str) -> str | None:
    """Token số tài khoản/mã nghiệp vụ đầu tiên có trong tên cột đã chuẩn hóa."""
    name = normalize_name(column_name)
    for token in ACCOUNT_EXCLUSION_TOKENS:
        if token in name:
            return token
    return None


def find_name_exclusion(column_name: str) -> str | None:
    """Tên trong ``NAME_TOKEN_EXCLUSIONS`` bằng tên cột đã chuẩn hóa, hoặc ``None``."""
    name = normalize_name(column_name)
    return name if name in NAME_TOKEN_EXCLUSIONS else None


def classify(column_name: str, comment: str | None) -> PiiResult:
    """Phân loại PII cho một cột theo tên và comment (Req 13.1)."""
    name_exclusion = find_name_exclusion(column_name)
    token = None if name_exclusion is not None else find_name_token(column_name)
    if token is not None:
        return PiiResult(True, f"tên cột chứa token PII '{token}'")
    keyword = find_comment_keyword(comment)
    if keyword is not None:
        return PiiResult(True, f"comment chứa từ khóa PII '{keyword}'")
    return PiiResult(False, None, name_exclusion or find_exclusion_token(column_name))


def apply_pii(table: TableInfo) -> list[str]:
    """Đặt ``is_pii``/``pii_reason`` cho mọi cột của bảng; trả tên các cột PII.

    Cột đã có ``is_pii = True`` (ví dụ do Data_Engineer xác nhận) giữ nguyên cờ và lý do:
    classifier không bao giờ gỡ cờ PII.
    """
    pii_columns: list[str] = []
    for col in table.columns:
        if col.is_pii:
            pii_columns.append(col.name)
            continue
        result = classify(col.name, col.comment)
        col.is_pii = result.is_pii
        col.pii_reason = result.reason
        if result.is_pii:
            pii_columns.append(col.name)
    return pii_columns


__all__ = [
    "ACCOUNT_EXCLUSION_TOKENS",
    "NAME_TOKEN_EXCLUSIONS",
    "PII_COMMENT_KEYWORDS",
    "PII_NAME_TOKENS",
    "PiiResult",
    "apply_pii",
    "classify",
    "find_comment_keyword",
    "find_exclusion_token",
    "find_name_exclusion",
    "find_name_token",
    "normalize_name",
    "normalize_text",
]
