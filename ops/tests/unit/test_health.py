"""Unit test cho Health_Checker (task 6.3).

- ``parse_thresholds`` trên ``ops/health_thresholds.json`` thật, và các trường hợp sai khung.
- ``dir_size_bytes`` trên cây thư mục tạm (cộng kích thước file lồng nhau; thư mục thiếu → 0).
- ``run_health`` với target giả: ``DWH_DB_*`` → 3 (không tạo target, không ghi Health_File);
  ``DwhStartFailed`` → 7, Health_File vẫn có kiểm tra dung lượng; Persistent_DWH giả dùng được → 0.

Host, IP và cổng giả được ghép lúc chạy. Health_File chỉ ghi trong ``tmp_path``.

**Validates: Requirements 11.1, 11.7, 11.8, 11.9**
"""

from __future__ import annotations

import json
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from dwh_ops.exit_codes import EXIT_DWH_UNAVAILABLE, EXIT_GUARD, EXIT_OK
from dwh_ops.health import (
    H_DQ,
    H_DWH_DIR_SIZE,
    H_DWH_STATE,
    H_FREE_DISK,
    H_LAST_JOB_STATUS,
    H_LAST_SUCCESS_AGE,
    H_OPS_LOCAL_SIZE,
    H_WATERMARK_PRESENT,
    HealthDeps,
    dir_size_bytes,
    parse_thresholds,
    run_health,
)
from dwh_ops.models import Watermark
from dwh_ops.paths import HEALTH_THRESHOLDS_PATH
from tests.conftest import FakeConnection, FakeTarget

NOW = datetime(2027, 3, 1, 8, 0, 0, tzinfo=timezone.utc)
GIB = 1024 * 1024 * 1024
SIZE_CODES = {H_DWH_DIR_SIZE, H_OPS_LOCAL_SIZE, H_FREE_DISK}


# ---------------------------------------------------------------------------
# parse_thresholds
# ---------------------------------------------------------------------------


def test_parse_thresholds_real_file() -> None:
    th = parse_thresholds(HEALTH_THRESHOLDS_PATH.read_text(encoding="utf-8-sig"))
    assert th.max_success_age_hours == 26
    assert th.stale_running_hours == 6
    assert th.max_watermark_lag_hours is None
    assert th.dq_warn_per_job["ORPHAN_LOOKUP"] == 50
    assert th.dq_threshold("ORPHAN_LOOKUP") == 50
    assert th.dq_threshold("NOT_DECLARED_RULE") == 0
    assert th.dwh_dir_mb == (2048, 8192)
    assert th.ops_local_mb == (512, 4096)
    assert th.free_disk_gb == (10, 2)
    assert th.max_evidence_age_days == 7


def _real_raw() -> dict[str, Any]:
    return json.loads(HEALTH_THRESHOLDS_PATH.read_text(encoding="utf-8-sig"))


@pytest.mark.parametrize(
    "mutate",
    [
        lambda raw: raw.update(format="other"),
        lambda raw: raw.update(max_success_age_hours=-1),
        lambda raw: raw.update(dwh_dir_mb={"warn": 10, "fail": 5}),
        lambda raw: raw.update(free_disk_gb={"warn": 1, "fail": 5}),
        lambda raw: raw["dq_warn_per_job"].update(ORPHAN_LOOKUP=True),
        lambda raw: raw.pop("promotion"),
    ],
)
def test_parse_thresholds_rejects_bad_shape(mutate: Any) -> None:
    raw = _real_raw()
    mutate(raw)
    with pytest.raises(ValueError):
        parse_thresholds(json.dumps(raw))


def test_parse_thresholds_rejects_bad_json() -> None:
    with pytest.raises(ValueError):
        parse_thresholds("{not json")


# ---------------------------------------------------------------------------
# dir_size_bytes
# ---------------------------------------------------------------------------


def test_dir_size_bytes_sums_nested_files(tmp_path: Path) -> None:
    root = tmp_path / "tree"
    (root / "a" / "b").mkdir(parents=True)
    (root / "empty").mkdir()
    (root / "f1.bin").write_bytes(b"x" * 100)
    (root / "a" / "f2.bin").write_bytes(b"y" * 2048)
    (root / "a" / "b" / "f3.bin").write_bytes(b"z" * 7)
    (root / "a" / "b" / "f4.bin").write_bytes(b"")
    assert dir_size_bytes(root) == 100 + 2048 + 7
    assert dir_size_bytes(root / "a" / "b") == 7


def test_dir_size_bytes_missing_dir_is_zero(tmp_path: Path) -> None:
    assert dir_size_bytes(tmp_path / "does-not-exist") == 0


# ---------------------------------------------------------------------------
# run_health với target giả
# ---------------------------------------------------------------------------


class CountingFactory:
    def __init__(self, target: Any) -> None:
        self.target = target
        self.calls = 0

    def __call__(self) -> Any:
        self.calls += 1
        return self.target


def _local(reused: Any, env: dict[str, str], factory: CountingFactory) -> Any:
    return reused.LocalDwhDeps(
        load_env=lambda: dict(env),
        target_factory=factory,
        server_class=lambda: None,
        clock=lambda: 0.0,
        sleep=lambda _s: None,
    )


def _make_dirs(tmp_path: Path) -> tuple[Path, Path]:
    dwh_dir = tmp_path / "dwh_pg"
    ops_local = tmp_path / "ops_local"
    (dwh_dir / "base").mkdir(parents=True)
    ops_local.mkdir()
    (dwh_dir / "base" / "data.bin").write_bytes(b"d" * 4096)
    (ops_local / "run_history.jsonl").write_bytes(b"h" * 512)
    return dwh_dir, ops_local


def _deps(reused: Any, tmp_path: Path, local: Any, out: list[str], **overrides: Any) -> HealthDeps:
    dwh_dir, ops_local = _make_dirs(tmp_path)
    kwargs: dict[str, Any] = dict(
        local_deps=local,
        reused_ns=reused,
        thresholds_path=HEALTH_THRESHOLDS_PATH,
        health_path=tmp_path / "out" / "health.json",
        dwh_dir=dwh_dir,
        ops_local_dir=ops_local,
        disk_path=tmp_path,
        plan_tables=lambda: ("tbl_alpha", "tbl_beta"),
        disk_free=lambda _p: 50 * GIB,
        now=lambda: NOW,
        out=out.append,
    )
    kwargs.update(overrides)
    return HealthDeps(**kwargs)


def _read_health(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def test_run_health_refuses_external_target(reused: Any, tmp_path: Path) -> None:
    host = "h" + secrets.token_hex(4) + ".invalid"
    factory = CountingFactory(FakeTarget())
    out: list[str] = []
    writes: list[Path] = []
    deps = _deps(
        reused,
        tmp_path,
        _local(reused, {reused.config_etl.DWH_HOST_VAR: host}, factory),
        out,
        write_text=lambda p, _t: writes.append(p),
    )
    code = run_health(deps)
    assert code == EXIT_GUARD == 3
    assert factory.calls == 0
    assert factory.target.start_calls == 0 and factory.target.status_calls == 0
    assert writes == []
    assert not deps.health_path.exists()
    assert len(out) == 1 and "EXTERNAL_TARGET_REFUSED" in out[0]
    assert host not in out[0]


def test_run_health_start_failed_is_7_with_disk_checks(reused: Any, tmp_path: Path) -> None:
    ip = ".".join(str(secrets.randbelow(200) + 20) for _ in range(4))
    port = str(40000 + secrets.randbelow(9999))
    err = reused.DwhTargetError("START_FAILED", f"could not connect to server at {ip}:{port}, port {port}")
    target = FakeTarget(start_outcomes=[err])
    factory = CountingFactory(target)
    out: list[str] = []
    reads: list[str] = []
    deps = _deps(
        reused,
        tmp_path,
        _local(reused, {}, factory),
        out,
        last_job=lambda _c: reads.append("last_job"),
    )
    code = run_health(deps)
    assert code == EXIT_DWH_UNAVAILABLE == 7
    assert target.status_calls >= 1 and target.start_calls == 1
    assert reads == []

    text = deps.health_path.read_text(encoding="utf-8")
    assert ip not in text and port not in text
    payload = json.loads(text)
    assert payload["exit_code"] == 7
    assert payload["overall"] == "FAIL"
    assert payload["dwh_state_before"] == "STOPPED"
    by_code = {c["code"]: c for c in payload["checks"]}
    assert by_code[H_DWH_STATE]["severity"] == "FAIL"
    assert "DWH_UNAVAILABLE" in by_code[H_DWH_STATE]["observed"]
    # Kiểm tra dung lượng vẫn có mặt (Req 11.8); không có kiểm tra dữ liệu etl.*
    assert SIZE_CODES <= set(by_code)
    assert set(by_code) == {H_DWH_STATE} | SIZE_CODES
    assert by_code[H_DWH_DIR_SIZE]["observed"] == f"{4096 / (1024 * 1024):.2f} MB"
    assert by_code[H_OPS_LOCAL_SIZE]["observed"] == f"{512 / (1024 * 1024):.2f} MB"
    assert by_code[H_FREE_DISK]["observed"] == "50.00 GB"
    assert all(by_code[c]["severity"] == "OK" for c in SIZE_CODES)
    assert out and "exit 7" in out[-1]
    assert all(ip not in line and port not in line for line in out)


def test_run_health_usable_dwh_is_0_and_reads_read_only(reused: Any, tmp_path: Path) -> None:
    target = FakeTarget(lambda: FakeConnection({"transaction_read_only": [("on",)]}))
    factory = CountingFactory(target)
    out: list[str] = []
    seen: list[Any] = []
    wms = {
        t: Watermark(table_name=t, column="c", value="10", wm_type="NUMERIC", updated_at=NOW)
        for t in ("tbl_alpha", "tbl_beta")
    }

    def last_succeeded(conn: Any) -> Any:
        seen.append(conn)
        return (42, NOW - timedelta(hours=2))

    deps = _deps(
        reused,
        tmp_path,
        _local(reused, {}, factory),
        out,
        last_succeeded_job=last_succeeded,
        last_job=lambda _c: (42, "SUCCEEDED", NOW - timedelta(hours=3)),
        read_watermarks=lambda _c: wms,
        dq_counts=lambda _c, job_id: {"fact_x": {"ORPHAN_LOOKUP": 3}, "fact_y": {"ORPHAN_LOOKUP": 3}}
        if job_id == 42
        else {},
    )
    code = run_health(deps)
    assert code == EXIT_OK == 0
    assert len(seen) == 1 and seen[0].readonly is True
    assert target.all_closed and target.stop_calls == 0

    payload = _read_health(deps.health_path)
    assert payload["exit_code"] == 0
    assert payload["dwh_state_before"] == "STOPPED"
    assert set(payload) == {"generated_at", "overall", "exit_code", "dwh_state_before", "checks"}
    codes = [c["code"] for c in payload["checks"]]
    assert codes[0] == H_DWH_STATE
    assert {H_LAST_SUCCESS_AGE, H_LAST_JOB_STATUS, H_WATERMARK_PRESENT, H_DQ} | SIZE_CODES <= set(codes)
    assert not any(c["severity"] == "FAIL" for c in payload["checks"])
    orphan = [c for c in payload["checks"] if c["code"] == H_DQ and c["subject"] == "ORPHAN_LOOKUP"]
    assert len(orphan) == 1 and orphan[0]["observed"] == "6" and orphan[0]["severity"] == "OK"
    present = {c["subject"] for c in payload["checks"] if c["code"] == H_WATERMARK_PRESENT}
    assert present == {"tbl_alpha", "tbl_beta"}
