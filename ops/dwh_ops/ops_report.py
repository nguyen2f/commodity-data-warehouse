"""Ops_Report của Chain_Run gần nhất và kế hoạch Dry_Run (Req 6.4, 6.5, 7.1).

Hai hàm thuần trả Markdown đã qua ``mask_output``:

- ``render_ops_report(run, recon, health)``: ``run`` là bản ghi Run_History (``history.chain_record``);
  ``recon`` là nội dung Source_Reconciliation_File và ``health`` là nội dung Health_File, ``None``
  khi chưa có. Khung được chấp nhận (khóa thiếu hoặc sai kiểu hiển thị ``-``, không raise):

  - ``recon``: ``{"generated_at", "load_start_date", "dq_job_id", "overall",
    "tables": [{"dwh_table", "status", "expected_rows", "dwh_rows", "difference", "measure_check",
    "reason", "exclusions": {loại: số}}], "internal_checks": [{"code", "left", "right", "ok"}]}``
    (Data Models). Tên logic nguồn (``logical``) không được đưa vào báo cáo.
  - ``health``: ``{"generated_at", "overall"?, "exit_code"?, "checks": [{"code", "severity",
    "observed", "threshold"}]}`` với ``severity`` ∈ ``OK``/``WARN``/``FAIL``; thiếu ``overall`` thì
    tính từ mức nghiêm trọng cao nhất.

- ``render_plan(job, uv_display)``: bảng Step theo thứ tự chạy (``id``, ``cwd``, ``timeout_s``,
  ``depends_on``, ``run_if``, Retry_Policy, dãy backoff), lệnh đầy đủ của từng Step (token ``uv`` đầu
  thay bằng ``uv_display``) và thời lượng xấu nhất.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any

from .job_def import MAX_CHAIN_WORST_CASE_S, Job, Step, resolve_command, worst_case_seconds
from .masking_ops import mask_output
from .retry import backoff_delays

__all__ = ["display_command", "health_overall", "render_ops_report", "render_plan"]

_DASH = "-"
_SEVERITY_RANK = {"OK": 0, "WARN": 1, "FAIL": 2}


# ---------------------------------------------------------------------------
# Tiện ích định dạng
# ---------------------------------------------------------------------------


def _cell(value: Any) -> str:
    """Giá trị an toàn trong ô bảng Markdown: một dòng, ``|`` được escape."""
    if value is None:
        return _DASH
    if isinstance(value, bool):
        text = "true" if value else "false"
    elif isinstance(value, float):
        text = f"{value:.1f}" if math.isfinite(value) else _DASH
    else:
        text = str(value)
    text = " ".join(text.split())
    return text.replace("|", "\\|") if text else _DASH


def _code(value: Any) -> str:
    """Code span Markdown một dòng; dùng dấu backtick dài hơn mọi dãy backtick bên trong."""
    text = " ".join(str(value).split())
    if not text:
        return _DASH
    longest = run = 0
    for ch in text:
        run = run + 1 if ch == "`" else 0
        longest = max(longest, run)
    fence = "`" * (longest + 1)
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def _table(header: Sequence[str], rows: Sequence[Sequence[Any]]) -> list[str]:
    lines = ["| " + " | ".join(header) + " |", "|" + "|".join("---" for _ in header) + "|"]
    lines += ["| " + " | ".join(_cell(v) for v in row) + " |" for row in rows]
    return lines


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _list(value: Any) -> list:
    return value if isinstance(value, list) else []


def _map(value: Any) -> Mapping:
    return value if isinstance(value, Mapping) else {}


def _seconds_text(total: int) -> str:
    hours, rem = divmod(int(total), 3600)
    minutes, seconds = divmod(rem, 60)
    return f"{total} giây ({hours} h {minutes:02d} m {seconds:02d} s)"


def display_command(argv: Sequence[str]) -> str:
    """Lệnh để hiển thị: đối số rỗng hoặc có khoảng trắng/nháy kép được đặt trong nháy kép (thuần)."""
    parts: list[str] = []
    for arg in argv:
        text = str(arg)
        if text == "" or any(ch.isspace() or ch == '"' for ch in text):
            text = '"' + text.replace('"', '\\"') + '"'
        parts.append(text)
    return " ".join(parts)


# ---------------------------------------------------------------------------
# Ops_Report
# ---------------------------------------------------------------------------


def _step_rows(steps: list) -> tuple[list[list[Any]], list[str]]:
    rows: list[list[Any]] = []
    logs: list[str] = []
    for index, step in enumerate(steps, start=1):
        step = _map(step)
        attempts = [_map(a) for a in _list(step.get("attempts"))]
        durations = [d for d in (_num(a.get("duration_s")) for a in attempts) if d is not None]
        waits = [w for w in (_num(a.get("waited_s")) for a in attempts) if w is not None]
        timeouts = sum(1 for a in attempts if a.get("timed_out") is True)
        rows.append(
            [
                index,
                step.get("id"),
                step.get("status"),
                step.get("final_exit_code"),
                len(attempts),
                sum(durations) if durations else None,
                int(sum(waits)) if waits else 0,
                timeouts,
            ]
        )
        for number, attempt in enumerate(attempts, start=1):
            exit_text = "timeout" if attempt.get("timed_out") is True else f"mã thoát {_cell(attempt.get('exit_code'))}"
            logs.append(f"- {_cell(step.get('id'))} attempt {number} ({exit_text}): {_code(attempt.get('log', ''))}")
    return rows, logs


def _recon_section(recon: Mapping | None) -> list[str]:
    lines = ["## Đối soát nguồn (Source_Reconciliation_File)", ""]
    if recon is None:
        return lines + ["Chưa có Source_Reconciliation_File cho lần chạy này.", ""]
    recon = _map(recon)
    tables = [_map(t) for t in _list(recon.get("tables"))]
    checks = [_map(c) for c in _list(recon.get("internal_checks"))]
    passed = sum(1 for t in tables if t.get("status") == "PASS")
    deleted = [t.get("dwh_table") for t in tables if t.get("status") == "SOURCE_DELETED"]
    lines += [
        f"- Kết quả chung: {_cell(recon.get('overall'))}",
        f"- Sinh lúc: {_cell(recon.get('generated_at'))}",
        f"- Load_Start_Date: {_cell(recon.get('load_start_date'))}",
        f"- Job DQ: {_cell(recon.get('dq_job_id'))}",
        f"- Bảng `PASS`: {passed}/{len(tables)}",
    ]
    if deleted:
        lines.append(
            f"- Cảnh báo `SOURCE_DELETED` (PA5-20, không chặn): {', '.join(_cell(d) for d in deleted)}"
            " có dòng đã bị xóa cứng ở nguồn nhưng vẫn còn trong DWH"
        )
    lines.append("")
    if tables:
        rows = []
        for t in tables:
            excl = _map(t.get("exclusions"))
            excl_text = ", ".join(f"{k} {_cell(v)}" for k, v in sorted(excl.items(), key=lambda kv: str(kv[0])))
            rows.append(
                [
                    t.get("dwh_table"),
                    t.get("status"),
                    t.get("expected_rows"),
                    t.get("dwh_rows"),
                    t.get("difference"),
                    excl_text or None,
                    t.get("measure_check"),
                    t.get("source_deleted_keys"),
                    t.get("reason") or None,
                ]
            )
        lines += _table(
            ["Bảng DWH", "Recon_Status", "Kỳ vọng", "DWH", "Chênh lệch", "Documented_Exclusion", "Số đo",
             "Khóa đã xóa ở nguồn", "Lý do"],
            rows,
        )
        lines.append("")
    if checks:
        rows = [
            [c.get("code"), c.get("left"), c.get("right"), "đạt" if c.get("ok") is True else "không đạt"] for c in checks
        ]
        lines += ["DWH_Internal_Check:", ""] + _table(["Kiểm tra", "Trái", "Phải", "Kết quả"], rows) + [""]
    return lines


def health_overall(health: Mapping) -> str:
    """``overall`` của Health_File; thiếu thì lấy mức nghiêm trọng cao nhất của ``checks`` (thuần)."""
    overall = health.get("overall")
    if isinstance(overall, str) and overall:
        return overall
    worst = "OK"
    for check in _list(health.get("checks")):
        severity = _map(check).get("severity")
        if _rank(severity, -1) > _SEVERITY_RANK[worst]:
            worst = severity
    return worst


def _rank(severity: Any, default: int) -> int:
    return _SEVERITY_RANK.get(severity, default) if isinstance(severity, str) else default


def _health_section(health: Mapping | None) -> list[str]:
    lines = ["## Sức khỏe (Health_File)", ""]
    if health is None:
        return lines + ["Chưa có Health_File cho lần chạy này.", ""]
    health = _map(health)
    checks = [_map(c) for c in _list(health.get("checks"))]
    counts = {sev: sum(1 for c in checks if c.get("severity") == sev) for sev in ("OK", "WARN", "FAIL")}
    lines += [
        f"- Kết quả chung: {_cell(health_overall(health))}",
        f"- Sinh lúc: {_cell(health.get('generated_at'))}",
        f"- Số kiểm tra: OK {counts['OK']}, WARN {counts['WARN']}, FAIL {counts['FAIL']}",
        "",
    ]
    flagged = [c for c in checks if c.get("severity") != "OK"]
    if flagged:
        flagged.sort(key=lambda c: (-_rank(c.get("severity"), 3), str(c.get("code"))))
        rows = [[c.get("code"), c.get("severity"), c.get("observed"), c.get("threshold")] for c in flagged]
        lines += _table(["Kiểm tra", "Mức", "Quan sát", "Ngưỡng"], rows) + [""]
    else:
        lines += ["Không có kiểm tra `WARN` hay `FAIL`.", ""]
    return lines


def render_ops_report(
    run: Mapping[str, Any],
    recon: Mapping[str, Any] | None,
    health: Mapping[str, Any] | None,
    *,
    secrets: Sequence[str] = (),
) -> str:
    """Ops_Report Markdown của một Chain_Run (thuần, Req 6.4); văn bản đã qua ``mask_output``."""
    run = _map(run)
    steps = _list(run.get("steps"))
    rows, logs = _step_rows(steps)
    total_duration = sum(r[5] for r in rows if r[5] is not None)
    lines = [
        f"# Ops_Report – Chain_Run {_cell(run.get('run_id'))}",
        "",
        f"- Job: {_cell(run.get('job'))}",
        f"- Trạng thái Chain_Run: **{_cell(run.get('status'))}**",
        f"- Kích hoạt: {_cell(run.get('trigger'))}",
        f"- Bắt đầu: {_cell(run.get('started_at'))}",
        f"- Kết thúc: {_cell(run.get('finished_at'))}",
        f"- Tổng thời lượng các Attempt: {total_duration:.1f} giây",
    ]
    if run.get("detail"):
        lines.append(f"- Chi tiết: {_cell(run.get('detail'))}")
    lines += ["", "## Step", ""]
    if rows:
        lines += _table(
            ["#", "Step", "Ops_Status", "Mã thoát cuối", "Số Attempt", "Thời lượng (s)", "Chờ backoff (s)", "Timeout"],
            rows,
        )
    else:
        lines.append("Không có Step nào được chạy.")
    lines += ["", "## Step_Log", ""]
    lines += logs if logs else ["Không có Step_Log."]
    lines.append("")
    lines += _recon_section(recon)
    lines += _health_section(health)
    return mask_output("\n".join(lines), [s for s in secrets if s])


# ---------------------------------------------------------------------------
# Kế hoạch Dry_Run
# ---------------------------------------------------------------------------


def _retry_text(step: Step) -> str:
    r = step.retry
    # Không đặt mã thoát trong ``[...]``: ``mask_output`` coi ``[<hex>]`` là IPv6 literal và che đi.
    codes = ", ".join(str(c) for c in sorted(r.on_exit_codes)) or "không có"
    return (
        f"tối đa {r.max_retries} lần; mã thoát retry: {codes}; base {r.base_delay_s} s; "
        f"factor {r.factor}; trần {r.max_delay_s} s"
    )


def _command_text(step: Step, uv_display: str) -> str:
    try:
        argv = resolve_command(step, uv_display)
    except ValueError:
        argv = list(step.command)
    return display_command(argv)


def render_plan(job: Job, uv_display: str, *, secrets: Sequence[str] = ()) -> str:
    """Kế hoạch chạy Markdown (thuần, Req 7.1); văn bản đã qua ``mask_output``."""
    rows = []
    for index, step in enumerate(job.steps, start=1):
        delays = backoff_delays(step.retry)
        rows.append(
            [
                index,
                step.id,
                step.cwd,
                step.timeout_s,
                ", ".join(step.depends_on) or None,
                step.run_if,
                _retry_text(step),
                ", ".join(str(d) for d in delays) or None,
            ]
        )
    worst = worst_case_seconds(job)
    lines = [f"# Kế hoạch chạy (Dry_Run) – job {_cell(job.name)}", ""]
    if job.description:
        lines += [_cell(job.description), ""]
    lines += _table(
        ["#", "Step", "cwd", "timeout_s", "depends_on", "run_if", "Retry_Policy", "Backoff (s)"], rows
    )
    lines += ["", "## Lệnh", ""]
    lines += [f"{i}. {_cell(step.id)}: {_code(_command_text(step, uv_display))}" for i, step in enumerate(job.steps, 1)]
    lines += [
        "",
        f"Thời lượng xấu nhất: {_seconds_text(worst)}; trần {MAX_CHAIN_WORST_CASE_S} giây.",
        "",
        "Dry_Run không chạy subprocess, không tạo Run_Lock, không ghi Run_History và không mở kết nối database.",
        "",
    ]
    return mask_output("\n".join(lines), [s for s in secrets if s])
