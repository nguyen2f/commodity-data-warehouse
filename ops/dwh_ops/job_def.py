"""Job_Definition và Command_Allow_List (Req 2, 7.3; design mục 3, D2).

``parse_job`` đọc khung JSON (``ops/jobs/<tên>.json``) thành ``Job`` bất biến và raise
``ValueError`` khi JSON hoặc khung sai (thiếu/thừa khóa, sai kiểu). ``validate_job`` kiểm ngữ nghĩa
và trả danh sách ``JobFinding`` (rỗng khi hợp lệ); Orchestrator không chạy Step nào khi danh sách
khác rỗng (Req 2.6).

Command_Allow_List viết cứng trong mã: file Job_Definition sửa được nhưng không mở đường chạy lệnh
tùy ý (PA5-04). Lệnh hợp lệ có dạng
``uv run --no-project --python 3.12 [--with <gói ghim>]... python -B -m <module> <lệnh con>``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Literal

from .retry import backoff_delays

__all__ = [
    "ALLOWED_WITH",
    "AllowedCommand",
    "COMMAND_ALLOW_LIST",
    "JOB_FORMAT",
    "JOB_VERSION",
    "Job",
    "JobFinding",
    "MAX_CHAIN_WORST_CASE_S",
    "MAX_RETRIES",
    "MAX_TIMEOUT_S",
    "PYTHON_LAUNCH",
    "RUN_IF_VALUES",
    "RetryPolicy",
    "RETRYABLE_EXIT_CODES",
    "STEP_ID_PATTERN",
    "Step",
    "UV_PREFIX",
    "allowed_command",
    "parse_job",
    "resolve_command",
    "validate_job",
    "worst_case_seconds",
]

JOB_FORMAT = "dwh-ops-job"
JOB_VERSION = 1

UV_PREFIX: tuple[str, ...] = ("uv", "run", "--no-project", "--python", "3.12")
PYTHON_LAUNCH: tuple[str, ...] = ("python", "-B", "-m")
ALLOWED_WITH: frozenset[str] = frozenset({"pgserver==0.1.4", "psycopg2-binary==2.9.10"})
RUN_IF_VALUES: frozenset[str] = frozenset({"deps_succeeded", "always"})
RETRYABLE_EXIT_CODES: frozenset[int] = frozenset({6})

MAX_TIMEOUT_S = 14400
MAX_CHAIN_WORST_CASE_S = 28800
MAX_RETRIES = 5

# id Step dùng trong tên Step_Log (``ops/local/runs/<run_id>/<id>.attempt<N>.log``) nên không được
# chứa dấu phân cách đường dẫn hay ``..``.
STEP_ID_PATTERN = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_JOB_NAME_PATTERN = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


@dataclass(frozen=True)
class AllowedCommand:
    """Một mục của Command_Allow_List: module, lệnh con, thư mục làm việc và có đọc CCP_DB không."""

    module: str
    subcommand: str
    cwd: str
    reads_ccp: bool


COMMAND_ALLOW_LIST: Mapping[tuple[str, str], AllowedCommand] = MappingProxyType(
    {
        (c.module, c.subcommand): c
        for c in (
            AllowedCommand("etl_pipeline", "run", "etl", True),
            AllowedCommand("dwh_analytics", "run", "analytics", False),
            AllowedCommand("dwh_ops", "dwh-ensure", "ops", False),
            AllowedCommand("dwh_ops", "reconcile-source", "ops", True),
            AllowedCommand("dwh_ops", "health", "ops", False),
        )
    }
)

# Mỗi module chỉ có một thư mục làm việc.
_MODULE_CWD: Mapping[str, str] = MappingProxyType({c.module: c.cwd for c in COMMAND_ALLOW_LIST.values()})


@dataclass(frozen=True)
class RetryPolicy:
    max_retries: int
    on_exit_codes: frozenset[int]
    base_delay_s: int
    factor: int
    max_delay_s: int


@dataclass(frozen=True)
class Step:
    id: str
    command: tuple[str, ...]
    cwd: str
    timeout_s: int
    depends_on: tuple[str, ...]
    run_if: Literal["deps_succeeded", "always"]
    retry: RetryPolicy

    def _launch_index(self) -> int | None:
        n = len(PYTHON_LAUNCH)
        for i in range(len(self.command) - n + 1):
            if tuple(self.command[i:i + n]) == PYTHON_LAUNCH:
                return i
        return None

    @property
    def module(self) -> str:
        """Token sau ``python -B -m`` đầu tiên; ``""`` khi không có."""
        i = self._launch_index()
        if i is None or i + 3 >= len(self.command):
            return ""
        return self.command[i + 3]

    @property
    def subcommand(self) -> str:
        """Token sau module; ``""`` khi không có."""
        i = self._launch_index()
        if i is None or i + 4 >= len(self.command):
            return ""
        return self.command[i + 4]


@dataclass(frozen=True)
class Job:
    name: str
    description: str
    steps: tuple[Step, ...]


@dataclass(frozen=True)
class JobFinding:
    """Một vi phạm Job_Definition; ``step_id`` là ``None`` với vi phạm mức job."""

    step_id: str | None
    code: str
    detail: str

    def render(self) -> str:
        return f"{self.step_id if self.step_id is not None else '-'}:{self.code}:{self.detail}"


# ---------------------------------------------------------------------------
# parse_job
# ---------------------------------------------------------------------------

_JOB_KEYS = frozenset({"format", "version", "name", "description", "steps"})
_STEP_KEYS = frozenset({"id", "command", "cwd", "timeout_s", "depends_on", "run_if", "retry"})
_RETRY_KEYS = frozenset({"max_retries", "on_exit_codes", "base_delay_s", "factor", "max_delay_s"})


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"JOB_DUPLICATE_KEY: {key}")
        out[key] = value
    return out


def _require_keys(obj: Any, keys: frozenset[str], where: str) -> Mapping[str, Any]:
    if not isinstance(obj, dict):
        raise ValueError(f"JOB_SHAPE: {where} phải là object")
    missing = sorted(keys - obj.keys())
    if missing:
        raise ValueError(f"JOB_SHAPE: {where} thiếu khóa {', '.join(missing)}")
    extra = sorted(obj.keys() - keys)
    if extra:
        raise ValueError(f"JOB_SHAPE: {where} có khóa không hỗ trợ {', '.join(extra)}")
    return obj


def _int(value: Any, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"JOB_SHAPE: {where} phải là số nguyên")
    return value


def _str(value: Any, where: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"JOB_SHAPE: {where} phải là chuỗi")
    return value


def _str_list(value: Any, where: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ValueError(f"JOB_SHAPE: {where} phải là danh sách")
    return tuple(_str(v, f"{where}[{i}]") for i, v in enumerate(value))


def _parse_retry(obj: Any, where: str) -> RetryPolicy:
    r = _require_keys(obj, _RETRY_KEYS, where)
    codes = r["on_exit_codes"]
    if not isinstance(codes, list):
        raise ValueError(f"JOB_SHAPE: {where}.on_exit_codes phải là danh sách")
    return RetryPolicy(
        max_retries=_int(r["max_retries"], f"{where}.max_retries"),
        on_exit_codes=frozenset(_int(c, f"{where}.on_exit_codes[{i}]") for i, c in enumerate(codes)),
        base_delay_s=_int(r["base_delay_s"], f"{where}.base_delay_s"),
        factor=_int(r["factor"], f"{where}.factor"),
        max_delay_s=_int(r["max_delay_s"], f"{where}.max_delay_s"),
    )


def _parse_step(obj: Any, index: int) -> Step:
    where = f"steps[{index}]"
    s = _require_keys(obj, _STEP_KEYS, where)
    return Step(
        id=_str(s["id"], f"{where}.id"),
        command=_str_list(s["command"], f"{where}.command"),
        cwd=_str(s["cwd"], f"{where}.cwd"),
        timeout_s=_int(s["timeout_s"], f"{where}.timeout_s"),
        depends_on=_str_list(s["depends_on"], f"{where}.depends_on"),
        run_if=_str(s["run_if"], f"{where}.run_if"),  # type: ignore[arg-type] - kiểm ở validate_job
        retry=_parse_retry(s["retry"], f"{where}.retry"),
    )


def parse_job(text: str) -> Job:
    """Đọc Job_Definition JSON thành ``Job`` (thuần).

    Raise ``ValueError`` khi JSON sai, khóa trùng, ``format``/``version`` sai, thiếu hoặc thừa khóa,
    sai kiểu, tên job không hợp lệ. Giá trị ngoài miền (timeout, retry, lệnh...) do ``validate_job``
    báo. Thông báo lỗi chỉ nêu vị trí, không lặp lại giá trị.
    """
    if not isinstance(text, str):
        raise ValueError("JOB_SHAPE: nội dung phải là văn bản")
    try:
        data = json.loads(text.lstrip("\ufeff"), object_pairs_hook=_no_duplicate_keys)
    except json.JSONDecodeError as exc:
        raise ValueError(f"JOB_JSON: JSON không hợp lệ tại dòng {exc.lineno}, cột {exc.colno}") from None
    job = _require_keys(data, _JOB_KEYS, "job")
    if job["format"] != JOB_FORMAT:
        raise ValueError("JOB_FORMAT: format phải là dwh-ops-job")
    if isinstance(job["version"], bool) or job["version"] != JOB_VERSION:
        raise ValueError("JOB_FORMAT: version phải là 1")
    name = _str(job["name"], "job.name")
    if _JOB_NAME_PATTERN.fullmatch(name) is None:
        raise ValueError("JOB_SHAPE: job.name chỉ gồm chữ thường, chữ số, _ và -")
    description = _str(job["description"], "job.description")
    steps = job["steps"]
    if not isinstance(steps, list):
        raise ValueError("JOB_SHAPE: job.steps phải là danh sách")
    return Job(name=name, description=description, steps=tuple(_parse_step(s, i) for i, s in enumerate(steps)))


# ---------------------------------------------------------------------------
# validate_job
# ---------------------------------------------------------------------------


def allowed_command(step: Step) -> AllowedCommand | None:
    """Mục Command_Allow_List ứng với cặp module/lệnh con của Step; ``None`` khi không có."""
    return COMMAND_ALLOW_LIST.get((step.module, step.subcommand))


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _check_command(step: Step) -> list[JobFinding]:
    sid = step.id
    cmd = tuple(step.command)
    out: list[JobFinding] = []
    if cmd[: len(UV_PREFIX)] != UV_PREFIX:
        return [JobFinding(sid, "JD_CMD_PREFIX", "lệnh phải bắt đầu bằng uv run --no-project --python 3.12")]
    i = len(UV_PREFIX)
    seen: set[str] = set()
    while i < len(cmd) and cmd[i] == "--with":
        if i + 1 >= len(cmd):
            out.append(JobFinding(sid, "JD_CMD_WITH", "--with thiếu tên gói"))
            return out
        pkg = cmd[i + 1]
        if pkg not in ALLOWED_WITH:
            out.append(JobFinding(sid, "JD_CMD_WITH", "gói --with ngoài danh sách ghim"))
        elif pkg in seen:
            out.append(JobFinding(sid, "JD_CMD_WITH", "gói --with bị lặp"))
        seen.add(pkg)
        i += 2
    if cmd[i:i + len(PYTHON_LAUNCH)] != PYTHON_LAUNCH:
        out.append(JobFinding(sid, "JD_CMD_PYTHON", "sau tiền tố uv và --with phải là python -B -m"))
        return out
    i += len(PYTHON_LAUNCH)
    module = cmd[i] if i < len(cmd) else None
    sub = cmd[i + 1] if i + 1 < len(cmd) else None
    if (module, sub) not in COMMAND_ALLOW_LIST:
        out.append(JobFinding(sid, "JD_CMD_NOT_ALLOWED", "cặp module/lệnh con không thuộc Command_Allow_List"))
    if len(cmd) > i + 2:
        out.append(JobFinding(sid, "JD_CMD_EXTRA", "lệnh có đối số thừa sau lệnh con"))
    return out


def _check_retry(step: Step, allowed: AllowedCommand | None) -> list[JobFinding]:
    sid = step.id
    r = step.retry
    out: list[JobFinding] = []
    codes = r.on_exit_codes
    if codes and frozenset(codes) != RETRYABLE_EXIT_CODES:
        out.append(JobFinding(sid, "JD_RETRY_CODES", "on_exit_codes phải rỗng hoặc đúng [6]"))
    if not _is_int(r.max_retries) or not 0 <= r.max_retries <= MAX_RETRIES:
        out.append(JobFinding(sid, "JD_RETRY_COUNT", f"max_retries phải trong 0..{MAX_RETRIES}"))
    if (
        not (_is_int(r.base_delay_s) and _is_int(r.factor) and _is_int(r.max_delay_s))
        or r.base_delay_s < 1
        or r.factor < 1
        or r.max_delay_s < r.base_delay_s
    ):
        out.append(JobFinding(sid, "JD_RETRY_DELAY", "cần base_delay_s >= 1, factor >= 1, max_delay_s >= base_delay_s"))
    if 6 in codes and allowed is not None and not allowed.reads_ccp:
        out.append(JobFinding(sid, "JD_RETRY_NOT_SOURCE", "chỉ Step đọc CCP_DB được retry mã thoát 6"))
    return out


def _policy_computable(r: RetryPolicy) -> bool:
    return (
        _is_int(r.max_retries)
        and 0 <= r.max_retries <= MAX_RETRIES
        and _is_int(r.base_delay_s)
        and _is_int(r.factor)
        and _is_int(r.max_delay_s)
    )


def validate_job(job: Job) -> list[JobFinding]:
    """Kiểm Job_Definition (thuần, Req 2.3–2.6). Danh sách rỗng khi hợp lệ.

    Thứ tự: finding của từng Step theo thứ tự khai báo, rồi finding mức job (``JD_EMPTY``,
    ``JD_TOTAL_TIMEOUT``).
    """
    findings: list[JobFinding] = []
    if not job.steps:
        return [JobFinding(None, "JD_EMPTY", "job không có Step nào")]

    all_ids = {s.id for s in job.steps}
    declared: set[str] = set()
    for step in job.steps:
        sid = step.id
        if not isinstance(sid, str) or STEP_ID_PATTERN.fullmatch(sid) is None:
            findings.append(JobFinding(sid, "JD_ID", "id chỉ gồm chữ thường, chữ số, _ và -, tối đa 64 ký tự"))
        if sid in declared:
            findings.append(JobFinding(sid, "JD_DUP_ID", "id Step bị trùng"))
        for dep in step.depends_on:
            if dep not in all_ids:
                findings.append(JobFinding(sid, "JD_DEP_UNKNOWN", "depends_on trỏ tới Step không tồn tại"))
            elif dep not in declared:
                findings.append(JobFinding(sid, "JD_DEP_ORDER", "depends_on phải trỏ tới Step khai báo trước"))
        if not _is_int(step.timeout_s) or not 1 <= step.timeout_s <= MAX_TIMEOUT_S:
            findings.append(JobFinding(sid, "JD_TIMEOUT", f"timeout_s phải trong 1..{MAX_TIMEOUT_S}"))
        findings.extend(_check_command(step))
        expected_cwd = _MODULE_CWD.get(step.module)
        if expected_cwd is not None and step.cwd != expected_cwd:
            findings.append(JobFinding(sid, "JD_CWD", "thư mục làm việc khác thư mục của module"))
        if step.run_if not in RUN_IF_VALUES:
            findings.append(JobFinding(sid, "JD_RUN_IF", "run_if phải là deps_succeeded hoặc always"))
        findings.extend(_check_retry(step, allowed_command(step)))
        declared.add(sid)

    computable = all(_is_int(s.timeout_s) and _policy_computable(s.retry) for s in job.steps)
    if computable:
        total = worst_case_seconds(job)
        if total > MAX_CHAIN_WORST_CASE_S:
            findings.append(
                JobFinding(None, "JD_TOTAL_TIMEOUT", f"thời lượng xấu nhất {total} s vượt trần {MAX_CHAIN_WORST_CASE_S} s")
            )
    return findings


def worst_case_seconds(job: Job) -> int:
    """Thời lượng xấu nhất của chuỗi (thuần, Req 2.3).

    Tổng ``timeout_s × (1 + max_retries)`` cộng mọi khoảng backoff của mọi Step.
    """
    total = 0
    for step in job.steps:
        retries = max(0, int(step.retry.max_retries))
        total += int(step.timeout_s) * (1 + retries) + sum(backoff_delays(step.retry))
    return total


def resolve_command(step: Step, uv_path: str) -> list[str]:
    """Danh sách đối số để chạy Step: thay token ``uv`` đầu tiên bằng ``uv_path`` (thuần).

    Chỉ token đầu được thay. Raise ``ValueError`` khi lệnh không bắt đầu bằng ``uv`` hoặc
    ``uv_path`` rỗng.
    """
    if not isinstance(uv_path, str) or not uv_path:
        raise ValueError("UV_PATH_EMPTY")
    command: Sequence[str] = step.command
    if not command or command[0] != UV_PREFIX[0]:
        raise ValueError("JD_CMD_PREFIX")
    return [uv_path, *command[1:]]
