"""Che Secret trong log và thông báo lỗi (Requirement 1.7).

Tập Secret gồm giá trị ``CCP_DB_PASSWORD`` và (khi có giá trị) ``EXCHANGE_DB_PASSWORD``.
Mỗi Secret được che ở dạng nguyên văn và các dạng URL-encoded thường gặp trong
connection string / thông báo lỗi của driver.

Thuật toán ``mask``:
1. Dựng danh sách biến thể (nguyên văn + URL-encoded), bỏ trùng, sắp theo độ dài giảm dần.
2. Tìm mọi vị trí xuất hiện (kể cả chồng lấn) của mọi biến thể trong văn bản gốc,
   gộp các khoảng giao nhau hoặc liền kề, rồi thay mỗi khoảng đã gộp bằng ``***``.
   Cách này cho kết quả như thay theo độ dài giảm dần, đồng thời xử lý đúng trường hợp
   một Secret là chuỗi con của Secret khác hoặc hai lần xuất hiện chồng lên nhau.
3. Phần văn bản nằm ngoài các khoảng khớp được giữ nguyên.
4. Nếu ``***`` ghép với ký tự lân cận tạo lại một Secret (chỉ xảy ra khi Secret chứa ``*``),
   lặp lại bước 2 trên kết quả cho tới khi không còn biến thể nào. Vòng lặp luôn dừng:
   mỗi lượt có thay đổi hoặc xóa ít nhất một ký tự khác ``*`` (``***`` không thêm ký tự
   nào như vậy), hoặc, khi mọi khoảng khớp chỉ gồm ``*``, thay khoảng dài ≥ 4 bằng 3 ký tự
   nên văn bản ngắn đi. Cặp (số ký tự khác ``*``, độ dài) giảm ngặt theo thứ tự từ điển.

Secret rỗng, hoặc chỉ gồm ký tự ``*`` đủ ngắn để là chuỗi con của ``***``, bị bỏ qua vì
không thể che có nghĩa (chuỗi thay thế luôn chứa chúng).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from urllib.parse import quote, quote_plus

MASK = "***"
_PERCENT_HEX = re.compile(r"%[0-9A-F]{2}")


def secret_variants(secrets: Iterable[str | None]) -> list[str]:
    """Trả mọi biến thể cần che của tập Secret, bỏ trùng, theo độ dài giảm dần.

    Biến thể: nguyên văn, ``quote(s, safe='')``, ``quote(s)`` (giữ ``/``), ``quote_plus(s)``,
    và bản percent-encoding với mã hex chữ thường.
    """
    found: set[str] = set()
    for s in secrets:
        if not s:
            continue
        encoded = (quote(s, safe=""), quote(s), quote_plus(s), quote_plus(s, safe="/"))
        found.add(s)
        for e in encoded:
            found.add(e)
            found.add(_PERCENT_HEX.sub(lambda m: m.group(0).lower(), e))
    usable = [v for v in found if v and v not in MASK]
    return sorted(usable, key=lambda v: (-len(v), v))


def _mask_once(text: str, variants: list[str]) -> str:
    spans: list[tuple[int, int]] = []
    for v in variants:
        start = text.find(v)
        while start != -1:
            spans.append((start, start + len(v)))
            start = text.find(v, start + 1)
    if not spans:
        return text
    spans.sort()
    merged: list[list[int]] = [list(spans[0])]
    for a, b in spans[1:]:
        last = merged[-1]
        if a <= last[1]:
            if b > last[1]:
                last[1] = b
        else:
            merged.append([a, b])
    parts: list[str] = []
    pos = 0
    for a, b in merged:
        parts.append(text[pos:a])
        parts.append(MASK)
        pos = b
    parts.append(text[pos:])
    return "".join(parts)


def _mask_with_variants(text: str, variants: list[str]) -> str:
    if not text or not variants:
        return text
    while True:  # dừng chắc chắn, xem bước 4 trong docstring module
        masked = _mask_once(text, variants)
        if masked == text:
            break
        text = masked
        if not any(v in text for v in variants):
            break
    return text


def mask(text: str, secrets: Iterable[str | None]) -> str:
    """Thay mọi lần xuất hiện của Secret (nguyên văn hoặc URL-encoded) bằng ``***``."""
    if not text:
        return text
    return _mask_with_variants(text, secret_variants(secrets))


class MaskingFilter(logging.Filter):
    """Filter logging che Secret trong message, args, exception text và stack info.

    Gắn vào mọi handler (console, ``run.log``). Message được format trước
    (``record.getMessage()``) rồi mới che, sau đó ``args`` được xóa để handler không
    format lại từ dữ liệu gốc. Traceback được format sẵn vào ``exc_text`` đã che và
    ``exc_info`` được bỏ đi, nên formatter không thể in lại traceback gốc.
    """

    def __init__(self, secrets: Iterable[str | None], name: str = "") -> None:
        super().__init__(name)
        self._variants = secret_variants(secrets)

    def _m(self, text: str) -> str:
        return _mask_with_variants(text, self._variants)

    def filter(self, record: logging.LogRecord) -> bool:
        if not self._variants:
            return True
        try:
            message = record.getMessage()
        except Exception:  # msg/args không khớp: che từng phần thay vì làm rơi bản ghi
            message = str(record.msg)
            if record.args:
                message = f"{message} {record.args!r}"
        record.msg = self._m(message)
        record.args = None

        if record.exc_info and record.exc_info[0] is not None:
            exc_text = record.exc_text or logging.Formatter().formatException(record.exc_info)
            record.exc_text = self._m(exc_text)
            record.exc_info = None
        elif record.exc_text:
            record.exc_text = self._m(record.exc_text)

        if record.stack_info:
            record.stack_info = self._m(record.stack_info)
        return True
