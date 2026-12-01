"""Property test cho ``dwh_ops.job_def.validate_job`` (task 2.2).

Job hợp lệ lấy từ ``valid_jobs()`` của ``strategies_p5``. Mỗi ví dụ đột biến áp đúng một vi phạm lên
một Step (hoặc lên cả job với ``JD_TOTAL_TIMEOUT``/``JD_EMPTY``); test kiểm:

- kết quả chứa finding đúng mã và đúng ``step_id`` của Step bị đột biến;
- mọi finding chỉ thuộc Step bị đột biến hoặc ở mức job (``step_id is None``): đột biến không làm
  phát sinh lỗi ở Step khác.

Generator đột biến khai báo trong file này (``strategies_p5`` chỉ sửa ở task 2.1).
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_ops.job_def import (
    ALLOWED_WITH,
    COMMAND_ALLOW_LIST,
    MAX_TIMEOUT_S,
    PYTHON_LAUNCH,
    RETRYABLE_EXIT_CODES,
    RUN_IF_VALUES,
    STEP_ID_PATTERN,
    UV_PREFIX,
    Job,
    Step,
    validate_job,
)
from tests.property.strategies_p5 import command_for, valid_jobs

Mutation = tuple[Job, str | None, str]   # (job đột biến, step_id kỳ vọng, mã kỳ vọng)

_token = st.text(max_size=12)
_NON_CCP = tuple(
    sorted((c for c in COMMAND_ALLOW_LIST.values() if not c.reads_ccp), key=lambda c: (c.module, c.subcommand))
)


# ---------------------------------------------------------------------------
# Trợ giúp
# ---------------------------------------------------------------------------


def _with_step(job: Job, index: int, **changes: Any) -> Job:
    steps = list(job.steps)
    steps[index] = dataclasses.replace(steps[index], **changes)
    return dataclasses.replace(job, steps=tuple(steps))


def _with_retry(job: Job, index: int, **changes: Any) -> Job:
    step = job.steps[index]
    return _with_step(job, index, retry=dataclasses.replace(step.retry, **changes))


def _rename(job: Job, index: int, new_id: str) -> Job:
    """Đổi id Step ``index`` và cập nhật ``depends_on`` của các Step sau trỏ tới id cũ."""
    old = job.steps[index].id
    steps = list(job.steps)
    steps[index] = dataclasses.replace(steps[index], id=new_id)
    for j in range(index + 1, len(steps)):
        deps = tuple(new_id if d == old else d for d in steps[j].depends_on)
        steps[j] = dataclasses.replace(steps[j], depends_on=deps)
    return dataclasses.replace(job, steps=tuple(steps))


def _with_end(cmd: tuple[str, ...]) -> int:
    """Chỉ số ngay sau phần ``--with <gói>`` (vị trí của ``python -B -m``) trong lệnh hợp lệ."""
    i = len(UV_PREFIX)
    while cmd[i] == "--with":
        i += 2
    assert cmd[i:i + len(PYTHON_LAUNCH)] == PYTHON_LAUNCH
    return i


def _pick(draw: Any, job: Job) -> int:
    return draw(st.integers(0, len(job.steps) - 1))


# ---------------------------------------------------------------------------
# Đột biến: mỗi hàm nhận (draw, job hợp lệ), trả (job đột biến, step_id kỳ vọng, mã)
# ---------------------------------------------------------------------------


def _m_id(draw: Any, job: Job) -> Mutation:
    i = _pick(draw, job)
    new_id = draw(st.text(max_size=70).filter(lambda s: STEP_ID_PATTERN.fullmatch(s) is None))
    return _rename(job, i, new_id), new_id, "JD_ID"


def _m_dup_id(draw: Any, job: Job) -> Mutation:
    j = draw(st.integers(1, len(job.steps) - 1))
    i = draw(st.integers(0, j - 1))
    target = job.steps[i].id
    return _rename(job, j, target), target, "JD_DUP_ID"


def _m_dep_unknown(draw: Any, job: Job) -> Mutation:
    i = _pick(draw, job)
    ids = {s.id for s in job.steps}
    dep = draw(_token.filter(lambda s: s not in ids))
    step = job.steps[i]
    return _with_step(job, i, depends_on=(*step.depends_on, dep)), step.id, "JD_DEP_UNKNOWN"


def _m_dep_order(draw: Any, job: Job) -> Mutation:
    i = _pick(draw, job)
    # Chính nó hoặc một Step khai báo sau.
    dep = draw(st.sampled_from([s.id for s in job.steps[i:]]))
    step = job.steps[i]
    deps = list(step.depends_on)
    deps.insert(draw(st.integers(0, len(deps))), dep)
    return _with_step(job, i, depends_on=tuple(deps)), step.id, "JD_DEP_ORDER"


def _m_timeout(draw: Any, job: Job) -> Mutation:
    i = _pick(draw, job)
    value = draw(
        st.one_of(
            st.integers(-(10**6), 0),
            st.integers(MAX_TIMEOUT_S + 1, 10**6),
            st.booleans(),
        )
    )
    return _with_step(job, i, timeout_s=value), job.steps[i].id, "JD_TIMEOUT"


def _m_cwd(draw: Any, job: Job) -> Mutation:
    i = _pick(draw, job)
    step = job.steps[i]
    other = sorted({c.cwd for c in COMMAND_ALLOW_LIST.values()} - {step.cwd})
    cwd = draw(st.one_of(st.sampled_from(other), _token.filter(lambda s: s != step.cwd)))
    return _with_step(job, i, cwd=cwd), step.id, "JD_CWD"


def _m_cmd_prefix(draw: Any, job: Job) -> Mutation:
    i = _pick(draw, job)
    step = job.steps[i]
    cmd = list(step.command)
    k = draw(st.integers(0, len(UV_PREFIX) - 1))
    if draw(st.booleans()):
        cmd[k] = draw(_token.filter(lambda s: s != UV_PREFIX[k]))
    else:
        del cmd[k]
    return _with_step(job, i, command=tuple(cmd)), step.id, "JD_CMD_PREFIX"


def _m_cmd_with(draw: Any, job: Job) -> Mutation:
    i = _pick(draw, job)
    step = job.steps[i]
    cmd = list(step.command)
    boundaries = list(range(len(UV_PREFIX), _with_end(step.command) + 1, 2))
    pos = draw(st.sampled_from(boundaries))
    if draw(st.booleans()):
        bad = draw(_token.filter(lambda s: s not in ALLOWED_WITH))
        insert = ["--with", bad]
    else:
        pkg = draw(st.sampled_from(sorted(ALLOWED_WITH)))
        insert = ["--with", pkg, "--with", pkg]   # chắc chắn lặp
    cmd[pos:pos] = insert
    return _with_step(job, i, command=tuple(cmd)), step.id, "JD_CMD_WITH"


def _m_cmd_python(draw: Any, job: Job) -> Mutation:
    i = _pick(draw, job)
    step = job.steps[i]
    cmd = list(step.command)
    launch = _with_end(step.command)
    choice = draw(st.sampled_from(("replace", "delete", "insert_before")))
    if choice == "replace":
        k = draw(st.integers(0, len(PYTHON_LAUNCH) - 1))
        cmd[launch + k] = draw(_token.filter(lambda s: s not in (PYTHON_LAUNCH[k], "--with")))
    elif choice == "delete":
        del cmd[launch + draw(st.integers(0, len(PYTHON_LAUNCH) - 1))]
    else:
        cmd.insert(launch, draw(_token.filter(lambda s: s != "--with")))
    return _with_step(job, i, command=tuple(cmd)), step.id, "JD_CMD_PYTHON"


def _m_cmd_not_allowed(draw: Any, job: Job) -> Mutation:
    i = _pick(draw, job)
    step = job.steps[i]
    cmd = list(step.command)
    mod_at = _with_end(step.command) + len(PYTHON_LAUNCH)
    module, sub = cmd[mod_at], cmd[mod_at + 1]
    choice = draw(st.sampled_from(("subcommand", "module", "drop")))
    if choice == "subcommand":
        cmd[mod_at + 1] = draw(_token.filter(lambda s: (module, s) not in COMMAND_ALLOW_LIST))
    elif choice == "module":
        cmd[mod_at] = draw(_token.filter(lambda s: (s, sub) not in COMMAND_ALLOW_LIST))
    else:
        del cmd[mod_at + 1]
    return _with_step(job, i, command=tuple(cmd)), step.id, "JD_CMD_NOT_ALLOWED"


def _m_cmd_extra(draw: Any, job: Job) -> Mutation:
    i = _pick(draw, job)
    step = job.steps[i]
    extra = draw(st.lists(_token, min_size=1, max_size=3))
    return _with_step(job, i, command=(*step.command, *extra)), step.id, "JD_CMD_EXTRA"


def _m_run_if(draw: Any, job: Job) -> Mutation:
    i = _pick(draw, job)
    value = draw(_token.filter(lambda s: s not in RUN_IF_VALUES))
    return _with_step(job, i, run_if=value), job.steps[i].id, "JD_RUN_IF"


def _m_retry_codes(draw: Any, job: Job) -> Mutation:
    i = _pick(draw, job)
    codes = draw(st.frozensets(st.integers(-5, 300), min_size=1, max_size=4).filter(lambda s: s != RETRYABLE_EXIT_CODES))
    return _with_retry(job, i, on_exit_codes=codes), job.steps[i].id, "JD_RETRY_CODES"


def _m_retry_not_source(draw: Any, job: Job) -> Mutation:
    i = _pick(draw, job)
    step = job.steps[i]
    allowed = draw(st.sampled_from(_NON_CCP))
    mutated = _with_step(
        job,
        i,
        command=draw(command_for(allowed)),
        cwd=allowed.cwd,
        retry=dataclasses.replace(step.retry, on_exit_codes=RETRYABLE_EXIT_CODES),
    )
    return mutated, step.id, "JD_RETRY_NOT_SOURCE"


def _m_retry_count(draw: Any, job: Job) -> Mutation:
    i = _pick(draw, job)
    value = draw(st.one_of(st.integers(-1000, -1), st.integers(6, 1000), st.booleans()))
    return _with_retry(job, i, max_retries=value), job.steps[i].id, "JD_RETRY_COUNT"


def _m_retry_delay(draw: Any, job: Job) -> Mutation:
    i = _pick(draw, job)
    r = job.steps[i].retry
    choice = draw(st.sampled_from(("base", "factor", "cap")))
    if choice == "base":
        changes = {"base_delay_s": draw(st.integers(-100, 0))}
    elif choice == "factor":
        changes = {"factor": draw(st.integers(-5, 0))}
    else:
        changes = {"max_delay_s": draw(st.integers(-100, r.base_delay_s - 1))}
    return _with_retry(job, i, **changes), job.steps[i].id, "JD_RETRY_DELAY"


def _m_total_timeout(draw: Any, job: Job) -> Mutation:
    # timeout tối đa và một retry: 2 × 14400 + backoff (>= 1) > 28800, các giá trị riêng lẻ vẫn hợp lệ.
    i = _pick(draw, job)
    step = job.steps[i]
    mutated = _with_step(job, i, timeout_s=MAX_TIMEOUT_S, retry=dataclasses.replace(step.retry, max_retries=1))
    return mutated, None, "JD_TOTAL_TIMEOUT"


def _m_empty(draw: Any, job: Job) -> Mutation:
    return dataclasses.replace(job, steps=()), None, "JD_EMPTY"


MUTATIONS: dict[str, tuple[Callable[[Any, Job], Mutation], int]] = {
    # mã -> (đột biến, số Step tối thiểu của job nền)
    "JD_ID": (_m_id, 1),
    "JD_DUP_ID": (_m_dup_id, 2),
    "JD_DEP_UNKNOWN": (_m_dep_unknown, 1),
    "JD_DEP_ORDER": (_m_dep_order, 1),
    "JD_TIMEOUT": (_m_timeout, 1),
    "JD_CWD": (_m_cwd, 1),
    "JD_CMD_PREFIX": (_m_cmd_prefix, 1),
    "JD_CMD_WITH": (_m_cmd_with, 1),
    "JD_CMD_PYTHON": (_m_cmd_python, 1),
    "JD_CMD_NOT_ALLOWED": (_m_cmd_not_allowed, 1),
    "JD_CMD_EXTRA": (_m_cmd_extra, 1),
    "JD_RUN_IF": (_m_run_if, 1),
    "JD_RETRY_CODES": (_m_retry_codes, 1),
    "JD_RETRY_NOT_SOURCE": (_m_retry_not_source, 1),
    "JD_RETRY_COUNT": (_m_retry_count, 1),
    "JD_RETRY_DELAY": (_m_retry_delay, 1),
    "JD_TOTAL_TIMEOUT": (_m_total_timeout, 1),
    "JD_EMPTY": (_m_empty, 1),
}


# ---------------------------------------------------------------------------
# Test
# ---------------------------------------------------------------------------


# Feature: dwh-phase5-operations, Property 1: Kiểm Job_Definition chấp nhận job hợp lệ và báo đúng vi phạm được chèn
@settings(max_examples=300, deadline=None)
@given(job=valid_jobs())
def test_valid_job_has_no_findings(job: Job) -> None:
    """**Validates: Requirements 2.3, 2.4, 2.5, 2.6**"""
    assert validate_job(job) == []


# Feature: dwh-phase5-operations, Property 1: Kiểm Job_Definition chấp nhận job hợp lệ và báo đúng vi phạm được chèn
@pytest.mark.parametrize("code", sorted(MUTATIONS))
@settings(max_examples=300, deadline=None)
@given(data=st.data())
def test_injected_violation_is_reported(code: str, data: st.DataObject) -> None:
    """**Validates: Requirements 2.3, 2.4, 2.5, 2.6**"""
    mutate, min_steps = MUTATIONS[code]
    base = data.draw(valid_jobs(min_steps=min_steps), label="job")
    job, expected_step, expected_code = mutate(data.draw, base)
    assert expected_code == code

    findings = validate_job(job)
    pairs = {(f.step_id, f.code) for f in findings}
    assert (expected_step, code) in pairs, findings

    # Đột biến chỉ chạm một Step: không có finding ở Step khác.
    for f in findings:
        assert f.step_id is None or f.step_id == expected_step, findings

    if code in ("JD_TOTAL_TIMEOUT", "JD_EMPTY"):
        # Đột biến mức job giữ mọi giá trị riêng lẻ hợp lệ: chỉ có đúng một finding.
        assert [f.code for f in findings] == [code], findings
