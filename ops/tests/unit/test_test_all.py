"""Unit test cho Test_Runner (``test-all``) với runner giả (Req 13.1, 13.2).

Không chạy bộ test thật: runner giả ghi argv/cwd và trả ``AttemptResult`` theo kịch bản. Marker và log
chỉ ghi trong ``tmp_path``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import dwh_ops.test_all as ta
from dwh_ops.exit_codes import EXIT_OK, EXIT_TESTS
from dwh_ops.fingerprint import LS_FILES_ARGS, fingerprint
from dwh_ops.models import AttemptResult

UV_PREFIX = ["uv", "run", "--no-project", "--python", "3.12"]
BASE_WITH = ["--with", "pgserver==0.1.4", "--with", "psycopg2-binary==2.9.10"]
TEST_WITH = ["--with", "pytest==8.3.4", "--with", "hypothesis==6.122.3"]
PYTEST = ["python", "-B", "-m", "pytest", "tests", "-q"]
YAML = ["--with", "pyyaml==6.0.2"]


@dataclass
class _GitResult:
    ok: bool
    stdout: bytes


class _Git:
    """GitRunner giả: chỉ trả output ``ls-files`` cấu hình sẵn, ghi lại lệnh."""

    def __init__(self, paths: list[str], ok: bool = True) -> None:
        self.paths = paths
        self.ok = ok
        self.calls: list[list[str]] = []

    def run(self, args: list[str], stdin: Any = None) -> _GitResult:
        self.calls.append(list(args))
        return _GitResult(self.ok, b"".join(p.encode() + b"\x00" for p in self.paths))


class _Runner:
    def __init__(self, exits: dict[str, int | None]) -> None:
        self.exits = exits
        self.calls: list[dict[str, Any]] = []

    def __call__(self, argv, cwd, timeout_s, log_path, secrets, *, runs_dir, repo_root) -> AttemptResult:
        phase = Path(log_path).stem
        self.calls.append({"argv": list(argv), "cwd": Path(cwd), "timeout_s": timeout_s, "log": Path(log_path)})
        code = self.exits.get(phase, 0)
        return AttemptResult(
            exit_code=code,
            timed_out=code is None,
            started_at="2026-01-01T00:00:00+00:00",
            duration_s=1.5,
            log_relpath=f"ops/local/tests/{phase}.log",
            waited_s=0,
        )


def _repo(tmp_path: Path) -> tuple[Path, _Git]:
    root = tmp_path / "repo"
    (root / "ops").mkdir(parents=True)
    (root / "ops" / "a.txt").write_text("a", encoding="utf-8")
    (root / "README.md").write_text("r", encoding="utf-8")
    return root, _Git(["ops/a.txt", "README.md"])


def _deps(tmp_path: Path, runner: _Runner, git: _Git, root: Path) -> ta.TestAllDeps:
    return ta.TestAllDeps(
        repo_root=root,
        uv_path="UVBIN",
        runner=runner,
        git_runner=git,
        marker_path=tmp_path / "local" / "test_results.json",
        logs_dir=tmp_path / "local" / "tests",
        now=lambda: datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
        log=lambda _t: None,
    )


def test_four_suites_with_pinned_commands_and_cwd(tmp_path: Path) -> None:
    root, git = _repo(tmp_path)
    runner = _Runner({})
    assert ta.run_all(_deps(tmp_path, runner, git, root)) == EXIT_OK

    assert git.calls == [list(LS_FILES_ARGS)]
    assert [c["cwd"] for c in runner.calls] == [root / "warehouse", root / "etl", root / "analytics", root / "ops"]
    with_yaml = ["UVBIN", *UV_PREFIX[1:], *BASE_WITH, *YAML, *TEST_WITH, *PYTEST]
    no_yaml = ["UVBIN", *UV_PREFIX[1:], *BASE_WITH, *TEST_WITH, *PYTEST]
    assert [c["argv"] for c in runner.calls] == [with_yaml, no_yaml, with_yaml, with_yaml]
    assert "pyyaml==6.0.2" not in runner.calls[1]["argv"]
    assert all(c["timeout_s"] == 3600 for c in runner.calls)
    assert [c["log"].name for c in runner.calls] == ["phase2.log", "phase3.log", "phase4.log", "phase5.log"]


def test_suite_definitions_match_pinned_commands() -> None:
    assert [(s.phase, s.cwd) for s in ta.TEST_SUITES] == [
        ("phase2", "warehouse"),
        ("phase3", "etl"),
        ("phase4", "analytics"),
        ("phase5", "ops"),
    ]
    assert list(ta.TEST_SUITES[1].argv) == [*UV_PREFIX, *BASE_WITH, *TEST_WITH, *PYTEST]
    assert ta.suite_argv(ta.TEST_SUITES[0], "X")[0] == "X"
    assert ta.suite_argv(ta.TEST_SUITES[0], "X")[1:] == list(ta.TEST_SUITES[0].argv[1:])


def test_marker_has_exit_code_duration_and_fingerprint(tmp_path: Path) -> None:
    root, git = _repo(tmp_path)
    expected_fp = fingerprint([("ops/a.txt", b"a"), ("README.md", b"r")])
    deps = _deps(tmp_path, _Runner({}), git, root)
    assert ta.run_all(deps) == EXIT_OK

    marker = json.loads(deps.marker_path.read_text(encoding="utf-8"))
    assert marker["fingerprint"] == expected_fp
    assert marker["generated_at"] == "2026-01-02T03:04:05+00:00"
    assert [s["phase"] for s in marker["suites"]] == ["phase2", "phase3", "phase4", "phase5"]
    for s in marker["suites"]:
        assert s["exit_code"] == 0
        assert s["timed_out"] is False
        assert s["duration_s"] == 1.5
        assert s["started_at"]


def test_one_suite_failing_returns_13(tmp_path: Path) -> None:
    root, git = _repo(tmp_path)
    deps = _deps(tmp_path, _Runner({"phase4": 1}), git, root)
    assert ta.run_all(deps) == EXIT_TESTS
    marker = json.loads(deps.marker_path.read_text(encoding="utf-8"))
    by_phase = {s["phase"]: s for s in marker["suites"]}
    assert by_phase["phase4"]["exit_code"] == 1
    assert by_phase["phase5"]["exit_code"] == 0  # các bộ sau vẫn chạy


def test_timeout_suite_returns_13(tmp_path: Path) -> None:
    root, git = _repo(tmp_path)
    deps = _deps(tmp_path, _Runner({"phase2": None}), git, root)
    assert ta.run_all(deps) == EXIT_TESTS
    marker = json.loads(deps.marker_path.read_text(encoding="utf-8"))
    assert marker["suites"][0]["timed_out"] is True
    assert marker["suites"][0]["exit_code"] is None


def test_git_failure_returns_13_without_running(tmp_path: Path) -> None:
    root, _ = _repo(tmp_path)
    runner = _Runner({})
    deps = _deps(tmp_path, runner, _Git([], ok=False), root)
    assert ta.run_all(deps) == EXIT_TESTS
    assert runner.calls == []
    assert not deps.marker_path.exists()
