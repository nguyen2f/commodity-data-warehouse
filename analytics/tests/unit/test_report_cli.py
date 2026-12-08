"""Unit test cho Checkpoint_Report_P4 và CLI ``python -B -m dwh_analytics`` (Req 2.3, 15.1, 15.2, 15.3).

- ``build_checkpoint_p4``: báo cáo chứa mọi mục của Req 15.1 (kết quả ``mart-apply`` với file áp dụng
  và số dòng trước/sau, khác biệt manifest, đối soát từng view, KPI tóm tắt, Dropped_KPI, quan sát
  PA4-08, hygiene, Phase4_Committable_File), từng Dropped_KPI của Req 2.3, và dòng cuối ``FINAL_LINE``.
- ``exit_code``: 0 khi và chỉ khi mọi view ``MATCHED`` và hygiene sạch (kiểm vét cạn trên tổ hợp nhỏ).
- ``main(["run"], deps=...)`` với ``Deps`` giả: các bước chạy đúng thứ tự ``RUN_STEPS``; dừng ở bước
  lỗi với mã thoát đúng (2 lint, 3 từ chối, 4 mart-apply, 6 DWH không lên, 1 lỗi không mong đợi);
  ``MISMATCHED`` (5) và hygiene có finding (7) vẫn chạy tới ``report``.
- ``--help`` chạy được (trong tiến trình và qua ``python -B -m dwh_analytics``).
- Console, ``run.log``, KPI_Results_File, Reconciliation_File và Checkpoint_Report_P4 không chứa URI,
  mật khẩu, host hay cổng (Local_Power_BI_Guide chứa giá trị kết nối cục bộ theo thiết kế nên không xét).

Mọi file ghi vào ``tmp_path``; không kết nối database nào; host, cổng, mật khẩu và URI dựng lúc chạy.
"""

from __future__ import annotations

import itertools
import os
import random
import re
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from dwh_analytics import dashboard as dashboard_mod
from dwh_analytics import mockup, paths
from dwh_analytics.__main__ import COMMANDS, RUN_STEPS, Deps, main
from dwh_analytics.local_dwh import DwhStartFailed, LocalDwhDeps, mart_apply_to_dict
from dwh_analytics.models import Endpoint, HygieneFinding, HygieneResult, MartApplyResult, ReconcileResult, ViewDiff
from dwh_analytics.reconcile import ReconcileRefused, reconciliation_document
from dwh_analytics.report_p4 import (
    DROPPED_KPIS,
    EXIT_DWH_UNAVAILABLE,
    EXIT_HYGIENE,
    EXIT_LINT,
    EXIT_MART_APPLY,
    EXIT_MISMATCHED,
    EXIT_OK,
    EXIT_OTHER,
    EXIT_REFUSED,
    FINAL_LINE,
    PHASE4_COMMITTABLE,
    build_checkpoint_p4,
    exit_code,
    report_summary,
)
from dwh_analytics.view_manifest import load_view_manifest

from ..conftest import FakeConnection

ANALYTICS_DIR = Path(__file__).resolve().parents[2]
VIEW_NAMES: tuple[str, ...] = load_view_manifest(paths.VIEW_MANIFEST_PATH).names
FIXED_NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
_IPV4 = re.compile(r"(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?![\d.])")
_STEP_START = re.compile(r"bước (\S+): bắt đầu")


# ---------------------------------------------------------------------------
# Giá trị dựng lúc chạy
# ---------------------------------------------------------------------------


def _loopback_host() -> str:
    return ".".join(str(n) for n in (127, 0, 0, 1))


def _private_host() -> str:
    return ".".join(str(n) for n in (10, random.randint(1, 254), random.randint(1, 254), random.randint(1, 254)))


def _port() -> int:
    return random.randint(20000, 65000)


def _uri(user: str, password: str, host: str, port: int) -> str:
    return "postgresql" + ":" + "//" + f"{user}:{password}@{host}:{port}/db"


def _token(n: int = 6) -> str:
    return uuid.uuid4().hex[:n].upper()


def _dwh_host_var() -> str:
    return "_".join(("DWH", "DB", "HOST"))


def _assert_clean(text: str, *, host: str, port: int, password: str | None = None) -> None:
    """Văn bản không chứa URI, IP literal, host, cổng hay mật khẩu."""
    assert ":" + "//" not in text
    assert host not in text
    assert not _IPV4.search(text)
    assert not re.search(rf"(?<!\d){port}(?!\d)", text)
    if password is not None:
        assert password not in text


# ---------------------------------------------------------------------------
# Dữ liệu mẫu
# ---------------------------------------------------------------------------


def _diffs(mismatched_view: str | None = None) -> tuple[ViewDiff, ...]:
    return tuple(
        ViewDiff(view=v, view_rows=2, ref_rows=2, missing=0, extra=0, mismatched=1 if v == mismatched_view else 0)
        for v in VIEW_NAMES
    )


def _mart_result(status: str = "SUCCEEDED") -> MartApplyResult:
    counts = {"dwh.fact_orders": 3, "dwh.fact_trades": 2}
    return MartApplyResult(
        status=status,
        files=tuple((f"00{i}_file.sql", "APPLIED") for i in range(1, 8)),
        schema_diff=(),
        view_diff=(),
        counts_before=dict(counts),
        counts_after=dict(counts),
    )


def _clean_hygiene() -> HygieneResult:
    return HygieneResult(findings=(), appended=(), ignored_ok=True)


def _dirty_hygiene() -> HygieneResult:
    return HygieneResult(
        findings=(HygieneFinding(file="analytics/powerbi/measures.dax", line=3, kind="HOST_LITERAL"),),
        appended=(),
        ignored_ok=True,
    )


def _kpi_results(member_code: str, group_code: str) -> dict[str, Any]:
    overview = [
        {
            "date_key": 20280817, "full_date": "2028-08-17", "year": 2028, "quarter": 3, "month": 8,
            "order_count": 3, "executed_order_count": 2, "order_qty": "10", "exec_qty": "5", "cancel_qty": "1",
            "trade_row_count": 2, "match_qty": "4", "order_to_trade_ratio": "1.500000",
        },
        {
            "date_key": -1, "full_date": None, "year": None, "quarter": None, "month": None,
            "order_count": 1, "executed_order_count": 0, "order_qty": "2", "exec_qty": "0", "cancel_qty": "0",
            "trade_row_count": 0, "match_qty": "0", "order_to_trade_ratio": None,
        },
    ]
    share = [
        {"member_code": member_code, "member_name": "Thành viên " + member_code, "exec_qty": "5",
         "share_ratio": "1.000000", "rank_no": 1, "is_top10": True},
    ]
    groups = [
        {"date_key": 20280817, "commodity_group_code": group_code, "order_count": 2, "executed_order_count": 1,
         "exec_qty": "3"},
        {"date_key": 20280817, "commodity_group_code": None, "order_count": 2, "executed_order_count": 1,
         "exec_qty": "2"},
    ]
    views: dict[str, Any] = {v: [] for v in VIEW_NAMES}
    views.update(
        {
            "v_calendar": [{"date_key": -1}, {"date_key": 20280817}],
            "v_powerbi_trading_overview": overview,
            "v_member_market_share": share,
            "v_commodity_group_activity": groups,
        }
    )
    return {"generated_at": FIXED_NOW.isoformat(), "anchor_date_key": 20280817, "views": views}


# ---------------------------------------------------------------------------
# Checkpoint_Report_P4 (Req 2.3, 15.1, 15.2)
# ---------------------------------------------------------------------------


def _report(hygiene: HygieneResult | None = None) -> tuple[str, str, str]:
    member, group = "M" + _token(), "G" + _token()
    mart_doc = mart_apply_to_dict(_mart_result(), error=None, generated_at=FIXED_NOW.isoformat())
    recon = reconciliation_document(ReconcileResult(anchor_date_key=20280817, diffs=_diffs()), FIXED_NOW.isoformat())
    text = build_checkpoint_p4(
        mart_doc,
        recon,
        report_summary(_kpi_results(member, group)),
        _clean_hygiene() if hygiene is None else hygiene,
        generated_at=FIXED_NOW.isoformat(),
    )
    return text, member, group


def test_report_contains_every_section_of_req_15_1() -> None:
    text, member, group = _report()

    # Kết quả mart-apply: file áp dụng, số dòng trước/sau.
    assert "Kết quả mart-apply" in text
    assert "SUCCEEDED" in text
    for i in range(1, 8):
        assert f"00{i}_file.sql" in text
    assert "| dwh.fact_orders | 3 | 3 | có |" in text
    assert "Số bảng đổi số dòng: 0." in text
    # View_Manifest diff (và Schema_Manifest).
    assert "Khác biệt Schema_Manifest và View_Manifest" in text
    # Đối soát từng view.
    for view in VIEW_NAMES:
        assert re.search(rf"\| mart\.{view} \| 2 \| 2 \| 0 \| 0 \| 0 \| MATCHED \|", text), view
    assert f"{len(VIEW_NAMES)}/{len(VIEW_NAMES)} view MATCHED" in text
    # KPI tóm tắt.
    assert "2028-08-17 (date_key 20280817)" in text  # Anchor_Date
    assert "| Tổng khối lượng khớp | Trade_Basis | 4 |" in text
    assert "| Số lệnh | Order_Basis | 4 |" in text
    assert "| Số lệnh khớp | Order_Basis | 2 |" in text
    assert "| Order_To_Trade_Ratio (toàn kỳ) | Order_Basis | 2.000000 |" in text
    assert "Top 10 thành viên" in text and member in text and "100.0000 %" in text
    assert "Phân bổ nhóm hàng hóa" in text and group in text and "(chưa phân loại)" in text
    # Cơ sở PA4-01 và quan sát PA4-08 (exec_qty 5 − match_qty 4 = 1).
    assert "PA4-01" in text
    assert "Quan sát PA4-08" in text
    assert "| Chênh lệch (Order_Basis − Trade_Basis) | — | 1 |" in text
    # Dropped_KPI, hygiene, Phase4_Committable_File.
    assert "## 8. Dropped_KPI" in text
    assert "Vệ sinh công bố" in text and "SẠCH" in text and "Không có finding." in text
    assert "Phase4_Committable_File" in text
    for item in PHASE4_COMMITTABLE:
        assert item in text, item


def test_report_lists_each_dropped_kpi_with_evidence() -> None:
    text, _, _ = _report()
    for d in DROPPED_KPIS:
        assert d.item in text
        assert " ".join(d.evidence.split()) in text
        assert d.status in text
    # Req 2.3: VND/USD, cơ cấu giá trị theo nhóm hàng hóa, phân loại thành viên, chỉ số theo ngày giao dịch.
    joined = " ".join(f"{d.item} {d.evidence}" for d in DROPPED_KPIS)
    for needle in ("VND", "USD", "PA-05", "nhóm hàng hóa", "member_type", "is_trading_day"):
        assert needle in joined, needle


def test_report_ends_with_final_line_and_has_no_connection_values() -> None:
    text, _, _ = _report()
    assert text.endswith(FINAL_LINE + "\n")
    assert text.rstrip("\n").splitlines()[-1] == FINAL_LINE
    assert FINAL_LINE == "Phase 4 dừng tại đây. Data_Engineer tự quyết định commit, push và dựng file Power BI."
    assert ":" + "//" not in text
    assert not _IPV4.search(text)


def test_report_renders_hygiene_findings_without_values() -> None:
    text, _, _ = _report(_dirty_hygiene())
    assert "CÓ FINDING" in text
    assert "analytics/powerbi/measures.dax:3:HOST_LITERAL" in text
    assert "| Mã thoát | 7 (chưa đạt) |" in text


def test_report_without_inputs_still_ends_with_final_line() -> None:
    text = build_checkpoint_p4(None, None, None, None)
    assert text.rstrip("\n").splitlines()[-1] == FINAL_LINE
    assert "chưa chạy `mart-apply`" in text


# ---------------------------------------------------------------------------
# exit_code (Req 15.3)
# ---------------------------------------------------------------------------


def test_exit_code_zero_only_when_all_matched_and_hygiene_clean() -> None:
    hygiene_options: list[HygieneResult | None] = [
        None,
        _clean_hygiene(),
        _dirty_hygiene(),
        HygieneResult(findings=(), appended=(), ignored_ok=False),
    ]
    view_options: list[tuple[ViewDiff, ...]] = [(), _diffs(), _diffs(VIEW_NAMES[0]), _diffs(VIEW_NAMES[-1])]
    for diffs, hyg, as_doc in itertools.product(view_options, hygiene_options, (False, True)):
        result = ReconcileResult(anchor_date_key=None, diffs=diffs)
        recon: Any = reconciliation_document(result, FIXED_NOW.isoformat()) if as_doc else result
        matched = bool(diffs) and all(d.status == "MATCHED" for d in diffs)
        clean = hyg is not None and hyg.clean
        code = exit_code(recon, hyg)
        assert (code == EXIT_OK) == (matched and clean)
        if not matched:
            assert code == EXIT_MISMATCHED
        elif not clean:
            assert code == EXIT_HYGIENE


def test_exit_code_rejects_inconsistent_reconciliation_documents() -> None:
    doc = reconciliation_document(ReconcileResult(anchor_date_key=None, diffs=_diffs()), FIXED_NOW.isoformat())
    assert exit_code(doc, _clean_hygiene()) == EXIT_OK
    assert exit_code({**doc, "status": "MISMATCHED"}, _clean_hygiene()) == EXIT_MISMATCHED
    assert exit_code({"views": "x"}, _clean_hygiene()) == EXIT_MISMATCHED
    assert exit_code(None, _clean_hygiene()) == EXIT_MISMATCHED


# ---------------------------------------------------------------------------
# CLI với Deps giả
# ---------------------------------------------------------------------------


def _dev_resolution(repo: Path) -> Any:
    """Env_Resolution ``dev`` giả với Env_Local_Root trong ``repo`` (Env_Guard giả không ghi marker)."""
    env = paths.environment
    return env.EnvResolution("dev", "dev", "DEV", None, None, env.roots_for("dev", repo))


class Harness:
    """``Deps`` giả ghi vào ``tmp_path``; ghi lại thứ tự gọi các hàm bước."""

    def __init__(self, tmp_path: Path, **overrides: Any) -> None:
        self.tmp = tmp_path
        self.calls: list[str] = []
        self.out: list[str] = []
        self.hygiene_kwargs: list[dict[str, Any]] = []
        self.host = _loopback_host()
        self.port = _port()
        self.password = uuid.uuid4().hex
        self.env: dict[str, str] = {}
        self.mart = _mart_result()
        self.diffs = _diffs()
        self.hygiene = _clean_hygiene()
        self.open_target_error: BaseException | None = None
        self.mart_apply_error: BaseException | None = None
        self.reconcile_error: BaseException | None = None
        for k, v in overrides.items():
            setattr(self, k, v)
        local = tmp_path / "analytics" / "local"
        self.paths = {
            "kpi": local / "kpi_results.json",
            "recon": local / "reconciliation.json",
            "mart": local / "mart_apply.json",
            "checkpoint": local / "checkpoint_report_p4.md",
            "log": local / "run.log",
            "mockup": local / "mockup",
            "dashboard": local / "dashboard",
            "source_recon": tmp_path / "ops" / "local" / "source_reconciliation.json",
            "guide": tmp_path / "docs" / "POWER_BI_GUIDE.md",
        }
        self.opened: list[Path] = []

    # --- fake ---

    def _record(self, name: str) -> None:
        self.calls.append(name)

    def open_target(self, local: LocalDwhDeps) -> Any:
        self._record("open_target")
        if self.open_target_error is not None:
            raise self.open_target_error
        return object()

    def mart_apply(self, target: Any, local: LocalDwhDeps) -> MartApplyResult:
        self._record("mart_apply")
        if self.mart_apply_error is not None:
            raise self.mart_apply_error
        return self.mart

    def open_read_only(self, target: Any, secrets: Any = ()) -> FakeConnection:
        self._record("open_read_only")
        return FakeConnection()

    def endpoint(self, conn: Any) -> Endpoint:
        self._record("endpoint")
        return Endpoint(host=self.host, port=self.port, dbname="dwh" + _token().lower(), user="u" + _token().lower())

    def reconcile(self, conn: Any, vm: Any, *, write: bool = True, **_kw: Any) -> ReconcileResult:
        self._record("reconcile")
        assert write is False
        if self.reconcile_error is not None:
            raise self.reconcile_error
        return ReconcileResult(anchor_date_key=None, diffs=self.diffs, view_rows={v: [] for v in vm.names})

    def run_hygiene(
        self,
        repo_root: Path,
        snapshot: Any,
        env_path: Path | None = None,
        git_runner: Any = None,
        *,
        apply_append: bool = True,
        reused: Any = None,
        environ: Any = None,
    ) -> HygieneResult:
        self._record("run_hygiene")
        self.hygiene_kwargs.append({"apply_append": apply_append, "reused": reused, "environ": environ})
        assert Path(repo_root) == self.tmp
        return self.hygiene

    def side_labels(self, meanings: Any, source_mapping: Any, manifest: Any) -> tuple[str, str]:
        self._record("side_labels")
        assert meanings is None and source_mapping is None  # không đọc file local thật
        return mockup.COLUMN_SIDE_LABELS

    def write_mockup(self, html: str, out_dir: Path) -> Path:
        self._record("write_mockup")
        return mockup.write_mockup(html, out_dir)

    def write_dashboard(self, html: str, out_dir: Path) -> Path:
        self._record("write_dashboard")
        assert Path(out_dir) == self.paths["dashboard"]
        return dashboard_mod.write_dashboard(html, out_dir)

    def open_file(self, path: Path) -> bool:
        """Hàm mở giả: không bao giờ mở trình duyệt."""
        self._record("open_file")
        self.opened.append(Path(path))
        return True

    def deps(self) -> Deps:
        p = self.paths
        env = self.env
        password = self.password
        return Deps(
            repo_root=self.tmp,
            kpi_results_path=p["kpi"],
            reconciliation_path=p["recon"],
            mart_apply_path=p["mart"],
            checkpoint_path=p["checkpoint"],
            run_log_path=p["log"],
            mockup_dir=p["mockup"],
            local_guide_path=p["guide"],
            snapshot_path=self.tmp / "missing_snapshot.json",
            confirmed_meanings_path=self.tmp / "missing_meanings.json",
            source_mapping_path=self.tmp / "missing_mapping.json",
            env_path=self.tmp / ".env",
            environ={},
            local=LocalDwhDeps(load_env=lambda: dict(env), secrets=(password,)),
            open_target=self.open_target,
            mart_apply=self.mart_apply,
            open_read_only=self.open_read_only,
            endpoint=self.endpoint,
            reconcile=self.reconcile,
            run_hygiene=self.run_hygiene,
            load_snapshot=lambda _p: None,
            side_labels=self.side_labels,
            write_mockup=self.write_mockup,
            dashboard_dir=p["dashboard"],
            source_recon_path=p["source_recon"],
            write_dashboard=self.write_dashboard,
            open_file=self.open_file,
            now=lambda: FIXED_NOW,
            env_resolution=_dev_resolution(self.tmp),
            env_guard=lambda _res, _write, _read: paths.environment.GuardResult(refused=False),
        )

    def main(self, argv: list[str], deps: Deps | None = None) -> int:
        return main(argv, deps=deps or self.deps(), out=self.out.append)

    # --- kết quả ---

    def log_text(self) -> str:
        return self.paths["log"].read_text(encoding="utf-8")

    def started_steps(self) -> list[str]:
        return _STEP_START.findall(self.log_text())

    def assert_outputs_clean(self) -> None:
        texts = ["\n".join(self.out), self.log_text()]
        for key in ("kpi", "recon", "checkpoint", "mart"):
            if self.paths[key].is_file():
                texts.append(self.paths[key].read_text(encoding="utf-8"))
        for text in texts:
            _assert_clean(text, host=self.host, port=self.port, password=self.password)


_REAL_LOCAL_OUTPUTS = (
    paths.KPI_RESULTS_PATH,
    paths.RECONCILIATION_PATH,
    paths.MART_APPLY_PATH,
    paths.CHECKPOINT_P4_PATH,
    paths.RUN_LOG_PATH,
    paths.MOCKUP_PATH,
    paths.DASHBOARD_PATH,
    paths.LOCAL_GUIDE_PATH,
)


def _stat_real_outputs() -> list[tuple[bool, int | None]]:
    out = []
    for p in _REAL_LOCAL_OUTPUTS:
        out.append((p.exists(), p.stat().st_mtime_ns if p.exists() else None))
    return out


def test_run_executes_steps_in_order_and_writes_only_in_tmp(tmp_path: Path) -> None:
    before = _stat_real_outputs()
    h = Harness(tmp_path)

    code = h.main(["run"])

    assert code == EXIT_OK
    assert h.started_steps() == list(RUN_STEPS)
    assert h.calls == [
        "open_target",
        "mart_apply",
        "open_read_only",
        "reconcile",
        "side_labels",
        "write_mockup",
        "side_labels",
        "write_dashboard",
        "open_read_only",
        "endpoint",
        "run_hygiene",
    ]
    assert list(RUN_STEPS) == [
        "lint", "mart-apply", "reconcile", "mockup", "dashboard", "guide", "hygiene", "report",
    ]
    # run không bao giờ mở Dashboard_HTML (Req 11.5).
    assert "open_file" not in h.calls and h.opened == []
    assert (h.paths["dashboard"] / dashboard_mod.DASHBOARD_FILE_NAME).is_file()
    # Bước hygiene append; report dùng lại kết quả, không quét lại.
    assert [k["apply_append"] for k in h.hygiene_kwargs] == [True]
    assert h.hygiene_kwargs[0]["reused"] is not None and h.hygiene_kwargs[0]["environ"] == {}
    assert h.out[0] == "ENVIRONMENT DEV (branch dev)"
    assert h.out[1].startswith("LINT PASSED")
    for key in ("kpi", "recon", "checkpoint", "log", "guide"):
        assert h.paths[key].is_file(), key
    assert (h.paths["mockup"] / mockup.MOCKUP_FILE_NAME).is_file()
    report = h.paths["checkpoint"].read_text(encoding="utf-8")
    assert report.rstrip("\n").splitlines()[-1] == FINAL_LINE
    assert "| Mã thoát | 0 (đạt) |" in report
    h.assert_outputs_clean()
    assert _stat_real_outputs() == before


def test_report_command_rescans_hygiene_without_append(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    assert h.main(["run"]) == EXIT_OK
    h.calls.clear()
    h.hygiene_kwargs.clear()

    assert h.main(["report"]) == EXIT_OK

    assert h.calls == ["run_hygiene"]
    assert [k["apply_append"] for k in h.hygiene_kwargs] == [False]
    assert h.started_steps() == ["report"]


def test_report_command_without_local_files_is_refused(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    assert h.main(["report"]) == EXIT_REFUSED
    assert not h.paths["checkpoint"].exists()
    assert any("THIẾU ĐẦU VÀO" in line for line in h.out)


def _expect_stop(h: Harness, code: int, last_step: str, calls: list[str]) -> None:
    assert h.main(["run"]) == code
    steps = list(RUN_STEPS)
    assert h.started_steps() == steps[: steps.index(last_step) + 1]
    assert h.calls == calls
    assert not h.paths["checkpoint"].exists()
    assert any(f"run: dừng tại bước {last_step} (mã thoát {code})" in line for line in h.out)
    h.assert_outputs_clean()


def test_run_stops_at_lint_failure(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    d = h.deps()
    d.view_migration_name = "999_missing_" + _token().lower() + ".sql"
    assert h.main(["run"], deps=d) == EXIT_LINT
    assert h.started_steps() == ["lint"]
    assert h.calls == []
    assert any("LINT FAILED" in line for line in h.out)
    assert not h.paths["checkpoint"].exists()


def test_run_refuses_external_target_before_connecting(tmp_path: Path) -> None:
    h = Harness(tmp_path, env={_dwh_host_var(): _private_host()})
    external = h.env[_dwh_host_var()]
    _expect_stop(h, EXIT_REFUSED, "mart-apply", [])
    assert any("EXTERNAL_TARGET_REFUSED" in line for line in h.out)
    assert external not in "\n".join(h.out) + h.log_text()


def test_run_stops_when_persistent_dwh_unavailable(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    h.open_target_error = DwhStartFailed("START_FAILED", f"cannot reach {h.host}:{h.port}")
    _expect_stop(h, EXIT_DWH_UNAVAILABLE, "mart-apply", ["open_target"])
    assert any("data dir giữ nguyên" in line for line in h.out)


def test_run_stops_when_mart_apply_failed(tmp_path: Path) -> None:
    h = Harness(tmp_path, mart=_mart_result("FAILED"))
    _expect_stop(h, EXIT_MART_APPLY, "mart-apply", ["open_target", "mart_apply"])


def test_run_stops_when_mart_not_applied(tmp_path: Path) -> None:
    h = Harness(tmp_path, reconcile_error=ReconcileRefused("MART_NOT_APPLIED", "mart"))
    _expect_stop(h, EXIT_REFUSED, "reconcile", ["open_target", "mart_apply", "open_read_only", "reconcile"])
    assert any("MART_NOT_APPLIED" in line for line in h.out)


def test_run_unexpected_error_hides_uri_password_and_host(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    h.host = _private_host()
    h.mart_apply_error = RuntimeError("boom " + _uri("u" + _token(), h.password, h.host, h.port))
    _expect_stop(h, EXIT_OTHER, "mart-apply", ["open_target", "mart_apply"])
    assert any("RuntimeError" in line for line in h.out)


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"diffs": _diffs(VIEW_NAMES[1])}, EXIT_MISMATCHED),
        ({"hygiene": _dirty_hygiene()}, EXIT_HYGIENE),
    ],
    ids=["mismatched", "hygiene-finding"],
)
def test_run_continues_to_report_on_mismatch_or_hygiene_finding(
    tmp_path: Path, overrides: dict[str, Any], expected: int
) -> None:
    h = Harness(tmp_path, **overrides)

    assert h.main(["run"]) == expected

    assert h.started_steps() == list(RUN_STEPS)
    assert h.calls[-1] == "run_hygiene"
    report = h.paths["checkpoint"].read_text(encoding="utf-8")
    assert report.rstrip("\n").splitlines()[-1] == FINAL_LINE
    assert f"| Mã thoát | {expected} (chưa đạt) |" in report
    # reconcile (5) và hygiene (7) không dừng chuỗi; chỉ bước cuối report trả mã thoát khác 0.
    stops = [line for line in h.out if "run: dừng tại bước" in line]
    assert stops == [f"run: dừng tại bước report (mã thoát {expected})"]
    h.assert_outputs_clean()


# ---------------------------------------------------------------------------
# --help
# ---------------------------------------------------------------------------


def test_help_in_process(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--help"]) == 0
    text = capsys.readouterr().out
    for command in COMMANDS:
        assert command in text


def test_help_via_module_entry_point() -> None:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("PG", "DWH_"))}
    env.update({"PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8"})
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "dwh_analytics", "--help"],
        cwd=ANALYTICS_DIR,
        env=env,
        capture_output=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    out = proc.stdout.decode("utf-8", errors="replace")
    for command in COMMANDS:
        assert command in out
    assert ":" + "//" not in out
