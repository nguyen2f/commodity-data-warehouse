"""Run_History: một dòng JSON mỗi Chain_Run, chỉ append (Req 4.5, 6.1–6.3, 6.5).

Định dạng một bản ghi (Data Models, mục Run_History)::

    {"run_id", "job", "started_at", "finished_at", "status", ["trigger"], ["detail"],
     "steps": [{"id", "status", "final_exit_code",
                "attempts": [{"exit_code", "timed_out", "started_at", "duration_s", "waited_s", "log"}]}]}

- ``history_line`` tuần tự hóa một ``ChainResult`` thành đúng một dòng (JSON ``sort_keys``,
  ``ensure_ascii=False``; mọi ký tự mà ``str.splitlines`` coi là xuống dòng và mọi surrogate lẻ đều
  được escape ``\\uXXXX`` nên dòng không bị tách khi đọc lại).
- ``append_history`` mở file ở chế độ append nhị phân, ghi đúng một lần ``write``, ``flush`` rồi
  ``os.fsync``; nội dung cũ luôn là tiền tố của nội dung mới (Req 6.2). Khi dòng cuối cũ thiếu ký tự
  xuống dòng (ví dụ lần ghi trước bị ngắt), một ``\\n`` được ghi kèm trước bản ghi mới trong cùng lần
  ``write`` để dòng hỏng không dính vào bản ghi mới.
- ``parse_history`` bỏ qua dòng trống, đếm và bỏ qua dòng không đọc được hoặc sai khung (Req 6.3).

Che: khi ``secrets`` khác ``None``, mọi chuỗi trong bản ghi đi qua ``mask_output`` trước khi ghi
(Req 6.5). Orchestrator luôn truyền ``secrets``; ``secrets=None`` chỉ để tuần tự hóa nguyên văn
(round trip). Bản ghi không chứa output của Step, chỉ trạng thái, mã thoát, thời điểm và đường dẫn
tương đối Step_Log.
"""

from __future__ import annotations

import json
import math
import os
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .masking_ops import mask_output
from .models import AttemptResult, ChainResult, StepResult

__all__ = [
    "attempt_record",
    "chain_from_record",
    "chain_record",
    "history_line",
    "is_valid_record",
    "last_run",
    "parse_history",
    "read_history",
    "append_history",
]

# Ký tự xuống dòng theo ``str.splitlines`` mà ``json.dumps(ensure_ascii=False)`` không escape, và
# surrogate lẻ (không mã hóa được UTF-8). Mọi ký tự không phải ASCII trong output JSON đều nằm trong
# chuỗi, nên thay bằng ``\uXXXX`` vẫn là JSON hợp lệ và giải mã ra đúng ký tự cũ.
_UNSAFE_CHARS_RE = re.compile("[\u0085\u2028\u2029\ud800-\udfff]")


def _escape_unsafe(text: str) -> str:
    return _UNSAFE_CHARS_RE.sub(lambda m: f"\\u{ord(m.group(0)):04x}", text)


def _duration(value: float) -> float | None:
    """Thời lượng hữu hạn; ``NaN``/vô cực (không có trong JSON chuẩn) ghi thành ``null``."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def attempt_record(attempt: AttemptResult) -> dict[str, Any]:
    return {
        "exit_code": attempt.exit_code,
        "timed_out": bool(attempt.timed_out),
        "started_at": attempt.started_at,
        "duration_s": _duration(attempt.duration_s),
        "waited_s": int(attempt.waited_s),
        "log": attempt.log_relpath,
    }


def _step_record(step: StepResult) -> dict[str, Any]:
    return {
        "id": step.step_id,
        "status": step.status,
        "final_exit_code": step.final_exit_code,
        "attempts": [attempt_record(a) for a in step.attempts],
    }


def _mask_tree(value: Any, secrets: Sequence[str]) -> Any:
    if isinstance(value, str):
        return mask_output(value, secrets)
    if isinstance(value, dict):
        return {k: _mask_tree(v, secrets) for k, v in value.items()}
    if isinstance(value, list):
        return [_mask_tree(v, secrets) for v in value]
    return value


def chain_record(
    result: ChainResult,
    *,
    trigger: str | None = None,
    detail: str | None = None,
    secrets: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Bản ghi Run_History của một Chain_Run (thuần).

    ``trigger`` (``manual``/``scheduler``) và ``detail`` (lý do ngắn cho ``LOCKED``/``REFUSED``/
    ``INVALID_JOB``) chỉ xuất hiện khi khác ``None``. ``secrets`` khác ``None`` → mọi chuỗi qua
    ``mask_output``.
    """
    record: dict[str, Any] = {
        "run_id": result.run_id,
        "job": result.job,
        "started_at": result.started_at,
        "finished_at": result.finished_at,
        "status": result.status,
        "steps": [_step_record(s) for s in result.steps],
    }
    if trigger is not None:
        record["trigger"] = trigger
    if detail is not None:
        record["detail"] = detail
    if secrets is not None:
        record = _mask_tree(record, [s for s in secrets if s])
    return record


def history_line(
    result: ChainResult,
    *,
    trigger: str | None = None,
    detail: str | None = None,
    secrets: Sequence[str] | None = None,
) -> str:
    """Đúng một dòng JSON (không gồm ký tự xuống dòng cuối) cho ``result`` (thuần)."""
    text = json.dumps(
        chain_record(result, trigger=trigger, detail=detail, secrets=secrets),
        sort_keys=True,
        ensure_ascii=False,
        allow_nan=False,
        separators=(", ", ": "),
    )
    return _escape_unsafe(text)


# ---------------------------------------------------------------------------
# Đọc lại
# ---------------------------------------------------------------------------


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)) and math.isfinite(value)


def _valid_attempt(a: Any) -> bool:
    return (
        isinstance(a, dict)
        and (a.get("exit_code") is None or _is_int(a.get("exit_code")))
        and "exit_code" in a
        and isinstance(a.get("timed_out"), bool)
        and isinstance(a.get("started_at"), str)
        and "duration_s" in a
        and (a.get("duration_s") is None or _is_number(a.get("duration_s")))
        and _is_int(a.get("waited_s"))
        and isinstance(a.get("log"), str)
    )


def _valid_step(s: Any) -> bool:
    return (
        isinstance(s, dict)
        and isinstance(s.get("id"), str)
        and isinstance(s.get("status"), str)
        and "final_exit_code" in s
        and (s.get("final_exit_code") is None or _is_int(s.get("final_exit_code")))
        and isinstance(s.get("attempts"), list)
        and all(_valid_attempt(a) for a in s["attempts"])
    )


def is_valid_record(record: Any) -> bool:
    """Bản ghi có đúng khung Run_History không (thuần; khóa lạ được chấp nhận và bỏ qua)."""
    if not isinstance(record, dict):
        return False
    for key in ("run_id", "job", "started_at", "finished_at", "status"):
        if not isinstance(record.get(key), str):
            return False
    for key in ("trigger", "detail"):
        if key in record and not isinstance(record[key], str):
            return False
    steps = record.get("steps")
    return isinstance(steps, list) and all(_valid_step(s) for s in steps)


def parse_history(text: str) -> tuple[list[dict], int]:
    """(bản ghi hợp lệ theo thứ tự, số dòng bị bỏ qua) (thuần, Req 6.3).

    Dòng ngăn bằng ``\\n`` (``\\r`` cuối dòng bị bỏ); dòng chỉ có khoảng trắng không tính là dòng
    hỏng. Dòng không phải JSON hoặc sai khung bị đếm vào số dòng bỏ qua.
    """
    if text.startswith("\ufeff"):
        text = text[1:]
    records: list[dict] = []
    skipped = 0
    for raw in text.split("\n"):
        line = raw[:-1] if raw.endswith("\r") else raw
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            skipped += 1
            continue
        if is_valid_record(record):
            records.append(record)
        else:
            skipped += 1
    return records, skipped


def chain_from_record(record: Mapping[str, Any]) -> ChainResult:
    """``ChainResult`` từ một bản ghi hợp lệ (thuần; ngược của ``chain_record`` khi không che)."""
    steps = tuple(
        StepResult(
            step_id=s["id"],
            status=s["status"],
            attempts=tuple(
                AttemptResult(
                    exit_code=a["exit_code"],
                    timed_out=a["timed_out"],
                    started_at=a["started_at"],
                    duration_s=a["duration_s"],
                    log_relpath=a["log"],
                    waited_s=a["waited_s"],
                )
                for a in s["attempts"]
            ),
        )
        for s in record["steps"]
    )
    return ChainResult(
        run_id=record["run_id"],
        job=record["job"],
        started_at=record["started_at"],
        finished_at=record["finished_at"],
        status=record["status"],
        steps=steps,
    )


def read_history(path: Path) -> tuple[list[dict], int]:
    """Đọc Run_History; file chưa có → ``([], 0)``. Byte UTF-8 hỏng được thay, dòng đó bị bỏ qua."""
    try:
        data = Path(path).read_bytes()
    except FileNotFoundError:
        return [], 0
    return parse_history(data.decode("utf-8", errors="replace"))


def last_run(path: Path, *, status: str | None = None) -> dict | None:
    """Bản ghi cuối (có ``status`` khớp khi được truyền) hoặc ``None``."""
    records, _skipped = read_history(path)
    for record in reversed(records):
        if status is None or record.get("status") == status:
            return record
    return None


# ---------------------------------------------------------------------------
# Ghi
# ---------------------------------------------------------------------------


def _needs_leading_newline(path: Path) -> bool:
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                return False
            fh.seek(-1, os.SEEK_END)
            return fh.read(1) != b"\n"
    except FileNotFoundError:
        return False


def append_history(
    path: Path,
    result: ChainResult,
    *,
    trigger: str | None = None,
    detail: str | None = None,
    secrets: Sequence[str] | None = None,
) -> str:
    """Append một dòng Run_History vào ``path`` (Req 6.1, 6.2); trả dòng đã ghi.

    Thư mục cha được tạo khi chưa có. Chế độ ``ab``, đúng một lần ``write``, ``flush`` + ``fsync``.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = history_line(result, trigger=trigger, detail=detail, secrets=secrets)
    payload = line.encode("utf-8") + b"\n"
    if _needs_leading_newline(path):
        payload = b"\n" + payload
    with open(path, "ab") as fh:
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())
    return line
