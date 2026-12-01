"""Unit test cho ``plan_gitignore``, ``plan_env_example``, ``plan_readme`` trên nội dung thật
của Git_Repo (chỉ đọc).

**Validates: Requirements 1.3, 14.4, 14.5, 14.6, 21.3**

- Chỉ đọc ``.gitignore``, ``.env.example`` và ``README.md`` ở gốc Git_Repo; không bao giờ đọc ``.env``.
- Không ghi file nào: các hàm ``plan_*`` là hàm thuần, test chỉ so sánh kết quả trả về.
- Kết quả mong đợi được tính động từ nội dung file, nên assertion đúng cả trước và sau khi
  pipeline đã append vào ``.env.example``/``README.md``.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from dwh_discovery.artifact_writer import (
    DISCOVER_COMMAND,
    DOCS_ONLY_COMMAND,
    HYPOTHESIS_VERSION,
    PSYCOPG2_BINARY_VERSION,
    PYTEST_VERSION,
    README_HEADING,
    TEST_COMMAND,
    plan_env_example,
    plan_gitignore,
    plan_readme,
)
from dwh_discovery.config import OPTIONAL_VARS, RESERVED_VARS, parse_env_file

# tests/unit -> tests -> discovery -> Git_Repo
REPO_ROOT = Path(__file__).resolve().parents[3]

UV_PREFIX = "uv run --no-project --with psycopg2-binary"
TOOL_MODULE = "python -m dwh_discovery"

_IPV4_RE = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
# Gán giá trị thật cho password/host/user (placeholder ``<...>`` không tính).
_ASSIGN_RE = re.compile(r"(?i)\b\w*(?:password|passwd|pwd|host|user)\w*\s*[=:]\s*(?![<\s`])\S")
_CONN_STRING_RE = re.compile(r"(?i)\bpostgres(?:ql)?://")


def _read_repo_file(name: str) -> str:
    assert name != ".env", "test không được đọc .env"
    path = REPO_ROOT / name
    assert path.is_file(), f"không tìm thấy {name} ở gốc Git_Repo"
    return path.read_text(encoding="utf-8-sig")


@pytest.fixture(scope="module")
def gitignore_text() -> str:
    return _read_repo_file(".gitignore")


@pytest.fixture(scope="module")
def env_example_text() -> str:
    return _read_repo_file(".env.example")


@pytest.fixture(scope="module")
def readme_text() -> str:
    return _read_repo_file("README.md")


# ---------------------------------------------------------------------------
# .gitignore
# ---------------------------------------------------------------------------


def test_plan_gitignore_on_real_file_is_empty(gitignore_text: str) -> None:
    assert plan_gitignore(gitignore_text) == []


# ---------------------------------------------------------------------------
# .env.example
# ---------------------------------------------------------------------------


def test_plan_env_example_appends_exactly_missing_optional_vars(env_example_text: str) -> None:
    present = parse_env_file(env_example_text)
    expected = [f"{key}={value}" for key, value in OPTIONAL_VARS.items() if key not in present]

    lines = plan_env_example(env_example_text)

    assert lines == expected
    appended_keys = [line.partition("=")[0] for line in lines]
    assert all(key in OPTIONAL_VARS for key in appended_keys)
    assert not any(key in present for key in appended_keys)


def test_plan_env_example_never_touches_reserved_vars(env_example_text: str) -> None:
    lines = plan_env_example(env_example_text)

    assert not any(line.startswith("EXCHANGE_DB_") for line in lines)
    # Reserved_Variables đang khai báo trong file vẫn được giữ, không bị append lại.
    present = parse_env_file(env_example_text)
    for key in RESERVED_VARS:
        if key in present:
            assert not any(line.partition("=")[0] == key for line in lines)


def test_plan_env_example_is_idempotent_on_real_file(env_example_text: str) -> None:
    lines = plan_env_example(env_example_text)
    after = env_example_text.rstrip("\r\n") + "\n" + "\n".join(lines) + "\n" if lines else env_example_text

    assert plan_env_example(after) == []
    # Nội dung cũ là tiền tố của nội dung sau append (append-only).
    assert after.startswith(env_example_text.rstrip("\r\n"))


# ---------------------------------------------------------------------------
# README.md
# ---------------------------------------------------------------------------


def _command_lines(lines: list[str]) -> tuple[list[str], list[str]]:
    tool_lines = [ln.strip() for ln in lines if UV_PREFIX in ln and TOOL_MODULE in ln]
    discover = [ln for ln in tool_lines if "--docs-only" not in ln]
    docs_only = [ln for ln in tool_lines if "--docs-only" in ln]
    return discover, docs_only


def test_plan_readme_on_real_file_has_commands(readme_text: str) -> None:
    planned = plan_readme(readme_text)
    has_heading = any(ln.strip() == README_HEADING for ln in readme_text.splitlines())

    if has_heading:
        # Mục đã được append trước đó: không append lại, lệnh phải có sẵn trong README.
        assert planned == []
        source = readme_text.splitlines()
    else:
        assert README_HEADING in planned
        assert DISCOVER_COMMAND in planned
        assert DOCS_ONLY_COMMAND in planned
        source = planned

    discover, docs_only = _command_lines(source)
    assert discover, "README thiếu lệnh khám phá bằng uv run --no-project --with psycopg2-binary"
    assert docs_only, "README thiếu lệnh --docs-only bằng uv run --no-project --with psycopg2-binary"
    assert all(ln.startswith(UV_PREFIX) for ln in discover + docs_only)


def test_plan_readme_on_empty_contains_commands_and_no_secrets() -> None:
    planned = plan_readme("")

    assert planned, "README rỗng phải nhận mục Discovery_Tool"
    assert planned[0] == ""  # dòng trống phân cách với nội dung cũ
    assert README_HEADING in planned
    assert DISCOVER_COMMAND in planned
    assert DOCS_ONLY_COMMAND in planned
    assert DISCOVER_COMMAND.startswith(UV_PREFIX)
    assert DOCS_ONLY_COMMAND.startswith(UV_PREFIX)
    assert "--docs-only" in DOCS_ONLY_COMMAND

    text = "\n".join(planned)
    assert not _IPV4_RE.search(text)
    assert not _ASSIGN_RE.search(text)
    assert not _CONN_STRING_RE.search(text)

    # Áp dụng lại sau khi append là idempotent.
    assert plan_readme(text) == []


_PIN_RE = re.compile(r"--with (\S+)")
_VERSION_RE = re.compile(r"^\d+(?:\.\d+)+$")


def _pins(command: str) -> dict[str, str]:
    """``--with name==ver`` trong lệnh -> ``{name: ver}``; thiếu ``==`` thì ver là ``""``."""
    pins: dict[str, str] = {}
    for spec in _PIN_RE.findall(command):
        name, sep, ver = spec.partition("==")
        pins[name] = ver if sep else ""
    return pins


def test_commands_pin_exact_library_versions() -> None:
    for version in (PSYCOPG2_BINARY_VERSION, PYTEST_VERSION, HYPOTHESIS_VERSION):
        assert _VERSION_RE.match(version)

    expected_tool = {"psycopg2-binary": PSYCOPG2_BINARY_VERSION}
    assert _pins(DISCOVER_COMMAND) == expected_tool
    assert _pins(DOCS_ONLY_COMMAND) == expected_tool
    assert _pins(TEST_COMMAND) == {
        "psycopg2-binary": PSYCOPG2_BINARY_VERSION,
        "pytest": PYTEST_VERSION,
        "hypothesis": HYPOTHESIS_VERSION,
    }
    assert "--docs-only --meanings output\\confirmed_meanings.json" in DOCS_ONLY_COMMAND
    assert TEST_COMMAND.startswith(UV_PREFIX)
    assert TEST_COMMAND.endswith("python -m pytest tests -q")


def test_plan_readme_lists_pinned_commands() -> None:
    planned = plan_readme("")

    for command in (DISCOVER_COMMAND, DOCS_ONLY_COMMAND, TEST_COMMAND):
        assert command in planned
    # Mọi lệnh uv run trong README đều pin phiên bản bằng "==".
    uv_lines = [ln for ln in planned if ln.startswith("uv run")]
    assert len(uv_lines) == 3
    for line in uv_lines:
        assert all(ver for ver in _pins(line).values()), line
