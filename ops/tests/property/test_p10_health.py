# Feature: dwh-phase5-operations, Property 10: Đánh giá sức khỏe đúng ngưỡng và đơn điệu
"""Property test cho ``dwh_ops.health.evaluate_health``.

Với mọi HealthObservations và Health_Thresholds hợp lệ, ``evaluate_health`` cho ``H_LAST_SUCCESS_AGE``
là ``FAIL`` khi và chỉ khi không có Job_Run ``SUCCEEDED`` hoặc tuổi lớn hơn ``max_success_age_hours``;
mỗi bảng thiếu watermark có đúng một ``H_WATERMARK_PRESENT`` ``FAIL``; không có ``H_WATERMARK_LAG`` khi
ngưỡng là ``null``; ``H_DQ`` của một ``rule_code`` là ``WARN`` khi và chỉ khi số dòng lớn hơn ngưỡng;
kiểm tra dung lượng theo cặp (warn, fail) cho đúng mức; tăng tuổi Job_Run, tăng dung lượng thư mục, tăng
số dòng ``data_quality_log`` hoặc giảm dung lượng trống không làm mức nghiêm trọng giảm; và mã thoát là 8
khi và chỉ khi có kiểm tra ``FAIL`` (Persistent_DWH dùng được).

Mô hình tham chiếu viết riêng trong file này. Tên bảng và ``rule_code`` là giá trị tổng hợp.

**Validates: Requirements 11.2, 11.3, 11.4, 11.5, 11.6, 11.7, 11.9**
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_ops.health import (
    H_DQ,
    H_DWH_DIR_SIZE,
    H_DWH_STATE,
    H_FREE_DISK,
    H_LAST_SUCCESS_AGE,
    H_OPS_LOCAL_SIZE,
    H_WATERMARK_LAG,
    H_WATERMARK_PRESENT,
    HealthObservations,
    HealthThresholds,
    evaluate_health,
    health_exit_code,
)
from dwh_ops.models import Watermark

_RANK = {"OK": 0, "WARN": 1, "FAIL": 2}
_MB = 1024 * 1024
_GB = 1024 * 1024 * 1024
_NOW = datetime(2027, 3, 1, 6, 0, 0, tzinfo=timezone.utc)

_TABLES = tuple(f"t_{c}" for c in "abcdefg")
_RULES = tuple(f"R_{c}" for c in "ABCDEF")


# ---------------------------------------------------------------------------
# Generators
# ---------------------------------------------------------------------------

_hours = st.floats(min_value=0, max_value=500, allow_nan=False, allow_infinity=False)


@st.composite
def _ts(draw: st.DrawFn) -> datetime:
    """Thời điểm trong khoảng 0..400 giờ trước ``now``; có thể naive (coi là UTC) hoặc aware."""
    seconds = draw(st.integers(min_value=0, max_value=400 * 3600))
    value = _NOW - timedelta(seconds=seconds)
    if draw(st.booleans()):
        return value.replace(tzinfo=None)
    offset = draw(st.integers(min_value=-12, max_value=12))
    return value.astimezone(timezone(timedelta(hours=offset)))


@st.composite
def _pair_up(draw: st.DrawFn, hi: float) -> tuple[float, float]:
    a = draw(st.floats(min_value=0, max_value=hi, allow_nan=False))
    b = draw(st.floats(min_value=0, max_value=hi, allow_nan=False))
    return (min(a, b), max(a, b))


@st.composite
def thresholds(draw: st.DrawFn) -> HealthThresholds:
    dq_rules = draw(st.lists(st.sampled_from(_RULES), unique=True, max_size=4))
    free = draw(_pair_up(100.0))
    return HealthThresholds(
        max_success_age_hours=draw(_hours),
        stale_running_hours=draw(_hours),
        max_watermark_lag_hours=draw(st.none() | _hours),
        dq_warn_per_job={r: draw(st.integers(min_value=0, max_value=60)) for r in dq_rules},
        dwh_dir_mb=draw(_pair_up(10_000.0)),
        ops_local_mb=draw(_pair_up(5_000.0)),
        free_disk_gb=(free[1], free[0]),  # warn ≥ fail
        max_evidence_age_days=draw(st.floats(min_value=0, max_value=30)),
    )


@st.composite
def _watermark(draw: st.DrawFn, table: str) -> Watermark:
    wm_type = draw(st.sampled_from(["TIMESTAMP", "timestamp", "NUMERIC", "DATE"]))
    if wm_type.upper() == "TIMESTAMP":
        value = draw(st.none() | _ts().map(lambda d: d.isoformat(sep=" ")) | st.just("not-a-time"))
    else:
        value = draw(st.none() | st.integers(min_value=0, max_value=10**6).map(str))
    return Watermark(table_name=table, column="w", value=value, wm_type=wm_type, updated_at=None)


@st.composite
def observations(draw: st.DrawFn, *, usable: bool | None = True) -> HealthObservations:
    if usable is None:
        usable = draw(st.booleans())
    expected = tuple(draw(st.lists(st.sampled_from(_TABLES), unique=True, max_size=6)))
    present = [t for t in _TABLES if draw(st.booleans())]
    watermarks = {t: draw(_watermark(t)) for t in present}
    dq_rules = draw(st.lists(st.sampled_from(_RULES), unique=True, max_size=5))
    status = draw(st.sampled_from(["SUCCEEDED", "FAILED", "RUNNING", "running"]))
    if usable:
        dwh_started, dwh_error = True, None
    else:
        dwh_started, dwh_error = draw(
            st.sampled_from([(False, "DWH_UNAVAILABLE START_TIMEOUT"), (False, None), (True, "READ_FAILED X")])
        )
    return HealthObservations(
        dwh_state_before=draw(st.sampled_from(["RUNNING", "STOPPED", "UNKNOWN"])),
        dwh_started=dwh_started,
        last_success_end=draw(st.none() | _ts()),
        last_job=draw(st.none() | _ts().map(lambda d: (status, d))),
        expected_tables=expected,
        watermarks=watermarks,
        dq_last_success={r: draw(st.integers(min_value=0, max_value=100)) for r in dq_rules},
        dwh_dir_bytes=draw(st.integers(min_value=0, max_value=12_000 * _MB)),
        ops_local_bytes=draw(st.integers(min_value=0, max_value=6_000 * _MB)),
        free_disk_bytes=draw(st.integers(min_value=0, max_value=120 * _GB)),
        dwh_error=dwh_error,
        plan_error=draw(st.none() | st.just("ExtractPlanError")) if usable else None,
    )


# ---------------------------------------------------------------------------
# Mô hình tham chiếu
# ---------------------------------------------------------------------------


def _age_hours(then: datetime) -> float:
    then_utc = then.replace(tzinfo=timezone.utc) if then.tzinfo is None else then.astimezone(timezone.utc)
    return (_NOW - then_utc).total_seconds() / 3600.0


def _level_above(value: float, warn: float, fail: float) -> str:
    return "FAIL" if value > fail else "WARN" if value > warn else "OK"


def _level_below(value: float, warn: float, fail: float) -> str:
    return "FAIL" if value < fail else "WARN" if value < warn else "OK"


def _by_code(checks, code):
    return [c for c in checks if c.code == code]


def _sev(checks, code, subject=None) -> int:
    found = [c for c in checks if c.code == code and c.subject == subject]
    assert len(found) == 1, (code, subject, found)
    return _RANK[found[0].severity]


# ---------------------------------------------------------------------------
# Property 10
# ---------------------------------------------------------------------------


@settings(max_examples=100, deadline=None)
@given(
    obs=observations(usable=None),
    th=thresholds(),
    extra_age_s=st.integers(min_value=0, max_value=200 * 3600),
    extra_dwh=st.integers(min_value=0, max_value=4_000 * _MB),
    extra_ops=st.integers(min_value=0, max_value=4_000 * _MB),
    less_free=st.integers(min_value=0, max_value=120 * _GB),
    extra_dq=st.dictionaries(st.sampled_from(_RULES), st.integers(min_value=0, max_value=100), max_size=6),
)
def test_evaluate_health_thresholds_and_monotonic(
    obs, th, extra_age_s, extra_dwh, extra_ops, less_free, extra_dq
) -> None:
    checks = evaluate_health(obs, th, _NOW)
    usable = obs.dwh_started and obs.dwh_error is None

    # H_DWH_STATE đứng đầu, đúng một lần
    assert checks[0].code == H_DWH_STATE and len(_by_code(checks, H_DWH_STATE)) == 1
    assert checks[0].severity == ("OK" if usable else "FAIL")

    # Dung lượng theo cặp (warn, fail) — luôn có mặt (Req 11.7)
    assert _by_code(checks, H_DWH_DIR_SIZE)[0].severity == _level_above(obs.dwh_dir_bytes / _MB, *th.dwh_dir_mb)
    assert _by_code(checks, H_OPS_LOCAL_SIZE)[0].severity == _level_above(
        obs.ops_local_bytes / _MB, *th.ops_local_mb
    )
    assert _by_code(checks, H_FREE_DISK)[0].severity == _level_below(obs.free_disk_bytes / _GB, *th.free_disk_gb)
    for code in (H_DWH_DIR_SIZE, H_OPS_LOCAL_SIZE, H_FREE_DISK):
        assert len(_by_code(checks, code)) == 1

    if not usable:
        # Persistent_DWH không dùng được: chỉ H_DWH_STATE FAIL và ba kiểm tra dung lượng
        assert [c.code for c in checks] == [H_DWH_STATE, H_DWH_DIR_SIZE, H_OPS_LOCAL_SIZE, H_FREE_DISK]
        assert health_exit_code(checks, dwh_started=obs.dwh_started) == (7 if not obs.dwh_started else 8)
        return

    # Req 11.2: tuổi Job_Run SUCCEEDED gần nhất
    age_checks = _by_code(checks, H_LAST_SUCCESS_AGE)
    assert len(age_checks) == 1
    expect_fail = obs.last_success_end is None or _age_hours(obs.last_success_end) > th.max_success_age_hours
    assert (age_checks[0].severity == "FAIL") == expect_fail
    assert age_checks[0].severity in ("OK", "FAIL")

    # Req 11.4: mỗi bảng thiếu watermark có đúng một H_WATERMARK_PRESENT FAIL
    expected = set(obs.expected_tables)
    for table in expected:
        per = [c for c in checks if c.code == H_WATERMARK_PRESENT and c.subject == table]
        assert len(per) == 1
        assert per[0].severity == ("FAIL" if table not in obs.watermarks else "OK")
    subjects = {c.subject for c in _by_code(checks, H_WATERMARK_PRESENT)}
    assert subjects - {None} == expected
    assert (None in subjects) == (obs.plan_error is not None)

    # Req 11.5: không có H_WATERMARK_LAG khi ngưỡng null; chỉ cho bảng TIMESTAMP có watermark
    lag_checks = _by_code(checks, H_WATERMARK_LAG)
    if th.max_watermark_lag_hours is None:
        assert lag_checks == []
    else:
        lag_tables = {
            t for t in expected if t in obs.watermarks and obs.watermarks[t].wm_type.upper() == "TIMESTAMP"
        }
        assert sorted(c.subject for c in lag_checks) == sorted(lag_tables)
        assert all(c.severity in ("OK", "WARN") for c in lag_checks)

    # Req 11.6: một H_DQ mỗi rule_code (quan sát ∪ khai báo); WARN khi và chỉ khi vượt ngưỡng
    dq_checks = _by_code(checks, H_DQ)
    rules = set(obs.dq_last_success) | set(th.dq_warn_per_job)
    assert sorted(c.subject for c in dq_checks) == sorted(rules)
    for c in dq_checks:
        count = obs.dq_last_success.get(c.subject, 0)
        limit = th.dq_warn_per_job.get(c.subject, 0)
        assert c.severity == ("WARN" if count > limit else "OK")

    # Req 11.9: mã thoát 8 khi và chỉ khi có FAIL
    has_fail = any(c.severity == "FAIL" for c in checks)
    assert health_exit_code(checks, dwh_started=True) == (8 if has_fail else 0)

    # Tính đơn điệu: quan sát xấu hơn không làm mức nghiêm trọng giảm
    worse_dq = dict(obs.dq_last_success)
    for rule, n in extra_dq.items():
        worse_dq[rule] = worse_dq.get(rule, 0) + n
    worse = replace(
        obs,
        last_success_end=(
            None if obs.last_success_end is None else obs.last_success_end - timedelta(seconds=extra_age_s)
        ),
        dwh_dir_bytes=obs.dwh_dir_bytes + extra_dwh,
        ops_local_bytes=obs.ops_local_bytes + extra_ops,
        free_disk_bytes=max(0, obs.free_disk_bytes - less_free),
        dq_last_success=worse_dq,
    )
    worse_checks = evaluate_health(worse, th, _NOW)
    for code in (H_LAST_SUCCESS_AGE, H_DWH_DIR_SIZE, H_OPS_LOCAL_SIZE, H_FREE_DISK):
        assert _sev(worse_checks, code) >= _sev(checks, code), code
    for rule in rules:
        assert _sev(worse_checks, H_DQ, rule) >= _sev(checks, H_DQ, rule), rule
    # Thời điểm đánh giá muộn hơn cũng không làm tuổi Job_Run "trẻ" lại
    later = evaluate_health(obs, th, _NOW + timedelta(seconds=extra_age_s))
    assert _sev(later, H_LAST_SUCCESS_AGE) >= _sev(checks, H_LAST_SUCCESS_AGE)
