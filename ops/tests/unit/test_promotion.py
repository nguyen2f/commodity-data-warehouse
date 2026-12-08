"""Unit test cho Promotion_Check (Req 12.1, 12.3, 12.4, 12.5).

Mọi đầu vào là giả hoặc file trong ``tmp_path``; ``PromotionDeps`` không có trường target/connect nên
không mở kết nối database nào. Chỉ ``check_checklist`` đọc file thật ``ops/PROMOTION_CHECKLIST.md``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from dwh_ops import promotion as pm
from dwh_ops.exit_codes import EXIT_NOT_READY, EXIT_OK
from dwh_ops.paths import PROMOTION_CHECKLIST_PATH

FP = "f" * 64
NOW = datetime(2026, 3, 10, 12, 0, 0, tzinfo=timezone.utc)


def _marker(fp: str = FP, **overrides: int | None) -> dict:
    suites = []
    for phase in pm.REQUIRED_SUITES:
        code = overrides.get(phase, 0)
        suites.append({"phase": phase, "exit_code": code, "timed_out": False, "duration_s": 1.0})
    return {"fingerprint": fp, "suites": suites}


# ---------------------------------------------------------------------------
# check_tests
# ---------------------------------------------------------------------------


def test_check_tests_pass() -> None:
    assert pm.check_tests(_marker(), FP).passed


def test_check_tests_marker_missing() -> None:
    c = pm.check_tests(None, FP)
    assert c.status == "FAIL" and c.reason.startswith("MARKER_MISSING")


def test_check_tests_fingerprint_mismatch() -> None:
    c = pm.check_tests(_marker(fp="0" * 64), FP)
    assert c.status == "FAIL" and c.reason.startswith("FINGERPRINT_MISMATCH")


def test_check_tests_nonzero_exit() -> None:
    c = pm.check_tests(_marker(phase3=1), FP)
    assert c.status == "FAIL" and "phase3" in c.reason and c.reason.startswith("SUITE_FAILED")


def test_check_tests_suite_missing() -> None:
    marker = _marker()
    marker["suites"] = marker["suites"][:3]
    c = pm.check_tests(marker, FP)
    assert c.status == "FAIL" and c.reason.startswith("SUITE_MISSING")


def test_check_tests_timeout() -> None:
    marker = _marker()
    marker["suites"][0]["timed_out"] = True
    assert not pm.check_tests(marker, FP).passed


# ---------------------------------------------------------------------------
# check_migrations
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Finding:
    code: str


def _no_lint(name: str, sql: str) -> list:
    return []


def _no_view_lint(name, sql, vm, tables) -> list:
    return []


VM = SimpleNamespace(migration="007_views.sql")
FILES = [(f"{n:03d}_m.sql" if n != 7 else "007_views.sql", "SELECT 1;") for n in range(1, 8)]


def test_check_migrations_pass() -> None:
    c = pm.check_migrations(FILES, _no_lint, _no_view_lint, VM, frozenset())
    assert c.passed, c.reason


def test_check_migrations_missing_number() -> None:
    files = [f for f in FILES if not f[0].startswith("003")]
    c = pm.check_migrations(files, _no_lint, _no_view_lint, VM, frozenset())
    assert c.status == "FAIL" and c.reason.startswith("NOT_CONSECUTIVE")


def test_check_migrations_lint_finding() -> None:
    lint = lambda name, sql: [_Finding("FORBIDDEN_DROP")] if name.startswith("002") else []  # noqa: E731
    c = pm.check_migrations(FILES, lint, _no_view_lint, VM, frozenset())
    assert c.status == "FAIL" and "FORBIDDEN_DROP" in c.reason


def test_check_migrations_view_lint_finding() -> None:
    vlint = lambda *a: [_Finding("VIEW_COLUMN_ORDER")]  # noqa: E731
    c = pm.check_migrations(FILES, _no_lint, vlint, VM, frozenset())
    assert c.status == "FAIL" and "VIEW_COLUMN_ORDER" in c.reason


def test_check_migrations_set_violation() -> None:
    c = pm.check_migrations(FILES, _no_lint, _no_view_lint, VM, frozenset(), violations=[_Finding("BAD_ENCODING")])
    assert c.status == "FAIL" and c.reason.startswith("MIGRATION_SET_INVALID")


# ---------------------------------------------------------------------------
# check_evidence
# ---------------------------------------------------------------------------


def _run(status: str, finished: datetime) -> dict:
    return {"run_id": "r", "job": "daily_chain", "status": status, "started_at": finished.isoformat(),
            "finished_at": finished.isoformat(), "steps": []}


SRC_OK = {
    "tables": [{"dwh_table": "fact_orders", "status": "PASS"}],
    "internal_checks": [{"code": "IC_SUMMARY_ORDERS", "ok": True}],
}
P4_OK = {"views": [{"view": "v_daily", "status": "MATCHED"}]}


def _evidence(history=None, src=SRC_OK, p4=P4_OK, max_age=7.0) -> dict[str, pm.PromotionCheck]:
    history = [_run("SUCCEEDED", NOW - timedelta(days=1))] if history is None else history
    return {c.code: c for c in pm.check_evidence(history, src, p4, NOW, max_age)}


def test_check_evidence_all_pass() -> None:
    checks = _evidence()
    assert all(c.passed for c in checks.values()), checks


def test_check_evidence_too_old() -> None:
    c = _evidence(history=[_run("SUCCEEDED", NOW - timedelta(days=8))])["PC_CHAIN_EVIDENCE"]
    assert c.status == "FAIL" and c.reason.startswith("EVIDENCE_TOO_OLD")


def test_check_evidence_no_succeeded_run() -> None:
    c = _evidence(history=[_run("FAILED", NOW)])["PC_CHAIN_EVIDENCE"]
    assert c.status == "FAIL" and c.reason.startswith("NO_SUCCEEDED_RUN")


def test_check_evidence_table_not_pass() -> None:
    src = {"tables": [{"dwh_table": "fact_trades", "status": "FAIL"}], "internal_checks": []}
    c = _evidence(src=src)["PC_SOURCE_RECON"]
    assert c.status == "FAIL" and "TABLE_NOT_PASS" in c.reason


def test_check_evidence_source_deleted_is_accepted_as_warning() -> None:
    # PA5-20: SOURCE_DELETED là cảnh báo không chặn PC_SOURCE_RECON.
    src = {
        "tables": [{"dwh_table": "fact_orders", "status": "PASS"}, {"dwh_table": "fact_trades", "status": "SOURCE_DELETED"}],
        "internal_checks": [{"code": "IC_SUMMARY_ORDERS", "ok": True}],
    }
    c = _evidence(src=src)["PC_SOURCE_RECON"]
    assert c.status == "PASS" and "SOURCE_DELETED" in c.reason and "fact_trades" in c.reason
    src_bad = {**src, "internal_checks": [{"code": "IC_SUMMARY_TRADES", "ok": False}]}
    assert _evidence(src=src_bad)["PC_SOURCE_RECON"].status == "FAIL"


def test_check_evidence_internal_check_failed() -> None:
    src = {"tables": [{"dwh_table": "x", "status": "PASS"}], "internal_checks": [{"code": "IC_MEMBER_CURRENT", "ok": False}]}
    c = _evidence(src=src)["PC_SOURCE_RECON"]
    assert c.status == "FAIL" and "IC_MEMBER_CURRENT" in c.reason


def test_check_evidence_view_mismatched() -> None:
    c = _evidence(p4={"views": [{"view": "v_daily", "status": "MISMATCHED"}]})["PC_ANALYTICS_RECON"]
    assert c.status == "FAIL" and c.reason.startswith("VIEW_NOT_MATCHED")


def test_check_evidence_missing_files() -> None:
    checks = _evidence(src=None, p4=None)
    assert checks["PC_SOURCE_RECON"].reason.startswith("FILE_MISSING")
    assert checks["PC_ANALYTICS_RECON"].reason.startswith("FILE_MISSING")


# ---------------------------------------------------------------------------
# check_checklist
# ---------------------------------------------------------------------------


def test_check_checklist_real_file_passes() -> None:
    text = Path(PROMOTION_CHECKLIST_PATH).read_text(encoding="utf-8")
    c = pm.check_checklist(text)
    assert c.passed, c.reason


def test_check_checklist_missing_heading() -> None:
    text = Path(PROMOTION_CHECKLIST_PATH).read_text(encoding="utf-8")
    broken = "\n".join(line for line in text.splitlines() if "Rollback" not in line)
    c = pm.check_checklist(broken)
    assert c.status == "FAIL" and "Rollback" in c.reason


def test_check_checklist_file_missing() -> None:
    assert pm.check_checklist(None).reason == "FILE_MISSING"


# ---------------------------------------------------------------------------
# run_promotion_check
# ---------------------------------------------------------------------------


def _clean_hygiene() -> dict:
    p23 = lambda: SimpleNamespace(errors=())  # noqa: E731
    p45 = lambda: SimpleNamespace(findings=(), clean=True)  # noqa: E731
    return {"PC_HYGIENE_P2": p23, "PC_HYGIENE_P3": p23, "PC_HYGIENE_P4": p45, "PC_HYGIENE_P5": p45}


def _write(path: Path, payload: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _deps(tmp_path: Path, *, hygiene=None, marker=None) -> pm.PromotionDeps:
    local = tmp_path / "local"
    _write(local / "test_results.json", marker if marker is not None else _marker())
    hist = local / "run_history.jsonl"
    hist.write_text(json.dumps(_run("SUCCEEDED", NOW - timedelta(hours=2))) + "\n", encoding="utf-8")
    _write(local / "source_reconciliation.json", SRC_OK)
    _write(local / "reconciliation.json", P4_OK)
    return pm.PromotionDeps(
        repo_root=tmp_path,
        marker_path=local / "test_results.json",
        history_path=hist,
        source_recon_path=local / "source_reconciliation.json",
        p4_recon_path=local / "reconciliation.json",
        checklist_path=Path(PROMOTION_CHECKLIST_PATH),
        thresholds_path=tmp_path / "missing_thresholds.json",
        output_path=local / "promotion_check.json",
        environment_check=lambda: pm.PromotionCheck("PC_ENVIRONMENT", "PASS", "ok"),
        current_fingerprint=lambda: FP,
        migration_check=lambda: pm.PromotionCheck("PC_MIGRATIONS", "PASS", "ok"),
        hygiene_runners=hygiene if hygiene is not None else _clean_hygiene(),
        now=lambda: NOW,
        log=lambda _t: None,
    )


def test_deps_have_no_database_fields() -> None:
    names = set(pm.PromotionDeps.__dataclass_fields__)
    assert not {n for n in names if "target" in n or "connect" in n}


def test_run_promotion_check_ready(tmp_path: Path) -> None:
    deps = _deps(tmp_path)
    assert pm.run_promotion_check(deps) == EXIT_OK
    out = json.loads(deps.output_path.read_text(encoding="utf-8"))
    assert out["status"] == "READY"
    assert [c["code"] for c in out["checks"]] == list(pm.CHECK_CODES)
    assert all(c["status"] == "PASS" for c in out["checks"])


@pytest.mark.parametrize("bad", ["hygiene", "marker"])
def test_run_promotion_check_not_ready(tmp_path: Path, bad: str) -> None:
    if bad == "hygiene":
        hyg = _clean_hygiene()
        hyg["PC_HYGIENE_P5"] = lambda: SimpleNamespace(findings=(SimpleNamespace(kind="LOCAL_PATH"),), clean=False)
        deps = _deps(tmp_path, hygiene=hyg)
        failing = "PC_HYGIENE_P5"
    else:
        deps = _deps(tmp_path, marker=_marker(fp="0" * 64))
        failing = "PC_TESTS"
    assert pm.run_promotion_check(deps) == EXIT_NOT_READY
    out = json.loads(deps.output_path.read_text(encoding="utf-8"))
    assert out["status"] == "NOT_READY"
    statuses = {c["code"]: c["status"] for c in out["checks"]}
    assert statuses[failing] == "FAIL"
    assert [c for c, s in statuses.items() if s == "FAIL"] == [failing]


def test_run_promotion_check_hygiene_error_is_fail(tmp_path: Path) -> None:
    hyg = _clean_hygiene()

    def boom():
        raise pm.SnapshotMissing("SNAPSHOT_MISSING")

    hyg["PC_HYGIENE_P2"] = boom
    deps = _deps(tmp_path, hygiene=hyg)
    assert pm.run_promotion_check(deps) == EXIT_NOT_READY
    out = json.loads(deps.output_path.read_text(encoding="utf-8"))
    p2 = next(c for c in out["checks"] if c["code"] == "PC_HYGIENE_P2")
    assert p2["status"] == "FAIL" and p2["reason"] == "ERROR SnapshotMissing"


# ---------------------------------------------------------------------------
# hygiene_check trên HygieneResult thật của Phase 2 (D19: ENV_VAR_REFERENCE là INFO)
# ---------------------------------------------------------------------------


def _p2_result(*findings: tuple[str, int, str, str]):
    from dwh_ops.reuse import reused  # noqa: PLC0415

    reused()  # thêm warehouse/ vào sys.path
    from dwh_warehouse.hygiene import CHECK_IDS, HygieneResult  # noqa: PLC0415
    from dwh_warehouse.models import HygieneFinding  # noqa: PLC0415

    items = tuple(HygieneFinding(file=f, line=ln, kind=k, severity=s) for f, ln, k, s in findings)
    steps = {cid: () for cid in CHECK_IDS}
    steps[CHECK_IDS[0]] = items
    return HygieneResult(steps=steps, files_scanned={cid: 0 for cid in CHECK_IDS})


def test_hygiene_check_p2_info_does_not_block() -> None:
    res = _p2_result(
        ("docker-compose.yml", 11, "ENV_VAR_REFERENCE", "INFO"),
        ("docker-compose.yml", 25, "ENV_VAR_REFERENCE", "INFO"),
    )
    assert res.passed
    assert pm.hygiene_check("PC_HYGIENE_P2", res).passed


def test_hygiene_check_p2_error_blocks() -> None:
    res = _p2_result(
        ("docker-compose.yml", 11, "ENV_VAR_REFERENCE", "INFO"),
        ("docker-compose.yml", 12, "PASSWORD_ASSIGNMENT", "ERROR"),
    )
    c = pm.hygiene_check("PC_HYGIENE_P2", res)
    assert c.status == "FAIL" and "PASSWORD_ASSIGNMENT" in c.reason and "ENV_VAR_REFERENCE" not in c.reason
