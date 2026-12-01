"""Unit test cho ``dwh_ops.ops_report``: Ops_Report và kế hoạch Dry_Run (Req 6.4, 6.5, 7.1).

Secret và IP literal giả được ghép lúc chạy để file test không chứa giá trị dạng đó.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from dwh_ops.history import chain_record
from dwh_ops.job_def import Job, parse_job
from dwh_ops.models import AttemptResult, ChainResult, StepResult
from dwh_ops.ops_report import display_command, render_ops_report, render_plan
from dwh_ops.paths import JOB_PATH

STEP_ORDER = ("dwh-ensure", "etl", "analytics", "reconcile-source", "health")
RUN_ID = "20250102T060000-abc123"

# Giá trị giả ghép lúc chạy.
FAKE_SECRET = "".join(["Zq", "7pW", "x!", "Lm9"])
FAKE_IP = ".".join(["10", "20", "30", "40"])


def _log(step: str, n: int) -> str:
    return f"ops/local/runs/{RUN_ID}/{step}.{n}.log"


def _attempt(step: str, n: int, code: int | None, *, waited: int = 0, timed_out: bool = False) -> AttemptResult:
    return AttemptResult(
        exit_code=code,
        timed_out=timed_out,
        started_at="2025-01-02T06:00:00",
        duration_s=12.5,
        log_relpath=_log(step, n),
        waited_s=waited,
    )


def _chain() -> ChainResult:
    steps = (
        StepResult("dwh-ensure", "SUCCEEDED", (_attempt("dwh-ensure", 1, 0),)),
        StepResult("etl", "SUCCEEDED", (_attempt("etl", 1, 6), _attempt("etl", 2, 0, waited=60))),
        StepResult("analytics", "TIMEOUT", (_attempt("analytics", 1, None, timed_out=True),)),
        StepResult("reconcile-source", "SUCCEEDED", (_attempt("reconcile-source", 1, 0),)),
        StepResult("health", "SUCCEEDED", (_attempt("health", 1, 0),)),
    )
    return ChainResult(
        run_id=RUN_ID,
        job="daily_chain",
        started_at="2025-01-02T06:00:00",
        finished_at="2025-01-02T06:10:00",
        status="FAILED",
        steps=steps,
    )


def _recon() -> dict:
    return {
        "generated_at": "2025-01-02T06:09:00",
        "load_start_date": "2024-01-01",
        "dq_job_id": 42,
        "overall": "FAIL",
        "tables": [
            {
                "dwh_table": "fact_orders",
                "status": "PASS",
                "expected_rows": 207,
                "dwh_rows": 207,
                "difference": 0,
                "measure_check": "PASS",
                "reason": None,
                "exclusions": {"ORPHAN_LOOKUP": 3},
            },
            {
                "dwh_table": "fact_trades",
                "status": "FAIL",
                "expected_rows": 40,
                "dwh_rows": 39,
                "difference": -1,
                "measure_check": "PASS",
                "reason": "SOURCE_GREATER",
                "exclusions": {},
            },
        ],
        "internal_checks": [
            {"code": "IC_SUMMARY_ORDERS", "left": 207, "right": 207, "ok": True},
            {"code": "IC_MEMBER_CURRENT", "left": 2, "right": 0, "ok": False},
        ],
    }


def _health() -> dict:
    return {
        "generated_at": "2025-01-02T06:10:00",
        "checks": [
            {"code": "H_JOB_AGE", "severity": "OK", "observed": 1, "threshold": 26},
            {"code": "H_DISK_FREE", "severity": "WARN", "observed": 4.0, "threshold": 5.0},
        ],
    }


@pytest.fixture(scope="module")
def daily_chain() -> Job:
    return parse_job(JOB_PATH("daily_chain").read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# render_ops_report
# ---------------------------------------------------------------------------


def test_report_has_chain_status_and_step_table() -> None:
    text = render_ops_report(chain_record(_chain(), trigger="manual"), None, None)
    assert RUN_ID in text
    assert "Trạng thái Chain_Run: **FAILED**" in text
    assert "Kích hoạt: manual" in text
    assert "## Step" in text
    rows = [line for line in text.splitlines() if line.startswith("| ") and line.split("|")[2].strip() in STEP_ORDER]
    assert [line.split("|")[2].strip() for line in rows] == list(STEP_ORDER)
    etl_row = next(r for r in rows if r.split("|")[2].strip() == "etl")
    cells = [c.strip() for c in etl_row.strip("|").split("|")]
    # #, Step, Ops_Status, Mã thoát cuối, Số Attempt, Thời lượng, Chờ backoff, Timeout
    assert cells[1:8] == ["etl", "SUCCEEDED", "0", "2", "25.0", "60", "0"]
    analytics_row = next(r for r in rows if r.split("|")[2].strip() == "analytics")
    acells = [c.strip() for c in analytics_row.strip("|").split("|")]
    assert acells[2] == "TIMEOUT" and acells[3] == "-" and acells[7] == "1"


def test_report_lists_every_step_log() -> None:
    text = render_ops_report(chain_record(_chain()), None, None)
    assert "## Step_Log" in text
    for step in _chain().steps:
        for n, _ in enumerate(step.attempts, start=1):
            assert _log(step.step_id, n) in text
    assert "analytics attempt 1 (timeout)" in text
    assert "etl attempt 1 (mã thoát 6)" in text


def test_report_without_recon_and_health_says_missing() -> None:
    text = render_ops_report(chain_record(_chain()), None, None)
    assert "Chưa có Source_Reconciliation_File" in text
    assert "Chưa có Health_File" in text


def test_report_includes_recon_summary() -> None:
    text = render_ops_report(chain_record(_chain()), _recon(), None)
    assert "## Đối soát nguồn" in text
    assert "Bảng `PASS`: 1/2" in text
    assert "Load_Start_Date: 2024-01-01" in text
    assert "fact_trades" in text and "SOURCE_GREATER" in text
    assert "ORPHAN_LOOKUP 3" in text
    assert "IC_MEMBER_CURRENT" in text and "không đạt" in text
    assert "Chưa có Source_Reconciliation_File" not in text


def test_report_shows_source_deleted_warning() -> None:
    recon = _recon()
    recon["tables"][1] = {
        "dwh_table": "fact_trades", "status": "SOURCE_DELETED", "expected_rows": 24, "dwh_rows": 39,
        "difference": 15, "measure_check": "COMPARED", "reason": "SOURCE_ROWS_DELETED", "exclusions": {},
        "source_deleted_keys": 15,
    }
    text = render_ops_report(chain_record(_chain()), recon, None)
    assert "Cảnh báo `SOURCE_DELETED`" in text and "fact_trades" in text
    row = next(line for line in text.splitlines() if line.startswith("| fact_trades"))
    assert "SOURCE_DELETED" in row and "15" in row


def test_report_includes_health_summary() -> None:
    text = render_ops_report(chain_record(_chain()), None, _health())
    assert "## Sức khỏe" in text
    # Thiếu ``overall`` → mức nghiêm trọng cao nhất.
    assert "Kết quả chung: WARN" in text
    assert "OK 1, WARN 1, FAIL 0" in text
    assert "H_DISK_FREE" in text
    assert "Chưa có Health_File" not in text


def test_report_tolerates_malformed_inputs() -> None:
    text = render_ops_report({"steps": "x"}, {"tables": 5, "internal_checks": None}, {"checks": [1, None]})
    assert "Không có Step nào được chạy." in text
    assert "Bảng `PASS`: 0/0" in text
    assert "Kết quả chung: OK" in text


def test_report_masks_secret_and_ip() -> None:
    record = chain_record(_chain(), detail=f"lỗi kết nối {FAKE_IP} mật khẩu {FAKE_SECRET}")
    recon = _recon()
    recon["tables"][1]["reason"] = f"host {FAKE_IP}"
    health = _health()
    health["checks"][1]["observed"] = FAKE_SECRET
    text = render_ops_report(record, recon, health, secrets=(FAKE_SECRET,))
    assert FAKE_SECRET not in text
    assert FAKE_IP not in text
    assert "Chi tiết:" in text


# ---------------------------------------------------------------------------
# render_plan
# ---------------------------------------------------------------------------


def _plan_rows(text: str) -> list[list[str]]:
    rows = []
    for line in text.splitlines():
        if not line.startswith("| "):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if cells and cells[0].isdigit():
            rows.append(cells)
    return rows


def test_plan_lists_five_steps_in_order(daily_chain: Job) -> None:
    text = render_plan(daily_chain, "uv")
    rows = _plan_rows(text)
    assert [r[1] for r in rows] == list(STEP_ORDER)
    assert [r[0] for r in rows] == ["1", "2", "3", "4", "5"]
    by_id = {r[1]: r for r in rows}
    assert by_id["etl"][2:6] == ["etl", "3600", "dwh-ensure", "deps_succeeded"]
    assert by_id["health"][4:6] == ["-", "always"]


def test_plan_shows_backoff_sequence(daily_chain: Job) -> None:
    rows = {r[1]: r for r in _plan_rows(render_plan(daily_chain, "uv"))}
    for sid in ("etl", "reconcile-source"):
        assert rows[sid][7] == "60, 120, 240"
        assert "mã thoát retry: 6" in rows[sid][6]
        assert "tối đa 3 lần" in rows[sid][6]
    for sid in ("dwh-ensure", "analytics", "health"):
        assert rows[sid][7] == "-"


def test_plan_shows_worst_case_duration(daily_chain: Job) -> None:
    text = render_plan(daily_chain, "uv")
    assert "Thời lượng xấu nhất: 25140 giây (6 h 59 m 00 s)" in text


def test_plan_commands_use_uv_display(daily_chain: Job) -> None:
    uv_display = "tools/uv bin/uv.exe"
    text = render_plan(daily_chain, uv_display)
    assert "## Lệnh" in text
    for i, step in enumerate(daily_chain.steps, start=1):
        line = next(l for l in text.splitlines() if l.startswith(f"{i}. {step.id}: "))
        assert '"tools/uv bin/uv.exe"' in line
        assert f"-m {step.module} {step.subcommand}" in line


def test_plan_masks_secret_and_ip(daily_chain: Job) -> None:
    job = replace(daily_chain, description=f"mô tả {FAKE_IP} {FAKE_SECRET}")
    text = render_plan(job, "uv", secrets=(FAKE_SECRET,))
    assert FAKE_SECRET not in text
    assert FAKE_IP not in text
    assert len(_plan_rows(text)) == 5


def test_display_command_quotes_spaces_and_empty() -> None:
    assert display_command(["uv", "run", "a b", "", 'x"y']) == 'uv run "a b" "" "x\\"y"'
