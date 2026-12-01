# Feature: dwh-phase5-operations, Property 3: Orchestrator khớp mô hình lịch chạy
"""Property test kiểm theo mô hình cho ``dwh_ops.executor.execute_chain``.

Với mọi Job hợp lệ (``valid_jobs()``) và mọi kịch bản kết quả (``outcome_scripts(job)``: mỗi Step một
dãy mã thoát hoặc ``None`` = timeout cho từng Attempt), ``execute_chain`` chạy với ``FakeRunner``,
``FakeSleep`` và ``FakeClock`` của ``conftest`` cho kết quả bằng mô hình tham chiếu viết riêng ở đây:

- Step được gọi theo đúng thứ tự khai báo, Attempt đánh số 1, 2, ... liên tiếp;
- Step ``deps_succeeded`` có phụ thuộc không ``SUCCEEDED`` là ``SKIPPED`` và không có Attempt;
  Step ``always`` luôn chạy;
- số Attempt bằng 1 + số retry thực dùng và không quá ``1 + max_retries``;
- retry chỉ khi mã thoát thuộc ``on_exit_codes`` và Attempt không timeout;
- các lần ``sleep`` bằng đúng tiền tố của dãy backoff (và ``waited_s`` của Attempt ghi đúng giá trị đó);
- Ops_Status của Step bằng ``ops_status`` của Attempt cuối;
- Chain_Run ``SUCCEEDED`` khi và chỉ khi mọi Step ``SUCCEEDED``.

**Validates: Requirements 3.1, 3.4, 3.5, 3.6, 3.8, 4.1, 4.3, 4.4**
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_ops.executor import execute_chain
from dwh_ops.exit_codes import ops_status
from dwh_ops.job_def import Job, Step
from tests.conftest import FakeClock, FakeRunner, FakeSleep
from tests.property.strategies_p5 import outcome_scripts, valid_jobs

RUN_ID = "20270101T060000Z-abc123"


# ---------------------------------------------------------------------------
# Mô hình tham chiếu (không gọi lại executor, retry.should_retry hay retry.backoff_delays)
# ---------------------------------------------------------------------------


@dataclass
class ModelStep:
    step_id: str
    status: str
    outcomes: list[int | None] = field(default_factory=list)   # mã thoát hoặc None (timeout) mỗi Attempt
    waits: list[int] = field(default_factory=list)              # waited_s mỗi Attempt


@dataclass
class ModelChain:
    calls: list[tuple[str, int]]
    sleeps: list[int]
    steps: list[ModelStep]
    status: str


def _model_delay(step: Step, k: int) -> int:
    """Khoảng chờ trước retry thứ ``k`` (bắt đầu từ 1): nhân dần từng bước, dừng ở trần."""
    policy = step.retry
    value = policy.base_delay_s
    for _ in range(k - 1):
        value = min(value * policy.factor, policy.max_delay_s)
    return min(value, policy.max_delay_s)


def _model_step(step: Step, script: list[int | None], calls: list[tuple[str, int]], sleeps: list[int]) -> ModelStep:
    policy = step.retry
    result = ModelStep(step_id=step.id, status="")
    wait_before = 0
    retries_used = 0
    for outcome in script:
        calls.append((step.id, len(result.outcomes) + 1))
        result.outcomes.append(outcome)
        result.waits.append(wait_before)
        timed_out = outcome is None
        retryable = (not timed_out) and outcome in policy.on_exit_codes and retries_used < policy.max_retries
        if not retryable:
            break
        retries_used += 1
        wait_before = _model_delay(step, retries_used)
        sleeps.append(wait_before)
    last = result.outcomes[-1]
    result.status = ops_status(step.module, last, timed_out=last is None)
    return result


def model_chain(job: Job, scripts: dict[str, list[int | None]]) -> ModelChain:
    calls: list[tuple[str, int]] = []
    sleeps: list[int] = []
    steps: list[ModelStep] = []
    status_of: dict[str, str] = {}
    for step in job.steps:
        deps_ok = all(status_of.get(dep) == "SUCCEEDED" for dep in step.depends_on)
        if step.run_if == "deps_succeeded" and not deps_ok:
            ms = ModelStep(step_id=step.id, status="SKIPPED")
        else:
            ms = _model_step(step, scripts[step.id], calls, sleeps)
        status_of[step.id] = ms.status
        steps.append(ms)
    chain_status = "SUCCEEDED" if all(s.status == "SUCCEEDED" for s in steps) else "FAILED"
    return ModelChain(calls=calls, sleeps=sleeps, steps=steps, status=chain_status)


# ---------------------------------------------------------------------------
# Property
# ---------------------------------------------------------------------------


@st.composite
def jobs_and_scripts(draw: Any) -> tuple[Job, dict[str, list[int | None]]]:
    job = draw(valid_jobs())
    return job, draw(outcome_scripts(job))


@settings(max_examples=300, deadline=None)
@given(case=jobs_and_scripts())
def test_execute_chain_matches_model(case: tuple[Job, dict[str, list[int | None]]]) -> None:
    job, scripts = case
    clock = FakeClock()
    sleep = FakeSleep(clock)
    runner = FakeRunner(scripts, clock=clock, run_id=RUN_ID, default="UNEXPECTED")
    logs: list[str] = []

    result = execute_chain(job, RUN_ID, runner, sleep=sleep, now=clock.utcnow, log=logs.append)
    expected = model_chain(job, scripts)

    # Thứ tự gọi Step/Attempt và các lần chờ backoff.
    assert runner.calls == expected.calls
    assert sleep.calls == [float(s) for s in expected.sleeps]
    assert all(isinstance(line, str) for line in logs)

    # Khung ChainResult.
    assert result.run_id == RUN_ID
    assert result.job == job.name
    assert result.status == expected.status
    assert (result.status == "SUCCEEDED") == all(s.status == "SUCCEEDED" for s in result.steps)
    assert [s.step_id for s in result.steps] == [s.id for s in job.steps]

    for step, actual, model in zip(job.steps, result.steps, expected.steps, strict=True):
        assert actual.status == model.status, step.id
        assert len(actual.attempts) == len(model.outcomes), step.id
        assert len(actual.attempts) <= 1 + step.retry.max_retries
        if model.status == "SKIPPED":
            assert actual.attempts == ()
            continue
        for attempt, outcome, wait in zip(actual.attempts, model.outcomes, model.waits, strict=True):
            assert attempt.timed_out == (outcome is None)
            assert attempt.exit_code == outcome
            assert attempt.waited_s == wait
        # Ops_Status = ops_status của Attempt cuối.
        last = actual.attempts[-1]
        assert actual.status == ops_status(step.module, last.exit_code, timed_out=last.timed_out)
        assert actual.final_exit_code == last.exit_code
        # Retry chỉ sau Attempt có mã thoát thuộc on_exit_codes và không timeout.
        for earlier in actual.attempts[:-1]:
            assert not earlier.timed_out
            assert earlier.exit_code in step.retry.on_exit_codes
        # Step "always" không bao giờ bị SKIPPED.
        if step.run_if == "always":
            assert actual.status != "SKIPPED"

    # Kịch bản luôn đủ 1 + max_retries phần tử nên runner không bao giờ dùng giá trị mặc định.
    for step in job.steps:
        assert runner.attempts_of(step.id) <= len(scripts[step.id])
