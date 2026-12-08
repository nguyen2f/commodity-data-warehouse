"""Unit test cho Pipeline và CLI với ``Deps`` giả (task 12.2).

Mọi phụ thuộc bên ngoài là bản giả của ``conftest``: ``FakeConnection`` (DWH_Target, kết quả theo
kịch bản), ``FakeTarget``, ``FakeSourceReader`` (không kết nối CCP_DB), ``FakeClock``,
``FakeGitRunner``. Đầu vào Extract_Plan (Phase1_Snapshot, Source_Mapping_File, ``analysis.json``),
Schema_Manifest và Confirmed_Meanings_File là dữ liệu tổng hợp với tên giả ``syn_*``; không đọc
Env_File, ``etl/local/`` hay file Local_Only nào của Git_Repo. ``run.log`` và Extract_Plan ghi vào
``tmp_path``. Mật khẩu/host giả được ghép lúc chạy.

**Validates: Requirements 6.3, 6.4, 14.5, 15.2, 16.1, 16.2, 16.3**

dwh-etl-update-capture (task 5.5): chế độ ``CAPTURE`` qua Pipeline, Change_Watermark ghi cùng
transaction với watermark chính, backfill/Job_Run ``FAILED`` không ghi, ``--lookback-days``.
Tên Change_Column giả được ghép lúc chạy từ một token cập nhật của Phase 1.

**Validates: dwh-etl-update-capture Requirements 3.1, 3.2, 6.4, 6.5, 6.6, 7.5**
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from etl_pipeline import __main__ as cli
from etl_pipeline.capture import DEFAULT_LOOKBACK_DAYS, CapturePolicy
from etl_pipeline.models import DwhDbConfig
from etl_pipeline.pipeline import (
    DIM_ORDER,
    FAILURE_INPUT,
    FAILURE_LOAD,
    FAILURE_SOURCE,
    JOB_NAME_BACKFILL,
    JOB_NAME_RUN,
    LOAD_ORDER,
    Deps,
    PipelineInputError,
    ResolvedConfig,
    policy_label,
    run_pipeline,
    run_pipeline_detailed,
    side_codes_from_meanings,
)
from etl_pipeline.transform.rows import build_row_mappings
from tests.conftest import (
    ETL_DIR,
    FakeClock,
    FakeConnection,
    FakeGitRunner,
    FakeSourceReader,
    FakeTarget,
)

# ---------------------------------------------------------------------------
# Dữ liệu tổng hợp (tên giả, không phải tên nguồn thật)
# ---------------------------------------------------------------------------

SYN_SCHEMA = "syn_schema"
KEY_COL = "syn_key"
WM_COL = "syn_wm"
SIDE_COL = "syn_side"
LOAD_START = "2024-01-01"

# Bảng DWH -> (bảng nguồn giả, cột khóa DWH)
TARGETS: dict[str, tuple[str, str]] = {
    "dim_commodity": ("syn_t1", "commodity_code"),
    "dim_contract": ("syn_t2", "contract_code"),
    "dim_member": ("syn_t3", "member_code"),
    "dim_account": ("syn_t4", "account_no"),
    "fact_orders": ("syn_t5", "order_id"),
    "fact_order_events": ("syn_t6", "source_event_id"),
    "fact_trades": ("syn_t7", "trade_id"),
}
SOURCE_ORDER = [TARGETS[t][0] for t in LOAD_ORDER if t in TARGETS]

TEXT_TYPE = "character varying(30)"
TS_TYPE = "timestamp without time zone"

# Mã Mua/Bán giả (ghép lúc chạy để không thành literal mã nguồn).
BUY_CODE = "X" + "1"
SELL_CODE = "X" + "2"

# Secret/host giả, ghép lúc chạy.
SECRET = "".join(["sy", "n-", "s3c", "r3t", "-v4l"])
HOST = ".".join(["dwh", "syn", "example", "test"])


def _make_env_repo(root: Path, branch: str = "dev") -> None:
    """Git_Repo tạm cho Env_Guard: ``.git/HEAD`` trỏ ``branch`` và bản sao Environment_Map_File."""
    git_dir = root / ".git"
    git_dir.mkdir(parents=True, exist_ok=True)
    (git_dir / "HEAD").write_text(f"ref: refs/heads/{branch}\n", encoding="utf-8")
    config_dir = root / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    real_map = Path(cli.REPO_ROOT) / "config" / "environments.json"
    (config_dir / "environments.json").write_text(real_map.read_text(encoding="utf-8"), encoding="utf-8")


def _source_mapping() -> dict[str, Any]:
    columns: list[dict[str, Any]] = []
    for dwh_table, (src, key_dwh) in TARGETS.items():
        role = "NATURAL_KEY" if dwh_table.startswith("dim_") else "SOURCE_KEY"
        columns.append(
            {
                "dwh_table": dwh_table,
                "dwh_column": key_dwh,
                "classification": "SOURCE_COLUMN",
                "role": role,
                "source": {"table": src, "column": KEY_COL},
            }
        )
        if dwh_table.startswith("dim_"):
            columns.append(
                {
                    "dwh_table": dwh_table,
                    "dwh_column": "source_last_change",
                    "classification": "SOURCE_COLUMN",
                    "source": {"table": src, "column": WM_COL},
                }
            )
    columns.append(
        {
            "dwh_table": "fact_trades",
            "dwh_column": "side_code",
            "classification": "SOURCE_COLUMN",
            "source": {"table": TARGETS["fact_trades"][0], "column": SIDE_COL},
        }
    )
    return {"load_start_date": LOAD_START, "columns": columns}


def _snapshot() -> dict[str, Any]:
    tables: dict[str, Any] = {}
    for _dwh, (src, _key) in TARGETS.items():
        attrs = [
            {"name": KEY_COL, "attnum": 1, "type_sql": TEXT_TYPE},
            {"name": WM_COL, "attnum": 2, "type_sql": TS_TYPE},
        ]
        if src == TARGETS["fact_trades"][0]:
            attrs.append({"name": SIDE_COL, "attnum": 3, "type_sql": TEXT_TYPE})
        tables[src] = {"schema": SYN_SCHEMA, "name": src, "attributes": attrs}
    return {"core_tables": tables}


def _analysis() -> dict[str, Any]:
    return {"watermarks": [{"table": src, "primary": WM_COL} for src, _k in TARGETS.values()]}


def _manifest() -> dict[str, Any]:
    tables = []
    for dwh_table, (_src, key_dwh) in TARGETS.items():
        cols = [{"name": key_dwh, "type": TEXT_TYPE}]
        if dwh_table.startswith("dim_"):
            cols.append({"name": "source_last_change", "type": TS_TYPE})
        if dwh_table == "fact_trades":
            cols.append({"name": "side_code", "type": TEXT_TYPE})
        tables.append({"schema": "dwh", "name": dwh_table, "columns": cols})
    return {"tables": tables}


def _meanings() -> dict[str, Any]:
    key = f"{TARGETS['fact_trades'][0]}.{SIDE_COL}"
    return {"columns": {key: {"meaning": f"{BUY_CODE} - Mua; {SELL_CODE} - Bán"}}}


def _commodity_rows() -> list[dict[str, Any]]:
    return [
        {KEY_COL: "C-01", WM_COL: datetime(2025, 1, 2, 8, 0, 0)},
        {KEY_COL: "C-02", WM_COL: datetime(2025, 1, 3, 9, 30, 0)},
    ]


# ---------------------------------------------------------------------------
# Kịch bản DWH_Target giả
# ---------------------------------------------------------------------------

JOB_ID = 7


def _dwh_results(*, calendar_rows: int = 10) -> Callable[[str, Any], Any]:
    """Kết quả theo kịch bản cho các câu lệnh Pipeline chạy trên DWH_Target."""

    def results(sql: str, params: Any) -> Any:
        if sql.startswith("SELECT count(*) FROM"):
            return [(calendar_rows,)] if ('"dim_date"' in sql or '"dim_time"' in sql) else [(0,)]
        if "RETURNING job_id" in sql:
            return [(JOB_ID,)]
        if sql.startswith("UPDATE") and '"etl_job_log"' in sql:
            return [(1,)]  # finish_job: đúng một dòng RUNNING được cập nhật
        if sql.startswith("SELECT status FROM"):
            return [("RUNNING",)]
        if sql.startswith("WITH up AS"):
            return [(1, 0)]
        return None

    return results


class Harness:
    """Gom các bản giả của một lần chạy để test kiểm tra."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        rows_by_table: dict[str, list[dict[str, Any]]] | None = None,
        reader_errors: dict[str, Any] | None = None,
        open_error: Any = None,
        calendar_rows: int = 10,
        before_commit: Callable[[str, Any], None] | None = None,
        config: ResolvedConfig | None = None,
        use_real_target_factory: bool = False,
    ) -> None:
        self.local_dir = tmp_path / "local"
        _make_env_repo(tmp_path)  # Env_Guard của CLI cần .git/HEAD và Environment_Map_File tạm
        self.reader = FakeSourceReader(
            rows_by_table if rows_by_table is not None else {TARGETS["dim_commodity"][0]: _commodity_rows()},
            errors_by_table=reader_errors,
            open_error=open_error,
        )
        self.target = FakeTarget(lambda: FakeConnection(_dwh_results(calendar_rows=calendar_rows)))
        self.git = FakeGitRunner()
        self.factory_calls = 0
        self.reader_calls = 0
        self.committed_tables: list[str] = []
        self._before_commit = before_commit

        def target_factory(ccp: Any, dwh: Any) -> FakeTarget:
            self.factory_calls += 1
            return self.target

        def prepare_target(t: FakeTarget) -> Any:
            t.start()
            status = SimpleNamespace(
                kind="EMBEDDED", running=True, server_version="16.2", server_version_num=160002, data_dir=None
            )
            return SimpleNamespace(conn=t.connect(), status=status, apply_result=None)

        def reader_factory(ccp: Any, **kwargs: Any) -> FakeSourceReader:
            self.reader_calls += 1
            return self.reader

        def hook(table: str, conn: Any) -> None:
            self.committed_tables.append(table)
            if self._before_commit is not None:
                self._before_commit(table, conn)

        self.deps = Deps(
            repo_root=tmp_path,
            env_path=tmp_path / ".env",  # không tồn tại; cấu hình truyền thẳng qua ``config``
            environ={},
            config=config
            or ResolvedConfig(
                ccp=SimpleNamespace(ccp=SimpleNamespace(host="ccp." + HOST, port=5432)),
                dwh=None,
                mask_values=(SECRET, HOST),
            ),
            target_factory=None if use_real_target_factory else target_factory,
            prepare_target=prepare_target,
            source_reader_factory=reader_factory,
            load_plan_inputs=lambda: (_snapshot(), _source_mapping(), _analysis()),
            load_manifest=_manifest,
            load_meanings=_meanings,
            clock=FakeClock(),
            extract_plan_path=self.local_dir / "extract_plan.json",
            local_dir=self.local_dir,
            run_log_path=self.local_dir / "run.log",
            git_runner=self.git,
            before_commit=hook,
        )

    @property
    def conn(self) -> FakeConnection:
        assert len(self.target.connections) == 1
        return self.target.connections[0]

    def statements(self, needle: str) -> list[tuple[str, Any]]:
        return [(s, p) for s, p in self.conn.executed_with_params if needle in s]

    def watermark_writes(self) -> list[tuple[str, Any]]:
        return self.statements('INSERT INTO "etl"."etl_watermark"')

    def finish_updates(self) -> list[tuple[str, Any]]:
        return [(s, p) for s, p in self.statements('"etl_job_log"') if s.startswith("UPDATE")]


# ---------------------------------------------------------------------------
# Thứ tự nạp, lịch DWH (Req 16.1, 16.2, 16.3)
# ---------------------------------------------------------------------------


def test_watermark_run_loads_tables_in_dependency_order(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    run = run_pipeline_detailed(deps=h.deps)

    assert run.succeeded, run.result.error_message
    assert run.result.job_id == JOB_ID
    assert run.tables_loaded == list(LOAD_ORDER)
    assert h.committed_tables == list(LOAD_ORDER)
    assert h.reader.fetched_tables == SOURCE_ORDER
    # Transaction có câu upsert (dim_commodity) kết thúc bằng commit.
    groups = h.conn.transactions()
    assert all(o == "commit" for stmts, o in groups if any(s.startswith("WITH up AS") for s in stmts))
    job_inserts = h.statements("RETURNING job_id")
    assert len(job_inserts) == 1 and job_inserts[0][1]["job_name"] == JOB_NAME_RUN
    # Hai dòng dim_commodity được trích xuất; side codes đọc từ Confirmed_Meanings_File giả.
    assert run.result.rows_extracted == 2


def test_run_pipeline_returns_job_result_summary(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    result = run_pipeline(deps=h.deps)

    assert result.status == "SUCCEEDED"
    assert result.rows_extracted == 2
    assert result.rows_excluded == 0
    assert set(result.row_counts) >= {"dim_date", "dim_time", *LOAD_ORDER}
    assert result.dq_counts == {}


def test_calendar_tables_are_never_loaded(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    run = run_pipeline_detailed(deps=h.deps)

    assert run.succeeded
    assert "dim_date" not in run.tables_loaded and "dim_time" not in run.tables_loaded
    for statement in h.conn.executed:
        for cal in ('"dwh"."dim_date"', '"dwh"."dim_time"'):
            if cal in statement:
                assert statement.startswith("SELECT count(*)"), statement


def test_empty_calendar_fails_before_job_starts(tmp_path: Path) -> None:
    h = Harness(tmp_path, calendar_rows=1)
    run = run_pipeline_detailed(deps=h.deps)

    assert run.result.status == "FAILED"
    assert run.failure_kind == FAILURE_INPUT
    assert run.result.job_id is None
    assert h.statements("RETURNING job_id") == []
    assert h.reader_calls == 0
    assert h.target.all_closed


# ---------------------------------------------------------------------------
# Watermark (Req 6.3, 14.5)
# ---------------------------------------------------------------------------


def test_watermark_written_only_at_end_with_succeeded(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    run = run_pipeline_detailed(deps=h.deps)
    assert run.succeeded

    writes = h.watermark_writes()
    assert [p["table_name"] for _s, p in writes] == [TARGETS["dim_commodity"][0]]
    assert writes[0][1]["watermark_column"] == WM_COL
    assert writes[0][1]["wm_type"] == "TIMESTAMP"
    assert writes[0][1]["value"].startswith("2025-01-03")

    groups = h.conn.transactions()
    with_wm = [
        i
        for i, (stmts, _o) in enumerate(groups)
        if any('"etl_watermark"' in s and s.startswith("INSERT") for s in stmts)
    ]
    assert len(with_wm) == 1
    final_stmts, outcome = groups[with_wm[0]]
    assert outcome == "commit"
    finish = [s for s in final_stmts if s.startswith("UPDATE") and '"etl_job_log"' in s]
    assert len(finish) == 1
    assert final_stmts.index(finish[0]) > max(
        i for i, s in enumerate(final_stmts) if '"etl_watermark"' in s and s.startswith("INSERT")
    )
    # Transaction watermark nằm sau mọi transaction nạp bảng.
    load_groups = [i for i, (stmts, _o) in enumerate(groups) if any(s.startswith("WITH up AS") for s in stmts)]
    assert load_groups and max(load_groups) < with_wm[0]
    assert [p["status"] for _s, p in h.finish_updates()] == ["SUCCEEDED"]


def test_backfill_never_writes_watermark(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    run = run_pipeline_detailed(date(2025, 1, 1), date(2025, 1, 31), h.deps)

    assert run.succeeded, run.result.error_message
    assert run.mode == "BACKFILL"
    assert run.tables_loaded == list(LOAD_ORDER)
    assert h.watermark_writes() == []
    assert h.statements("RETURNING job_id")[0][1]["job_name"] == JOB_NAME_BACKFILL
    assert [p["status"] for _s, p in h.finish_updates()] == ["SUCCEEDED"]
    # Backfill truyền khoảng ngày, không truyền watermark đã lưu.
    assert all(c.watermark is None and c.date_range is not None for c in h.reader.fetch_calls)


def test_backfill_accepts_iso_strings(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    result = run_pipeline("2025-01-01", "2025-01-31", h.deps)
    assert result.status == "SUCCEEDED"
    assert h.watermark_writes() == []


# ---------------------------------------------------------------------------
# Lỗi giữa chừng (Req 14.5, 15.2)
# ---------------------------------------------------------------------------


def test_failure_mid_load_marks_failed_and_keeps_watermark(tmp_path: Path) -> None:
    def boom(table: str, conn: Any) -> None:
        if table == "fact_orders":
            raise RuntimeError("tiêm lỗi khi nạp")

    rows = {
        TARGETS["dim_commodity"][0]: _commodity_rows(),
        TARGETS["fact_orders"][0]: [{KEY_COL: "O-01", WM_COL: datetime(2025, 1, 4, 10, 0, 0)}],
    }
    h = Harness(tmp_path, rows_by_table=rows, before_commit=boom)
    run = run_pipeline_detailed(deps=h.deps)

    assert run.result.status == "FAILED"
    assert run.failure_kind == FAILURE_LOAD
    assert run.failed_table == "fact_orders"
    assert run.tables_loaded == list(DIM_ORDER)
    # dim_commodity đã đọc watermark mới nhưng Job_Run FAILED → không ghi watermark nào.
    assert h.watermark_writes() == []
    finish = h.finish_updates()
    assert [p["status"] for _s, p in finish] == ["FAILED"]
    assert "tiêm lỗi" in (finish[0][1]["error_message"] or "")
    # Transaction của bảng lỗi bị rollback; bảng sau không được nạp.
    groups = h.conn.transactions()
    assert any(o == "rollback" and any(s.startswith("WITH up AS") for s in stmts) for stmts, o in groups)
    assert h.committed_tables == [*DIM_ORDER, "fact_orders"]
    assert h.reader.fetched_tables == SOURCE_ORDER[:5]
    assert h.reader.closed and h.target.all_closed


def test_source_error_while_reading_table_fails_job(tmp_path: Path) -> None:
    h = Harness(tmp_path, reader_errors={TARGETS["dim_account"][0]: RuntimeError("đọc nguồn lỗi")})
    run = run_pipeline_detailed(deps=h.deps)

    assert run.result.status == "FAILED"
    assert run.failed_table == "dim_account"
    assert run.tables_loaded == list(DIM_ORDER[:3])
    assert h.watermark_writes() == []
    assert [p["status"] for _s, p in h.finish_updates()] == ["FAILED"]


# ---------------------------------------------------------------------------
# Khoảng ngày không hợp lệ (Req 6.4)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("start", "end"),
    [
        (date(2025, 2, 1), date(2025, 1, 1)),
        ("2025-02-01", "2025-01-31"),
        (date(2025, 1, 1), None),
        ("not-a-date", "2025-01-31"),
    ],
)
def test_invalid_range_fails_before_any_connection(tmp_path: Path, start: Any, end: Any) -> None:
    h = Harness(tmp_path)
    run = run_pipeline_detailed(start, end, h.deps)

    assert run.result.status == "FAILED"
    assert run.failure_kind == FAILURE_INPUT
    assert run.result.job_id is None
    assert h.factory_calls == 0 and h.target.connections == [] and h.reader_calls == 0


# ---------------------------------------------------------------------------
# Mã Mua/Bán từ Confirmed_Meanings_File
# ---------------------------------------------------------------------------


def test_side_codes_from_meanings() -> None:
    mappings = build_row_mappings(_source_mapping(), _manifest())
    assert side_codes_from_meanings(_meanings(), mappings) == (BUY_CODE, SELL_CODE)
    with pytest.raises(PipelineInputError):
        side_codes_from_meanings({"columns": {}}, mappings)


def test_missing_side_meaning_fails_as_input(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    h.deps.load_meanings = lambda: {"columns": {}}
    run = run_pipeline_detailed(deps=h.deps)
    assert run.result.status == "FAILED"
    assert run.failure_kind == FAILURE_INPUT
    assert h.factory_calls == 0


# ---------------------------------------------------------------------------
# CLI: exit code, đóng kết nối, che Secret, không dừng Embedded_PG bền
# ---------------------------------------------------------------------------


def test_cli_run_succeeds_and_leaves_persistent_target_running(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    out: list[str] = []
    code = cli.main(["run"], deps=h.deps, out=out.append)

    assert code == cli.EXIT_OK, out
    assert h.target.stop_calls == 0 and h.target.running
    assert any("dwh-stop" in line for line in out)
    assert h.target.all_closed and h.reader.closed
    # Pipeline không gọi lệnh git nào (git chỉ dùng cho hygiene với allow-list của Phase 1).
    assert h.git.calls == []
    assert (h.local_dir / "run.log").is_file()
    assert (h.local_dir / "extract_plan.json").is_file()


def test_cli_ccp_unavailable_exits_6_and_closes_connections(tmp_path: Path, reused: Any) -> None:
    h = Harness(tmp_path, open_error=reused.SourceUnavailable("UNREACHABLE"))
    out: list[str] = []
    code = cli.main(["run"], deps=h.deps, out=out.append)

    assert code == cli.EXIT_SOURCE_UNAVAILABLE
    assert h.reader.open_calls == 1 and h.reader.close_calls >= 1
    assert h.target.all_closed
    assert h.target.stop_calls == 0
    assert h.watermark_writes() == []
    assert [p["status"] for _s, p in h.finish_updates()] == ["FAILED"]
    again = Harness(tmp_path / "again", open_error=reused.SourceUnavailable("UNREACHABLE"))
    assert run_pipeline_detailed(deps=again.deps).failure_kind == FAILURE_SOURCE


def test_cli_same_endpoint_exits_3_without_connecting(tmp_path: Path) -> None:
    port = 5432
    cfg = ResolvedConfig(
        ccp=SimpleNamespace(ccp=SimpleNamespace(host=HOST, port=port)),
        dwh=DwhDbConfig(host=HOST, port=port, dbname="syn_dwh", user="syn_user", password=SECRET),
        mask_values=(SECRET, HOST),
    )
    h = Harness(tmp_path, config=cfg, use_real_target_factory=True)
    out: list[str] = []
    code = cli.main(["run"], deps=h.deps, out=out.append)

    assert code == cli.EXIT_GUARD
    assert h.target.connections == [] and h.reader_calls == 0
    assert all(SECRET not in line and HOST not in line for line in out)


@pytest.mark.parametrize(
    "argv",
    [
        ["backfill", "--start-date", "2025-02-01", "--end-date", "2025-01-01"],
        ["backfill", "--start-date", "2025-13-01", "--end-date", "2025-01-01"],
        ["backfill", "--start-date", "2025-01-01"],
    ],
)
def test_cli_bad_backfill_dates_exit_2(tmp_path: Path, argv: list[str]) -> None:
    h = Harness(tmp_path)
    out: list[str] = []
    code = cli.main(argv, deps=h.deps, out=out.append)

    assert code == cli.EXIT_INPUT
    assert h.factory_calls == 0 and h.target.connections == [] and h.reader_calls == 0


def test_cli_masks_secrets_in_run_log_and_output(tmp_path: Path) -> None:
    import logging

    def boom(table: str, conn: Any) -> None:
        if table == "dim_contract":
            logging.getLogger("etl_pipeline.pipeline").info("raw detail %s @ %s", SECRET, HOST)
            raise RuntimeError(f"failure near {HOST} using {SECRET}")

    h = Harness(tmp_path, before_commit=boom)
    out: list[str] = []
    code = cli.main(["run"], deps=h.deps, out=out.append)

    assert code == cli.EXIT_OTHER
    log_text = (h.local_dir / "run.log").read_text(encoding="utf-8")
    assert "raw detail" in log_text and "failure near" in log_text
    assert SECRET not in log_text and HOST not in log_text
    assert "***" in log_text
    joined = "\n".join(out)
    assert "FAILED" in joined
    assert SECRET not in joined and HOST not in joined
    # error_message ghi vào etl_job_log đã che Secret.
    finish = h.finish_updates()
    assert [p["status"] for _s, p in finish] == ["FAILED"]
    msg = finish[0][1]["error_message"] or ""
    assert SECRET not in msg and HOST not in msg
    assert h.target.stop_calls == 0
    # Logger được trả lại trạng thái cũ sau lệnh.
    assert logging.getLogger(cli.LOGGER_NAME).handlers == []


def test_cli_backfill_success_does_not_write_watermark(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    out: list[str] = []
    code = cli.main(
        ["backfill", "--start-date", "2025-01-01", "--end-date", "2025-01-31"], deps=h.deps, out=out.append
    )
    assert code == cli.EXIT_OK, out
    assert h.watermark_writes() == []
    assert h.target.stop_calls == 0


# ---------------------------------------------------------------------------
# dwh-etl-update-capture: CAPTURE, Change_Watermark, --lookback-days (task 5.5)
# ---------------------------------------------------------------------------

FACT_SRC = TARGETS["fact_orders"][0]
# Change_Column giả: tên chứa một token cập nhật của Phase 1, ghép lúc chạy.
CHG_COL = "_".join(["syn", "u" + "pd", "ts"])
DAY_COL = "syn_day"
DATE_TYPE = "date"
OLD_WM = "2025-06-01T00:00:00"
OLD_CHG = "2025-06-02T00:00:00"
STORED_CHG_AFTER = "2025-12-30T10:00:00"
CHANGE_WM_INSERT = 'INSERT INTO "etl"."etl_change_watermark"'
WM_INSERT = 'INSERT INTO "etl"."etl_watermark"'


def _capture_source_mapping() -> dict[str, Any]:
    sm = _source_mapping()
    sm["columns"].append(
        {
            "dwh_table": "fact_orders",
            "dwh_column": "order_date_key",
            "classification": "DERIVED_COLUMN",
            "derivation": "DATE_KEY",
            "fact_grain_date": True,
            "inputs": [{"source_table": FACT_SRC, "source_column": DAY_COL}],
        }
    )
    return sm


def _capture_snapshot() -> dict[str, Any]:
    snap = _snapshot()
    snap["core_tables"][FACT_SRC]["attributes"] += [
        {"name": CHG_COL, "attnum": 4, "type_sql": TS_TYPE},
        {"name": DAY_COL, "attnum": 5, "type_sql": DATE_TYPE},
    ]
    return snap


def _capture_manifest() -> dict[str, Any]:
    manifest = _manifest()
    for t in manifest["tables"]:
        if t["name"] == "fact_orders":
            t["columns"].append({"name": "order_date_key", "type": "integer"})
    return manifest


def _capture_rows() -> dict[str, list[dict[str, Any]]]:
    return {
        TARGETS["dim_commodity"][0]: _commodity_rows(),
        # Dòng Fact đã nạp (Watermark_Column < Watermark), được sửa ở nguồn: Change_Column tăng.
        FACT_SRC: [
            {
                KEY_COL: "O-01",
                WM_COL: datetime(2025, 1, 1, 9, 0, 0),
                CHG_COL: datetime(2025, 12, 30, 10, 0, 0),
                DAY_COL: date(2025, 12, 30),
            }
        ],
    }


def _capture_results(*, stored_change_column: str | None = None) -> Callable[[str, Any], Any]:
    base = _dwh_results()
    change_column = CHG_COL if stored_change_column is None else stored_change_column

    def results(sql: str, params: Any) -> Any:
        table = params.get("table_name") if isinstance(params, dict) else None
        if sql.startswith("SELECT table_name, watermark_column") and table == FACT_SRC:
            return [(FACT_SRC, WM_COL, OLD_WM, "TIMESTAMP")]
        if sql.startswith("SELECT table_name, change_column") and table == FACT_SRC:
            return [(FACT_SRC, change_column, OLD_CHG, "TIMESTAMP")]
        if sql.startswith("SELECT table_name, last_change_value"):
            return [(FACT_SRC, STORED_CHG_AFTER)]
        return base(sql, params)

    return results


def _capture_harness(tmp_path: Path, **kwargs: Any) -> Harness:
    stored_change_column = kwargs.pop("stored_change_column", None)
    h = Harness(tmp_path, rows_by_table=_capture_rows(), **kwargs)
    h.deps.load_plan_inputs = lambda: (_capture_snapshot(), _capture_source_mapping(), _analysis())
    h.deps.load_manifest = _capture_manifest
    h.target.connection_factory = lambda: FakeConnection(
        _capture_results(stored_change_column=stored_change_column)
    )
    return h


def _fact_call(h: Harness) -> Any:
    calls = [c for c in h.reader.fetch_calls if c.table == FACT_SRC]
    assert len(calls) == 1
    return calls[0]


def test_policy_label_has_no_column_name() -> None:
    assert policy_label(None) == "tắt"
    assert policy_label(CapturePolicy(None, False)) == "tắt"
    assert policy_label(CapturePolicy(None, True)) == "bật (Lookback_Window)"
    assert policy_label(CapturePolicy(CHG_COL, False)) == "bật (Change_Column)"
    label = policy_label(CapturePolicy(CHG_COL, True))
    assert label == "bật (Change_Column, Lookback_Window)"
    assert CHG_COL not in label


def test_capture_run_uses_capture_and_writes_change_watermark_with_main_watermark(tmp_path: Path) -> None:
    h = _capture_harness(tmp_path)
    run = run_pipeline_detailed(deps=h.deps)
    assert run.succeeded, run.result.error_message

    # Bảng Fact có Watermark và Capture_Policy bật → CAPTURE; Dimension chưa có Watermark → FULL.
    r = run.result
    assert r.capture_modes[FACT_SRC] == "CAPTURE"
    assert r.capture_modes[TARGETS["dim_commodity"][0]] == "FULL"
    assert r.capture_policies[FACT_SRC] == "bật (Change_Column, Lookback_Window)"
    for dim in DIM_ORDER:
        assert r.capture_policies[TARGETS[dim][0]] == "tắt"
    assert r.change_watermarks == {FACT_SRC: STORED_CHG_AFTER}

    # Reader nhận Capture_Policy, Lookback_Bound (FakeClock 2026-01-01 UTC − 7 ngày) và Change_Watermark.
    call = _fact_call(h)
    assert call.policy == CapturePolicy(CHG_COL, True)
    assert call.lookback == date(2025, 12, 25)
    assert call.change_watermark is not None and call.change_watermark.value == OLD_CHG
    assert call.watermark is not None and call.watermark.value == OLD_WM

    # Dòng đọc lại (Watermark_Column < Watermark) được đếm trong rows_extracted (Req 7.5).
    assert r.rows_extracted == len(_commodity_rows()) + 1

    # Một transaction chứa cả watermark chính và Change_Watermark, rồi finish_job; nằm sau mọi
    # transaction nạp bảng (Req 6.4).
    groups = h.conn.transactions()
    with_change = [i for i, (stmts, _o) in enumerate(groups) if any(s.startswith(CHANGE_WM_INSERT) for s in stmts)]
    with_wm = [i for i, (stmts, _o) in enumerate(groups) if any(s.startswith(WM_INSERT) for s in stmts)]
    assert len(with_change) == 1 and with_change == with_wm
    stmts, outcome = groups[with_change[0]]
    assert outcome == "commit"
    wm_idx = [i for i, s in enumerate(stmts) if s.startswith(WM_INSERT)]
    chg_idx = [i for i, s in enumerate(stmts) if s.startswith(CHANGE_WM_INSERT)]
    finish_idx = [i for i, s in enumerate(stmts) if s.startswith("UPDATE") and '"etl_job_log"' in s]
    assert len(chg_idx) == 1 and len(finish_idx) == 1
    assert max(wm_idx) < chg_idx[0] < finish_idx[0]
    load_groups = [i for i, (g, _o) in enumerate(groups) if any(s.startswith("WITH up AS") for s in g)]
    assert load_groups and max(load_groups) < with_change[0]

    # Watermark chính của bảng Fact không lùi (giá trị đọc lại nhỏ hơn) nên không ghi;
    # Change_Watermark tiến tới Change_Column lớn nhất đã đọc.
    assert [p["table_name"] for _s, p in h.watermark_writes()] == [TARGETS["dim_commodity"][0]]
    change_writes = h.statements(CHANGE_WM_INSERT)
    assert len(change_writes) == 1
    params = change_writes[0][1]
    assert params["table_name"] == FACT_SRC
    assert params["change_column"] == CHG_COL
    assert params["change_type"] == "TIMESTAMP"
    assert params["value"].startswith("2025-12-30")
    assert [p["status"] for _s, p in h.finish_updates()] == ["SUCCEEDED"]


def test_capture_lookback_zero_keeps_change_column_condition(tmp_path: Path) -> None:
    h = _capture_harness(tmp_path)
    run = run_pipeline_detailed(deps=h.deps, lookback_days=0)
    assert run.succeeded, run.result.error_message
    call = _fact_call(h)
    assert call.policy == CapturePolicy(CHG_COL, False)
    assert call.lookback is None
    assert run.result.capture_modes[FACT_SRC] == "CAPTURE"
    assert run.result.capture_policies[FACT_SRC] == "bật (Change_Column)"


def test_capture_stale_change_watermark_is_ignored(tmp_path: Path) -> None:
    h = _capture_harness(tmp_path, stored_change_column="syn_other")
    run = run_pipeline_detailed(deps=h.deps)
    assert run.succeeded, run.result.error_message
    assert _fact_call(h).change_watermark is None
    # Khởi tạo lại từ dòng đã đọc, ghi cho đúng Change_Column của plan (Req 5.6).
    params = h.statements(CHANGE_WM_INSERT)[0][1]
    assert params["change_column"] == CHG_COL and params["value"].startswith("2025-12-30")


def test_capture_failed_job_writes_no_change_watermark(tmp_path: Path) -> None:
    def boom(table: str, conn: Any) -> None:
        if table == "fact_trades":
            raise RuntimeError("tiêm lỗi sau fact_orders")

    h = _capture_harness(tmp_path, before_commit=boom)
    run = run_pipeline_detailed(deps=h.deps)

    assert run.result.status == "FAILED"
    assert run.failed_table == "fact_trades"
    assert "fact_orders" in run.tables_loaded
    assert h.statements(CHANGE_WM_INSERT) == []
    assert h.watermark_writes() == []
    assert [p["status"] for _s, p in h.finish_updates()] == ["FAILED"]


def test_capture_backfill_writes_no_watermark_table(tmp_path: Path) -> None:
    h = _capture_harness(tmp_path)
    run = run_pipeline_detailed(date(2025, 1, 1), date(2025, 12, 31), h.deps)

    assert run.succeeded, run.result.error_message
    assert h.statements(CHANGE_WM_INSERT) == []
    assert h.watermark_writes() == []
    # Backfill không dùng Capture_Policy, không đọc Change_Watermark.
    assert all(c.policy is None and c.change_watermark is None and c.lookback is None for c in h.reader.fetch_calls)
    assert h.statements("SELECT table_name, change_column") == []
    assert run.result.capture_policies == {}
    assert set(run.result.capture_modes.values()) == {"RANGE"}


@pytest.mark.parametrize("bad", [91, -1, True, "7", 7.0])
def test_invalid_lookback_days_fails_before_any_connection(tmp_path: Path, bad: Any) -> None:
    h = _capture_harness(tmp_path)
    run = run_pipeline_detailed(deps=h.deps, lookback_days=bad)

    assert run.result.status == "FAILED"
    assert run.failure_kind == FAILURE_INPUT
    assert run.result.job_id is None
    assert h.factory_calls == 0 and h.target.connections == [] and h.reader_calls == 0


def test_invalid_deps_lookback_days_fails_as_input(tmp_path: Path) -> None:
    h = _capture_harness(tmp_path)
    h.deps.lookback_days = 91
    result = run_pipeline(deps=h.deps)
    assert result.status == "FAILED"
    assert h.factory_calls == 0 and h.reader_calls == 0


def test_cli_run_lookback_default_from_env_map() -> None:
    # dwh-env-config Req 8.1: thiếu cờ → None, Pipeline lấy lookback_days từ Environment_Map_File.
    args = cli.build_parser().parse_args(["run"])
    assert args.lookback_days is None
    assert DEFAULT_LOOKBACK_DAYS == 7
    assert cli.build_parser().parse_args(["run", "--lookback-days", "0"]).lookback_days == 0
    assert cli.build_parser().parse_args(["run", "--lookback-days", "90"]).lookback_days == 90


@pytest.mark.parametrize(
    ("argv", "expected"),
    [(["run"], date(2025, 12, 25)), (["run", "--lookback-days", "3"], date(2025, 12, 29))],
)
def test_cli_run_passes_lookback_days(tmp_path: Path, argv: list[str], expected: date) -> None:
    h = _capture_harness(tmp_path)
    out: list[str] = []
    code = cli.main(argv, deps=h.deps, out=out.append)
    assert code == cli.EXIT_OK, out
    assert _fact_call(h).lookback == expected


@pytest.mark.parametrize(
    "argv",
    [
        ["run", "--lookback-days", "91"],
        ["run", "--lookback-days", "-1"],
        ["run", "--lookback-days", "abc"],
        ["run", "--lookback-days", "7.5"],
        ["backfill", "--start-date", "2025-01-01", "--end-date", "2025-01-31", "--lookback-days", "7"],
    ],
)
def test_cli_bad_lookback_days_exit_2(
    tmp_path: Path, argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    h = _capture_harness(tmp_path)
    out: list[str] = []
    code = cli.main(argv, deps=h.deps, out=out.append)

    assert code == cli.EXIT_INPUT
    assert h.factory_calls == 0 and h.target.connections == [] and h.reader_calls == 0
    capsys.readouterr()


# ---------------------------------------------------------------------------
# python -B -m etl_pipeline --help
# ---------------------------------------------------------------------------


def test_module_help_runs() -> None:
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "etl_pipeline", "--help"],
        cwd=str(ETL_DIR),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    for command in ("run", "backfill", "dwh-start", "dwh-status", "dwh-stop", "hygiene", "checkpoint"):
        assert command in proc.stdout


def test_main_help_returns_zero(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--help"]) == cli.EXIT_OK
    assert "backfill" in capsys.readouterr().out
