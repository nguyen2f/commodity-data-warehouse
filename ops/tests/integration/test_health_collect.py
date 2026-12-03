"""Integration test ``health.collect`` / ``run_health`` trên Throwaway_PG (task 6.3).

Throwaway_PG được áp dụng Migration_Set ``001``–``009`` bằng ``apply_migrations`` của Phase 3, rồi chèn
dữ liệu cố định vào ``etl.etl_job_log``, ``etl.etl_watermark``, ``etl.data_quality_log`` bằng một kết
nối ghi riêng của test. ``collect`` (qua ``LocalDwhDeps`` trỏ Throwaway_PG) phải đọc đúng Job_Run
``SUCCEEDED`` gần nhất, Job_Run gần nhất theo ``start_time``, watermark và số dòng DQ theo
``rule_code`` của Job_Run ``SUCCEEDED`` gần nhất, trong phiên ``transaction_read_only = on``.

Không kết nối CCP_DB hay Persistent_DWH; Health_File chỉ ghi trong ``tmp_path``. Tên bảng logic là
tên tổng hợp.

**Validates: Requirements 11.1, 11.7, 11.8, 11.9**
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import psycopg2
import pytest

from dwh_ops import recon_dwh
from dwh_ops.exit_codes import EXIT_HEALTH
from dwh_ops.health import (
    H_DQ,
    H_DWH_STATE,
    H_LAST_JOB_STATUS,
    H_LAST_SUCCESS_AGE,
    H_WATERMARK_PRESENT,
    HealthDeps,
    collect,
    run_health,
)
from dwh_ops.paths import HEALTH_THRESHOLDS_PATH, MIGRATIONS_DIR

pytestmark = pytest.mark.embedded_pg

T0 = datetime(2027, 2, 27, 1, 0, 0, tzinfo=timezone.utc)
T1 = datetime(2027, 2, 28, 1, 0, 0, tzinfo=timezone.utc)
T2 = datetime(2027, 2, 28, 5, 0, 0, tzinfo=timezone.utc)
NOW = datetime(2027, 2, 28, 7, 0, 0, tzinfo=timezone.utc)

TBL_TS = "syn_tbl_ts"
TBL_NUM = "syn_tbl_num"
TBL_MISSING = "syn_tbl_missing"
GIB = 1024 * 1024 * 1024

# job 1: SUCCEEDED cũ; job 2: SUCCEEDED gần nhất (end T1+5m); job 3: FAILED, start gần nhất.
JOBS = (
    (1, "etl_daily", T0, T0 + timedelta(minutes=10), "SUCCEEDED"),
    (2, "etl_daily", T1, T1 + timedelta(minutes=5), "SUCCEEDED"),
    (3, "etl_daily", T2, T2 + timedelta(minutes=1), "FAILED"),
)
WATERMARKS = (
    (TBL_TS, "wm_col_a", "2027-02-28 00:30:00", "TIMESTAMP"),
    (TBL_NUM, "wm_col_b", "12345", "NUMERIC"),
)
# (job_id, table_name, rule_code, số dòng)
DQ_ROWS = (
    (1, "fact_x", "ORPHAN_LOOKUP", 5),
    (2, "fact_x", "ORPHAN_LOOKUP", 2),
    (2, "fact_y", "ORPHAN_LOOKUP", 4),
    (2, "fact_y", "DUPLICATE_SOURCE_KEY", 1),
    (3, "fact_y", "DATE_OUT_OF_RANGE", 9),
)


@pytest.fixture(scope="module")
def seeded_pg(throwaway_pg: Any, reused: Any) -> Iterator[Any]:
    conn = throwaway_pg.connect(application_name="dwh_phase5_t63_writer")
    try:
        conn.autocommit = False
        conn.rollback()
        reused.apply_migrations(conn, MIGRATIONS_DIR)
        conn.autocommit = True
        with conn.cursor() as cur:
            for job_id, name, start, end, status in JOBS:
                cur.execute(
                    "INSERT INTO etl.etl_job_log (job_id, job_name, start_time, end_time, status)"
                    " VALUES (%s, %s, %s, %s, %s)",
                    (job_id, name, start, end, status),
                )
            for table, column, value, wm_type in WATERMARKS:
                cur.execute(
                    "INSERT INTO etl.etl_watermark (table_name, watermark_column, last_watermark_value,"
                    " last_watermark_type, updated_at) VALUES (%s, %s, %s, %s, %s)",
                    (table, column, value, wm_type, T1),
                )
            for job_id, table, rule, n in DQ_ROWS:
                for i in range(n):
                    cur.execute(
                        "INSERT INTO etl.data_quality_log (job_id, table_name, record_key, rule_code, message)"
                        " VALUES (%s, %s, %s, %s, %s)",
                        (job_id, table, f"k{i}", rule, "synthetic"),
                    )
    finally:
        conn.close()
    yield throwaway_pg


class ReadOnlyProbe:
    """Bọc ``dq_counts`` thật: sau khi đọc, xác nhận phiên read-only và câu ghi bị từ chối."""

    def __init__(self) -> None:
        self.conns: list[Any] = []
        self.read_only_setting: str | None = None
        self.write_rejected = False

    def __call__(self, conn: Any, job_id: int) -> Any:
        result = recon_dwh.dq_counts(conn, job_id)
        self.conns.append(conn)
        with conn.cursor() as cur:
            cur.execute("SHOW transaction_read_only")
            self.read_only_setting = str(cur.fetchone()[0])
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO etl.etl_job_log (job_name, status) VALUES (%s, %s)", ("probe", "RUNNING")
                )
        except psycopg2.errors.ReadOnlySqlTransaction:
            self.write_rejected = True
        finally:
            conn.rollback()
        return result


def _deps(reused: Any, target: Any, tmp_path: Path, **overrides: Any) -> HealthDeps:
    dwh_dir = tmp_path / "dwh_pg"
    ops_local = tmp_path / "ops_local"
    dwh_dir.mkdir(exist_ok=True)
    ops_local.mkdir(exist_ok=True)
    (dwh_dir / "data.bin").write_bytes(b"d" * 3000)
    (ops_local / "log.txt").write_bytes(b"l" * 1000)
    local = reused.LocalDwhDeps(
        load_env=lambda: {},
        target_factory=lambda: target,
        server_class=lambda: None,
    )
    kwargs: dict[str, Any] = dict(
        local_deps=local,
        reused_ns=reused,
        thresholds_path=HEALTH_THRESHOLDS_PATH,
        health_path=tmp_path / "health.json",
        dwh_dir=dwh_dir,
        ops_local_dir=ops_local,
        disk_path=tmp_path,
        plan_tables=lambda: (TBL_TS, TBL_NUM, TBL_MISSING),
        disk_free=lambda _p: 40 * GIB,
        now=lambda: NOW,
        out=lambda _s: None,
    )
    kwargs.update(overrides)
    return HealthDeps(**kwargs)


def test_collect_reads_fixed_etl_rows_read_only(seeded_pg: Any, reused: Any, tmp_path: Path) -> None:
    probe = ReadOnlyProbe()
    obs = collect(_deps(reused, seeded_pg, tmp_path, dq_counts=probe))

    assert obs.dwh_state_before == "RUNNING"
    assert obs.dwh_started is True
    assert obs.dwh_error is None and obs.plan_error is None
    assert obs.last_success_end == JOBS[1][3]
    assert obs.last_job == ("FAILED", T2)
    assert set(obs.watermarks) == {TBL_TS, TBL_NUM}
    wm_ts = obs.watermarks[TBL_TS]
    assert (wm_ts.column, wm_ts.value, wm_ts.wm_type) == ("wm_col_a", "2027-02-28 00:30:00", "TIMESTAMP")
    wm_num = obs.watermarks[TBL_NUM]
    assert (wm_num.column, wm_num.value, wm_num.wm_type) == ("wm_col_b", "12345", "NUMERIC")
    # Chỉ Job_Run SUCCEEDED gần nhất (job 2), cộng mọi bảng.
    assert dict(obs.dq_last_success) == {"ORPHAN_LOOKUP": 6, "DUPLICATE_SOURCE_KEY": 1}
    assert obs.expected_tables == (TBL_TS, TBL_NUM, TBL_MISSING)
    assert obs.dwh_dir_bytes == 3000 and obs.ops_local_bytes == 1000
    assert obs.free_disk_bytes == 40 * GIB

    assert len(probe.conns) == 1
    assert probe.conns[0].readonly is True
    assert probe.read_only_setting == "on"
    assert probe.write_rejected is True
    assert probe.conns[0].closed


def test_run_health_writes_health_file(seeded_pg: Any, reused: Any, tmp_path: Path) -> None:
    deps = _deps(reused, seeded_pg, tmp_path)
    code = run_health(deps)
    # TBL_MISSING không có watermark → FAIL → mã 8.
    assert code == EXIT_HEALTH == 8
    payload = json.loads(deps.health_path.read_text(encoding="utf-8"))
    assert payload["exit_code"] == 8 and payload["overall"] == "FAIL"
    assert payload["dwh_state_before"] == "RUNNING"
    checks = payload["checks"]
    by_code: dict[str, list[dict[str, Any]]] = {}
    for c in checks:
        by_code.setdefault(c["code"], []).append(c)
    assert by_code[H_DWH_STATE][0]["severity"] == "OK"
    assert by_code[H_LAST_SUCCESS_AGE][0]["severity"] == "OK"
    assert by_code[H_LAST_JOB_STATUS][0] == {
        "code": H_LAST_JOB_STATUS,
        "severity": "WARN",
        "observed": "FAILED",
        "threshold": by_code[H_LAST_JOB_STATUS][0]["threshold"],
        "subject": None,
    }
    present = {c["subject"]: c["severity"] for c in by_code[H_WATERMARK_PRESENT]}
    assert present == {TBL_TS: "OK", TBL_NUM: "OK", TBL_MISSING: "FAIL"}
    dq = {c["subject"]: (c["observed"], c["severity"]) for c in by_code[H_DQ]}
    assert dq["ORPHAN_LOOKUP"] == ("6", "OK")
    assert dq["DUPLICATE_SOURCE_KEY"] == ("1", "OK")
    assert dq["DATE_OUT_OF_RANGE"] == ("0", "OK")
    # Persistent_DWH không bị dừng sau health.
    assert seeded_pg.status().running
