"""Điều phối Chain_Run (Req 3.1, 3.3–3.6, 3.8, 4.1, 4.3, 4.4; design mục 5, D4, D5).

``execute_chain`` là hàm điều phối thuần: không import ``subprocess``, không đọc/ghi file, không đọc
đồng hồ hay ngủ thật. Việc chạy một Attempt (``process_runner.run_attempt``), chờ backoff và đọc
thời gian đều được tiêm vào qua ``runner``, ``sleep`` và ``now`` để kiểm theo mô hình (Property 3).

Quy tắc:

- Step chạy tuần tự theo thứ tự khai báo trong Job_Definition.
- ``run_if = deps_succeeded``: có phụ thuộc không ``SUCCEEDED`` → ``SKIPPED``, không có Attempt.
  ``run_if = always``: luôn chạy (Step ``health``).
- Sau mỗi Attempt, ``retry.should_retry`` quyết định có Attempt mới không (chỉ mã thoát thuộc
  ``on_exit_codes``, không timeout, còn lượt). Trước Attempt thứ ``k + 1`` gọi
  ``sleep(backoff_delays(policy)[k - 1])`` và ghi giá trị đó vào ``AttemptResult.waited_s``.
- Ops_Status của Step = ``exit_codes.ops_status`` của Attempt cuối (Exit_Code_Map theo module).
- Chain_Run ``SUCCEEDED`` khi và chỉ khi mọi Step ``SUCCEEDED``; ngược lại ``FAILED``.

Ngoại lệ do ``runner`` raise không bị nuốt: nó lan ra để CLI xử lý (ghi Run_History, giải phóng
Run_Lock trong ``finally``). Các dòng ``log`` chỉ chứa id Step, số Attempt, mã thoát, Ops_Status và
số giây chờ; caller che (``mask_output``) trước khi ghi ra console hay ``run.log``.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from datetime import datetime

from .exit_codes import STATUS_FAILED, STATUS_SKIPPED, STATUS_SUCCEEDED, ops_status
from .job_def import Job, Step
from .models import AttemptResult, ChainResult, StepResult
from .retry import backoff_delays, should_retry

__all__ = [
    "AttemptResult",
    "AttemptRunner",
    "CHAIN_FAILED",
    "CHAIN_SUCCEEDED",
    "ChainResult",
    "StepResult",
    "execute_chain",
    "run_step",
]

CHAIN_SUCCEEDED = STATUS_SUCCEEDED
CHAIN_FAILED = STATUS_FAILED

AttemptRunner = Callable[[Step, int], AttemptResult]
"""``(step, số thứ tự Attempt bắt đầu từ 1) -> AttemptResult``."""


def _stamp(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


def _describe(attempt: AttemptResult) -> str:
    return "timeout" if attempt.timed_out else f"exit {attempt.exit_code}"


def run_step(
    step: Step,
    runner: AttemptRunner,
    *,
    sleep: Callable[[float], None],
    log: Callable[[str], None],
) -> StepResult:
    """Chạy một Step (đã được phép chạy) với retry theo Retry_Policy (thuần với I/O tiêm vào)."""
    policy = step.retry
    delays = backoff_delays(policy)
    attempts: list[AttemptResult] = []
    retries_used = 0
    waited = 0
    while True:
        attempt_no = len(attempts) + 1
        log(f"step {step.id}: attempt {attempt_no} bắt đầu")
        result = runner(step, attempt_no)
        if result.waited_s != waited:
            result = dataclasses.replace(result, waited_s=waited)
        attempts.append(result)
        status = ops_status(step.module, result.exit_code, timed_out=result.timed_out)
        log(f"step {step.id}: attempt {attempt_no} kết thúc ({_describe(result)}) -> {status}")
        if not should_retry(policy, result.exit_code, result.timed_out, retries_used):
            return StepResult(step_id=step.id, status=status, attempts=tuple(attempts))
        waited = int(delays[retries_used])
        retries_used += 1
        log(f"step {step.id}: retry {retries_used}/{policy.max_retries} sau {waited} s")
        sleep(waited)


def execute_chain(
    job: Job,
    run_id: str,
    runner: AttemptRunner,
    *,
    sleep: Callable[[float], None],
    now: Callable[[], datetime],
    log: Callable[[str], None],
) -> ChainResult:
    """Chạy tuần tự các Step của ``job`` (đã qua ``validate_job``) và trả ``ChainResult``."""
    started_at = _stamp(now())
    log(f"chain {job.name} ({run_id}): bắt đầu, {len(job.steps)} step")
    statuses: dict[str, str] = {}
    results: list[StepResult] = []
    for step in job.steps:
        blocked = [dep for dep in step.depends_on if statuses.get(dep) != STATUS_SUCCEEDED]
        if step.run_if != "always" and blocked:
            log(f"step {step.id}: {STATUS_SKIPPED} (phụ thuộc chưa thành công: {', '.join(blocked)})")
            result = StepResult(step_id=step.id, status=STATUS_SKIPPED, attempts=())
        else:
            result = run_step(step, runner, sleep=sleep, log=log)
        statuses[step.id] = result.status
        results.append(result)
    status = CHAIN_SUCCEEDED if all(r.status == STATUS_SUCCEEDED for r in results) else CHAIN_FAILED
    finished_at = _stamp(now())
    log(f"chain {job.name} ({run_id}): {status}")
    return ChainResult(
        run_id=run_id,
        job=job.name,
        started_at=started_at,
        finished_at=finished_at,
        status=status,
        steps=tuple(results),
    )
