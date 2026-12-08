"""Unit/smoke test cho CLI ``python -m dwh_discovery`` (task 27.6).

Mọi test chức năng gọi ``main(..., root=<repo tạm>)`` với ``.gitignore``/``.env.example``/
``README.md``/``.env`` riêng (giá trị giả ghép lúc chạy), ``environ={}`` để không đọc biến môi
trường thật, phiên DB giả và git giả. Không chạm repo thật, ``.env`` thật hay database.

Requirements: 1.5, 2.6, 14.5, 17.6, 19.1, 20.4.
"""

from __future__ import annotations

import builtins
import json
import os
import secrets
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from dwh_discovery import pipeline
from dwh_discovery.__main__ import main
from dwh_discovery.artifact_writer import DOC_NAMES, ArtifactWriter
from dwh_discovery.checkpoint import STOP_NOTE
from dwh_discovery.connection import SourceUnavailable
from dwh_discovery.git_guard import GitRunner
from dwh_discovery.sql_guard import GuardViolation

from tests.conftest import DISCOVERY_DIR, FailingConnectFactory
from tests.unit.test_pipeline import _InfoSession

HOST = "db.example.invalid"
ENV_MAP_FILE = DISCOVERY_DIR.parent / "config" / "environments.json"


# ---------------------------------------------------------------------------
# Repo tạm, git giả, phiên giả
# ---------------------------------------------------------------------------


class _Repo:
    def __init__(self, root: Path, password: str) -> None:
        self.root = root
        self.password = password

    def out(self, name: str) -> Path:
        return self.root / "discovery" / "output" / name

    def docs_state(self) -> dict[str, bytes]:
        docs = self.root / "docs"
        return {p.name: p.read_bytes() for p in sorted(docs.iterdir())}


def _env_text(password: str, *, drop: str | None = None) -> str:
    values = {
        "CCP_DB_HOST": HOST,
        "CCP_DB_PORT": "5432",
        "CCP_DB_NAME": "ccp",
        "CCP_DB_USER": "u_test",
        "CCP_DB_PASSWORD": password,
        "SOURCE_SCHEMA": "fcom",
        "ENV_LABEL": "DEV",  # Env_Guard: dev chỉ chấp nhận ENV_LABEL vắng hoặc DEV
    }
    return "".join(f"{k}={v}\n" for k, v in values.items() if k != drop)


@pytest.fixture
def repo(tmp_path: Path) -> _Repo:
    root = tmp_path / "repo"
    (root / "docs").mkdir(parents=True)
    # Env_Guard: nhánh feature/* ánh xạ dev (Legacy_Layout), map bản sao của repo thật.
    (root / ".git").mkdir()
    (root / ".git" / "HEAD").write_text("ref: refs/heads/feature/test\n", encoding="utf-8")
    (root / "config").mkdir()
    (root / "config" / "environments.json").write_bytes(ENV_MAP_FILE.read_bytes())
    (root / "docs" / ".gitkeep").write_text("", encoding="utf-8")
    (root / ".gitignore").write_text("# existing\n__pycache__/\n", encoding="utf-8")
    (root / ".env.example").write_text(
        "CCP_DB_HOST=<host>\nCCP_DB_PASSWORD=<password>\nEXCHANGE_DB_PASSWORD=<password>\n",
        encoding="utf-8",
    )
    (root / "README.md").write_text("# Test repo\n", encoding="utf-8")
    password = "pw" + secrets.token_hex(8)  # sinh lúc chạy, không có trong mã nguồn
    (root / ".env").write_text(_env_text(password), encoding="utf-8")
    return _Repo(root, password)


class _Git:
    """Runner giả cho ``GitRunner``: check-ignore xác nhận mọi đường dẫn bị ignore, trừ
    ``not_ignored``; ``status`` trả ``status``; lệnh khác trả rỗng."""

    def __init__(self, *, not_ignored: tuple[str, ...] = (), status: bytes = b"") -> None:
        self.not_ignored = set(not_ignored)
        self.status = status
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        args = tuple(argv[argv.index("-C") + 2:])
        self.calls.append(args)
        out = b""
        if args[0] == "check-ignore":
            paths = [p for p in (kwargs.get("input") or b"").split(b"\x00") if p]
            out = b"".join(p + b"\x00" for p in paths if p.decode("utf-8") not in self.not_ignored)
        elif args[0] == "status":
            out = self.status
        return subprocess.CompletedProcess(argv, 0, out, b"")


class _DisallowedGit(GitRunner):
    """GitRunner bị lỗi lập trình: luôn yêu cầu một lệnh git ghi (phải bị Git guard chặn)."""

    def run(self, args: Any, stdin: bytes | None = None, repo: Any = None):  # type: ignore[override]
        return super().run(("add", "-A"), None, repo)


def _session_factory(session: Any = None):
    def factory(target: Any, *, secrets: Any) -> Any:
        return session if session is not None else _InfoSession()
    return factory


def _run(repo: _Repo, argv: list[str] | None = None, *, factory: Any = None,
         git: Any = None, lines: list[str] | None = None) -> int:
    lines = [] if lines is None else lines
    runner = git if git is not None else _Git()
    git_runner = runner if isinstance(runner, GitRunner) else GitRunner(repo.root, runner=runner)
    return main(
        argv or [], root=repo.root,
        connect_factory=factory if factory is not None else _session_factory(),
        git_runner=git_runner, environ={}, out=lines.append,
    )


def _assert_no_secret(repo: _Repo, lines: list[str]) -> None:
    assert all(repo.password not in line for line in lines)
    output = repo.root / "discovery" / "output"
    if output.is_dir():
        for path in output.rglob("*"):
            if path.is_file():
                assert repo.password not in path.read_text(encoding="utf-8", errors="replace"), path


# ---------------------------------------------------------------------------
# --help (Req 14.5)
# ---------------------------------------------------------------------------


def test_help_subprocess_runs() -> None:
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    proc = subprocess.run(
        [sys.executable, "-m", "dwh_discovery", "--help"], cwd=DISCOVERY_DIR,
        capture_output=True, timeout=60, env=env,
    )
    stdout = proc.stdout.decode("utf-8", errors="replace")
    assert proc.returncode == 0, stdout + proc.stderr.decode("utf-8", errors="replace")
    for opt in ("--env", "--docs-only", "--meanings"):
        assert opt in stdout


def test_help_in_process_returns_0_before_touching_repo(tmp_path: Path, capsys: Any) -> None:
    root = tmp_path / "empty"
    root.mkdir()
    assert main(["--help"], root=root, connect_factory=FailingConnectFactory(), environ={}) == 0
    assert "--docs-only" in capsys.readouterr().out
    assert list(root.iterdir()) == []  # P0 chưa chạy


def test_unknown_argument_exit2(repo: _Repo) -> None:
    assert main(["--no-such-option"], root=repo.root, environ={}, out=lambda s: None) == 2


# ---------------------------------------------------------------------------
# Thành công + điểm dừng sau Checkpoint_Report (Req 20.4)
# ---------------------------------------------------------------------------


def test_discover_ok_and_returns_right_after_checkpoint(repo: _Repo, monkeypatch: Any) -> None:
    events: list[str] = []
    orig_output, orig_doc = ArtifactWriter.write_output, ArtifactWriter.write_doc

    def write_output(self: ArtifactWriter, relpath: str, text: str) -> Path:
        events.append(relpath)
        return orig_output(self, relpath, text)

    def write_doc(self: ArtifactWriter, name: str, text: str) -> Path:
        events.append(f"docs/{name}")
        return orig_doc(self, name, text)

    def no_input(*args: Any, **kwargs: Any) -> str:
        raise AssertionError("CLI không được chờ nhập liệu")

    monkeypatch.setattr(ArtifactWriter, "write_output", write_output)
    monkeypatch.setattr(ArtifactWriter, "write_doc", write_doc)
    monkeypatch.setattr(builtins, "input", no_input)

    session = _InfoSession()
    lines: list[str] = []
    code = _run(repo, factory=_session_factory(session), lines=lines)

    assert code == 0, lines
    assert session.closed
    for name in DOC_NAMES:
        assert (repo.root / "docs" / name).is_file()
    # Checkpoint_Report là thao tác ghi cuối cùng và là dòng in cuối cùng.
    assert events[-1] == "discovery/output/checkpoint_report.md"
    assert events.count("discovery/output/checkpoint_report.md") == 1
    assert STOP_NOTE in lines[-1]
    assert repo.out("checkpoint_report.md").read_text(encoding="utf-8") == lines[-1]
    # P0 đã append vào file đã chấp nhận của repo tạm (không ghi đè nội dung cũ).
    assert (repo.root / ".gitignore").read_text(encoding="utf-8").startswith("# existing\n")
    assert "discovery/output/" in (repo.root / ".gitignore").read_text(encoding="utf-8")
    assert (repo.root / "README.md").read_text(encoding="utf-8").startswith("# Test repo\n")
    _assert_no_secret(repo, lines)


# ---------------------------------------------------------------------------
# Exit 2: cấu hình / đầu vào (Req 1.5)
# ---------------------------------------------------------------------------


def test_missing_config_variable_exit2_names_variable_only(repo: _Repo) -> None:
    (repo.root / ".env").write_text(_env_text(repo.password, drop="CCP_DB_PASSWORD"), encoding="utf-8")
    factory = FailingConnectFactory()
    lines: list[str] = []
    code = _run(repo, factory=factory, lines=lines)

    assert code == 2
    assert factory.calls == 0
    text = "\n".join(lines)
    assert "CCP_DB_PASSWORD" in text
    for value in (HOST, "u_test", repo.password):
        assert value not in text


def test_missing_env_file_exit2(repo: _Repo) -> None:
    (repo.root / ".env").unlink()
    factory = FailingConnectFactory()
    lines: list[str] = []
    assert _run(repo, factory=factory, lines=lines) == 2
    assert factory.calls == 0
    assert any("Env_File" in line for line in lines)


@pytest.mark.parametrize("field,value", [("status", "UNREACHABLE"), ("schema_version", 1)])
def test_docs_only_invalid_snapshot_exit2(repo: _Repo, field: str, value: Any) -> None:
    assert _run(repo) == 0
    snap_path = repo.out("ccp_snapshot.json")
    data = json.loads(snap_path.read_text(encoding="utf-8"))
    data[field] = value
    snap_path.write_text(json.dumps(data), encoding="utf-8")
    docs_before = repo.docs_state()

    factory = FailingConnectFactory()
    code = _run(repo, ["--docs-only"], factory=factory)

    assert code == 2
    assert factory.calls == 0
    assert repo.docs_state() == docs_before


def test_docs_only_without_snapshot_exit2(repo: _Repo) -> None:
    factory = FailingConnectFactory()
    assert _run(repo, ["--docs-only"], factory=factory) == 2
    assert factory.calls == 0


# ---------------------------------------------------------------------------
# Exit 3: SQL guard / Git guard
# ---------------------------------------------------------------------------


def test_sql_guard_violation_exit3(repo: _Repo) -> None:
    session = _InfoSession()
    session.responses["Q01_relations"] = GuardViolation("NOT_ALLOWED", "DELETE FROM x")
    lines: list[str] = []
    code = _run(repo, factory=_session_factory(session), lines=lines)

    assert code == 3
    assert session.closed
    assert not any((repo.root / "docs" / n).exists() for n in DOC_NAMES)
    _assert_no_secret(repo, lines)


def test_git_guard_violation_exit3_runner_not_called(repo: _Repo) -> None:
    runner = _Git()
    lines: list[str] = []
    code = _run(repo, git=_DisallowedGit(repo.root, runner=runner), lines=lines)

    assert code == 3
    assert runner.calls == []  # lệnh bị chặn trước subprocess
    assert not repo.out("checkpoint_report.md").exists()
    _assert_no_secret(repo, lines)


# ---------------------------------------------------------------------------
# Exit 4 / 5: quét Secret / Publication_Check (Req 19.1)
# ---------------------------------------------------------------------------


def test_secret_found_exit4(repo: _Repo) -> None:
    (repo.root / "notes.txt").write_text(f"ghi chu\nvalue {repo.password}\n", encoding="utf-8")
    lines: list[str] = []
    code = _run(repo, lines=lines)

    assert code == 4
    assert any("PASSWORD_VALUE notes.txt:2" in line for line in lines)
    assert not repo.out("checkpoint_report.md").exists()
    scan = json.loads(repo.out("secret_scan.json").read_text(encoding="utf-8"))
    assert scan["passed"] is False
    assert all(repo.password not in line for line in lines)


def test_untracked_unignored_local_only_exit5(repo: _Repo) -> None:
    (repo.root / ".env.local").write_text("ENV_LABEL=TEST\n", encoding="utf-8")
    git = _Git(not_ignored=(".env.local",), status=b"?? .env.local\x00")
    lines: list[str] = []
    code = _run(repo, git=git, lines=lines)

    assert code == 5
    text = "\n".join(lines)
    assert "NOT_IGNORED .env.local" in text
    assert "UNTRACKED_VISIBLE .env.local" in text
    assert not repo.out("checkpoint_report.md").exists()
    _assert_no_secret(repo, lines)


def test_secret_and_publication_fail_exit4_reports_both(repo: _Repo) -> None:
    (repo.root / "notes.txt").write_text(f"{repo.password}\n", encoding="utf-8")
    (repo.root / ".env.local").write_text("ENV_LABEL=TEST\n", encoding="utf-8")
    git = _Git(not_ignored=(".env.local",), status=b"?? .env.local\x00")
    lines: list[str] = []
    code = _run(repo, git=git, lines=lines)

    assert code == 4
    text = "\n".join(lines)
    assert "PASSWORD_VALUE notes.txt:1" in text
    assert "NOT_IGNORED .env.local" in text


# ---------------------------------------------------------------------------
# Exit 6: CCP_DB không dùng được (Req 2.6)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", ["UNREACHABLE", "CONNECT_FAILED", "READONLY_NOT_CONFIRMED"])
def test_source_unavailable_exit6_no_docgen_docs_unchanged(
    repo: _Repo, monkeypatch: Any, status: str,
) -> None:
    (repo.root / "docs" / "DATABASE_DISCOVERY.md").write_text("ban cu\n", encoding="utf-8")
    docs_before = repo.docs_state()
    docgen_calls: list[Any] = []
    monkeypatch.setattr(pipeline, "render_all", lambda model: docgen_calls.append(model) or {})

    def factory(target: Any, *, secrets: Any) -> Any:
        raise SourceUnavailable(status, "connection timeout")  # type: ignore[arg-type]

    lines: list[str] = []
    code = _run(repo, factory=factory, lines=lines)

    assert code == 6
    assert docgen_calls == []
    assert repo.docs_state() == docs_before
    conn = json.loads(repo.out("connection_status.json").read_text(encoding="utf-8"))
    assert conn["status"] == status
    assert not repo.out("ccp_snapshot.json").exists()
    assert not repo.out("checkpoint_report.md").exists()
    _assert_no_secret(repo, lines)


# ---------------------------------------------------------------------------
# --docs-only (Req 17.6, 19.1)
# ---------------------------------------------------------------------------


def test_docs_only_no_connection_runs_scan_and_publication(repo: _Repo) -> None:
    assert _run(repo) == 0
    for name in ("secret_scan.json", "publication_check.json", "checkpoint_report.md"):
        repo.out(name).unlink()
    (repo.root / "docs" / "SOURCE_SCHEMA.md").unlink()

    factory = FailingConnectFactory()
    git = _Git()
    lines: list[str] = []
    code = _run(repo, ["--docs-only"], factory=factory, git=git, lines=lines)

    assert code == 0, lines
    assert factory.calls == 0
    regen = json.loads(repo.out("regeneration_result.json").read_text(encoding="utf-8"))
    assert regen["warnings"] == [pipeline.NO_MEANINGS_FILE_WARNING]
    assert json.loads(repo.out("secret_scan.json").read_text(encoding="utf-8"))["passed"] is True
    assert json.loads(repo.out("publication_check.json").read_text(encoding="utf-8"))["passed"] is True
    assert {c[0] for c in git.calls} >= {"ls-files", "check-ignore", "status"}
    for name in DOC_NAMES:
        assert (repo.root / "docs" / name).is_file()
    meta = json.loads(repo.out("run_meta.json").read_text(encoding="utf-8"))
    assert meta["mode"] == "docs-only"
    assert STOP_NOTE in lines[-1]
    _assert_no_secret(repo, lines)


def test_docs_only_secret_found_exit4_without_connection(repo: _Repo) -> None:
    assert _run(repo) == 0
    (repo.root / "notes.txt").write_text(f"{repo.password}\n", encoding="utf-8")
    factory = FailingConnectFactory()
    lines: list[str] = []
    code = _run(repo, ["--docs-only"], factory=factory, lines=lines)

    assert code == 4
    assert factory.calls == 0
    assert repo.out("regeneration_result.json").is_file()
    assert any("PASSWORD_VALUE notes.txt:1" in line for line in lines)
