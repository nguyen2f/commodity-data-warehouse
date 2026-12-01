"""Committable_Fingerprint (Req 13.3, 12.3; design D17).

``fingerprint`` là SHA-256 của các dòng ``<đường dẫn POSIX>\\0<sha256 nội dung dạng hex>\\n`` sắp theo
đường dẫn. ``committable_entries`` lấy danh sách Committable_File bằng đúng một lệnh git chỉ đọc
``git ls-files -z --cached --others --exclude-standard`` qua ``GitRunner`` của Phase 1 (Git guard), rồi
đọc nội dung từng file. Module không gọi lệnh git nào khác và không import ``subprocess``.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from pathlib import Path, PurePosixPath
from typing import Any

__all__ = ["LS_FILES_ARGS", "FingerprintError", "committable_entries", "fingerprint", "parse_ls_files"]

LS_FILES_ARGS: tuple[str, ...] = ("ls-files", "-z", "--cached", "--others", "--exclude-standard")


class FingerprintError(RuntimeError):
    """Không lấy được danh sách Committable_File. ``code`` là mã ngắn, không có Secret hay đường dẫn."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def fingerprint(entries: Iterable[tuple[str, bytes]]) -> str:
    """Băm SHA-256 xác định của tập (đường dẫn, nội dung) (thuần).

    Thứ tự đầu vào không ảnh hưởng kết quả; đường dẫn trùng raise ``ValueError``.
    """
    items: dict[str, bytes] = {}
    for path, content in entries:
        key = str(path)
        if key in items:
            raise ValueError("DUPLICATE_PATH")
        items[key] = bytes(content)
    outer = hashlib.sha256()
    for key in sorted(items):
        outer.update(key.encode("utf-8"))
        outer.update(b"\x00")
        outer.update(hashlib.sha256(items[key]).hexdigest().encode("ascii"))
        outer.update(b"\n")
    return outer.hexdigest()


def parse_ls_files(stdout: bytes) -> list[str]:
    """Đường dẫn POSIX tương đối từ output ``ls-files -z`` (thuần): bỏ phần tử rỗng, bỏ trùng, sắp xếp."""
    out: set[str] = set()
    for raw in bytes(stdout).split(b"\x00"):
        if not raw:
            continue
        path = raw.decode("utf-8", errors="surrogateescape")
        pure = PurePosixPath(path)
        if pure.is_absolute() or ".." in pure.parts:
            raise FingerprintError("LS_FILES_PATH_INVALID")
        out.add(pure.as_posix())
    return sorted(out)


def committable_entries(repo_root: Path, git_runner: Any) -> list[tuple[str, bytes]]:
    """(đường dẫn POSIX, nội dung) của mọi Committable_File trong ``repo_root``.

    ``git_runner`` có API ``run(args, stdin=None)`` như ``GitRunner`` của Phase 1 (lệnh bị Git guard từ
    chối thì ``GitGuardViolation`` lan ra). Lệnh git thất bại → ``FingerprintError("GIT_LS_FILES_FAILED")``.
    File có trong index nhưng đã bị xóa khỏi cây làm việc được bỏ qua (sự vắng mặt của nó vẫn làm
    fingerprint đổi).
    """
    result = git_runner.run(list(LS_FILES_ARGS))
    if not getattr(result, "ok", False):
        raise FingerprintError("GIT_LS_FILES_FAILED")
    root = Path(repo_root)
    entries: list[tuple[str, bytes]] = []
    for rel in parse_ls_files(result.stdout or b""):
        path = root.joinpath(*PurePosixPath(rel).parts)
        if not path.is_file():
            continue
        entries.append((rel, path.read_bytes()))
    return entries
