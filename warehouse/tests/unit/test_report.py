"""Unit test cho ``report.render_checkpoint`` (Req 24.3, 24.4, 24.5, 24.6).

Chỉ dùng ``RunResult`` tổng hợp và ``tmp_path``; không khởi chạy Embedded_PG, không ghi vào
``warehouse/local/``.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from dwh_warehouse import report
from dwh_warehouse.mapping import OpenQuestion, PaStatus
from dwh_warehouse.models import CheckResult
from dwh_warehouse.report import (
    EXPECTED_PA_CODES,
    FINAL_LINE,
    RunResult,
    build_report,
    exit_code,
    overall_status,
    render_checkpoint,
    write_reports,
)

# ---------------------------------------------------------------------------
# Dữ liệu tổng hợp
# ---------------------------------------------------------------------------


def _passed_checks() -> tuple[CheckResult, ...]:
    return tuple(
        CheckResult(check_id=cid, status="PASSED", expected=None, observed=None)
        for cid in report.CHECK_IDS
        if cid not in (report.GUARD_CHECK_ID, report.UNEXPECTED_CHECK_ID)
    )


def _run(checks: tuple[CheckResult, ...]) -> RunResult:
    return RunResult(
        run_id="20260101T000000Z-test",
        started_at="2026-01-01T00:00:00Z",
        finished_at="2026-01-01T00:01:00Z",
        checks=checks,
        row_counts={"dwh.dim_date": 3653, "dwh.dim_time": 86400},
    )


def _replace(checks: tuple[CheckResult, ...], *replacements: CheckResult) -> tuple[CheckResult, ...]:
    """Thay check cùng ``check_id``; check chưa có thì thêm vào cuối."""
    by_id = {c.check_id: c for c in replacements}
    present = {c.check_id for c in checks}
    return tuple(by_id.get(c.check_id, c) for c in checks) + tuple(
        c for c in replacements if c.check_id not in present
    )


def _failed_checks() -> tuple[CheckResult, ...]:
    return _replace(
        _passed_checks(),
        CheckResult(
            check_id="V07_ROW_COUNTS",
            status="FAILED",
            expected={"dwh.dim_date": 3653},
            observed={"dwh.dim_date": 3652},
            details=({"table": "dwh.dim_date", "expected": 3653, "observed": 3652},),
        ),
        CheckResult(check_id="V10_DIM_TIME_CONTENT", status="SKIPPED", expected=86400, observed=None),
    )


QUESTIONS = (
    OpenQuestion(code="Q-P2-01", text="Câu hỏi một", status="ANSWERED", answer="Trả lời một"),
    OpenQuestion(code="Q-P2-02", text="Câu hỏi hai", status="ANSWERED", answer="Trả lời hai"),
    OpenQuestion(code="Q-P2-03", text="Câu hỏi ba", status="ANSWERED", answer="Trả lời ba"),
    OpenQuestion(code="Q-P2-04", text="Câu hỏi bốn", status="ANSWERED", answer="Trả lời bốn"),
    OpenQuestion(code="Q-P2-05", text="Câu hỏi năm", status="OPEN", answer=None),
    OpenQuestion(code="Q-P2-06", text="Câu hỏi sáu", status="OPEN", answer="   "),
)

PA = tuple(
    PaStatus(code=code, status="CONFIRMED", answer=f"Đồng ý {code}", text=f"Giả định {code}")
    for code in EXPECTED_PA_CODES
)


def _sections(text: str) -> dict[str, str]:
    """``{"1": nội dung mục 1, ...}`` theo tiêu đề ``## <số>. ...``."""
    parts = re.split(r"(?m)^## (\d+)\. ", text)
    return {parts[i]: parts[i + 1] for i in range(1, len(parts) - 1, 2)}


def _render(checks: tuple[CheckResult, ...], **kwargs) -> str:
    return render_checkpoint(build_report(_run(checks)), PA, QUESTIONS, **kwargs)


# ---------------------------------------------------------------------------
# Câu dừng chờ nghiệm thu (Req 24.5, 24.6)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("checks", [_passed_checks(), _failed_checks()], ids=["passed", "failed"])
def test_ends_with_stop_and_self_commit_line(checks: tuple[CheckResult, ...]) -> None:
    text = _render(checks)
    assert text.endswith(FINAL_LINE + "\n")
    assert text.rstrip("\n").splitlines()[-1] == FINAL_LINE
    assert text.count(FINAL_LINE) == 1
    assert "Phase 2 dừng tại đây. Chờ Data_Engineer nghiệm thu trước khi bắt đầu Phase 3." in FINAL_LINE
    assert FINAL_LINE.endswith("Data_Engineer tự quyết định commit và push.")


def test_sections_1_to_17_present_in_order() -> None:
    text = _render(_passed_checks())
    numbers = [int(n) for n in re.findall(r"(?m)^## (\d+)\. ", text)]
    assert numbers == list(range(1, 18))


# ---------------------------------------------------------------------------
# PA và câu hỏi Phase 2 (Req 24.3)
# ---------------------------------------------------------------------------


def test_answered_and_open_questions_in_separate_lists() -> None:
    sections = _sections(_render(_passed_checks()))
    answered, pending = sections["15"], sections["16"]
    assert answered.startswith("Câu hỏi Phase 2 đã trả lời")
    assert pending.startswith("Câu hỏi còn mở")
    for i in range(1, 5):
        code = f"Q-P2-0{i}"
        assert code in answered and code not in pending
        assert f"Trả lời {['một', 'hai', 'ba', 'bốn'][i - 1]}" in answered
    for code in ("Q-P2-05", "Q-P2-06"):
        assert code in pending and code not in answered
    # Câu hỏi không xuất hiện ở mục khác.
    others = "".join(v for k, v in sections.items() if k not in ("15", "16"))
    assert "Q-P2-" not in others


def test_no_questions_renders_empty_tables() -> None:
    text = render_checkpoint(build_report(_run(_passed_checks())), PA, ())
    sections = _sections(text)
    assert "Q-P2-" not in sections["15"] and "Q-P2-" not in sections["16"]
    assert "| — | — | — |" in sections["16"]


def test_pa_codes_listed_with_answers() -> None:
    sec = _sections(_render(_passed_checks()))["14"]
    for code in EXPECTED_PA_CODES:
        assert re.search(rf"\| {code} \| Giả định {code} \| CONFIRMED \| Đồng ý {code} \|", sec)
    assert "Thiếu trong Source_Mapping_File" not in sec


def test_missing_pa_codes_are_reported() -> None:
    text = render_checkpoint(build_report(_run(_passed_checks())), PA[:12], QUESTIONS)
    sec = _sections(text)["14"]
    assert "Thiếu trong Source_Mapping_File: PA-13, PA-14" in sec


# ---------------------------------------------------------------------------
# Trạng thái đạt / chưa đạt (Req 24.4)
# ---------------------------------------------------------------------------


def test_passed_report_has_no_failed_checks() -> None:
    r = build_report(_run(_passed_checks()))
    assert overall_status(r) == "PASSED" and exit_code(r) == 0
    text = render_checkpoint(r, PA, QUESTIONS)
    assert "- Trạng thái tổng: **ĐẠT** (PASSED)" in text
    assert "- Exit code: 0" in text
    assert "Không có. Mọi kiểm tra đạt." in _sections(text)["1"]


def test_failed_report_lists_failed_checks_with_expected_and_observed() -> None:
    r = build_report(_run(_failed_checks()))
    assert overall_status(r) == "FAILED" and exit_code(r) == 5
    text = render_checkpoint(r, PA, QUESTIONS)
    assert "- Trạng thái tổng: **CHƯA ĐẠT** (FAILED)" in text
    assert "- Exit code: 5" in text
    sec1 = _sections(text)["1"]
    assert "| Check | Trạng thái | Giá trị mong đợi | Giá trị quan sát |" in sec1
    assert '| `V07_ROW_COUNTS` | CHƯA ĐẠT | {"dwh.dim_date": 3653} | {"dwh.dim_date": 3652} |' in sec1
    assert "| `V10_DIM_TIME_CONTENT` | BỎ QUA | 86400 | — |" in sec1
    assert "Chi tiết `V07_ROW_COUNTS` (1 mục):" in sec1
    # Check đạt không nằm trong danh sách không đạt.
    assert "`V05_SCHEMA_MANIFEST`" not in sec1
    assert text.endswith(FINAL_LINE + "\n")


def test_failed_details_are_truncated() -> None:
    details = tuple({"i": i} for i in range(25))
    checks = _replace(_passed_checks(), CheckResult("V06_CONVENTIONS", "FAILED", 0, 25, details))
    sec1 = _sections(_render(checks))["1"]
    assert '- `{"i": 19}`' in sec1 and '- `{"i": 20}`' not in sec1
    assert "còn 5 mục trong Verification_Report" in sec1


@pytest.mark.parametrize(
    ("failed_ids", "expected"),
    [
        (("H01_SECRET_IP_HOST", "V07_ROW_COUNTS", "S02_MIGRATION_LINT", "G01_GUARD", "V01_EMBEDDED_PG_START"), 6),
        (("H01_SECRET_IP_HOST", "V07_ROW_COUNTS", "S02_MIGRATION_LINT", "G01_GUARD"), 3),
        (("H01_SECRET_IP_HOST", "V07_ROW_COUNTS", "V18_APPENDS"), 2),
        (("H05_GIT_TRACKED_STATUS", "V13_REAPPLY_IDEMPOTENT"), 5),
        (("H04_CHECK_IGNORE",), 4),
        (("X01_UNEXPECTED_ERROR",), 1),
        (("X01_UNEXPECTED_ERROR", "H02_SOURCE_REFERENCES"), 4),
    ],
)
def test_exit_code_priority(failed_ids: tuple[str, ...], expected: int) -> None:
    checks = _passed_checks() + (CheckResult(report.UNEXPECTED_CHECK_ID, "PASSED", None, None),)
    checks = _replace(checks, *(CheckResult(cid, "FAILED", None, None) for cid in failed_ids))
    r = build_report(_run(checks))
    assert exit_code(r) == expected
    assert f"- Exit code: {expected}" in render_checkpoint(r, PA, QUESTIONS)


def test_info_counts_as_passed() -> None:
    checks = _replace(_passed_checks(), CheckResult("H05_GIT_TRACKED_STATUS", "INFO", None, 3))
    r = build_report(_run(checks))
    assert overall_status(r) == "PASSED" and exit_code(r) == 0


# ---------------------------------------------------------------------------
# Che giá trị nhạy cảm
# ---------------------------------------------------------------------------


def test_masks_values_and_uris() -> None:
    scheme = "postgresql"
    secret = "s3cr3t-value"
    uri = f"{scheme}://u@h/db"
    checks = _replace(_passed_checks(), CheckResult("V04_APPLY_FIRST", "FAILED", "ok", f"{secret} {uri}"))
    text = _render(checks, mask_values=[secret])
    assert secret not in text
    assert f"{scheme}://" not in text
    assert "***" in text and "<uri>" in text
    assert text.endswith(FINAL_LINE + "\n")


# ---------------------------------------------------------------------------
# write_reports chỉ ghi trong Local_Work_Dir (dùng tmp_path)
# ---------------------------------------------------------------------------


def test_write_reports_into_tmp_local_dir(tmp_path: Path) -> None:
    local = tmp_path / "local"
    r = build_report(_run(_failed_checks()))
    jpath, cpath = write_reports(r, PA, QUESTIONS, local_dir=local)
    assert jpath.parent == local and cpath.parent == local
    assert cpath.read_text(encoding="utf-8") == render_checkpoint(r, PA, QUESTIONS)
    assert '"status": "FAILED"' in jpath.read_text(encoding="utf-8")
    assert sorted(p.name for p in local.iterdir()) == sorted([jpath.name, cpath.name])


@pytest.mark.parametrize("which", ["json_path", "checkpoint_path"])
def test_write_reports_refuses_target_outside_local_dir(tmp_path: Path, which: str) -> None:
    local = tmp_path / "local"
    outside = tmp_path / "outside" / "report.out"
    r = build_report(_run(_passed_checks()))
    with pytest.raises(ValueError):
        write_reports(r, PA, QUESTIONS, local_dir=local, **{which: outside})
    assert not local.exists()
    assert not outside.parent.exists()
