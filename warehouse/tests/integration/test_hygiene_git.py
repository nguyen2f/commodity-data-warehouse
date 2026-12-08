"""Hygiene H4/H5 trên repo git tạm với git thật (task 13.6).

Fixture ``tmp_repo`` tự ``git init`` một repo mới trong ``tmp_path`` (không bao giờ là Git_Repo
thật), ghi ``.gitignore`` bỏ qua mọi Local_Only_Artifact, một ``.env`` giả có giá trị sinh lúc
chạy và commit các file thường. Phase1_Snapshot là snapshot tổng hợp với tên sinh lúc chạy.

Lệnh git ghi (``init``, ``add``, ``add -f``, ``commit``) chỉ do fixture chạy trên repo tạm, với
``GIT_CONFIG_GLOBAL`` trỏ tới ``os.devnull``, ``GIT_CONFIG_NOSYSTEM=1`` và danh tính commit truyền
qua ``-c``. Mã được kiểm thử chỉ chạy lệnh git qua ``GitRunner`` của Phase 1; test ghi lại argv
và xác nhận từng lệnh thuộc allow-list, đồng thời xác nhận byte của ``.git/index``, ``HEAD``,
``config`` (và toàn bộ ``.git/``) không đổi sau ``run_hygiene``.

**Validates: Requirements 22.6, 22.7**
"""

from __future__ import annotations

import importlib
import os
import secrets
import shutil
import subprocess
from pathlib import Path

import pytest

from dwh_warehouse.hygiene import (
    CHECK_IDS,
    HOST_VARS,
    PASSWORD_VARS,
    REQUIRED_IGNORED,
    HygieneResult,
    run_hygiene,
)
from dwh_warehouse.paths import REPO_ROOT
from dwh_warehouse.phase1 import PHASE1_PACKAGE, Phase1Modules, load_phase1_modules

pytestmark = pytest.mark.git

H01, H02, H03, H04, H05 = CHECK_IDS

GITIGNORE = "\n".join(
    [
        ".env",
        ".env.*",
        "!.env.example",
        "docs/*.md",
        "discovery/output/",
        "warehouse/local/",
        # Env_Local_Root của stg/uat (dwh-env-config Req 11.1), như `.gitignore` thật.
        "discovery/output.*/",
        "warehouse/local.*/",
        "/docs.*/",
        "",
    ]
)
# Không có warehouse/local/ để thử Local_Only_Artifact không bị ignore.
GITIGNORE_WITHOUT_LOCAL = GITIGNORE.replace("warehouse/local/\n", "")

COMMITTED_FILES = (".gitignore", "README.md", ".env.example", "warehouse/migrations/001_init.sql")
DISCOVERY_OUTPUT_FILE = "discovery/output/tmp_output.json"

# Biến môi trường có thể chuyển hướng git sang repo/index/config khác.
_REDIRECT_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_NAMESPACE",
    "GIT_CONFIG",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
)
_IDENTITY = ("-c", "user.name=hygiene-test", "-c", "user.email=hygiene-test@example.invalid")


# ---------------------------------------------------------------------------
# Hỗ trợ
# ---------------------------------------------------------------------------


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
    except ValueError:
        return False
    return True


class TmpRepo:
    """Repo git tạm; mọi lệnh git ghi chỉ chạy được trên repo này."""

    def __init__(self, root: Path, tmp_path: Path) -> None:
        self.root = root
        self.tmp_path = tmp_path
        self.password = "pw" + secrets.token_hex(12)
        self.host = "h" + secrets.token_hex(8) + ".invalid"

    def _assert_safe(self) -> None:
        assert _is_within(self.root, self.tmp_path), "repo tạm phải nằm trong tmp_path"
        assert not _is_within(self.root, REPO_ROOT), "không được chạy git ghi trong Git_Repo thật"
        assert (self.root / ".git").is_dir() or not (self.root / ".git").exists()

    def git(self, *args: str) -> subprocess.CompletedProcess:
        self._assert_safe()
        return subprocess.run(
            ["git", *_IDENTITY, "-c", "commit.gpgsign=false", "-C", str(self.root), *args],
            shell=False,
            capture_output=True,
            check=True,
            timeout=60,
        )

    def write(self, rel: str, text: str) -> None:
        full = self.root / rel
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(text, encoding="utf-8", newline="\n")

    def git_state(self) -> dict[str, bytes]:
        """Byte của mọi file dưới ``.git/`` (gồm ``index``, ``HEAD``, ``config``)."""
        git_dir = self.root / ".git"
        return {
            p.relative_to(git_dir).as_posix(): p.read_bytes() for p in sorted(git_dir.rglob("*")) if p.is_file()
        }


class RecordingRun:
    """Thay ``subprocess.run`` cho ``GitRunner``: ghi argv rồi chạy git thật."""

    def __init__(self) -> None:
        self.argvs: list[list[str]] = []

    def __call__(self, argv: list[str], **kwargs):  # noqa: ANN003, ANN204
        self.argvs.append(list(argv))
        return subprocess.run(argv, **kwargs)


def _env_text(repo: TmpRepo) -> str:
    lines = ["=".join((name, repo.password)) for name in PASSWORD_VARS]
    lines += ["=".join((name, repo.host)) for name in HOST_VARS]
    return "\n".join(lines) + "\n"


def _env_example_text() -> str:
    return "\n".join("=".join((name, "<host>")) for name in HOST_VARS) + "\n"


def _synthetic_snapshot() -> dict:
    return {
        "source_schema": "srcx_" + secrets.token_hex(4),
        "core_tables": {"tblx_" + secrets.token_hex(4): {"columns": []}},
        "allcode": {"values": [{"cdval": "CDX" + secrets.token_hex(4).upper()}]},
    }


def _kinds(result: HygieneResult, check_id: str) -> set[tuple[str, str]]:
    return {(f.file, f.kind) for f in result.steps[check_id]}


def _statuses(result: HygieneResult) -> dict[str, str]:
    return {c.check_id: c.status for c in result.check_results()}


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def phase1() -> Phase1Modules:
    return load_phase1_modules()


@pytest.fixture(scope="module")
def git_guard(phase1: Phase1Modules):  # noqa: ANN201
    return importlib.import_module(f"{PHASE1_PACKAGE}.git_guard")


@pytest.fixture
def git_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cô lập git khỏi cấu hình global/system và biến chuyển hướng (fixture lẫn mã được test)."""
    assert shutil.which("git") is not None, "cần git trong PATH cho test @pytest.mark.git"
    for name in _REDIRECT_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")


def _build_repo(tmp_path: Path, gitignore: str) -> TmpRepo:
    root = tmp_path / "repo"
    root.mkdir()
    repo = TmpRepo(root, tmp_path)
    repo.git("-c", "init.defaultBranch=main", "init", "-q")
    repo.write(".gitignore", gitignore)
    repo.write("README.md", "# Repo tạm cho test hygiene\n")
    repo.write(".env.example", _env_example_text())
    repo.write("warehouse/migrations/001_init.sql", "SELECT 1;\n")
    repo.write(".env", _env_text(repo))
    for rel in REQUIRED_IGNORED:
        repo.write(rel, "{}\n" if rel.endswith(".json") else "# Báo cáo tạm\n")
    repo.write(DISCOVERY_OUTPUT_FILE, "{}\n")
    repo.git("add", "--", *COMMITTED_FILES)
    repo.git("commit", "-q", "-m", "init")
    return repo


@pytest.fixture
def tmp_repo(tmp_path: Path, git_env: None) -> TmpRepo:
    return _build_repo(tmp_path, GITIGNORE)


def _run(repo: TmpRepo, phase1: Phase1Modules, recorder: RecordingRun | None = None) -> HygieneResult:
    git = None if recorder is None else phase1.GitRunner(repo.root, runner=recorder)
    before = repo.git_state()
    result = run_hygiene(repo.root, _synthetic_snapshot(), phase1, git=git, environ={})
    after = repo.git_state()
    for name in ("index", "HEAD", "config"):
        assert name in before
        assert after[name] == before[name], f".git/{name} đổi sau run_hygiene"
    assert after == before, ".git/ đổi sau run_hygiene"
    # Finding và CheckResult không chứa giá trị Secret/host.
    text = repr(result.findings) + repr(result.check_results())
    assert repo.password not in text
    assert repo.host not in text
    return result


def _assert_allow_listed(recorder: RecordingRun, repo: TmpRepo, git_guard) -> None:  # noqa: ANN001
    assert recorder.argvs, "run_hygiene phải gọi git qua GitRunner"
    fixed = list(git_guard.FIXED_PREFIX)
    seen: set[tuple[str, ...]] = set()
    for argv in recorder.argvs:
        assert argv[0] == "git"
        assert argv[1 : 1 + len(fixed)] == fixed
        i = 1 + len(fixed)
        assert argv[i] == "-C"
        assert os.path.normcase(str(Path(argv[i + 1]).resolve())) == os.path.normcase(str(repo.root.resolve()))
        args = tuple(argv[i + 2 :])
        assert args in git_guard.ALLOWED_GIT, args
        seen.add(args)
    assert seen == set(git_guard.ALLOWED_GIT)


# ---------------------------------------------------------------------------
# Test
# ---------------------------------------------------------------------------


def test_local_only_artifacts_ignored_pass(tmp_repo: TmpRepo, phase1: Phase1Modules, git_guard) -> None:  # noqa: ANN001
    recorder = RecordingRun()
    result = _run(tmp_repo, phase1, recorder)

    _assert_allow_listed(recorder, tmp_repo, git_guard)
    assert result.errors == []
    assert result.passed
    assert _statuses(result) == {cid: "PASSED" for cid in CHECK_IDS}
    assert result.steps[H04] == ()
    assert result.steps[H05] == ()
    assert result.files_scanned[H04] == len(REQUIRED_IGNORED)
    assert result.files_scanned[H05] == len(COMMITTED_FILES)
    # .env giả có đủ mật khẩu và host nên không có INFO NO_SECRET_VALUES.
    assert all(f.kind != "NO_SECRET_VALUES" for f in result.steps[H01])


def test_default_git_runner_on_tmp_repo(tmp_repo: TmpRepo, phase1: Phase1Modules) -> None:
    """``git=None``: ``run_hygiene`` tự dựng ``phase1.GitRunner(repo_root)``."""
    result = _run(tmp_repo, phase1)
    assert result.passed
    assert _statuses(result)[H04] == "PASSED"
    assert _statuses(result)[H05] == "PASSED"


@pytest.mark.parametrize("rel", [*REQUIRED_IGNORED, DISCOVERY_OUTPUT_FILE, ".env"])
def test_force_added_local_only_reported_staged_and_tracked(
    tmp_repo: TmpRepo, phase1: Phase1Modules, git_guard, rel: str  # noqa: ANN001
) -> None:
    tmp_repo.git("add", "-f", "--", rel)

    recorder = RecordingRun()
    result = _run(tmp_repo, phase1, recorder)

    _assert_allow_listed(recorder, tmp_repo, git_guard)
    assert not result.passed
    assert _statuses(result)[H05] == "FAILED"
    assert _kinds(result, H05) == {(rel, "STAGED"), (rel, "TRACKED")}
    # File đã tracked không còn được check-ignore báo là ignored.
    expected_h04 = {(rel, "NOT_IGNORED")} if rel in REQUIRED_IGNORED else set()
    assert _kinds(result, H04) == expected_h04
    assert all(f.severity == "ERROR" and f.line is None for f in result.steps[H05])


def test_committed_local_only_reported_tracked(tmp_repo: TmpRepo, phase1: Phase1Modules) -> None:
    rel = REQUIRED_IGNORED[1]
    tmp_repo.git("add", "-f", "--", rel)
    tmp_repo.git("commit", "-q", "-m", "add local-only")

    result = _run(tmp_repo, phase1)

    assert not result.passed
    assert _kinds(result, H05) == {(rel, "TRACKED")}
    assert _kinds(result, H04) == {(rel, "NOT_IGNORED")}


def test_local_work_dir_not_ignored_reported(tmp_path: Path, git_env: None, phase1: Phase1Modules) -> None:
    repo = _build_repo(tmp_path, GITIGNORE_WITHOUT_LOCAL)
    local = [p for p in REQUIRED_IGNORED if p.startswith("warehouse/local/")]
    assert local

    result = _run(repo, phase1)

    assert not result.passed
    assert _kinds(result, H04) == {(p, "NOT_IGNORED") for p in local}
    assert _kinds(result, H05) == {(p, "UNTRACKED_VISIBLE") for p in local}
    assert _statuses(result)[H04] == "FAILED"
    assert _statuses(result)[H05] == "FAILED"
