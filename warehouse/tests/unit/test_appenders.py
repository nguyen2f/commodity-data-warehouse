"""Unit test cho ``plan_*`` của ``dwh_warehouse.appenders`` trên nội dung thật của Git_Repo.

(Req 17.1, 18.8, 20.4, 22.1, 23.2.)

Chỉ đọc ``.gitignore``, ``.env.example``, ``README.md`` thật ở thư mục gốc Git_Repo; không đọc
``.env`` và không ghi vào file thật (``apply_appends`` chỉ chạy trên bản sao trong ``tmp_path``).
Mọi assert đúng cả trước lẫn sau khi Phase 2 append: khi ``plan_*`` trả chuỗi thì chuỗi đó phải là
đúng phần còn thiếu; khi trả ``None`` thì phần đó đã nằm sẵn trong file.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from dwh_warehouse.appenders import (
    APPEND_TARGETS,
    ENV_EXAMPLE_COMMENT,
    ENV_EXAMPLE_VARS,
    GITIGNORE_LINES,
    README_HEADING,
    apply_appends,
    plan_env_example,
    plan_gitignore,
    plan_readme,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
REAL_FILES = tuple(APPEND_TARGETS.values())

# Lệnh ghim phiên bản viết nguyên văn (không dựng lại từ hằng số của module) để test bắt được
# thay đổi phiên bản ngoài ý muốn (Req 17.1, 18.8).
_PINNED = (
    "uv run --no-project --python 3.12"
    " --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 --with pyyaml==6.0.2"
)
EXPECTED_VERIFY = f"{_PINNED} python -B -m dwh_warehouse verify"
EXPECTED_VERIFY_KEEP = f"{EXPECTED_VERIFY} --keep-data-dir"
EXPECTED_CLEANUP = f"{_PINNED} python -B -m dwh_warehouse cleanup"
EXPECTED_TEST = (
    f"{_PINNED} --with pytest==8.3.4 --with hypothesis==6.122.3 python -B -m pytest tests -q"
)

_IPV4 = re.compile(r"(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?![\d.])")


def _read_real(name: str) -> str:
    assert name != ".env"
    path = REPO_ROOT / name
    assert path.is_file(), f"thiếu {name} ở thư mục gốc Git_Repo"
    with open(path, "r", encoding="utf-8", newline="") as fh:
        return fh.read()


def _stat(name: str) -> tuple[int, int, bytes]:
    path = REPO_ROOT / name
    st = path.stat()
    return st.st_size, st.st_mtime_ns, path.read_bytes()


def _lines(text: str) -> list[str]:
    return text.splitlines()


@pytest.fixture(scope="module")
def real_texts() -> dict[str, str]:
    return {name: _read_real(name) for name in REAL_FILES}


# ---------------------------------------------------------------------------
# .gitignore (Req 22.1)
# ---------------------------------------------------------------------------


def test_plan_gitignore_returns_exactly_missing_pattern(real_texts: dict[str, str]) -> None:
    text = real_texts[".gitignore"]
    plan = plan_gitignore(text)
    present = any(line.strip() in ("warehouse/local/", "warehouse/local") for line in _lines(text))

    if plan is None:
        assert present
        return

    assert not present
    nl = "\r\n" if "\r\n" in text else "\n"
    prefix = "" if text == "" or text.endswith(("\n", "\r")) else nl
    assert plan == prefix + nl.join(GITIGNORE_LINES) + nl
    assert _lines(plan)[-1] == "warehouse/local/"
    assert plan.count("warehouse/local/") == 1

    combined = text + plan
    assert _lines(combined)[: len(_lines(text))] == _lines(text)
    assert "warehouse/local/" in [line.strip() for line in _lines(combined)]
    assert plan_gitignore(combined) is None


# ---------------------------------------------------------------------------
# .env.example (Req 20.4)
# ---------------------------------------------------------------------------


def _env_keys(text: str) -> list[str]:
    keys = []
    for raw in _lines(text):
        line = raw.strip()
        if line and not line.startswith("#") and "=" in line:
            keys.append(line.split("=", 1)[0].strip())
    return keys


def test_plan_env_example_only_returns_missing_dwh_vars(real_texts: dict[str, str]) -> None:
    text = real_texts[".env.example"]
    existing_keys = _env_keys(text)
    # File thật có sẵn biến nguồn; Phase 2 không được đụng tới chúng.
    assert any(k.startswith("EXCHANGE_DB_") for k in existing_keys)
    assert any(k.startswith("CCP_DB_") for k in existing_keys)

    missing = [k for k in ENV_EXAMPLE_VARS if k not in existing_keys]
    plan = plan_env_example(text)

    if plan is None:
        assert missing == []
        return

    assert missing
    plan_keys = _env_keys(plan)
    assert plan_keys == missing
    assert not any(k.startswith(("EXCHANGE_DB_", "CCP_DB_")) for k in plan_keys)
    assert not set(plan_keys) & set(existing_keys)
    for raw in _lines(plan):
        line = raw.strip()
        if line and not line.startswith("#"):
            key, value = line.split("=", 1)
            assert value == ENV_EXAMPLE_VARS[key]
            assert re.fullmatch(r"<[^<>\s]+>", value), f"{key} không dùng placeholder <...>"
    assert ENV_EXAMPLE_COMMENT in _lines(plan)
    assert plan.endswith("\n")

    combined = text + plan
    assert _lines(combined)[: len(_lines(text))] == _lines(text)
    assert plan_env_example(combined) is None


def test_env_example_has_every_dwh_var_after_plan(real_texts: dict[str, str]) -> None:
    text = real_texts[".env.example"]
    combined = text + (plan_env_example(text) or "")
    keys = _env_keys(combined)
    assert set(ENV_EXAMPLE_VARS) <= set(keys)
    assert all(keys.count(k) == 1 for k in ENV_EXAMPLE_VARS)


# ---------------------------------------------------------------------------
# README.md (Req 17.1, 18.8, 23.2, 23.3)
# ---------------------------------------------------------------------------


def _phase2_section(text: str) -> tuple[str, str | None]:
    """(mục Phase 2 sẽ có trong README, plan). Khi plan là None lấy mục đã có trong file."""
    plan = plan_readme(text)
    if plan is not None:
        return plan, plan
    lines = _lines(text)
    idx = [i for i, line in enumerate(lines) if line.strip() == README_HEADING]
    assert len(idx) == 1, "heading Phase 2 phải xuất hiện đúng một lần"
    # Mục Phase 2 dừng ở heading cấp 2 kế tiếp (``## ``) hoặc cuối file: các phase sau (Phase 3,
    # Phase 4...) nối thêm mục ``## `` riêng với lệnh uv ghim khác; ``###`` vẫn thuộc mục Phase 2.
    start = idx[0]
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
    return "\n".join(lines[start:end]) + "\n", None


def test_plan_readme_none_only_when_heading_present(real_texts: dict[str, str]) -> None:
    text = real_texts["README.md"]
    plan = plan_readme(text)
    has_heading = README_HEADING in [line.strip() for line in _lines(text)]
    assert (plan is None) == has_heading
    if plan is not None:
        assert README_HEADING not in text
        combined = text + plan
        assert combined.startswith(text)
        assert _lines(combined)[: len(_lines(text))] == _lines(text)
        assert plan_readme(combined) is None


def test_readme_section_has_pinned_uv_commands(real_texts: dict[str, str]) -> None:
    section, _ = _phase2_section(real_texts["README.md"])
    lines = [line.strip() for line in _lines(section)]

    # Plan mở đầu bằng một dòng trống phân cách với nội dung cũ; dòng có chữ đầu tiên là heading.
    assert next(line for line in lines if line) == README_HEADING
    for command in (EXPECTED_VERIFY, EXPECTED_VERIFY_KEEP, EXPECTED_CLEANUP, EXPECTED_TEST):
        assert command in lines, f"thiếu lệnh: {command}"
    assert f'{EXPECTED_TEST} -m "not embedded_pg and not git"' in lines

    # Mọi lệnh uv run trong mục Phase 2 đều ghim cùng phiên bản (Req 18.8).
    uv_lines = [line for line in lines if line.startswith("uv run")]
    assert uv_lines
    assert all(line.startswith(_PINNED) for line in uv_lines)
    assert "--keep-data-dir" in section
    assert "Compose_File" in section and "Phase 2 chưa chạy Compose_File" in section


def test_readme_section_has_no_source_names_or_ip(real_texts: dict[str, str]) -> None:
    section, _ = _phase2_section(real_texts["README.md"])
    assert not _IPV4.search(section)
    # Tên schema nguồn lấy từ placeholder của .env.example để mã test không chứa literal tên nguồn.
    env_text = real_texts[".env.example"]
    schema_values = [
        line.split("=", 1)[1].strip()
        for line in _lines(env_text)
        if line.strip().startswith("SOURCE_SCHEMA=")
    ]
    for value in schema_values:
        if value and not value.startswith("<"):
            assert not re.search(rf"\b{re.escape(value)}\b", section, re.IGNORECASE)
    for key in ENV_EXAMPLE_VARS:
        assert f"{key}=" not in section


# ---------------------------------------------------------------------------
# Không ghi file thật; apply_appends trên bản sao trong tmp_path
# ---------------------------------------------------------------------------


def test_plans_do_not_touch_real_files() -> None:
    before = {name: _stat(name) for name in REAL_FILES}
    plan_gitignore(_read_real(".gitignore"))
    plan_env_example(_read_real(".env.example"))
    plan_readme(_read_real("README.md"))
    after = {name: _stat(name) for name in REAL_FILES}
    assert after == before


def test_apply_appends_on_copy_matches_plans(real_texts: dict[str, str], tmp_path: Path) -> None:
    before_real = {name: _stat(name) for name in REAL_FILES}
    plans = {
        ".gitignore": plan_gitignore(real_texts[".gitignore"]),
        ".env.example": plan_env_example(real_texts[".env.example"]),
        "README.md": plan_readme(real_texts["README.md"]),
    }
    for name in REAL_FILES:
        (tmp_path / name).write_bytes(real_texts[name].encode("utf-8"))

    result = apply_appends(tmp_path)

    assert set(result.appended) == {n for n, p in plans.items() if p is not None}
    assert set(result.unchanged) == {n for n, p in plans.items() if p is None}
    for name in REAL_FILES:
        expected = real_texts[name] + (plans[name] or "")
        assert (tmp_path / name).read_bytes() == expected.encode("utf-8")

    again = apply_appends(tmp_path)
    assert again.appended == ()
    assert set(again.unchanged) == set(REAL_FILES)
    assert {name: _stat(name) for name in REAL_FILES} == before_real
