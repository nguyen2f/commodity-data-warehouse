"""Unit test cho Operation_Guide, Local_Operation_Guide và Checkpoint_Report_P5 (Req 14.1, 14.2, 14.4,
17.1, 17.2, 17.3).

Đường dẫn tuyệt đối và Secret giả được ghép lúc chạy để file test không chứa giá trị dạng đó.
"""

from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path

import pytest

from dwh_ops.guide import LOCAL_ARTIFACTS, GuideContext, render_local_guide
from dwh_ops.models import HygieneFinding, HygieneResult
from dwh_ops.report_p5 import (
    FINAL_LINE,
    PA5_DECISIONS,
    CheckpointInputs,
    build_checkpoint_p5,
    checkpoint_exit_code,
)

OPS_README = Path(__file__).resolve().parents[2] / "README.md"
BS = chr(92)
FAKE_ROOT = BS.join(["Q" + ":", "work", "cdw"])
FAKE_UV = BS.join(["Q" + ":", "tools", "uv.exe"])
FAKE_SECRET = "".join(["Hx", "4!", "pQ", "z8"])
REQ_17_2_LINE = "Phase 5 dừng tại đây. Data_Engineer tự quyết định commit, push và việc đăng ký Task Scheduler."


# ---------------------------------------------------------------------------
# ops/README.md (Operation_Guide)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def readme() -> str:
    return OPS_README.read_text(encoding="utf-8")


def _headings(text: str) -> list[str]:
    return [line.lstrip("#").strip() for line in text.splitlines() if line.startswith("#")]


@pytest.mark.parametrize(
    "fragment",
    [
        "Vận hành hằng ngày",
        "Khởi chạy và dừng Persistent_DWH",
        "Chạy chuỗi và Dry_Run",
        "Đọc kết quả",
        "Ops_Report",
        "Source_Reconciliation_File",
        "Health_File",
        "Backfill thủ công",
        "Khôi phục sau khi máy tắt không sạch",
        "Vị trí log",
        "Đăng ký Scheduler_Definition",
        "Airflow",
        "Giới hạn đã biết",
        "Xử lý sự cố theo mã thoát",
    ],
)
def test_readme_has_section(readme: str, fragment: str) -> None:
    assert any(fragment in h for h in _headings(readme)), fragment


def test_readme_recovery_covers_start_timeout_and_stale_lock(readme: str) -> None:
    section = readme.split("Khôi phục sau khi máy tắt không sạch", 1)[1].split("\n## ", 1)[0]
    assert "START_TIMEOUT" in section
    assert "Run_Lock cũ" in section
    assert "postmaster.pid" in section


def _section(readme: str, heading: str) -> str:
    return readme.split("\n## " + heading, 1)[1].split("\n## ", 1)[0]


def test_readme_recovery_covers_assertion_error_and_wait_limit(readme: str) -> None:
    # dwh-cleanup-start-fix Req 5.5: AssertionError, Start_Wait_Limit 180 s, dwh-ensure trước etl_pipeline run.
    section = _section(readme, "7. Khôi phục sau khi máy tắt không sạch")
    assert "AssertionError" in section
    assert "180" in section
    assert "dwh_ops dwh-ensure" in section
    assert "etl_pipeline run" in section


def test_readme_known_limitations_supabase_cancelled(readme: str) -> None:
    # dwh-cleanup-start-fix Req 5.3, 5.4.
    section = _section(readme, "11. Giới hạn đã biết")
    assert "tạm dừng" not in section
    assert "đã hủy" in section
    assert "EXTERNAL_TARGET_REFUSED" in section
    assert "xác nhận giữ nguyên" in section


def _exit_table_codes(readme: str, heading: str) -> list[str]:
    section = readme.split(heading, 1)[1]
    section = re.split(r"\n#{2,3} ", section, maxsplit=1)[0]
    codes = []
    for line in section.splitlines():
        if line.startswith("| "):
            first = line.strip("|").split("|")[0].strip()
            if first.isdigit():
                codes.append(first)
    return codes


@pytest.mark.parametrize(
    ("heading", "top"),
    [("### Phase 3", 7), ("### Phase 4", 7), ("### Phase 5", 13)],
)
def test_readme_exit_code_tables(readme: str, heading: str, top: int) -> None:
    assert _exit_table_codes(readme, heading) == [str(i) for i in range(top + 1)]


# ---------------------------------------------------------------------------
# render_local_guide
# ---------------------------------------------------------------------------


def _ctx(**overrides: object) -> GuideContext:
    values: dict = dict(
        repo_root=FAKE_ROOT,
        uv_path=FAKE_UV,
        dwh_state="RUNNING",
        last_run={
            "run_id": "20270101T060000Z-abc123",
            "job": "daily_chain",
            "status": "SUCCEEDED",
            "started_at": "2027-01-01T06:00:00+00:00",
            "finished_at": "2027-01-01T06:20:00+00:00",
            "trigger": f"manual {FAKE_SECRET}",
            "steps": [{"id": "etl", "status": "SUCCEEDED", "final_exit_code": 0,
                       "attempts": [{"duration_s": 12.0}]}],
        },
        schedule_time="06:00",
        scheduler_generated=True,
        generated_at="2027-01-01T07:00:00+00:00",
        secrets=(FAKE_SECRET,),
    )
    values.update(overrides)
    return GuideContext(**values)


def test_local_guide_contains_paths_and_state() -> None:
    text = render_local_guide(_ctx())
    assert FAKE_ROOT in text
    assert FAKE_UV in text
    assert FAKE_ROOT + BS + "ops" in text
    for _label, rel in LOCAL_ARTIFACTS:
        assert FAKE_ROOT + BS + rel.replace("/", BS) in text
    assert "**RUNNING**" in text
    assert "06:00" in text
    assert "20270101T060000Z-abc123" in text


def test_local_guide_masks_secret() -> None:
    text = render_local_guide(_ctx())
    assert FAKE_SECRET not in text


def test_local_guide_without_uv_and_history() -> None:
    text = render_local_guide(_ctx(uv_path=None, last_run=None, scheduler_generated=False, schedule_time=None,
                                   dwh_state="UNKNOWN"))
    assert "--uv" in text
    assert "Chưa có Chain_Run nào" in text
    assert "Chưa sinh Scheduler_Definition" in text
    assert "**UNKNOWN**" in text


# ---------------------------------------------------------------------------
# build_checkpoint_p5 / checkpoint_exit_code
# ---------------------------------------------------------------------------

CLEAN = HygieneResult(findings=(), appended=(), ignored_ok=True)


def _inputs(**overrides: object) -> CheckpointInputs:
    values: dict = dict(
        generated_at="2027-01-01T07:00:00+00:00",
        last_run={
            "run_id": "20270101T060000Z-abc123",
            "job": "daily_chain",
            "status": "SUCCEEDED",
            "trigger": "manual",
            "started_at": "2027-01-01T06:00:00+00:00",
            "finished_at": "2027-01-01T06:20:00+00:00",
            "detail": f"ghi chú {FAKE_SECRET}",
            "steps": [
                {"id": sid, "status": "SUCCEEDED", "final_exit_code": 0,
                 "attempts": [{"exit_code": 0, "timed_out": False, "duration_s": 3.0, "waited_s": 0,
                               "log": f"ops/local/runs/r/{sid}.attempt1.log"}]}
                for sid in ("dwh-ensure", "etl", "analytics", "reconcile-source", "health")
            ],
        },
        dwh_counts={"dwh.fact_orders": 210, "dwh.dim_member": 71},
        dwh_counts_at="2027-01-01T06:15:00+00:00",
        source_recon={
            "overall": "PASS",
            "generated_at": "2027-01-01T06:18:00+00:00",
            "tables": [
                {"dwh_table": "fact_orders", "status": "PASS", "expected_rows": 210, "dwh_rows": 210,
                 "difference": 0, "measure_check": "COMPARED", "source": {"scope_rows": 212},
                 "exclusions": {"EMPTY_KEY": 2}, "measures": {"order_qty": {"source": "5", "dwh": "5"}}},
            ],
            "internal_checks": [{"code": "IC_SUMMARY_ORDERS", "left": 210, "right": 210, "ok": True}],
        },
        health={"overall": "WARN", "generated_at": "2027-01-01T06:19:00+00:00",
                "checks": [{"code": "H_DQ", "severity": "WARN", "observed": 6, "threshold": 5},
                           {"code": "H_FREE_DISK", "severity": "OK", "observed": 90, "threshold": 5}]},
        promotion={"status": "READY", "generated_at": "2027-01-01T06:30:00+00:00",
                   "checks": [{"code": "PC_TESTS", "status": "PASS", "reason": ""}]},
        test_results={"generated_at": "2027-01-01T05:00:00+00:00", "fingerprint": "ab" * 32,
                      "suites": [{"phase": "phase5", "cwd": "ops", "exit_code": 0, "timed_out": False,
                                  "duration_s": 100.0, "log": "ops/local/tests/phase5.log"}]},
        scheduler_xml="ops/local/scheduler/dwh_daily_chain.xml",
        register_script="ops/local/scheduler/register_task.ps1",
        schedule_time="06:00",
        local_guide="docs/OPERATION_GUIDE.md",
        hygiene=CLEAN,
        committable_files=("ops/README.md", "ops/dwh_ops/__main__.py", ".gitignore"),
        secrets=(FAKE_SECRET,),
    )
    values.update(overrides)
    return CheckpointInputs(**values)


def test_checkpoint_contains_every_req_17_1_item() -> None:
    text = build_checkpoint_p5(_inputs())
    for fragment in (
        "## Chain_Run gần nhất",
        "## Số dòng DWH sau chuỗi",
        "## Đối soát nguồn",
        "DWH_Internal_Check",
        "IC_SUMMARY_ORDERS",
        "## Sức khỏe",
        "H_DQ",
        "## Promotion_Check",
        "## Test_Results_Marker",
        "ops/local/scheduler/dwh_daily_chain.xml",
        "ops/local/scheduler/register_task.ps1",
        "chưa được đăng ký",
        "docs/OPERATION_GUIDE.md",
        "## Vệ sinh công bố",
        "## Quyết định PA5",
        "## Phase5_Committable_File",
    ):
        assert fragment in text, fragment
    for code, _ in PA5_DECISIONS:
        assert code in text
    assert [c for c, _ in PA5_DECISIONS] == [f"PA5-{i:02d}" for i in range(1, 21)]
    for path in ("ops/README.md", "ops/dwh_ops/__main__.py", ".gitignore"):
        assert f"`{path}`" in text
    for sid in ("dwh-ensure", "etl", "analytics", "reconcile-source", "health"):
        assert f"| {sid} | SUCCEEDED |" in text
    assert "fact_orders" in text and "210" in text


def test_checkpoint_final_line() -> None:
    assert FINAL_LINE == REQ_17_2_LINE
    for inputs in (_inputs(), CheckpointInputs(generated_at="2027-01-01T07:00:00+00:00")):
        text = build_checkpoint_p5(inputs)
        assert text.rstrip("\n").splitlines()[-1] == REQ_17_2_LINE


def test_checkpoint_masks_secret() -> None:
    assert FAKE_SECRET not in build_checkpoint_p5(_inputs())


def test_checkpoint_exit_code_zero_when_all_conditions_met() -> None:
    assert checkpoint_exit_code(_inputs()) == 0


def test_checkpoint_accepts_source_deleted_as_warning() -> None:
    # PA5-20: SOURCE_DELETED không chặn CK_SOURCE_RECON, báo cáo nêu cảnh báo.
    base = _inputs()
    recon = dict(base.source_recon)
    recon["tables"] = [
        *recon["tables"],
        {"dwh_table": "fact_trades", "status": "SOURCE_DELETED", "expected_rows": 24, "dwh_rows": 39,
         "difference": 15, "measure_check": "COMPARED", "source": {"scope_rows": 24}, "exclusions": {},
         "measures": {}, "reason": "SOURCE_ROWS_DELETED", "source_deleted_keys": 15},
    ]
    inputs = replace(base, source_recon=recon)
    assert checkpoint_exit_code(inputs) == 0
    text = build_checkpoint_p5(inputs)
    assert "SOURCE_DELETED" in text and "fact_trades" in text
    recon_fail = dict(recon, tables=[*recon["tables"][:-1], {**recon["tables"][-1], "status": "FAIL"}])
    assert checkpoint_exit_code(replace(base, source_recon=recon_fail)) == 12


def _recon_with(status: str) -> dict:
    recon = dict(_inputs().source_recon or {})
    recon["tables"] = [dict(recon["tables"][0], status=status)]
    return recon


@pytest.mark.parametrize(
    "overrides",
    [
        {"last_run": None},
        {"last_run": {"status": "FAILED", "steps": []}},
        {"source_recon": None},
        {"source_recon": {"tables": []}},
        {"source_recon": _recon_with("FAIL")},
        {"source_recon": _recon_with("DRIFT")},
        {"health": None},
        {"health": {"overall": "FAIL", "checks": [{"code": "H_LAST_SUCCESS_AGE", "severity": "FAIL"}]}},
        {"promotion": None},
        {"promotion": {"status": "NOT_READY", "checks": [{"code": "PC_TESTS", "status": "FAIL"}]}},
        {"hygiene": None},
        {"hygiene": None, "hygiene_error": "GitGuardViolation"},
        {"hygiene": HygieneResult(findings=(HygieneFinding("ops/x.py", 3, "SECRET"),), appended=(),
                                  ignored_ok=True)},
        {"hygiene": HygieneResult(findings=(), appended=(), ignored_ok=False)},
    ],
)
def test_checkpoint_exit_code_nonzero_when_any_condition_fails(overrides: dict) -> None:
    inputs = replace(_inputs(), **overrides)
    assert checkpoint_exit_code(inputs) == 12
    # Báo cáo vẫn được sinh và vẫn kết thúc bằng dòng Req 17.2.
    assert build_checkpoint_p5(inputs).rstrip("\n").splitlines()[-1] == REQ_17_2_LINE


# ---------------------------------------------------------------------------
# dwh-cleanup-start-fix Req 5.2, 5.4: spec Supabase đã hủy, PA5-20 được xác nhận giữ nguyên
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "inputs",
    [_inputs(), CheckpointInputs(generated_at="2027-01-01T07:00:00+00:00")],
    ids=["full", "empty"],
)
def test_checkpoint_supabase_cancelled(inputs: CheckpointInputs) -> None:
    text = build_checkpoint_p5(inputs)
    assert "ĐÃ HỦY" in text
    assert "Ảnh hưởng tới Phase 5" not in text


def test_checkpoint_pa5_20_confirmed() -> None:
    text = build_checkpoint_p5(_inputs())
    pa5_20 = dict(PA5_DECISIONS)["PA5-20"]
    assert "xác nhận giữ nguyên" in pa5_20
    line = next(ln for ln in text.splitlines() if "PA5-20" in ln and "DWH_GREATER" in ln)
    assert "xác nhận giữ nguyên" in line


def test_report_p5_has_no_supabase_impact() -> None:
    import dwh_ops.report_p5 as report_p5

    assert not hasattr(report_p5, "SUPABASE_IMPACT")
    assert "SUPABASE_IMPACT" not in report_p5.__all__
