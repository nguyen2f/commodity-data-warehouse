"""Unit test hygiene và tài liệu của dwh-env-config (Req 11.1, 11.2, 11.3, 12.1–12.5).

- ``REQUIRED_IGNORED`` của Phase 5 chứa đường dẫn của cả ba môi trường ``dev``, ``stg``, ``uat``.
- ``find_env_map_keys`` báo khóa ngoài Req 1.1 trong map mẫu chỉ bằng số dòng và loại; Environment_Map_File
  thật ``config/environments.json`` đạt (không khóa lạ, không Secret/IP/host/đường dẫn máy).
- Mục "Môi trường theo nhánh" của ``ops/README.md``, ``README.md`` và ``ops/PROMOTION_CHECKLIST.md`` có đủ
  chủ đề bắt buộc, không chứa host, IP, Secret hay đường dẫn máy; ``check_checklist`` đạt.

Không chạy CLI hygiene, không gọi git, không đọc Env_Secret_File, không kết nối database. Tên khóa lạ
trong map mẫu sinh lúc chạy.
"""

from __future__ import annotations

import json
import secrets
from pathlib import Path
from typing import Any

import pytest

from dwh_ops import promotion as pm
from dwh_ops.hygiene_p5 import ENV_MAP_RELPATH, REQUIRED_IGNORED, find_env_map_keys, find_local_paths
from dwh_ops.paths import PROMOTION_CHECKLIST_PATH, REPO_ROOT, environment

ENVS = ("dev", "stg", "uat")
SECTION_TITLE = "Môi trường theo nhánh"


def _rel(path: Path) -> str:
    return path.relative_to(REPO_ROOT).as_posix()


# ---------------------------------------------------------------------------
# REQUIRED_IGNORED và .gitignore (Req 11.1, 11.2)
# ---------------------------------------------------------------------------


def test_valid_envs_are_the_three_environments() -> None:
    assert tuple(environment.VALID_ENVS) == ENVS


def test_required_ignored_covers_all_three_envs() -> None:
    per_env = len(REQUIRED_IGNORED) // len(ENVS)
    assert per_env * len(ENVS) == len(REQUIRED_IGNORED) == 21
    assert len(set(REQUIRED_IGNORED)) == len(REQUIRED_IGNORED)
    for i, env in enumerate(ENVS):
        roots = environment.roots_for(env, REPO_ROOT)
        prefixes = (_rel(roots.ops_local) + "/", _rel(roots.docs) + "/")
        chunk = REQUIRED_IGNORED[i * per_env : (i + 1) * per_env]
        assert all(p.startswith(prefixes) for p in chunk), (env, chunk)
        assert any(p.startswith(prefixes[0]) for p in chunk), env
        assert any(p.startswith(prefixes[1]) for p in chunk), env


def test_required_ignored_same_relative_files_per_env() -> None:
    per_env = len(REQUIRED_IGNORED) // len(ENVS)

    def tails(i: int) -> list[str]:
        return [p.split("/", 1)[1] if p.startswith("docs") else p.split("/", 2)[2]
                for p in REQUIRED_IGNORED[i * per_env : (i + 1) * per_env]]

    assert tails(0) == tails(1) == tails(2)


def test_required_ignored_namespaced_paths_use_env_suffix() -> None:
    for env in ("stg", "uat"):
        assert any(p.startswith(f"ops/local.{env}/") for p in REQUIRED_IGNORED), env
        assert any(p.startswith(f"docs.{env}/") for p in REQUIRED_IGNORED), env


def test_gitignore_has_namespaced_patterns() -> None:
    lines = {line.strip() for line in (REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()}
    for pattern in ("discovery/output.*/", "warehouse/local.*/", "etl/local.*/", "analytics/local.*/",
                    "ops/local.*/", "/docs.*/"):
        assert pattern in lines, pattern


# ---------------------------------------------------------------------------
# Environment_Map_File: khóa lạ (Req 11.3)
# ---------------------------------------------------------------------------


def _real_map_text() -> str:
    return (REPO_ROOT / ENV_MAP_RELPATH).read_text(encoding="utf-8")


def _key() -> str:
    return "k" + secrets.token_hex(4)


def _assert_no_names(findings: list[tuple[int | None, str]], *names: str) -> None:
    for item in findings:
        assert len(item) == 2
        line, kind = item
        assert line is None or isinstance(line, int)
        assert kind in ("ENV_MAP_UNKNOWN_KEY", "ENV_MAP_INVALID")
    text = repr(findings)
    for name in names:
        assert name not in text


def test_real_map_has_no_unknown_keys() -> None:
    assert find_env_map_keys(_real_map_text()) == []


def test_real_map_validates() -> None:
    env_map = environment.load_map(REPO_ROOT)
    assert env_map is not None


def test_real_map_has_no_secret_ip_host_or_local_path(reused: Any) -> None:
    text = _real_map_text()
    assert reused.find_secrets(ENV_MAP_RELPATH, text, []) == []
    assert reused.find_private_ips(text) == []
    assert reused.find_host_literals(text) == []
    assert find_local_paths(text) == []


@pytest.mark.parametrize("where", ["root", "rule", "env_config", "env_name"])
def test_unknown_key_reported_with_line_only(where: str) -> None:
    doc = json.loads(_real_map_text())
    name, value = _key(), "v" + secrets.token_hex(4)
    if where == "root":
        doc[name] = value
    elif where == "rule":
        doc["branches"][1][name] = value
    elif where == "env_config":
        doc["environments"]["stg"][name] = value
    else:
        doc["environments"][name] = {"lookback_days": 7}
    text = json.dumps(doc, indent=2)
    findings = find_env_map_keys(text)
    expected_line = next(i for i, line in enumerate(text.splitlines(), start=1) if json.dumps(name) in line)
    assert findings == [(expected_line, "ENV_MAP_UNKNOWN_KEY")]
    _assert_no_names(findings, name, value)


def test_several_unknown_keys_sorted_by_line() -> None:
    doc = json.loads(_real_map_text())
    a, b = _key(), _key()
    doc[a] = 1
    doc["environments"]["uat"][b] = 2
    text = json.dumps(doc, indent=2)
    findings = find_env_map_keys(text)
    assert [kind for _, kind in findings] == ["ENV_MAP_UNKNOWN_KEY", "ENV_MAP_UNKNOWN_KEY"]
    lines = [line for line, _ in findings]
    assert lines == sorted(lines) and None not in lines
    _assert_no_names(findings, a, b)


@pytest.mark.parametrize("text", ["{", "[]", "1", ""])
def test_non_object_map_is_invalid(text: str) -> None:
    assert find_env_map_keys(text) == [(None, "ENV_MAP_INVALID")]


def test_bom_map_is_accepted() -> None:
    assert find_env_map_keys("\ufeff" + _real_map_text()) == []


# ---------------------------------------------------------------------------
# Tài liệu (Req 12.1–12.5)
# ---------------------------------------------------------------------------


def _section(relpath: str) -> str:
    """Mục cấp 2 có tiêu đề chứa ``SECTION_TITLE`` tới trước heading cấp 1–2 kế tiếp ngoài khối code."""
    lines = (REPO_ROOT / relpath).read_text(encoding="utf-8").lstrip("\ufeff").splitlines()
    out: list[str] = []
    inside = in_fence = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
        elif not in_fence and (line.startswith("## ") or line.startswith("# ")):
            if inside:
                break
            inside = line.startswith("## ") and SECTION_TITLE in line
        if inside:
            out.append(line)
    assert out, f"{relpath}: thiếu mục {SECTION_TITLE}"
    return "\n".join(out)


OPS_README_TOPICS = (
    "`dev`", "`feature/*`", "`stg`", "`uat`", "merge",
    "config/environments.json", "giống nhau trên mọi nhánh",
    ".env.stg", ".env.uat", "ENV_LABEL",
    "discovery/output.stg/", "warehouse/local.stg/", "etl/local.stg/", "analytics/local.stg/",
    "ops/local.stg/", "docs.stg/",
    "etl_pipeline dwh-stop", "dwh_ops env", "--expect-env", "DWH_ENV_EXPECTED",
    ".dwh_env.json", "ENV_REFUSED", "ENVIRONMENT <Env_Label>",
    "`prod` không được hỗ trợ",
    "Chạy lần đầu", "Discovery_Tool read-only", "confirmed_meanings.json", "source_mapping.json",
    "dwh_ops run --job daily_chain",
    "STG/UAT chỉ được truy vấn sau khi checkout",
    "Tool không tạo, checkout",
)

ROOT_README_TOPICS = (
    "config/environments.json", "`feature/*`", "`stg`", "`uat`",
    ".env.stg", ".env.uat", "ENV_LABEL", ".dwh_env.json", "ENV_REFUSED",
    "dwh_ops env", "--expect-env", "`prod` không được hỗ trợ",
    "STG/UAT chỉ được truy vấn sau khi checkout", "Tool không tạo, checkout hay đổi nhánh",
    "ops/README.md",
)

CHECKLIST_TOPICS = (
    "PC_ENVIRONMENT", "config/environments.json", "dwh_ops env", ".env.stg", "ENV_LABEL",
    "etl_pipeline dwh-stop", "--expect-env", "`prod` không được hỗ trợ",
)


@pytest.mark.parametrize(("relpath", "topics"), [
    ("ops/README.md", OPS_README_TOPICS),
    ("README.md", ROOT_README_TOPICS),
    ("ops/PROMOTION_CHECKLIST.md", CHECKLIST_TOPICS),
])
def test_doc_section_has_required_topics(relpath: str, topics: tuple[str, ...]) -> None:
    text = _section(relpath)
    missing = [t for t in topics if t not in text]
    assert not missing, (relpath, missing)


@pytest.mark.parametrize("relpath", ["ops/README.md", "README.md", "ops/PROMOTION_CHECKLIST.md"])
def test_doc_section_has_no_host_ip_secret_or_local_path(reused: Any, relpath: str) -> None:
    text = _section(relpath)
    assert reused.find_secrets(relpath, text, []) == []
    assert reused.find_private_ips(text) == []
    assert reused.find_host_literals(text) == []
    assert find_local_paths(text) == []
    assert ("local" + "host") not in text.lower()  # ghép lúc chạy: file này cũng nằm trong phạm vi hygiene


def test_checklist_heading_required_and_present() -> None:
    assert SECTION_TITLE in pm.REQUIRED_CHECKLIST_HEADINGS
    text = Path(PROMOTION_CHECKLIST_PATH).read_text(encoding="utf-8")
    assert SECTION_TITLE.casefold() in pm.checklist_headings(text)
    c = pm.check_checklist(text)
    assert c.passed, c.reason


def test_checklist_without_env_heading_fails() -> None:
    text = Path(PROMOTION_CHECKLIST_PATH).read_text(encoding="utf-8")
    broken = "\n".join(line for line in text.splitlines() if not (line.startswith("#") and SECTION_TITLE in line))
    c = pm.check_checklist(broken)
    assert c.status == "FAIL" and SECTION_TITLE in c.reason
