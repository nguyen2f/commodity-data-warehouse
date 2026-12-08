"""Unit test cho CLI ``dwh_ops.__main__`` (Req 3.9, 5.2, 7.2, 7.3, 8.6).

Mọi đường dẫn của ``Deps`` trỏ vào ``tmp_path``; Job_Definition thật chỉ được đọc rồi chép sang
``tmp_path``. Runner, biến ``DWH_DB_*`` và Secret được thay bằng giá trị giả (Secret ghép lúc chạy).
Không test nào chạy subprocess, kết nối database hay đọc Env_File thật.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from dwh_ops.__main__ import Deps, main
from dwh_ops.exit_codes import EXIT_CHAIN, EXIT_GUARD, EXIT_INPUT, EXIT_LOCKED, EXIT_OK, EXIT_OTHER
from dwh_ops.history import read_history
from dwh_ops.lock import current_lock_info, encode_lock, read_lock
from dwh_ops.models import AttemptResult
from dwh_ops import paths
from dwh_ops.paths import JOB_PATH

from tests.conftest import FakeClock, FakeSleep

STEP_ORDER = ("dwh-ensure", "etl", "analytics", "reconcile-source", "health")
RUN_ID = "20270101T060000Z-abc123"
FAKE_SECRET = "".join(["Pw", "9x", "!Kq", "7z"])
EXTERNAL_ENV = {"DWH_DB_" + "HOST": "managed-dwh"}


class RecordingRunner:
    """Thay ``process_runner.run_attempt``: mã thoát theo Step (lấy từ tên Step_Log), ghi lời gọi."""

    def __init__(self, codes: dict[str, int] | None = None, *, error: BaseException | None = None) -> None:
        self.codes = dict(codes or {})
        self.error = error
        self.calls: list[str] = []

    def __call__(self, argv: Any, cwd: Path, timeout_s: int, log_path: Path, secrets: Any, **kwargs: Any) -> AttemptResult:
        step_id = Path(log_path).name.split(".attempt", 1)[0]
        self.calls.append(step_id)
        if self.error is not None:
            raise self.error
        return AttemptResult(
            exit_code=self.codes.get(step_id, 0),
            timed_out=False,
            started_at="2027-01-01T06:00:00+00:00",
            duration_s=1.0,
            log_relpath=f"ops/local/runs/{RUN_ID}/{Path(log_path).name}",
            waited_s=0,
        )


class Printed:
    """Hàm ``out`` giả ghi lại mọi dòng (không phải list: ``main`` dùng ``out or _console``)."""

    def __init__(self) -> None:
        self.lines: list[str] = []

    def __call__(self, text: str) -> None:
        self.lines.append(text)

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


def _never(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("không được gọi")


@pytest.fixture
def jobs_dir(tmp_path: Path) -> Path:
    d = tmp_path / "jobs"
    d.mkdir()
    (d / "daily_chain.json").write_text(JOB_PATH("daily_chain").read_text(encoding="utf-8"), encoding="utf-8")
    return d


def _deps(tmp_path: Path, jobs_dir: Path, *, env: dict[str, str] | None = None,
          runner: Any = None, **overrides: Any) -> Deps:
    local = tmp_path / "ops_local"
    uv = tmp_path / "bin" / "uv.exe"
    uv.parent.mkdir(parents=True, exist_ok=True)
    uv.write_bytes(b"")
    clock = FakeClock()
    values: dict[str, Any] = dict(
        repo_root=tmp_path,
        ops_dir=tmp_path / "ops",
        jobs_dir=jobs_dir,
        env_path=tmp_path / "missing.env",
        history_path=local / "run_history.jsonl",
        lock_path=local / "chain.lock",
        runs_dir=local / "runs",
        ops_report_path=local / "ops_report.md",
        run_log_path=local / "run.log",
        source_recon_path=local / "source_reconciliation.json",
        health_path=local / "health.json",
        test_results_path=local / "test_results.json",
        promotion_check_path=local / "promotion_check.json",
        checkpoint_path=local / "checkpoint_report_p5.md",
        scheduler_dir=local / "scheduler",
        local_guide_path=tmp_path / "docs" / "OPERATION_GUIDE.md",
        snapshot_path=tmp_path / "missing_snapshot.json",
        mart_apply_path=tmp_path / "missing_mart_apply.json",
        load_dwh_env=lambda: dict(env or {}),
        load_secrets=lambda: (FAKE_SECRET,),
        which=lambda name: str(uv),
        run_attempt=runner if runner is not None else _never,
        sleep=FakeSleep(clock),
        now=clock.utcnow,
        new_run_id=lambda _moment: RUN_ID,
        # Env_Resolution DEV trên repo tạm: Env_Guard thật chỉ ghi Env_Marker trong tmp_path.
        env_resolution=_tmp_resolution(tmp_path),
    )
    values.update(overrides)
    return Deps(**values)


def _tmp_resolution(root: Path) -> Any:
    env = paths.environment
    return env.EnvResolution(branch="feature/test", environment="dev", label="DEV", error=None,
                             secret_file=None, roots=env.roots_for("dev", root))


@pytest.fixture
def no_connect(monkeypatch: pytest.MonkeyPatch) -> None:
    import psycopg2

    monkeypatch.setattr(psycopg2, "connect", _never)


def _no_side_effects(deps: Deps) -> None:
    assert not Path(deps.lock_path).exists()
    assert not Path(deps.history_path).exists()
    assert not Path(deps.run_log_path).exists()
    assert not Path(deps.runs_dir).exists()
    assert not Path(deps.ops_report_path).exists()


# ---------------------------------------------------------------------------
# --help, plan, Dry_Run
# ---------------------------------------------------------------------------


def test_help_exits_zero(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--help"]) == EXIT_OK
    out = capsys.readouterr().out
    for command in ("plan", "run", "reconcile-source", "health", "scheduler", "checkpoint"):
        assert command in out


@pytest.mark.parametrize("argv", [["plan"], ["run", "--dry-run"]])
def test_dry_run_has_no_side_effects(tmp_path: Path, jobs_dir: Path, no_connect: None, argv: list[str]) -> None:
    deps = _deps(tmp_path, jobs_dir, acquire=_never, release=_never, lock_info=_never)
    printed = Printed()
    assert main(argv, deps=deps, out=printed) == EXIT_OK
    for step in STEP_ORDER:
        assert step in printed.text
    assert "60, 120, 240" in printed.text
    assert "25140" in printed.text
    _no_side_effects(deps)


def test_plan_with_external_env_only_warns(tmp_path: Path, jobs_dir: Path, no_connect: None) -> None:
    deps = _deps(tmp_path, jobs_dir, env=EXTERNAL_ENV)
    printed = Printed()
    assert main(["plan"], deps=deps, out=printed) == EXIT_OK
    assert "EXTERNAL_TARGET_REFUSED" in printed.text
    _no_side_effects(deps)


def test_dry_run_with_external_env_refused(tmp_path: Path, jobs_dir: Path, no_connect: None) -> None:
    deps = _deps(tmp_path, jobs_dir, env=EXTERNAL_ENV)
    printed = Printed()
    assert main(["run", "--dry-run"], deps=deps, out=printed) == EXIT_GUARD == 3
    _no_side_effects(deps)


# ---------------------------------------------------------------------------
# Job_Definition sai → 2
# ---------------------------------------------------------------------------


def _bad_job(jobs_dir: Path) -> None:
    job = json.loads((jobs_dir / "daily_chain.json").read_text(encoding="utf-8"))
    job["steps"][1]["timeout_s"] = 0
    (jobs_dir / "daily_chain.json").write_text(json.dumps(job), encoding="utf-8")


@pytest.mark.parametrize("argv", [["plan"], ["run", "--dry-run"]])
def test_invalid_job_dry_run_exit_input(tmp_path: Path, jobs_dir: Path, argv: list[str]) -> None:
    _bad_job(jobs_dir)
    deps = _deps(tmp_path, jobs_dir)
    printed = Printed()
    assert main(argv, deps=deps, out=printed) == EXIT_INPUT == 2
    assert "etl:" in printed.text
    _no_side_effects(deps)


def test_invalid_job_run_exit_input_and_history(tmp_path: Path, jobs_dir: Path) -> None:
    _bad_job(jobs_dir)
    deps = _deps(tmp_path, jobs_dir)
    assert main(["run"], deps=deps, out=Printed()) == EXIT_INPUT
    records, skipped = read_history(deps.history_path)
    assert skipped == 0 and [r["status"] for r in records] == ["INVALID_JOB"]
    assert not Path(deps.lock_path).exists()


def test_malformed_job_exit_input(tmp_path: Path, jobs_dir: Path) -> None:
    (jobs_dir / "daily_chain.json").write_text("{not json", encoding="utf-8")
    deps = _deps(tmp_path, jobs_dir)
    assert main(["plan"], deps=deps, out=Printed()) == EXIT_INPUT


# ---------------------------------------------------------------------------
# run
# ---------------------------------------------------------------------------


def test_run_external_env_refused_without_runner(tmp_path: Path, jobs_dir: Path) -> None:
    deps = _deps(tmp_path, jobs_dir, env=EXTERNAL_ENV, acquire=_never)
    printed = Printed()
    assert main(["run"], deps=deps, out=printed) == EXIT_GUARD == 3
    assert "EXTERNAL_TARGET_REFUSED" in printed.text
    records, _ = read_history(deps.history_path)
    assert [r["status"] for r in records] == ["REFUSED"]
    assert not Path(deps.lock_path).exists()


def test_run_busy_lock_exit_locked(tmp_path: Path, jobs_dir: Path) -> None:
    deps = _deps(tmp_path, jobs_dir)
    lock = Path(deps.lock_path)
    lock.parent.mkdir(parents=True, exist_ok=True)
    holder = current_lock_info("other-run", "2027-01-01T05:00:00+00:00")
    lock.write_bytes(encode_lock(holder))
    printed = Printed()
    assert main(["run"], deps=deps, out=printed) == EXIT_LOCKED == 9
    records, _ = read_history(deps.history_path)
    assert [r["status"] for r in records] == ["LOCKED"]
    assert records[0]["steps"] == []
    # Khóa của Chain_Run khác giữ nguyên.
    existing = read_lock(lock)
    assert existing is not None and getattr(existing, "run_id", None) == "other-run"


def test_run_all_steps_succeed(tmp_path: Path, jobs_dir: Path) -> None:
    runner = RecordingRunner()
    deps = _deps(tmp_path, jobs_dir, runner=runner)
    printed = Printed()
    assert main(["run", "--job", "daily_chain"], deps=deps, out=printed) == EXIT_OK
    assert runner.calls == list(STEP_ORDER)
    records, skipped = read_history(deps.history_path)
    assert skipped == 0 and len(records) == 1
    assert records[0]["status"] == "SUCCEEDED" and records[0]["run_id"] == RUN_ID
    assert [s["status"] for s in records[0]["steps"]] == ["SUCCEEDED"] * 5
    assert Path(deps.ops_report_path).is_file()
    assert not Path(deps.lock_path).exists()
    assert FAKE_SECRET not in Path(deps.run_log_path).read_text(encoding="utf-8")


def test_run_failed_step_exit_chain(tmp_path: Path, jobs_dir: Path) -> None:
    runner = RecordingRunner({"etl": 1})
    deps = _deps(tmp_path, jobs_dir, runner=runner)
    assert main(["run"], deps=deps, out=Printed()) == EXIT_CHAIN == 10
    assert runner.calls == ["dwh-ensure", "etl", "health"]
    records, _ = read_history(deps.history_path)
    assert records[-1]["status"] == "FAILED"
    statuses = {s["id"]: s["status"] for s in records[-1]["steps"]}
    assert statuses["analytics"] == statuses["reconcile-source"] == "SKIPPED"
    assert not Path(deps.lock_path).exists()


def test_run_lock_released_when_runner_raises(tmp_path: Path, jobs_dir: Path) -> None:
    runner = RecordingRunner(error=RuntimeError(f"boom {FAKE_SECRET}"))
    deps = _deps(tmp_path, jobs_dir, runner=runner)
    printed = Printed()
    assert main(["run"], deps=deps, out=printed) == EXIT_OTHER
    assert runner.calls == ["dwh-ensure"]
    assert not Path(deps.lock_path).exists()
    assert "RuntimeError" in printed.text and FAKE_SECRET not in printed.text
    records, _ = read_history(deps.history_path)
    assert [r["status"] for r in records] == ["FAILED"]


def test_run_lock_released_when_runner_raises_with_real_release_spy(tmp_path: Path, jobs_dir: Path) -> None:
    from dwh_ops.lock import release as real_release

    released: list[str] = []

    def release(path: Path, run_id: str) -> bool:
        released.append(run_id)
        return real_release(path, run_id)

    deps = _deps(tmp_path, jobs_dir, runner=RecordingRunner(error=KeyError("x")), release=release)
    assert main(["run"], deps=deps, out=Printed()) == EXIT_OTHER
    assert released == [RUN_ID]
    assert not Path(deps.lock_path).exists()


# ---------------------------------------------------------------------------
# scheduler
# ---------------------------------------------------------------------------


def test_scheduler_invalid_time_writes_nothing(tmp_path: Path, jobs_dir: Path) -> None:
    deps = _deps(tmp_path, jobs_dir)
    printed = Printed()
    assert main(["scheduler", "--time", "25:00"], deps=deps, out=printed) == EXIT_INPUT == 2
    assert "TIME_INVALID" in printed.text
    assert not Path(deps.scheduler_dir).exists()


def test_scheduler_valid_time_writes_two_files(tmp_path: Path, jobs_dir: Path) -> None:
    deps = _deps(tmp_path, jobs_dir, today=lambda: datetime(2027, 1, 1).date())
    assert main(["scheduler", "--time", "06:00"], deps=deps, out=Printed()) == EXIT_OK
    names = sorted(p.name for p in Path(deps.scheduler_dir).iterdir())
    assert names == ["dwh_daily_chain.xml", "register_task.ps1"]
