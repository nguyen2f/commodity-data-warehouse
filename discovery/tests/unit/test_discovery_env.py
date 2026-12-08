"""Unit test Env_Guard của Discovery_Tool (dwh-env-config task 4.2).

Mỗi test dựng một Git_Repo tạm (``.git/HEAD`` giả, bản sao ``config/environments.json``) với
Env_Secret_File chứa giá trị giả sinh lúc chạy, gọi ``main(..., root=<repo tạm>, environ={})``
với phiên DB giả và git giả. Không chạm repo thật, ``.env`` thật hay CCP_DB.

Requirements: 3.5, 7.1, 7.3, 9.4.
"""

from __future__ import annotations

import json
import secrets
from pathlib import Path
from typing import Any

import pytest

from dwh_discovery import __main__ as cli
from dwh_discovery.__main__ import main
from dwh_discovery.artifact_writer import DOC_NAMES
from dwh_discovery.checkpoint import ENV_LINE_PREFIX
from dwh_discovery.environment import (
    ENV_FILE_OVERRIDE_MISMATCH,
    ENV_LABEL_MISMATCH,
    ENV_MARKER_MISMATCH,
    ENV_SECRET_FILE_MISSING,
    ENV_SOURCE_SAME_AS_DEV,
    GUARD_EXIT_CODE,
    MARKER_NAME,
    build_marker,
    parse_marker,
)
from dwh_discovery.git_guard import GitRunner

from tests.conftest import FailingConnectFactory
from tests.unit.test_cli import ENV_MAP_FILE, _Git, _session_factory
from tests.unit.test_pipeline import _InfoSession

DEV_HOST = "dev-db.example.invalid"
STG_HOST = "stg-db.example.invalid"


# ---------------------------------------------------------------------------
# Repo tạm
# ---------------------------------------------------------------------------


def _env_text(*, host: str, password: str, label: str | None) -> str:
    values = {
        "CCP_DB_HOST": host,
        "CCP_DB_PORT": "5432",
        "CCP_DB_NAME": "ccp",
        "CCP_DB_USER": "u_test",
        "CCP_DB_PASSWORD": password,
        "SOURCE_SCHEMA": "fcom",
    }
    if label is not None:
        values["ENV_LABEL"] = label
    return "".join(f"{k}={v}\n" for k, v in values.items())


class _Repo:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.dev_password = "pw" + secrets.token_hex(8)  # giá trị giả sinh lúc chạy
        self.stg_password = "pw" + secrets.token_hex(8)

    def set_branch(self, branch: str) -> None:
        (self.root / ".git" / "HEAD").write_text(f"ref: refs/heads/{branch}\n", encoding="utf-8")

    def write_stg_secret(self, *, host: str = STG_HOST, label: str | None = "STG") -> Path:
        path = self.root / ".env.stg"
        path.write_text(
            _env_text(host=host, password=self.stg_password, label=label), encoding="utf-8",
        )
        return path

    def tree(self) -> dict[str, bytes]:
        """Toàn bộ file và thư mục (trừ ``.git``) để so sánh trước/sau khi từ chối."""
        state: dict[str, bytes] = {}
        for path in sorted(self.root.rglob("*")):
            rel = path.relative_to(self.root).as_posix()
            if rel == ".git" or rel.startswith(".git/"):
                continue
            state[rel + ("/" if path.is_dir() else "")] = path.read_bytes() if path.is_file() else b""
        return state

    def assert_no_secret(self, lines: list[str]) -> None:
        for pw in (self.dev_password, self.stg_password):
            assert all(pw not in line for line in lines)
            for path in self.root.rglob("*"):
                if path.is_file() and not path.name.startswith(".env"):
                    assert pw not in path.read_text(encoding="utf-8", errors="replace"), path


@pytest.fixture
def repo(tmp_path: Path) -> _Repo:
    root = tmp_path / "repo"
    root.mkdir()
    r = _Repo(root)
    (root / ".git").mkdir()
    r.set_branch("feature/test")
    (root / "config").mkdir()
    (root / "config" / "environments.json").write_bytes(ENV_MAP_FILE.read_bytes())
    (root / "docs").mkdir()
    (root / "docs" / ".gitkeep").write_text("", encoding="utf-8")
    (root / ".gitignore").write_text("# existing\n__pycache__/\n", encoding="utf-8")
    (root / ".env.example").write_text("CCP_DB_HOST=<host>\nCCP_DB_PASSWORD=<password>\n", encoding="utf-8")
    (root / "README.md").write_text("# Test repo\n", encoding="utf-8")
    (root / ".env").write_text(
        _env_text(host=DEV_HOST, password=r.dev_password, label="DEV"), encoding="utf-8",
    )
    return r


def _run(repo: _Repo, argv: list[str] | None = None, *, factory: Any = None,
         lines: list[str] | None = None) -> int:
    lines = [] if lines is None else lines
    return main(
        argv or [], root=repo.root,
        connect_factory=factory if factory is not None else _session_factory(_InfoSession()),
        git_runner=GitRunner(repo.root, runner=_Git()), environ={}, out=lines.append,
    )


@pytest.fixture
def forbid_config(monkeypatch: Any) -> list[Any]:
    """``load_config`` không được gọi khi Env_Guard từ chối (``.env`` chưa được đọc)."""
    calls: list[Any] = []

    def boom(*args: Any, **kwargs: Any) -> Any:
        calls.append(args)
        raise AssertionError("Env_File bị đọc trước khi Env_Guard đạt")

    monkeypatch.setattr(cli, "load_config", boom)
    return calls


def _assert_refused(repo: _Repo, lines: list[str], code: int, err: str,
                    factory: FailingConnectFactory, before: dict[str, bytes]) -> None:
    assert code == GUARD_EXIT_CODE
    assert len(lines) == 1, lines
    assert lines[0].startswith(f"ENV_REFUSED {err} ")
    assert factory.calls == 0
    assert repo.tree() == before  # không tạo/ghi/xóa file nào
    repo.assert_no_secret(lines)


# ---------------------------------------------------------------------------
# Nhánh hợp lệ → dòng ENVIRONMENT, output theo môi trường (Req 7.3, 9.4)
# ---------------------------------------------------------------------------


def test_dev_branch_prints_environment_first_and_uses_legacy_layout(repo: _Repo) -> None:
    lines: list[str] = []
    code = _run(repo, lines=lines)

    assert code == 0, lines
    assert lines[0] == "ENVIRONMENT DEV (branch feature/test)"
    out = repo.root / "discovery" / "output"
    assert (out / "checkpoint_report.md").is_file()
    assert parse_marker((out / MARKER_NAME).read_bytes()) == "dev"
    assert not (repo.root / "docs" / MARKER_NAME).exists()  # Legacy docs/ chỉ được kiểm
    for name in DOC_NAMES:
        assert (repo.root / "docs" / name).is_file()
    assert not (repo.root / "discovery" / "output.stg").exists()
    assert not (repo.root / "docs.stg").exists()
    report = (out / "checkpoint_report.md").read_text(encoding="utf-8")
    assert f"{ENV_LINE_PREFIX}DEV\n" in report
    repo.assert_no_secret(lines)


def test_stg_branch_writes_only_env_roots(repo: _Repo) -> None:
    repo.set_branch("stg")
    repo.write_stg_secret()
    lines: list[str] = []
    code = _run(repo, lines=lines)

    assert code == 0, lines
    assert lines[0] == "ENVIRONMENT STG (branch stg)"
    out = repo.root / "discovery" / "output.stg"
    docs = repo.root / "docs.stg"
    for root in (out, docs):
        assert parse_marker((root / MARKER_NAME).read_bytes()) == "stg"
    for name in DOC_NAMES:
        assert (docs / name).is_file()
        assert not (repo.root / "docs" / name).exists()
    assert not (repo.root / "discovery" / "output").exists()
    report = (out / "checkpoint_report.md").read_text(encoding="utf-8")
    assert f"{ENV_LINE_PREFIX}STG\n" in report
    assert lines[-1] == report
    # Quét Secret bỏ qua .env.stg (chứa mật khẩu giả) nên vẫn đạt.
    assert json.loads((out / "secret_scan.json").read_text(encoding="utf-8"))["passed"] is True
    repo.assert_no_secret(lines)


def test_docs_only_reads_snapshot_of_active_environment(repo: _Repo) -> None:
    assert _run(repo) == 0  # snapshot dev trong discovery/output
    repo.set_branch("stg")
    repo.write_stg_secret()
    factory = FailingConnectFactory()
    lines: list[str] = []
    code = _run(repo, ["--docs-only"], factory=factory, lines=lines)

    # output.stg chưa có snapshot: không được dùng snapshot của dev.
    assert code == 2, lines
    assert lines[0] == "ENVIRONMENT STG (branch stg)"
    assert factory.calls == 0
    assert not any((repo.root / "docs.stg" / n).exists() for n in DOC_NAMES)


def test_env_option_pointing_to_selected_file_is_accepted(repo: _Repo) -> None:
    repo.set_branch("stg")
    selected = repo.write_stg_secret()
    lines: list[str] = []
    assert _run(repo, ["--env", str(selected)], lines=lines) == 0, lines
    assert lines[0] == "ENVIRONMENT STG (branch stg)"


# ---------------------------------------------------------------------------
# Từ chối: một dòng ENV_REFUSED, exit 3, không đọc .env, không ghi, không kết nối (Req 3.5, 7.1)
# ---------------------------------------------------------------------------


def test_env_option_mismatch_dev(repo: _Repo, tmp_path: Path, forbid_config: list[Any]) -> None:
    other = tmp_path / "other.env"
    other.write_text(_env_text(host=DEV_HOST, password=repo.dev_password, label="DEV"), encoding="utf-8")
    before = repo.tree()
    factory = FailingConnectFactory()
    lines: list[str] = []
    code = _run(repo, ["--env", str(other)], factory=factory, lines=lines)

    _assert_refused(repo, lines, code, ENV_FILE_OVERRIDE_MISMATCH, factory, before)
    assert forbid_config == []


def test_env_option_mismatch_stg_pointing_to_dev_env(repo: _Repo, forbid_config: list[Any]) -> None:
    repo.set_branch("stg")
    repo.write_stg_secret()
    before = repo.tree()
    factory = FailingConnectFactory()
    lines: list[str] = []
    code = _run(repo, ["--env", str(repo.root / ".env")], factory=factory, lines=lines)

    _assert_refused(repo, lines, code, ENV_FILE_OVERRIDE_MISMATCH, factory, before)
    assert forbid_config == []


@pytest.mark.parametrize("case,err", [
    ("missing_secret", ENV_SECRET_FILE_MISSING),
    ("label_mismatch", ENV_LABEL_MISMATCH),
    ("same_as_dev", ENV_SOURCE_SAME_AS_DEV),
    ("marker_mismatch", ENV_MARKER_MISMATCH),
])
def test_stg_guard_refusals(repo: _Repo, forbid_config: list[Any], case: str, err: str) -> None:
    repo.set_branch("stg")
    if case == "label_mismatch":
        repo.write_stg_secret(label="DEV")
    elif case == "same_as_dev":
        repo.write_stg_secret(host=DEV_HOST.upper())
    elif case != "missing_secret":
        repo.write_stg_secret()
    if case == "marker_mismatch":
        out = repo.root / "discovery" / "output.stg"
        out.mkdir(parents=True)
        (out / MARKER_NAME).write_text(build_marker("uat", "2024-01-01T00:00:00Z"), encoding="utf-8")
    before = repo.tree()
    factory = FailingConnectFactory()
    lines: list[str] = []
    code = _run(repo, factory=factory, lines=lines)

    _assert_refused(repo, lines, code, err, factory, before)
    assert forbid_config == []
