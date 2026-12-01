"""Generator Hypothesis dùng chung của Phase 5 (chỉ sửa ở task 2.1).

- ``valid_jobs()``: ``Job`` hợp lệ theo ``validate_job``: lệnh thuộc Command_Allow_List với tập con
  bất kỳ (thứ tự bất kỳ) của gói ``--with`` ghim, ``cwd`` đúng module, ``depends_on`` chỉ trỏ tới
  Step trước, ``timeout_s`` và Retry_Policy hợp lệ, thời lượng xấu nhất không quá trần.
- ``outcome_scripts(job)``: kịch bản kết quả Attempt cho ``FakeRunner`` của ``conftest``: mỗi Step
  một danh sách đủ ``1 + max_retries`` phần tử; phần tử là mã thoát ``int`` hoặc ``None`` (Attempt bị
  timeout).
- ``chain_results()``: ``ChainResult`` có Attempt timeout (``exit_code`` null), chuỗi Unicode bất kỳ
  và ``duration_s`` hữu hạn.

Không chuỗi nào ở đây giống host, IP, Secret hay tên nguồn.
"""

from __future__ import annotations

from typing import Any

from hypothesis import strategies as st

from dwh_ops.job_def import (
    ALLOWED_WITH,
    COMMAND_ALLOW_LIST,
    MAX_CHAIN_WORST_CASE_S,
    MAX_RETRIES,
    MAX_TIMEOUT_S,
    PYTHON_LAUNCH,
    RETRYABLE_EXIT_CODES,
    UV_PREFIX,
    AllowedCommand,
    Job,
    RetryPolicy,
    Step,
)
from dwh_ops.models import AttemptResult, ChainResult, StepResult
from dwh_ops.retry import backoff_delays

__all__ = [
    "MAX_STEPS",
    "allowed_commands",
    "attempt_results",
    "chain_results",
    "command_for",
    "outcome_scripts",
    "retry_policies",
    "step_ids",
    "valid_jobs",
]

MAX_STEPS = 6

_ALLOWED: tuple[AllowedCommand, ...] = tuple(
    sorted(COMMAND_ALLOW_LIST.values(), key=lambda c: (c.module, c.subcommand))
)
_WITH_SORTED: tuple[str, ...] = tuple(sorted(ALLOWED_WITH))

STATUSES: tuple[str, ...] = (
    "SUCCEEDED",
    "FAILED",
    "CCP_UNAVAILABLE",
    "DWH_UNAVAILABLE",
    "TIMEOUT",
    "SKIPPED",
    "FAILED_INPUT",
    "FAILED_RECON",
    "FAILED_HEALTH",
)

# Chữ cái/khoảng trắng/ký tự điều khiển Unicode bất kỳ (không surrogate) để thử JSON round trip.
_unicode_text = st.text(st.characters(exclude_categories=("Cs",)), max_size=40)


def step_ids() -> st.SearchStrategy[str]:
    """id Step hợp lệ (khớp ``STEP_ID_PATTERN``), thiên về id thật của ``daily_chain``."""
    return st.one_of(
        st.sampled_from(("dwh-ensure", "etl", "analytics", "reconcile-source", "health")),
        st.from_regex(r"[a-z0-9][a-z0-9_-]{0,20}", fullmatch=True),
    )


def allowed_commands() -> st.SearchStrategy[AllowedCommand]:
    return st.sampled_from(_ALLOWED)


@st.composite
def command_for(draw: Any, allowed: AllowedCommand) -> tuple[str, ...]:
    """Lệnh hợp lệ cho một mục Allow_List với tập con bất kỳ (thứ tự bất kỳ) của gói ghim."""
    packages = draw(st.permutations(_WITH_SORTED))
    count = draw(st.integers(min_value=0, max_value=len(packages)))
    with_args: list[str] = []
    for pkg in packages[:count]:
        with_args += ["--with", pkg]
    return (*UV_PREFIX, *with_args, *PYTHON_LAUNCH, allowed.module, allowed.subcommand)


@st.composite
def retry_policies(draw: Any, *, reads_ccp: bool, max_retries: int | None = None) -> RetryPolicy:
    """Retry_Policy hợp lệ; ``on_exit_codes = {6}`` chỉ có thể xuất hiện khi Step đọc CCP_DB."""
    retries = draw(st.integers(0, MAX_RETRIES)) if max_retries is None else max_retries
    base = draw(st.integers(1, 120))
    factor = draw(st.integers(1, 4))
    cap = draw(st.integers(base, 600))
    codes = draw(st.sampled_from((frozenset(), RETRYABLE_EXIT_CODES))) if reads_ccp else frozenset()
    return RetryPolicy(max_retries=retries, on_exit_codes=codes, base_delay_s=base, factor=factor, max_delay_s=cap)


@st.composite
def valid_jobs(draw: Any, *, min_steps: int = 1, max_steps: int = MAX_STEPS) -> Job:
    """``Job`` hợp lệ; tổng ``timeout_s × (1 + max_retries)`` + backoff không quá trần.

    Mỗi Step được cấp ngân sách thời gian còn lại trừ 1 giây cho mỗi Step chưa sinh, nên mọi Step sau
    vẫn có ``timeout_s >= 1``.
    """
    n = draw(st.integers(min_value=min_steps, max_value=max_steps))
    ids = draw(st.lists(step_ids(), min_size=n, max_size=n, unique=True))
    remaining = MAX_CHAIN_WORST_CASE_S
    steps: list[Step] = []
    for index, sid in enumerate(ids):
        budget = remaining - (n - index - 1)
        allowed = draw(allowed_commands())
        policy = draw(retry_policies(reads_ccp=allowed.reads_ccp))
        backoff = sum(backoff_delays(policy))
        if budget - backoff < 1 + policy.max_retries:
            policy = RetryPolicy(0, frozenset(), policy.base_delay_s, policy.factor, policy.max_delay_s)
            backoff = 0
        max_timeout = min(MAX_TIMEOUT_S, (budget - backoff) // (1 + policy.max_retries))
        timeout = draw(st.integers(min_value=1, max_value=max_timeout))
        remaining -= timeout * (1 + policy.max_retries) + backoff
        previous = [s.id for s in steps]
        depends = draw(st.lists(st.sampled_from(previous), unique=True, max_size=3)) if previous else []
        steps.append(
            Step(
                id=sid,
                command=draw(command_for(allowed)),
                cwd=allowed.cwd,
                timeout_s=timeout,
                depends_on=tuple(depends),
                run_if=draw(st.sampled_from(("deps_succeeded", "always"))),
                retry=policy,
            )
        )
    name = draw(st.one_of(st.just("daily_chain"), st.from_regex(r"[a-z0-9][a-z0-9_-]{0,20}", fullmatch=True)))
    return Job(name=name, description=draw(_unicode_text), steps=tuple(steps))


_exit_codes = st.one_of(
    st.just(0),
    st.just(6),
    st.integers(min_value=0, max_value=13),
    st.integers(min_value=-5, max_value=300),
)
_outcome = st.one_of(_exit_codes, _exit_codes, _exit_codes, st.none())


def outcome_scripts(job: Job) -> st.SearchStrategy[dict[str, list[int | None]]]:
    """Kịch bản kết quả mỗi Attempt: ``{step_id: [mã thoát | None, ...]}`` dài ``1 + max_retries``.

    ``None`` nghĩa là Attempt bị timeout (``FakeRunner`` của ``conftest`` hiểu ``None`` như vậy).
    """
    return st.fixed_dictionaries(
        {
            step.id: st.lists(_outcome, min_size=1 + step.retry.max_retries, max_size=1 + step.retry.max_retries)
            for step in job.steps
        }
    )


_finite_seconds = st.floats(min_value=0.0, max_value=1e6, allow_nan=False, allow_infinity=False)


@st.composite
def attempt_results(draw: Any) -> AttemptResult:
    """Attempt bất kỳ: timeout (``exit_code`` null) hoặc mã thoát nguyên bất kỳ."""
    timed_out = draw(st.booleans())
    exit_code = None if timed_out else draw(st.one_of(st.none(), st.integers(min_value=-(2**31), max_value=2**31)))
    return AttemptResult(
        exit_code=exit_code,
        timed_out=timed_out,
        started_at=draw(_unicode_text),
        duration_s=draw(_finite_seconds),
        log_relpath=draw(_unicode_text),
        waited_s=draw(st.integers(min_value=0, max_value=3000)),
    )


@st.composite
def chain_results(draw: Any) -> ChainResult:
    """``ChainResult`` bất kỳ; Step ``SKIPPED`` không có Attempt, Step khác có 1..6 Attempt."""
    n = draw(st.integers(min_value=0, max_value=MAX_STEPS))
    ids = draw(st.lists(st.one_of(step_ids(), _unicode_text), min_size=n, max_size=n, unique=True))
    steps: list[StepResult] = []
    for sid in ids:
        status = draw(st.one_of(st.sampled_from(STATUSES), _unicode_text))
        attempts: tuple[AttemptResult, ...] = ()
        if status != "SKIPPED":
            attempts = tuple(draw(st.lists(attempt_results(), min_size=1, max_size=1 + MAX_RETRIES)))
        steps.append(StepResult(step_id=sid, status=status, attempts=attempts))
    return ChainResult(
        run_id=draw(st.one_of(st.from_regex(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{6}", fullmatch=True), _unicode_text)),
        job=draw(st.one_of(st.just("daily_chain"), _unicode_text)),
        started_at=draw(_unicode_text),
        finished_at=draw(_unicode_text),
        status=draw(st.one_of(st.sampled_from(("SUCCEEDED", "FAILED", "LOCKED", "REFUSED", "INVALID_JOB")), _unicode_text)),
        steps=tuple(steps),
    )
