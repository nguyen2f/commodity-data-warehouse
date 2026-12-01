"""Unit test cho ``hygiene_p5.find_local_paths`` (task 9.4).

Mọi chuỗi giống đường dẫn tuyệt đối được ghép lúc chạy từ ký tự rời (gạch chéo ngược lấy bằng
``chr(92)``), nên file này không chứa literal nào bị chính hygiene Phase 5 báo (Req 16.5).

**Validates: Requirements 15.1, 15.5, 16.5**
"""

from __future__ import annotations

import secrets

import pytest

from dwh_ops.hygiene_p5 import find_local_paths

BS = chr(92)
COLON = ":"
SLASH = "/"


def _name() -> str:
    return "d" + secrets.token_hex(3)


def _drive_backslash() -> str:
    return "D" + COLON + BS + _name() + BS + "x.txt"


def _drive_slash() -> str:
    return "e" + COLON + SLASH + _name() + SLASH + "y"


def _unc() -> str:
    return BS * 2 + "srv" + secrets.token_hex(2) + BS + "share"


def _users_dir() -> str:
    return BS + "Users" + BS + _name()


def _home_dir() -> str:
    return SLASH + "home" + SLASH + _name()


def _escaped_drive() -> str:
    """Dạng escape trong mã nguồn (gạch chéo ngược nhân đôi)."""
    return "C" + COLON + BS * 2 + _name()


POSITIVE = {
    "drive_backslash": _drive_backslash,
    "drive_slash": _drive_slash,
    "unc": _unc,
    "users_dir": _users_dir,
    "home_dir": _home_dir,
    "escaped_drive": _escaped_drive,
}


@pytest.mark.parametrize("case", sorted(POSITIVE))
def test_positive_paths_are_detected(case: str) -> None:
    value = POSITIVE[case]()
    for line in (value, f'X = "{value}"', f"Xem `{value}` để biết thêm"):
        assert find_local_paths(line) == [1], case


NEGATIVE = {
    "relative_posix": lambda: "ops" + SLASH + "local" + SLASH + "run_history.jsonl",
    "relative_windows": lambda: "ops" + BS + "local" + BS + "health.json",
    "dot_relative": lambda: "." + SLASH + "ops" + SLASH + "jobs",
    "parent_relative": lambda: ".." + BS + "etl",
    "url_https": lambda: "https" + COLON + SLASH * 2 + "example.invalid" + SLASH + "docs",
    "url_file_like": lambda: "http" + COLON + SLASH * 2 + "example.invalid",
    "drive_alone": lambda: "Ổ C" + COLON + " còn trống 97 GB",
    "drive_alone_end": lambda: "Dung lượng trống của ổ C" + COLON,
    "time_value": lambda: "Chạy lúc 06" + COLON + "00 hằng ngày",
    "users_word": lambda: "Users và roles được tạo trên đích quản lý",
    "empty": lambda: "",
}


@pytest.mark.parametrize("case", sorted(NEGATIVE))
def test_negative_texts_are_not_detected(case: str) -> None:
    assert find_local_paths(NEGATIVE[case]()) == [], case


def test_line_numbers_sorted_unique_and_no_value_returned() -> None:
    drive = _drive_backslash()
    text = "\n".join(
        [
            "# tiêu đề",
            drive + " và " + _unc(),  # hai mẫu trên cùng một dòng → một số dòng
            "ops" + SLASH + "local",
            _home_dir(),
            "",
        ]
    )
    result = find_local_paths(text)
    assert result == [2, 4]
    assert all(isinstance(n, int) for n in result)
    assert drive not in repr(result)


def test_crlf_lines_counted_like_lf() -> None:
    text = "a\r\n" + _drive_slash() + "\r\nb\r\n"
    assert find_local_paths(text) == [2]
