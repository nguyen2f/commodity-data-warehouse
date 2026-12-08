"""Ops_Tool theo môi trường (dwh-env-config task 6.4): ``env``, ``run --expect-env``, ``child_env``,
``scheduler``, ``PC_ENVIRONMENT`` và khóa ``environment`` của Promotion_Check_File.

Req 7.5, 7.6, 9.5, 9.6, 10.1, 10.2.

Mỗi env dùng một Git_Repo tạm (``.git/HEAD`` trỏ nhánh cùng tên, Environment_Map_File chép từ repo thật,
``.env.<env>`` giả chỉ có ``ENV_LABEL``); Env_Resolution lấy bằng ``resolve_layout`` thật. Runner là bản
giả (không subprocess), không kết nối database, không đăng ký Task Scheduler, không ghi gì vào repo thật.
"""

from __future__ import annotations

import json
import shutil
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from dwh_ops import paths
from dwh_ops import promotion as pm
from dwh_ops.__main__ import main
from dwh_ops.exit_codes import EXIT_GUARD, EXIT_OK
from dwh_ops.paths import REGISTER_SCRIPT_NAME, SCHEDULER_XML_NAME
from dwh_ops.process_runner import EXPECTED_ENV_VAR, child_env
from dwh_ops.scheduler import EXPECT_ENV_OPTION, TASK_NS, task_arguments, task_name

from tests.unit.test_cli import Printed, RecordingRunner, STEP_ORDER, _deps, _never, _no_side_effects, jobs_dir  # noqa: F401
from tests.unit.test_promotion import _deps as _promotion_deps

env_mod = paths.environment
ENVS = ("dev", "stg", "uat")


def _temp_repo(tmp_path: Path, env: str) -> Path:
    repo = tmp_path / ("repo_" + env)
    (repo / ".git").mkdir(parents=True)
    (repo / ".git" / "HEAD").write_text(f"ref: refs/heads/{env}\n", encoding="utf-8")
    (repo / "config").mkdir()
    shutil.copyfile(paths.REPO_ROOT / "config" / "environments.json", repo / "config" / "environments.json")
    if env != "dev":
        (repo / f".env.{env}").write_text(f"ENV_LABEL={env.upper()}\n", encoding="utf-8")
    return repo


def _resolve(tmp_path: Path, env: str) -> Any:
    res = env_mod.resolve_layout(_temp_repo(tmp_path, env), environ={}, use_cache=False)
    assert res.error is None, res.error
    assert (res.environment, res.label, res.branch) == (env, env.upper(), env)
    return res


def _tree(root: Path) -> list[tuple[str, bytes | None]]:
    return sorted((p.relative_to(root).as_posix(), p.read_bytes() if p.is_file() else None)
                  for p in root.rglob("*"))


# ---------------------------------------------------------------------------
# Lệnh env (Req 7.6): đúng trường, không ghi file
# ---------------------------------------------------------------------------


def test_env_command_prints_fields_and_writes_nothing(tmp_path: Path, jobs_dir: Path) -> None:
    res = _resolve(tmp_path, "stg")
    repo = res.roots.docs.parent
    env_mod.write_marker(res.roots.ops_local, "stg")
    deps = _deps(tmp_path, jobs_dir, repo_root=repo, env_resolution=res, env_guard=None)
    before = _tree(tmp_path)
    printed = Printed()
    assert main(["env"], deps=deps, out=printed) == EXIT_OK
    assert _tree(tmp_path) == before
    assert printed.lines[0] == "ENVIRONMENT STG (branch stg)"
    for line in ("env: environment stg", "env: label STG", "env: branch stg", "env: secret_file .env.stg",
                 "env: root ops_local ops/local.stg marker OK stg"):
        assert line in printed.lines, line
    for name, rel in (("discovery_output", "discovery/output.stg"), ("warehouse_local", "warehouse/local.stg"),
                      ("etl_local", "etl/local.stg"), ("analytics_local", "analytics/local.stg"),
                      ("docs", "docs.stg"), ("persistent_dwh", "warehouse/local.stg/dwh_pg")):
        assert any(line.startswith(f"env: root {name} {rel} marker ABSENT") for line in printed.lines), name
    assert str(tmp_path) not in printed.text
    assert "ENV_LABEL=" not in printed.text


def test_env_command_reports_mismatch_and_writes_nothing(tmp_path: Path, jobs_dir: Path) -> None:
    res = _resolve(tmp_path, "uat")
    env_mod.write_marker(res.roots.warehouse_local, "stg")
    deps = _deps(tmp_path, jobs_dir, repo_root=res.roots.docs.parent, env_resolution=res, env_guard=None)
    before = _tree(tmp_path)
    printed = Printed()
    assert main(["env"], deps=deps, out=printed) == EXIT_GUARD == 3
    assert _tree(tmp_path) == before
    assert printed.lines[0].startswith("ENV_REFUSED ENV_MARKER_MISMATCH")
    line = next(x for x in printed.lines if x.startswith("env: root warehouse_local "))
    assert "ENV_MARKER_MISMATCH" in line


# ---------------------------------------------------------------------------
# run --expect-env (Req 7.5) và DWH_ENV_EXPECTED (Req 7.4)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("wanted", ["stg", "uat", "prod"])
def test_run_expect_env_mismatch_exit_3_without_steps(tmp_path: Path, jobs_dir: Path, wanted: str) -> None:
    res = _resolve(tmp_path, "dev")
    runner = RecordingRunner()
    deps = _deps(tmp_path, jobs_dir, runner=runner, acquire=_never, env_resolution=res)
    before = _tree(tmp_path)
    printed = Printed()
    assert main(["run", "--expect-env", wanted], deps=deps, out=printed) == EXIT_GUARD == 3
    assert runner.calls == []
    assert printed.lines[0].startswith("ENV_REFUSED ENV_EXPECTED_MISMATCH")
    assert len(printed.lines) == 1
    _no_side_effects(deps)
    assert _tree(tmp_path) == before  # không Env_Marker, Run_History hay run.log


class EnvRecordingRunner(RecordingRunner):
    def __init__(self) -> None:
        super().__init__()
        self.expected: list[Any] = []

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.expected.append(kwargs.get("expected_env"))
        return super().__call__(*args, **kwargs)


@pytest.mark.parametrize("env", ENVS)
def test_run_expect_env_match_passes_expected_env_to_every_step(tmp_path: Path, jobs_dir: Path, env: str) -> None:
    res = _resolve(tmp_path, env)
    runner = EnvRecordingRunner()
    deps = _deps(tmp_path, jobs_dir, runner=runner, env_resolution=res)
    printed = Printed()
    assert main(["run", "--expect-env", env], deps=deps, out=printed) == EXIT_OK
    assert printed.lines[0] == f"ENVIRONMENT {env.upper()} (branch {env})"
    assert runner.calls == list(STEP_ORDER)
    assert runner.expected == [env] * len(STEP_ORDER)


def test_child_env_sets_expected_env_var() -> None:
    base = {"PATH": "x", EXPECTED_ENV_VAR: "old"}
    env = child_env(base, "stg")
    assert EXPECTED_ENV_VAR == "DWH_ENV_EXPECTED"
    assert env[EXPECTED_ENV_VAR] == "stg"
    assert env["PYTHONIOENCODING"] == "utf-8" and env["PYTHONDONTWRITEBYTECODE"] == "1"
    assert base[EXPECTED_ENV_VAR] == "old"  # base không bị sửa
    assert child_env(base)[EXPECTED_ENV_VAR] == "old"
    assert EXPECTED_ENV_VAR not in child_env({"PATH": "x"})
    with pytest.raises(ValueError):
        child_env({}, " ")


# ---------------------------------------------------------------------------
# scheduler (Req 10.1, 10.2): tên tác vụ có Env_Label, lệnh có --expect-env
# ---------------------------------------------------------------------------


def test_task_name_and_arguments_are_env_bound() -> None:
    assert [task_name(e.upper()) for e in ENVS] == ["DWH Daily Chain DEV", "DWH Daily Chain STG",
                                                     "DWH Daily Chain UAT"]
    for bad in ("dev", "PROD", "", None):
        with pytest.raises(ValueError):
            task_name(bad)  # type: ignore[arg-type]
    args = task_arguments("daily_chain", "UVBIN", "uat")
    i = args.index("--job")
    assert args[i:i + 4] == ["--job", "daily_chain", EXPECT_ENV_OPTION, "uat"]
    assert EXPECT_ENV_OPTION not in task_arguments("daily_chain", "UVBIN")
    with pytest.raises(ValueError):
        task_arguments("daily_chain", "UVBIN", "prod")


@pytest.mark.parametrize("env", ENVS)
def test_scheduler_command_binds_task_to_env(tmp_path: Path, jobs_dir: Path, env: str) -> None:
    res = _resolve(tmp_path, env)
    deps = _deps(tmp_path, jobs_dir, env_resolution=res, today=lambda: datetime(2027, 1, 1).date())
    printed = Printed()
    assert main(["scheduler", "--time", "06:00"], deps=deps, out=printed) == EXIT_OK
    label = env.upper()
    assert printed.lines[0] == f"ENVIRONMENT {label} (branch {env})"
    assert f"scheduler: tác vụ 'DWH Daily Chain {label}' (--expect-env {env})" in printed.lines
    sched = Path(deps.scheduler_dir)
    script = (sched / REGISTER_SCRIPT_NAME).read_text(encoding="utf-8-sig")
    assert f"DWH Daily Chain {label}" in script
    root = ET.fromstring((sched / SCHEDULER_XML_NAME).read_bytes())
    arguments = root.find(f".//{{{TASK_NS}}}Arguments").text
    assert f"{EXPECT_ENV_OPTION} {env}" in arguments
    assert (res.roots.ops_local / env_mod.MARKER_NAME).is_file()  # marker chỉ trong repo tạm


# ---------------------------------------------------------------------------
# PC_ENVIRONMENT (Req 9.6) và khóa environment (Req 9.5)
# ---------------------------------------------------------------------------


def _env_check_deps(res: Any) -> pm.PromotionDeps:
    return pm.PromotionDeps(env_resolution=res, ops_local_dir=res.roots.ops_local,
                            warehouse_local_dir=res.roots.warehouse_local,
                            persistent_dwh_dir=res.roots.persistent_dwh)


@pytest.mark.parametrize("env", ENVS)
def test_pc_environment_passes_when_all_markers_match(tmp_path: Path, env: str) -> None:
    res = _resolve(tmp_path, env)
    for root in (res.roots.ops_local, res.roots.warehouse_local, res.roots.persistent_dwh):
        env_mod.write_marker(root, env)
    before = _tree(tmp_path)
    check = pm._real_environment_check(_env_check_deps(res))()
    assert (check.code, check.status) == ("PC_ENVIRONMENT", "PASS"), check.reason
    assert _tree(tmp_path) == before  # chỉ đọc


@pytest.mark.parametrize(("case", "expect"), [
    ("missing", "ENV_MARKER_MISSING"),
    ("other", "ENV_MARKER_MISMATCH"),
])
def test_pc_environment_fails_on_missing_or_other_marker(tmp_path: Path, case: str, expect: str) -> None:
    res = _resolve(tmp_path, "stg")
    env_mod.write_marker(res.roots.ops_local, "stg")
    env_mod.write_marker(res.roots.persistent_dwh, "stg")
    if case == "other":
        (res.roots.warehouse_local / env_mod.MARKER_NAME).unlink(missing_ok=True)
        env_mod.write_marker(res.roots.warehouse_local, "uat")
    before = _tree(tmp_path)
    check = pm._real_environment_check(_env_check_deps(res))()
    assert check.status == "FAIL" and expect in check.reason
    assert _tree(tmp_path) == before


def test_check_environment_pure_cases(tmp_path: Path) -> None:
    res = _resolve(tmp_path, "dev")
    ok = env_mod.GuardResult(refused=False)
    owners = dict.fromkeys(pm.ENVIRONMENT_ROOTS, "dev")
    assert pm.check_environment(res, ok, owners).status == "PASS"
    assert "GUARD_NOT_RUN" in pm.check_environment(res, None, owners).reason
    refused = env_mod.GuardResult(refused=True, code=env_mod.ENV_LABEL_MISMATCH)
    assert "GUARD_REFUSED: ENV_LABEL_MISMATCH" in pm.check_environment(res, refused, owners).reason
    bad = dict(owners, ops_local=pm.MARKER_INVALID_OWNER)
    assert "ENV_MARKER_INVALID: ops_local" in pm.check_environment(res, ok, bad).reason
    unresolved = env_mod.EnvResolution(None, None, None, env_mod.ENV_BRANCH_UNMAPPED, None,
                                       env_mod.roots_for(None, tmp_path))
    assert "ENV_UNRESOLVED: ENV_BRANCH_UNMAPPED" in pm.check_environment(unresolved, ok, owners).reason
    assert pm.CHECK_CODES[0] == "PC_ENVIRONMENT"


def test_promotion_payload_has_environment_key() -> None:
    checks = [pm.PromotionCheck("PC_ENVIRONMENT", "PASS", "ok")]
    assert pm.promotion_payload("2027-01-01T00:00:00+00:00", checks, "uat")["environment"] == "uat"
    payload = pm.promotion_payload("2027-01-01T00:00:00+00:00", checks)
    assert "environment" in payload and payload["environment"] is None


def test_run_promotion_check_writes_environment(tmp_path: Path) -> None:
    res = _resolve(tmp_path, "stg")
    deps = _promotion_deps(tmp_path / "promo")
    deps.env_resolution = res
    pm.run_promotion_check(deps)
    out = json.loads(Path(deps.output_path).read_text(encoding="utf-8"))
    assert out["environment"] == "stg"
    assert out["checks"][0]["code"] == "PC_ENVIRONMENT"
