"""Unit test cho ``dwh_ops.job_def`` trên Job_Definition thật ``ops/jobs/daily_chain.json``.

Kiểm: file thật hợp lệ, đúng 5 Step theo PA5-07, thời lượng xấu nhất 25140 giây,
``resolve_command`` chỉ thay token ``uv`` đầu, JSON sai hoặc thiếu trường → ``ValueError``
(Req 2.1, 2.2, 2.3).
"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from dwh_ops.job_def import (
    UV_PREFIX,
    Job,
    Step,
    parse_job,
    resolve_command,
    validate_job,
    worst_case_seconds,
)
from dwh_ops.paths import JOB_PATH

EXPECTED_ORDER = ("dwh-ensure", "etl", "analytics", "reconcile-source", "health")
# PA5-07: analytics và reconcile-source phụ thuộc etl; etl phụ thuộc dwh-ensure; health luôn chạy.
EXPECTED_DEPS = {
    "dwh-ensure": (),
    "etl": ("dwh-ensure",),
    "analytics": ("etl",),
    "reconcile-source": ("etl",),
    "health": (),
}
EXPECTED_RUN_IF = {
    "dwh-ensure": "deps_succeeded",
    "etl": "deps_succeeded",
    "analytics": "deps_succeeded",
    "reconcile-source": "deps_succeeded",
    "health": "always",
}
EXPECTED_TIMEOUT = {"dwh-ensure": 300, "etl": 3600, "analytics": 1800, "reconcile-source": 1800, "health": 600}
EXPECTED_CWD = {"dwh-ensure": "ops", "etl": "etl", "analytics": "analytics", "reconcile-source": "ops", "health": "ops"}
EXPECTED_MODULE_SUB = {
    "dwh-ensure": ("dwh_ops", "dwh-ensure"),
    "etl": ("etl_pipeline", "run"),
    "analytics": ("dwh_analytics", "run"),
    "reconcile-source": ("dwh_ops", "reconcile-source"),
    "health": ("dwh_ops", "health"),
}
RETRIED = {"etl", "reconcile-source"}


def _raw_text() -> str:
    return JOB_PATH("daily_chain").read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def daily_chain() -> Job:
    return parse_job(_raw_text())


def _by_id(job: Job) -> dict[str, Step]:
    return {s.id: s for s in job.steps}


# ---------------------------------------------------------------------------
# Job_Definition thật
# ---------------------------------------------------------------------------


def test_daily_chain_has_no_findings(daily_chain: Job) -> None:
    findings = validate_job(daily_chain)
    assert findings == [], [f.render() for f in findings]


def test_daily_chain_name(daily_chain: Job) -> None:
    assert daily_chain.name == "daily_chain"


def test_daily_chain_steps_in_order(daily_chain: Job) -> None:
    assert tuple(s.id for s in daily_chain.steps) == EXPECTED_ORDER


def test_daily_chain_dependencies_and_run_if(daily_chain: Job) -> None:
    steps = _by_id(daily_chain)
    for sid in EXPECTED_ORDER:
        assert steps[sid].depends_on == EXPECTED_DEPS[sid], sid
        assert steps[sid].run_if == EXPECTED_RUN_IF[sid], sid


def test_daily_chain_timeouts_cwd_and_commands(daily_chain: Job) -> None:
    steps = _by_id(daily_chain)
    for sid in EXPECTED_ORDER:
        step = steps[sid]
        assert step.timeout_s == EXPECTED_TIMEOUT[sid], sid
        assert step.cwd == EXPECTED_CWD[sid], sid
        assert tuple(step.command[: len(UV_PREFIX)]) == UV_PREFIX, sid
        assert (step.module, step.subcommand) == EXPECTED_MODULE_SUB[sid], sid
        assert "backfill" not in step.command, sid


def test_daily_chain_retry_policies(daily_chain: Job) -> None:
    for step in daily_chain.steps:
        r = step.retry
        if step.id in RETRIED:
            assert r.max_retries == 3, step.id
            assert r.on_exit_codes == frozenset({6}), step.id
            assert (r.base_delay_s, r.factor, r.max_delay_s) == (60, 2, 600), step.id
        else:
            assert r.max_retries == 0, step.id
            assert r.on_exit_codes == frozenset(), step.id


def test_daily_chain_worst_case_seconds(daily_chain: Job) -> None:
    # 300 + 3600×4 + (60+120+240) + 1800 + 1800×4 + (60+120+240) + 600
    assert worst_case_seconds(daily_chain) == 25140


# ---------------------------------------------------------------------------
# resolve_command
# ---------------------------------------------------------------------------


def test_resolve_command_replaces_only_first_uv(daily_chain: Job) -> None:
    uv_path = "/opt/tools/bin/uv"
    for step in daily_chain.steps:
        resolved = resolve_command(step, uv_path)
        assert resolved[0] == uv_path
        assert resolved[1:] == list(step.command[1:])
        assert len(resolved) == len(step.command)


def test_resolve_command_keeps_later_uv_tokens(daily_chain: Job) -> None:
    base = daily_chain.steps[0]
    step = replace(base, command=(*base.command, "uv"))
    resolved = resolve_command(step, "uv-bin")
    assert resolved[0] == "uv-bin"
    assert resolved[-1] == "uv"
    assert resolved.count("uv-bin") == 1


def test_resolve_command_does_not_mutate_step(daily_chain: Job) -> None:
    step = daily_chain.steps[1]
    before = step.command
    resolve_command(step, "uv-bin")
    assert step.command == before
    assert step.command[0] == "uv"


def test_resolve_command_rejects_empty_uv_path(daily_chain: Job) -> None:
    with pytest.raises(ValueError):
        resolve_command(daily_chain.steps[0], "")


def test_resolve_command_rejects_command_not_starting_with_uv(daily_chain: Job) -> None:
    base = daily_chain.steps[0]
    with pytest.raises(ValueError):
        resolve_command(replace(base, command=("python", *base.command[1:])), "uv-bin")
    with pytest.raises(ValueError):
        resolve_command(replace(base, command=()), "uv-bin")


# ---------------------------------------------------------------------------
# JSON sai định dạng hoặc thiếu trường → ValueError
# ---------------------------------------------------------------------------


def _mutated(mutate) -> str:
    data = json.loads(_raw_text())
    mutate(data)
    return json.dumps(data)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "{",
        "not json",
        '{"format": "dwh-ops-job",}',
        "[]",
        '"daily_chain"',
    ],
    ids=["empty", "unclosed", "garbage", "trailing-comma", "array", "string"],
)
def test_parse_job_rejects_malformed_json(text: str) -> None:
    with pytest.raises(ValueError):
        parse_job(text)


def test_parse_job_rejects_duplicate_key() -> None:
    raw = _raw_text()
    text = raw.replace('"version": 1,', '"version": 1, "version": 1,', 1)
    assert text != raw
    with pytest.raises(ValueError):
        parse_job(text)


@pytest.mark.parametrize("key", ["format", "version", "name", "description", "steps"])
def test_parse_job_rejects_missing_job_key(key: str) -> None:
    with pytest.raises(ValueError):
        parse_job(_mutated(lambda d: d.pop(key)))


@pytest.mark.parametrize("key", ["id", "command", "cwd", "timeout_s", "depends_on", "run_if", "retry"])
def test_parse_job_rejects_missing_step_key(key: str) -> None:
    with pytest.raises(ValueError):
        parse_job(_mutated(lambda d: d["steps"][1].pop(key)))


@pytest.mark.parametrize("key", ["max_retries", "on_exit_codes", "base_delay_s", "factor", "max_delay_s"])
def test_parse_job_rejects_missing_retry_key(key: str) -> None:
    with pytest.raises(ValueError):
        parse_job(_mutated(lambda d: d["steps"][1]["retry"].pop(key)))


def test_parse_job_rejects_unknown_key() -> None:
    with pytest.raises(ValueError):
        parse_job(_mutated(lambda d: d["steps"][0].update({"shell": True})))


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.update({"format": "other"}),
        lambda d: d.update({"version": 2}),
        lambda d: d.update({"version": True}),
        lambda d: d.update({"steps": {}}),
        lambda d: d["steps"][0].update({"timeout_s": "300"}),
        lambda d: d["steps"][0].update({"timeout_s": True}),
        lambda d: d["steps"][0].update({"command": "uv run"}),
        lambda d: d["steps"][0].update({"depends_on": "etl"}),
        lambda d: d["steps"][1]["retry"].update({"on_exit_codes": 6}),
    ],
    ids=["format", "version", "version-bool", "steps-object", "timeout-str", "timeout-bool",
         "command-str", "depends-str", "codes-int"],
)
def test_parse_job_rejects_wrong_shape(mutate) -> None:
    with pytest.raises(ValueError):
        parse_job(_mutated(mutate))


def test_parse_job_accepts_utf8_bom() -> None:
    assert parse_job("\ufeff" + _raw_text()).name == "daily_chain"
