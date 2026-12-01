"""Che Secret, host, IP literal và cổng trong output của Ops_Tool (Req 1.9, 3.7, 6.5, 13.4).

``mask_output`` là lớp che duy nhất cho Step_Log, Run_History, Ops_Report, ``run.log`` và output
console: ``masking.mask`` của Phase 1 (Secret nguyên văn và URL-encoded), rồi
``local_dwh.safe_message`` của Phase 4 (URI, IP literal, tên host loopback, cổng). Sau đó che thêm mọi
dãy dạng IPv4 còn sót (ví dụ IP nằm giữa các dấu chấm khác) và chạy ``mask`` lần cuối để chuỗi thay
thế của bước trước không ghép thành Secret.

``secrets_from_env`` chỉ lấy giá trị trong bộ nhớ; không in, không ghi giá trị nào.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence

__all__ = ["HOST_MASK", "mask_output", "secrets_from_env"]

HOST_MASK = "<host>"
_SECRET_SUFFIXES: tuple[str, ...] = ("_PASSWORD", "_HOST")
# Mọi dãy 4 nhóm số ngăn bởi dấu chấm, kể cả khi dính dấu chấm/chữ số khác hai bên.
_IPV4_ANY_RE = re.compile(r"\d{1,3}(?:\.\d{1,3}){3}")


def secrets_from_env(env: Mapping[str, str]) -> tuple[str, ...]:
    """Giá trị khác rỗng của mọi biến có tên kết thúc bằng ``_PASSWORD`` hoặc ``_HOST`` (thuần).

    Trả cả giá trị nguyên văn và giá trị đã bỏ khoảng trắng hai đầu (nếu khác), bỏ trùng, theo thứ
    tự tên biến.
    """
    out: list[str] = []
    for name in sorted(env):
        if not isinstance(name, str) or not name.upper().endswith(_SECRET_SUFFIXES):
            continue
        value = env[name]
        if not isinstance(value, str) or not value.strip():
            continue
        for candidate in (value, value.strip()):
            if candidate not in out:
                out.append(candidate)
    return tuple(out)


def mask_output(text: str, secrets: Sequence[str | None]) -> str:
    """Văn bản đã che Secret, URI, IP literal, tên host loopback và cổng (thuần)."""
    if not text:
        return "" if text is None else text
    from .reuse import reused  # import trễ: module thuần khi không cần che

    r = reused()
    usable = [s for s in secrets if s]
    out = r.mask(text, usable)
    out = r.safe_message(out, usable)
    out = _IPV4_ANY_RE.sub(HOST_MASK, out)
    return r.mask(out, usable)
