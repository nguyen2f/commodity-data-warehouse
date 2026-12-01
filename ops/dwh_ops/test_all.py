"""Test_Runner: lệnh ``test-all`` chạy bộ test Phase 2, 3, 4, 5 và ghi Test_Results_Marker (Req 13).

- Mỗi bộ chạy bằng đúng lệnh ``uv run`` đã ghim của phase đó (Phase 3 không có ``pyyaml``), một
  subprocess có timeout ``SUITE_TIMEOUT_S`` qua ``process_runner.run_attempt`` (``shell=False``, kết
  thúc cây tiến trình khi quá hạn, bỏ qua ``postgres``). Module này không tự import ``subprocess``.
- Output mỗi bộ đã che Secret và host được ghi vào ``ops/local/tests/<phase>.log`` (Req 13.4).
- Committable_Fingerprint được tính **trước** khi chạy bộ đầu tiên (Req 13.2, 13.3).
- Mã thoát: 0 khi cả bốn bộ exit 0, ``EXIT_TESTS`` (13) trong mọi trường hợp còn lại.

Bộ test Phase 5 không gọi ``run_all`` thật (test dùng runner giả), nên ``test-all`` không đệ quy.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .exit_codes import EXIT_OK, EXIT_TESTS
from .fingerprint import FingerprintError, committable_entries, fingerprint
from .masking_ops import mask_output, secrets_from_env
from .models import AttemptResult
from .paths import ENV_PATH, REPO_ROOT, TEST_RESULTS_PATH, TESTS_LOG_DIR

__all__ = [
    "SUITE_TIMEOUT_S",
    "TEST_SUITES",
    "TestAllDeps",
    "TestSuite",
    "default_deps",
    "marker_payload",
    "run_all",
    "suite_argv",
]

SUITE_TIMEOUT_S = 3600

_UV_RUN = ("uv", "run", "--no-project", "--python", "3.12")
_WITH_BASE = ("--with", "pgserver==0.1.4", "--with", "psycopg2-binary==2.9.10")
_WITH_YAML = ("--with", "pyyaml==6.0.2")
_WITH_TEST = ("--with", "pytest==8.3.4", "--with", "hypothesis==6.122.3")
_PYTEST = ("python", "-B", "-m", "pytest", "tests", "-q")


@dataclass(frozen=True)
class TestSuite:
    """Một bộ test: ``cwd`` tương đối Git_Repo (POSIX), ``argv`` bắt đầu bằng token ``uv``."""

    __test__ = False  # không để pytest thu thập lớp này

    phase: str
    cwd: str
    argv: tuple[str, ...]
    timeout_s: int = SUITE_TIMEOUT_S


def _cmd(with_yaml: bool) -> tuple[str, ...]:
    return (*_UV_RUN, *_WITH_BASE, *(_WITH_YAML if with_yaml else ()), *_WITH_TEST, *_PYTEST)


TEST_SUITES: tuple[TestSuite, ...] = (
    TestSuite("phase2", "warehouse", _cmd(True)),
    TestSuite("phase3", "etl", _cmd(False)),
    TestSuite("phase4", "analytics", _cmd(True)),
    TestSuite("phase5", "ops", _cmd(True)),
)


def suite_argv(suite: TestSuite, uv_path: str) -> list[str]:
    """``argv`` của bộ test với token ``uv`` đầu thay bằng ``uv_path`` (thuần)."""
    argv = list(suite.argv)
    if argv and argv[0] == "uv":
        argv[0] = str(uv_path)
    return argv


SuiteRunner = Callable[..., AttemptResult]
"""Cùng chữ ký ``process_runner.run_attempt(argv, cwd, timeout_s, log_path, secrets, *, runs_dir, repo_root)``."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class TestAllDeps:
    """I/O của Test_Runner, thay được trong test."""

    __test__ = False

    repo_root: Path
    uv_path: str
    runner: SuiteRunner
    git_runner: Any
    secrets: Sequence[str] = ()
    suites: Sequence[TestSuite] = TEST_SUITES
    marker_path: Path = TEST_RESULTS_PATH
    logs_dir: Path = TESTS_LOG_DIR
    now: Callable[[], datetime] = _utc_now
    log: Callable[[str], None] = field(default=print)


def marker_payload(generated_at: str, fp: str, rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Nội dung Test_Results_Marker (thuần)."""
    return {"generated_at": generated_at, "fingerprint": fp, "suites": [dict(r) for r in rows]}


def _write_marker(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=True)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def run_all(deps: TestAllDeps) -> int:
    """Chạy mọi bộ test theo thứ tự, ghi log từng bộ và Test_Results_Marker; trả 0 hoặc 13.

    Không tính được Committable_Fingerprint (git thất bại) → 13, không chạy bộ nào, không ghi marker.
    ``GitGuardViolation`` lan ra cho CLI (mã 3).
    """
    secrets = [s for s in deps.secrets if s]
    say = lambda text: deps.log(mask_output(text, secrets))  # noqa: E731

    try:
        fp = fingerprint(committable_entries(deps.repo_root, deps.git_runner))
    except FingerprintError as exc:
        say(f"test-all: FINGERPRINT_FAILED {exc.code}")
        return EXIT_TESTS

    generated_at = deps.now().isoformat(timespec="seconds")
    rows: list[dict[str, Any]] = []
    all_ok = True
    for suite in deps.suites:
        log_path = Path(deps.logs_dir) / f"{suite.phase}.log"
        result = deps.runner(
            suite_argv(suite, deps.uv_path),
            Path(deps.repo_root) / suite.cwd,
            suite.timeout_s,
            log_path,
            secrets,
            runs_dir=Path(deps.logs_dir),
            repo_root=Path(deps.repo_root),
        )
        ok = (not result.timed_out) and result.exit_code == EXIT_OK
        all_ok = all_ok and ok
        rows.append(
            {
                "phase": suite.phase,
                "cwd": suite.cwd,
                "exit_code": None if result.timed_out else result.exit_code,
                "timed_out": bool(result.timed_out),
                "started_at": result.started_at,
                "duration_s": result.duration_s,
                "log": result.log_relpath,
            }
        )
        state = "TIMEOUT" if result.timed_out else f"exit {result.exit_code}"
        say(f"test-all: {suite.phase} ({suite.cwd}) {state} in {result.duration_s} s -> {result.log_relpath}")

    _write_marker(Path(deps.marker_path), marker_payload(generated_at, fp, rows))
    say(f"test-all: {'PASS' if all_ok else 'FAIL'}; fingerprint {fp}")
    return EXIT_OK if all_ok else EXIT_TESTS


def default_deps(uv_explicit: str | None = None, *, log: Callable[[str], None] = print) -> TestAllDeps:
    """Deps thật: ``uv`` đã phân giải, ``run_attempt``, ``GitRunner`` trên Git_Repo, Secret từ Env_File.

    Env_File chỉ được đọc trong bộ nhớ để lấy giá trị cần che; không in, không ghi.
    """
    from .process_runner import resolve_uv, run_attempt  # noqa: PLC0415
    from .reuse import reused  # noqa: PLC0415

    r = reused()
    env: dict[str, str] = {}
    if ENV_PATH.is_file():
        env.update(r.parse_env_file(ENV_PATH.read_text(encoding="utf-8")))
    env.update({k: v for k, v in os.environ.items() if isinstance(v, str)})
    return TestAllDeps(
        repo_root=REPO_ROOT,
        uv_path=resolve_uv(uv_explicit),
        runner=run_attempt,
        git_runner=r.GitRunner(REPO_ROOT),
        secrets=secrets_from_env(env),
        log=log,
    )
