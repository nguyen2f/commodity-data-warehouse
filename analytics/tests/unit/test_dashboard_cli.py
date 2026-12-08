"""Unit test cho lệnh ``dwh_analytics dashboard [--open]`` và tích hợp Phase 4 (dwh-html-dashboard).

Req 1.2, 11.1–11.5, 11.7, 13.2, 13.5, 14.4, 15.5.

- ``main(["dashboard"])`` với ``Deps`` giả: KPI_Results_File mẫu trong ``tmp_path``; ``open_target`` và
  ``open_read_only`` ném lỗi nếu bị gọi (lệnh không kết nối database); Dashboard_HTML ghi trong ``tmp_path``.
- Thiếu KPI_Results_File → mã thoát 3; writer ném ``OSError`` → mã thoát 1, console không có đường dẫn
  tuyệt đối; ``--open`` gọi ``open_file`` giả đúng một lần; ``run`` không gọi ``open_file``.
- ``REQUIRED_IGNORED``, ``LOCAL_ARTIFACTS``, ``PHASE4_COMMITTABLE`` và ``render_local_guide`` có Dashboard_HTML.

Không bao giờ mở trình duyệt (``open_file`` luôn là hàm giả). Mã thành viên, host và cổng dựng lúc chạy.
"""

from __future__ import annotations

import ipaddress
import json
import random
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from dwh_analytics import dashboard as dashboard_mod
from dwh_analytics import mockup, paths
from dwh_analytics.__main__ import RUN_STEPS, Deps, main
from dwh_analytics.dashboard_html import audit_html, extract_data_block
from dwh_analytics.guide import DASHBOARD_HTML, DASHBOARD_README, render_local_guide, summarize_kpis
from dwh_analytics.hygiene_p4 import REQUIRED_IGNORED
from dwh_analytics.local_dwh import LocalDwhDeps
from dwh_analytics.models import Endpoint
from dwh_analytics.report_p4 import EXIT_OK, EXIT_OTHER, EXIT_REFUSED, LOCAL_ARTIFACTS, PHASE4_COMMITTABLE
from dwh_analytics.view_manifest import load_view_manifest

FIXED_NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
DASHBOARD_REL = "analytics/local/dashboard/index.html"


def _token(n: int = 6) -> str:
    return uuid.uuid4().hex[:n].upper()


def _kpi_results() -> tuple[dict[str, Any], str]:
    member = "M" + _token()
    overview = [
        {
            "date_key": 20280817, "full_date": "2028-08-17", "year": 2028, "quarter": 3, "month": 8,
            "order_count": 3, "executed_order_count": 2, "order_qty": "10", "exec_qty": "5", "cancel_qty": "1",
            "trade_row_count": 2, "match_qty": "4", "order_to_trade_ratio": "1.500000",
        },
    ]
    share = [
        {"member_code": member, "member_name": "Thành viên " + member, "exec_qty": "5",
         "share_ratio": "1.000000", "rank_no": 1, "is_top10": True},
    ]
    doc = {
        "generated_at": FIXED_NOW.isoformat(),
        "anchor_date_key": 20280817,
        "views": {"v_powerbi_trading_overview": overview, "v_member_market_share": share},
    }
    return doc, member


def _dev_resolution(repo: Path) -> Any:
    """Env_Resolution ``dev`` giả với Env_Local_Root trong ``repo`` (Env_Guard giả không ghi marker)."""
    env = paths.environment
    return env.EnvResolution("dev", "dev", "DEV", None, None, env.roots_for("dev", repo))


class Harness:
    """``Deps`` giả: mọi đường dẫn trong ``tmp_path``; kết nối database bị cấm; ``open_file`` giả."""

    def __init__(self, tmp_path: Path, *, write_kpi: bool = True, writer_error: BaseException | None = None) -> None:
        self.tmp = tmp_path
        self.calls: list[str] = []
        self.out: list[str] = []
        self.opened: list[Path] = []
        self.writer_error = writer_error
        local = tmp_path / "analytics" / "local"
        self.kpi_path = local / "kpi_results.json"
        self.dashboard_dir = local / "dashboard"
        self.member = ""
        if write_kpi:
            doc, self.member = _kpi_results()
            self.kpi_path.parent.mkdir(parents=True, exist_ok=True)
            self.kpi_path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")

    def _forbidden(self, *_a: Any, **_kw: Any) -> Any:
        raise AssertionError("lệnh dashboard không được kết nối database")

    def side_labels(self, meanings: Any, source_mapping: Any, manifest: Any) -> tuple[str, str]:
        self.calls.append("side_labels")
        return mockup.COLUMN_SIDE_LABELS

    def write_dashboard(self, html: str, out_dir: Path) -> Path:
        self.calls.append("write_dashboard")
        assert Path(out_dir) == self.dashboard_dir
        if self.writer_error is not None:
            raise self.writer_error
        return dashboard_mod.write_dashboard(html, out_dir)

    def open_file(self, path: Path) -> bool:
        self.calls.append("open_file")
        self.opened.append(Path(path))
        return True

    def deps(self) -> Deps:
        local = self.tmp / "analytics" / "local"
        return Deps(
            repo_root=self.tmp,
            kpi_results_path=self.kpi_path,
            reconciliation_path=local / "reconciliation.json",
            mart_apply_path=local / "mart_apply.json",
            checkpoint_path=local / "checkpoint_report_p4.md",
            run_log_path=local / "run.log",
            mockup_dir=local / "mockup",
            local_guide_path=self.tmp / "docs" / "POWER_BI_GUIDE.md",
            snapshot_path=self.tmp / "missing_snapshot.json",
            confirmed_meanings_path=self.tmp / "missing_meanings.json",
            source_mapping_path=self.tmp / "missing_mapping.json",
            env_path=self.tmp / ".env",
            environ={},
            local=LocalDwhDeps(load_env=dict),
            open_target=self._forbidden,
            mart_apply=self._forbidden,
            open_read_only=self._forbidden,
            endpoint=self._forbidden,
            reconcile=self._forbidden,
            side_labels=self.side_labels,
            dashboard_dir=self.dashboard_dir,
            source_recon_path=self.tmp / "ops" / "local" / "source_reconciliation.json",
            write_dashboard=self.write_dashboard,
            open_file=self.open_file,
            now=lambda: FIXED_NOW,
            env_resolution=_dev_resolution(self.tmp),
            env_guard=lambda _res, _write, _read: paths.environment.GuardResult(refused=False),
        )

    def main(self, argv: list[str]) -> int:
        return main(argv, deps=self.deps(), out=self.out.append)

    @property
    def html_path(self) -> Path:
        return self.dashboard_dir / dashboard_mod.DASHBOARD_FILE_NAME


def test_dashboard_command_writes_html_in_tmp_without_database(tmp_path: Path) -> None:
    h = Harness(tmp_path)

    assert h.main(["dashboard"]) == EXIT_OK

    assert h.calls == ["side_labels", "write_dashboard"]
    assert h.opened == []
    html = h.html_path.read_text(encoding="utf-8")
    assert audit_html(html) == []
    data = json.loads(extract_data_block(html))
    assert data["kpi_generated_at"] == FIXED_NOW.isoformat()
    assert data["anchor_date_key"] == 20280817
    # Đường dẫn tương đối và kích thước được in; không in đường dẫn tuyệt đối.
    joined = "\n".join(h.out)
    assert f"Đã ghi Dashboard_HTML: {DASHBOARD_REL} ({len(html.encode('utf-8'))} byte)" in joined
    assert str(tmp_path) not in joined
    assert not any("Persistent_DWH vẫn chạy" in line for line in h.out)
    # Nhãn là tên cột → ghi run.log (không in console).
    log = (tmp_path / "analytics" / "local" / "run.log").read_text(encoding="utf-8")
    assert "nhãn dùng tên cột" in log


def test_dashboard_command_without_kpi_results_is_refused(tmp_path: Path) -> None:
    h = Harness(tmp_path, write_kpi=False)

    assert h.main(["dashboard"]) == EXIT_REFUSED

    assert "write_dashboard" not in h.calls
    assert not h.html_path.exists()
    joined = "\n".join(h.out)
    assert "THIẾU ĐẦU VÀO" in joined and "reconcile" in joined
    assert str(tmp_path) not in joined


def test_dashboard_command_writer_error_reports_class_name_only(tmp_path: Path) -> None:
    secret_path = str(tmp_path / ("x" + _token()) / "index.html")
    h = Harness(tmp_path, writer_error=OSError(f"cannot write {secret_path}"))

    assert h.main(["dashboard"]) == EXIT_OTHER

    joined = "\n".join(h.out)
    assert "OSError" in joined
    assert secret_path not in joined and str(tmp_path) not in joined


def test_dashboard_open_calls_open_file_exactly_once(tmp_path: Path) -> None:
    h = Harness(tmp_path)

    assert h.main(["dashboard", "--open"]) == EXIT_OK

    assert h.calls.count("open_file") == 1
    assert h.opened == [h.html_path]
    assert h.calls.index("write_dashboard") < h.calls.index("open_file")


def test_dashboard_open_failure_keeps_file_and_exit_zero(tmp_path: Path) -> None:
    h = Harness(tmp_path)

    def failing_open(_path: Path) -> bool:
        h.calls.append("open_file")
        raise OSError("no handler")

    d = h.deps()
    d.open_file = failing_open
    assert main(["dashboard", "--open"], deps=d, out=h.out.append) == EXIT_OK
    assert h.calls.count("open_file") == 1
    assert h.html_path.is_file()
    assert any("Không mở được Dashboard_HTML (OSError)" in line for line in h.out)


def test_open_flag_only_valid_for_dashboard_command(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    for argv in (["run", "--open"], ["mockup", "--open"]):
        assert h.main(argv) == 2
    assert h.calls == []


def test_run_has_dashboard_step_and_never_opens(tmp_path: Path) -> None:
    assert RUN_STEPS.index("dashboard") == RUN_STEPS.index("mockup") + 1
    assert RUN_STEPS.index("guide") == RUN_STEPS.index("dashboard") + 1
    # Kịch bản run đầy đủ được kiểm ở test_report_cli; ở đây chặn kết nối nên run dừng ở mart-apply
    # và không bước nào gọi open_file.
    h = Harness(tmp_path)
    h.main(["run"])
    assert "open_file" not in h.calls and h.opened == []


def test_phase4_lists_include_dashboard_html() -> None:
    assert DASHBOARD_REL in REQUIRED_IGNORED
    # 6 Local_Only_Artifact cho mỗi môi trường dev, stg, uat (dwh-env-config Req 11.2).
    assert len(REQUIRED_IGNORED) == 18
    assert ("Dashboard_HTML", DASHBOARD_REL) in LOCAL_ARTIFACTS
    assert "analytics/DASHBOARD.md" in PHASE4_COMMITTABLE
    assert DASHBOARD_HTML == DASHBOARD_REL and DASHBOARD_README == "analytics/DASHBOARD.md"


def test_local_guide_mentions_dashboard_html() -> None:
    vm = load_view_manifest()
    ep = Endpoint(
        host=str(ipaddress.IPv4Address((127 << 24) | random.randint(1, 254))),
        port=random.randint(1024, 65535),
        dbname="db_" + _token().lower(),
        user="usr_" + _token().lower(),
    )
    for summary in (summarize_kpis(_kpi_results()[0]), summarize_kpis({"views": {}})):
        text = render_local_guide(ep, summary, vm)
        assert "## 4. Dashboard HTML cục bộ" in text
        section = text.split("## 4. Dashboard HTML cục bộ", 1)[1].split("\n## ", 1)[0]
        assert DASHBOARD_REL in section
        assert "dashboard --open" in section
        assert "analytics/DASHBOARD.md" in section
        assert "Không có dữ liệu." not in section


@pytest.mark.parametrize("argv", [["dashboard"], ["dashboard", "--open"]])
def test_dashboard_command_does_not_touch_real_outputs(tmp_path: Path, argv: list[str]) -> None:
    from dwh_analytics import paths

    real = paths.DASHBOARD_PATH
    before = real.stat().st_mtime_ns if real.exists() else None
    h = Harness(tmp_path)
    assert h.main(argv) == EXIT_OK
    assert (real.stat().st_mtime_ns if real.exists() else None) == before
