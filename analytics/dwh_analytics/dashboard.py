"""Ghi và mở Dashboard_HTML (dwh-html-dashboard, design mục 6; Req 1.5, 11).

I/O mỏng: không mở kết nối database hay mạng. ``write_dashboard`` chỉ ghi trong thư mục được truyền
vào (mặc định ``analytics/local/dashboard/``); ghi file tạm cùng thư mục rồi ``os.replace`` nên file cũ
giữ nguyên khi ghi lỗi. ``default_open`` chỉ được gọi bởi lệnh ``dwh_analytics dashboard --open``.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from .paths import DASHBOARD_DIR

__all__ = ["DASHBOARD_FILE_NAME", "default_open", "write_dashboard"]

DASHBOARD_FILE_NAME = "index.html"


def write_dashboard(html: str, out_dir: Path = DASHBOARD_DIR) -> Path:
    """Ghi ``html`` (UTF-8, LF) vào ``out_dir/index.html`` và trả đường dẫn; ghi đè file cũ một cách nguyên tử."""
    target_dir = Path(out_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    path = target_dir / DASHBOARD_FILE_NAME
    data = html.replace("\r\n", "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".index.", suffix=".tmp", dir=target_dir)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return path


def default_open(path: Path) -> bool:
    """Mở ``path`` bằng ứng dụng mặc định (``os.startfile``); trả ``False`` khi hệ điều hành không hỗ trợ.

    Lỗi của ``os.startfile`` được ném lại để CLI báo tên lớp lỗi (file đã ghi vẫn giữ).
    """
    startfile = getattr(os, "startfile", None)
    if startfile is None:
        return False
    startfile(str(path))
    return True
