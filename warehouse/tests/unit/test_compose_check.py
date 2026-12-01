"""Unit test cho ``docker-compose.yml`` thật (Req 20.4, 20.5, 22.9; design mục 12, D19, D20).

- Compose_File được đọc bằng ``parse_compose_text`` (``yaml.safe_load``) rồi ``check_compose``;
  không chạy ``docker``.
- ``.env.example`` chỉ được đọc (không ghi). Tập biến được tính trên nội dung đã áp dụng
  ``plan_env_example`` trong bộ nhớ, nên assert đúng cả trước lẫn sau khi Phase 2 append.
- Không đọc ``.env``. Quét Phase 1 chạy với tập Secret rỗng, chỉ để kiểm tra quy tắc mẫu.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from dwh_warehouse.appenders import ENV_EXAMPLE_VARS, plan_env_example
from dwh_warehouse.compose_check import (
    check_compose,
    example_var_names,
    parse_compose_text,
    referenced_variables,
)
from dwh_warehouse.hygiene import COMPOSE_RELPATH, reclassify_compose, scan_text
from dwh_warehouse.models import HygieneFinding, ScanSecrets
from dwh_warehouse.paths import COMPOSE_PATH, REPO_ROOT
from dwh_warehouse.phase1 import load_phase1_modules

ENV_EXAMPLE_PATH = REPO_ROOT / ".env.example"

# Dòng ``<KHÓA chứa PASSWORD>: ${TÊN}`` trong YAML (D19: chỉ dạng tham chiếu biến thuần).
_PASSWORD_REF_LINE = re.compile(r"^\s*[A-Z_]*PASSWORD\s*:\s*\$\{[A-Z_][A-Z0-9_]*\}\s*$")


def _read(path: Path) -> str:
    # newline="" giữ nguyên \r\n như appenders đọc file.
    with open(path, "r", encoding="utf-8", newline="") as fh:
        return fh.read()


@pytest.fixture(scope="module")
def compose_text() -> str:
    return _read(COMPOSE_PATH)


@pytest.fixture(scope="module")
def compose_doc(compose_text: str) -> object:
    return parse_compose_text(compose_text)


@pytest.fixture(scope="module")
def example_vars_after_append() -> frozenset[str]:
    """Tên biến của ``.env.example`` sau ``plan_env_example`` (chỉ trong bộ nhớ)."""
    text = _read(ENV_EXAMPLE_PATH)
    payload = plan_env_example(text)
    return example_var_names(text + (payload or ""))


def test_env_example_after_append_has_all_dwh_vars(example_vars_after_append: frozenset[str]) -> None:
    assert set(ENV_EXAMPLE_VARS) <= example_vars_after_append


def test_real_compose_has_no_findings(compose_doc: object, example_vars_after_append: frozenset[str]) -> None:
    assert check_compose(compose_doc, example_vars_after_append) == []


def test_real_compose_references_only_dwh_vars(compose_text: str) -> None:
    # ``$${...}`` trong healthcheck là ``$`` thoát, không phải tham chiếu.
    refs = set(referenced_variables(compose_text))
    assert refs == set(ENV_EXAMPLE_VARS)


def test_check_detects_vars_missing_from_example(
    compose_doc: object, example_vars_after_append: frozenset[str]
) -> None:
    # Bỏ biến DWH khỏi tập: mỗi biến còn thiếu bị báo đúng một lần, không có mã khác.
    without_dwh = example_vars_after_append - set(ENV_EXAMPLE_VARS)
    findings = check_compose(compose_doc, without_dwh)
    assert {f.code for f in findings} == {"ENV_VAR_NOT_IN_EXAMPLE"}
    assert len(findings) == len(ENV_EXAMPLE_VARS)
    for f in findings:
        assert any(f"biến {name} " in f.detail for name in ENV_EXAMPLE_VARS)


def test_real_compose_passes_phase1_private_ip_scan(compose_text: str) -> None:
    mods = load_phase1_modules()
    assert mods.find_private_ips(compose_text) == []


def test_real_compose_phase1_secret_hits_are_env_references(compose_text: str) -> None:
    mods = load_phase1_modules()
    hits = mods.find_secrets(COMPOSE_RELPATH, compose_text, [])
    lines = compose_text.split("\n")
    expected_lines = {
        n for n, line in enumerate(lines, start=1) if _PASSWORD_REF_LINE.match(line.rstrip("\r"))
    }
    # POSTGRES_PASSWORD và PGADMIN_DEFAULT_PASSWORD.
    assert len(expected_lines) == 2
    assert {h.kind for h in hits} == {"PASSWORD_ASSIGNMENT"}
    assert {h.line for h in hits} == expected_lines

    as_hygiene = [HygieneFinding(file=h.file, line=h.line, kind=h.kind, severity="ERROR") for h in hits]
    reclassified = reclassify_compose(as_hygiene, COMPOSE_RELPATH, compose_text)
    assert {(f.kind, f.severity) for f in reclassified} == {("ENV_VAR_REFERENCE", "INFO")}
    assert {f.line for f in reclassified} == expected_lines


def test_real_compose_hygiene_scan_has_no_errors(compose_text: str) -> None:
    mods = load_phase1_modules()
    findings = scan_text(
        COMPOSE_RELPATH, compose_text, ScanSecrets(), mods.find_secrets, mods.find_private_ips
    )
    assert [f for f in findings if f.severity != "INFO"] == []
    assert {f.kind for f in findings} == {"ENV_VAR_REFERENCE"}
