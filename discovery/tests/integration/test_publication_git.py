"""Integration test Publication_Check trên repo git tạm (task 24.7).

Fixture tự ``git init`` một repo trong ``tmp_path`` (không đụng Git_Repo thật), commit các
Committable_File, ``pack-refs`` để có ``packed-refs`` và tạo thêm một nhánh để cây ``refs/``
không rỗng. Mọi lệnh git ghi chỉ do fixture chạy; mã nguồn được kiểm tra chỉ dùng
``GitRunner`` (allow-list chỉ đọc).

Môi trường git của fixture và của ``GitRunner`` đều bỏ cấu hình global/system
(``GIT_CONFIG_GLOBAL`` trỏ tới ``os.devnull``, ``GIT_CONFIG_NOSYSTEM=1``) để kết quả không phụ
thuộc ``core.excludesFile`` hay ``core.autocrlf`` trên máy. Identity commit truyền bằng ``-c``
trên từng lệnh, không ghi vào config nào.

Mã nguồn không chứa literal IP hay Secret: chuỗi IP được dựng từ số nguyên.

Validates: Requirements 21.6, 21.7, 21.8, 21.10
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

from dwh_discovery.git_guard import GitRunner, build_env
from dwh_discovery.publication import render_report, run_publication_check

pytestmark = pytest.mark.git

GITIGNORE_FULL = ".env\n.env.*\n!.env.example\ndocs/*.md\ndiscovery/output/\n"
GITIGNORE_NO_DOCS = ".env\n.env.*\n!.env.example\ndiscovery/output/\n"

FAKE_SECRET = "fixture-secret-token-q7z"
FAKE_IP = ".".join(str(n) for n in (10, 20, 30, 40))

DOCS_MD = ("docs/DATABASE_DISCOVERY.md", "docs/SOURCE_SCHEMA.md")
OUTPUT_FILES = ("discovery/output/snapshot.json", "discovery/output/confirmed_meanings.json")
LOCAL_ONLY = (".env", *DOCS_MD, *OUTPUT_FILES)

FIXTURE_IDENTITY = (
    "-c", "user.name=Discovery Fixture",
    "-c", "user.email=fixture@example.invalid",
    "-c", "commit.gpgsign=false",
)

REPORT_LINE = re.compile(r"^[A-Z_]+ [^\s:]+(?::\d+)?$")


# ---------------------------------------------------------------------------
# Fixture
# ---------------------------------------------------------------------------


def _hermetic_env() -> dict[str, str]:
    env = build_env()
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    return env


def _fixture_git(repo: Path, *args: str) -> None:
    """Lệnh git của fixture (có thể ghi), chỉ chạy trên repo tạm."""
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        env=_hermetic_env(),
        timeout=60,
    )


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


@pytest.fixture
def temp_repo(tmp_path: Path) -> Path:
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    assert repo.is_relative_to(tmp_path.resolve())

    _fixture_git(repo, "init", "-q", "-b", "main")
    assert (repo / ".git").is_dir()

    # Committable_File
    _write(repo, ".gitignore", GITIGNORE_FULL)
    _write(repo, ".env.example", "CCP_DB_HOST=<host>\nCCP_DB_USER=<user>\n")
    _write(repo, "README.md", "# Repo tạm cho test Publication_Check\n")
    _write(repo, "docs/.gitkeep", "")
    _write(repo, "discovery/sql/Q01_tables.sql", "SELECT 1;\n")
    _fixture_git(repo, "add", "--", ".gitignore", ".env.example", "README.md", "docs/.gitkeep", "discovery/sql")
    _fixture_git(repo, *FIXTURE_IDENTITY, "commit", "-q", "-m", "init")
    _fixture_git(repo, "pack-refs", "--all")
    _fixture_git(repo, "branch", "side")

    # Local_Only_Artifact (chứa IP riêng và Secret giả: chỉ được phép vì bị ignore)
    _write(repo, ".env", f"CCP_DB_HOST={FAKE_IP}\nCCP_DB_USER=reader\n")
    _write(repo, "docs/DATABASE_DISCOVERY.md", "# Discovery\n\nNội dung khảo sát.\n")
    _write(repo, "docs/SOURCE_SCHEMA.md", f"# Schema\nhost {FAKE_IP}\n{FAKE_SECRET}\n")
    _write(repo, "discovery/output/snapshot.json", "{}\n")
    _write(repo, "discovery/output/confirmed_meanings.json", "{\"columns\": []}\n")

    for name in ("index", "config", "HEAD", "packed-refs"):
        assert (repo / ".git" / name).is_file(), name
    assert any(p.is_file() for p in (repo / ".git" / "refs").rglob("*"))
    return repo


# ---------------------------------------------------------------------------
# Helper
# ---------------------------------------------------------------------------


def _git_meta_snapshot(repo: Path) -> dict[str, object]:
    git_dir = repo / ".git"
    snap: dict[str, object] = {name: (git_dir / name).read_bytes() for name in ("index", "config", "HEAD", "packed-refs")}
    refs = git_dir / "refs"
    snap["refs"] = {
        p.relative_to(refs).as_posix(): (p.read_bytes() if p.is_file() else "<dir>")
        for p in sorted(refs.rglob("*"))
    }
    snap["top_level"] = sorted(p.name for p in git_dir.iterdir())
    return snap


def _run(repo: Path):
    """Chạy Publication_Check và xác nhận metadata git không đổi (Req 21.10)."""
    before = _git_meta_snapshot(repo)
    result = run_publication_check(repo, [FAKE_SECRET], GitRunner(repo, base_env=_hermetic_env()))
    after = _git_meta_snapshot(repo)
    assert after == before
    report = render_report(result)
    for line in report:
        assert REPORT_LINE.match(line), line
        assert FAKE_IP not in line
        assert FAKE_SECRET not in line
    return result, report


def _kinds(result) -> set[tuple[str, str]]:
    return {(f.kind, f.file) for f in result.findings}


# ---------------------------------------------------------------------------
# Test
# ---------------------------------------------------------------------------


def test_passes_when_local_only_ignored(temp_repo: Path) -> None:
    result, report = _run(temp_repo)

    assert result.passed is True
    assert result.findings == []
    assert report == []
    assert result.local_only_confirmed == len(LOCAL_ONLY)
    # .gitignore, .env.example, README.md, docs/.gitkeep, discovery/sql/Q01_tables.sql
    assert result.committable_scanned == 5


def test_docs_pattern_removed_reports_not_ignored_and_untracked(temp_repo: Path) -> None:
    _write(temp_repo, ".gitignore", GITIGNORE_NO_DOCS)

    result, report = _run(temp_repo)

    assert result.passed is False
    kinds = _kinds(result)
    for rel in DOCS_MD:
        assert ("NOT_IGNORED", rel) in kinds
        assert ("UNTRACKED_VISIBLE", rel) in kinds
        assert f"NOT_IGNORED {rel}" in report
        assert f"UNTRACKED_VISIBLE {rel}" in report
    # Local_Only_Artifact khác vẫn bị ignore
    flagged = {f.file for f in result.findings}
    assert flagged.isdisjoint({".env", *OUTPUT_FILES})
    assert result.local_only_confirmed == len(LOCAL_ONLY) - len(DOCS_MD)

    # docs/*.md giờ là Committable_File: vi phạm nội dung báo file:dòng, không lộ giá trị (Req 21.8)
    assert "PRIVATE_IP docs/SOURCE_SCHEMA.md:2" in report
    assert "PASSWORD_VALUE docs/SOURCE_SCHEMA.md:3" in report
    assert all(f.kind not in {"TRACKED", "STAGED"} for f in result.findings)


@pytest.mark.parametrize("commit", [False, True], ids=["staged", "committed"])
def test_force_added_local_only_reports_tracked(temp_repo: Path, commit: bool) -> None:
    forced = ("docs/DATABASE_DISCOVERY.md", "discovery/output/confirmed_meanings.json")
    _fixture_git(temp_repo, "add", "-f", "--", *forced)
    if commit:
        _fixture_git(temp_repo, *FIXTURE_IDENTITY, "commit", "-q", "-m", "force add local-only")

    result, report = _run(temp_repo)

    assert result.passed is False
    kinds = _kinds(result)
    for rel in forced:
        assert ("TRACKED", rel) in kinds
        assert f"TRACKED {rel}" in report
        # File tracked không chịu luật exclude nên check-ignore không báo là ignored
        assert ("NOT_IGNORED", rel) in kinds
        assert (("STAGED", rel) in kinds) is (not commit)
    assert all(f.file in forced for f in result.findings)


def test_git_metadata_unchanged_across_runs(temp_repo: Path) -> None:
    initial = _git_meta_snapshot(temp_repo)
    for _ in range(3):
        _run(temp_repo)
    assert _git_meta_snapshot(temp_repo) == initial
