"""Appenders Phase 3: ``plan_gitignore``, ``plan_env_example``, ``plan_readme``, ``apply_appends`` (task 13.2).

Mọi lần ghi đều trên file trong ``tmp_path``: bản sao của ``README.md``, ``.env.example``,
``.gitignore`` thật (chỉ đọc file gốc, không bao giờ đọc ``.env``) hoặc nội dung tổng hợp. Test xác
nhận append-only (nội dung cũ là tiền tố byte của nội dung mới), idempotent (lần hai không đổi gì),
``etl/local/`` chỉ được thêm khi thiếu và ``.env.example`` chỉ nhận biến ``DWH_DB_*`` còn thiếu với
placeholder ``<...>``.

**Validates: Requirements 18.1, 19.3, 19.4, 19.5**
"""

from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path

import pytest

from etl_pipeline.hygiene_etl import (
    APPEND_TARGETS,
    ENV_EXAMPLE_VARS,
    GITIGNORE_PATTERN,
    README_HEADING,
    AppendError,
    apply_appends,
    plan_env_example,
    plan_gitignore,
    plan_readme,
)
from etl_pipeline.paths import REPO_ROOT

TARGETS = tuple(APPEND_TARGETS.values())  # .gitignore, .env.example, README.md
DWH_VARS = tuple(ENV_EXAMPLE_VARS)


def _lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines()]


def _env_keys(text: str) -> list[str]:
    return [
        line.split("=", 1)[0].strip()
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#") and "=" in line
    ]


def _bytes(root: Path) -> dict[str, bytes]:
    return {rel: (root / rel).read_bytes() for rel in TARGETS if (root / rel).exists()}


# ---------------------------------------------------------------------------
# plan_gitignore
# ---------------------------------------------------------------------------


def test_gitignore_adds_etl_local_when_missing() -> None:
    existing = ".env\nwarehouse/local/\n"
    payload = plan_gitignore(existing)
    assert payload is not None
    assert GITIGNORE_PATTERN in _lines(payload)
    assert plan_gitignore(existing + payload) is None


@pytest.mark.parametrize("line", ["etl/local/", "etl/local", "/etl/local/", "/etl/local", "  etl/local/  "])
def test_gitignore_unchanged_when_pattern_present(line: str) -> None:
    assert plan_gitignore(f".env\n{line}\n*.log\n") is None


def test_gitignore_commented_pattern_does_not_count() -> None:
    payload = plan_gitignore("# etl/local/\n")
    assert payload is not None and GITIGNORE_PATTERN in _lines(payload)


def test_gitignore_missing_final_newline_and_crlf() -> None:
    assert plan_gitignore(".env").startswith("\n")
    crlf = plan_gitignore(".env\r\nwarehouse/local/\r\n")
    assert crlf is not None
    assert crlf.endswith("\r\n")
    assert "\n" not in crlf.replace("\r\n", "")


# ---------------------------------------------------------------------------
# plan_env_example
# ---------------------------------------------------------------------------


def test_env_example_adds_only_missing_vars_with_placeholders() -> None:
    existing = "CCP_DB_HOST=<host>\nDWH_DB_HOST=<host_dwh>\nexport DWH_DB_PORT=<cong>\n# DWH_DB_USER=<user>\n"
    payload = plan_env_example(existing)
    assert payload is not None
    added = _env_keys(payload)
    assert added == [k for k in DWH_VARS if k not in ("DWH_DB_HOST", "DWH_DB_PORT")]
    assert "DWH_DB_USER" in added  # dòng comment không tính là đã có
    for line in payload.splitlines():
        if "=" in line and not line.startswith("#"):
            value = line.split("=", 1)[1]
            assert value.startswith("<") and value.endswith(">")
    assert plan_env_example(existing + payload) is None


def test_env_example_unchanged_when_all_present() -> None:
    existing = "".join(f"{k}=<x>\n" for k in DWH_VARS)
    assert plan_env_example(existing) is None


def test_env_example_empty_file_gets_all_vars() -> None:
    payload = plan_env_example("")
    assert payload is not None
    assert _env_keys(payload) == list(DWH_VARS)
    assert not payload.startswith("\n")


# ---------------------------------------------------------------------------
# plan_readme
# ---------------------------------------------------------------------------


def test_readme_appends_section_once(reused) -> None:  # noqa: ANN001
    existing = "# Dự án\n\nNội dung cũ.\n"
    payload = plan_readme(existing)
    assert payload is not None
    assert payload.startswith("\n" + README_HEADING)
    assert plan_readme(existing + payload) is None
    # README Phase 3 không chứa IP nội bộ, URI kết nối hay phép gán mật khẩu (Req 19.5).
    assert reused.find_private_ips(payload) == []
    assert reused.find_secrets("README.md", payload, []) == []


def test_readme_heading_present_unchanged() -> None:
    assert plan_readme(f"# Dự án\n\n{README_HEADING}\n\nĐã có.\n") is None


# ---------------------------------------------------------------------------
# apply_appends
# ---------------------------------------------------------------------------


def _assert_append_only(before: dict[str, bytes], after: dict[str, bytes]) -> None:
    for rel, old in before.items():
        assert after[rel].startswith(old), f"{rel} bị ghi đè hoặc xóa dòng"


def test_apply_appends_on_copies_of_real_root_files(tmp_path: Path) -> None:
    real_hash = {rel: hashlib.sha256((REPO_ROOT / rel).read_bytes()).hexdigest() for rel in TARGETS}
    root = tmp_path / "repo"
    root.mkdir()
    for rel in TARGETS:
        shutil.copyfile(REPO_ROOT / rel, root / rel)
    before = _bytes(root)

    first = apply_appends(root)
    after = _bytes(root)
    _assert_append_only(before, after)
    assert set(first.appended) | set(first.unchanged) == set(TARGETS)
    for rel in first.unchanged:
        assert after[rel] == before[rel]
    gitignore = after[".gitignore"].decode("utf-8")
    assert GITIGNORE_PATTERN in _lines(gitignore)
    env_example = after[".env.example"].decode("utf-8")
    assert set(DWH_VARS) <= set(_env_keys(env_example))
    assert README_HEADING in _lines(after["README.md"].decode("utf-8"))

    second = apply_appends(root)
    assert second.appended == ()
    assert second.env_vars_added == ()
    assert set(second.unchanged) == set(TARGETS)
    assert _bytes(root) == after
    # File gốc của Git_Repo không bị chạm.
    assert {rel: hashlib.sha256((REPO_ROOT / rel).read_bytes()).hexdigest() for rel in TARGETS} == real_hash


def test_apply_appends_partial_env_example(tmp_path: Path) -> None:
    (tmp_path / ".gitignore").write_bytes(b".env\r\netl/local/\r\n")
    (tmp_path / ".env.example").write_bytes(b"CCP_DB_HOST=<host>\nDWH_DB_HOST=<host_dwh>\nDWH_DB_NAME=<db>")
    (tmp_path / "README.md").write_bytes(b"# Repo\n")
    before = _bytes(tmp_path)

    res = apply_appends(tmp_path)

    assert res.appended == (".env.example", "README.md")
    assert res.unchanged == (".gitignore",)
    assert res.env_vars_added == tuple(k for k in DWH_VARS if k not in ("DWH_DB_HOST", "DWH_DB_NAME"))
    after = _bytes(tmp_path)
    _assert_append_only(before, after)
    assert after[".gitignore"] == before[".gitignore"]
    env_text = after[".env.example"].decode("utf-8")
    assert "DWH_DB_NAME=<db>\n" in env_text  # thêm xuống dòng trước khi append
    keys = _env_keys(env_text)
    assert all(keys.count(k) == 1 for k in DWH_VARS)

    again = apply_appends(tmp_path)
    assert again.appended == ()
    assert _bytes(tmp_path) == after


def test_apply_appends_creates_missing_files(tmp_path: Path) -> None:
    res = apply_appends(tmp_path)
    assert res.appended == TARGETS
    assert res.env_vars_added == DWH_VARS
    assert GITIGNORE_PATTERN in _lines((tmp_path / ".gitignore").read_text(encoding="utf-8"))
    assert apply_appends(tmp_path).appended == ()


def test_apply_appends_rejects_non_directory_root(tmp_path: Path) -> None:
    missing = tmp_path / "khong_co"
    with pytest.raises(AppendError):
        apply_appends(missing)
    assert not missing.exists()


def test_apply_appends_rejects_symlink_target(tmp_path: Path) -> None:
    real = tmp_path / "real_gitignore"
    real.write_text(".env\n", encoding="utf-8")
    root = tmp_path / "repo"
    root.mkdir()
    try:
        os.symlink(real, root / ".gitignore")
    except (OSError, NotImplementedError):
        pytest.skip("hệ điều hành không cho tạo symlink")
    with pytest.raises(AppendError):
        apply_appends(root)
    assert real.read_text(encoding="utf-8") == ".env\n"
