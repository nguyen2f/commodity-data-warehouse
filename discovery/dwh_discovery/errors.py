"""Exception dùng chung, không phụ thuộc ``psycopg2``.

Module này nhẹ để các module logic thuần (``measure``, ``profiler``...) và chế độ
``--docs-only`` import được mà không kéo theo ``psycopg2``. ``connection.py`` re-export
``QueryTimeout`` nên mã hiện có ``from dwh_discovery.connection import QueryTimeout`` vẫn dùng được.
"""

from __future__ import annotations

__all__ = ["QueryTimeout"]


class QueryTimeout(Exception):
    """Câu lệnh vượt ``statement_timeout`` (``QueryCanceled``) hoặc ``lock_timeout``
    (``LockNotAvailable``). Caller (``measure.run_with_fallback``) quyết định fallback."""

    def __init__(self, qid: str, detail_masked: str | None = None, *, kind: str = "STATEMENT") -> None:
        self.qid = qid
        self.detail_masked = detail_masked
        self.kind = kind  # "STATEMENT" | "LOCK"
        super().__init__(f"{qid} timeout ({kind})" + (f": {detail_masked}" if detail_masked else ""))
