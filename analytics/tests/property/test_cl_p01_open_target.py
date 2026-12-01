"""Property 1 (dwh-cleanup-start-fix): ``open_target`` chờ đúng theo mô hình.

Kịch bản sinh ngẫu nhiên gồm dãy kết quả ``start()`` (thành công, Recoverable_Start_Error
``START_TIMEOUT``/``AssertionError``, lỗi không recoverable), dãy trạng thái ``status()``
(``RUNNING``/``STOPPED``/raise), Start_Wait_Limit, khoảng hỏi dương và thời điểm bắt đầu của đồng hồ
giả. ``open_target`` phải cho cùng kết quả và cùng dãy lời gọi ``start``/``status`` như mô hình tham
chiếu trong file này; mỗi lần ``start()`` sau lần đầu đứng ngay sau một ``status()`` báo ``RUNNING``
và Stale_Server_Entry của data dir đã bị bỏ khỏi cache; tổng thời gian ngủ không vượt
Start_Wait_Limit cộng một khoảng hỏi.

Chỉ dùng fake (target, đồng hồ, sleep, lớp server); không chạm Persistent_DWH, không kết nối.

**Validates: Requirements 6.1, 6.2, 6.3, 6.4, 6.5, 6.6**
"""

# Feature: dwh-cleanup-start-fix, Property 1: open_target chờ đúng theo mô hình

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_analytics import local_dwh
from dwh_analytics.local_dwh import DwhStartFailed, LocalDwhDeps, Refused, open_target

# ---------------------------------------------------------------------------
# Loại kết quả start() và cách dựng exception tương ứng
# ---------------------------------------------------------------------------

OK = "OK"
# Recoverable_Start_Error: (cause, detail) như Phase 3 bọc.
RECOVERABLE: dict[str, tuple[str, str]] = {
    "TIMEOUT": ("START_FAILED", "START_TIMEOUT timeout=10s"),
    "TIMEOUT_BARE": ("START_FAILED", "START_TIMEOUT"),
    "ASSERT": ("START_FAILED", "AssertionError"),
}
# Không recoverable: (cause, detail); TargetRejected được dựng riêng.
NON_RECOVERABLE: dict[str, tuple[str, str]] = {
    "CALLED_PROCESS": ("START_FAILED", "CalledProcessError"),
    "ASSERT_LIKE": ("START_FAILED", "AssertionErrorX"),
    "TIMEOUT_OTHER_CAUSE": ("CONNECT_FAILED", "START_TIMEOUT"),
    "MAJOR": ("MAJOR_VERSION", "15.4"),
}
REJECTED = "REJECTED"
START_KINDS = (OK, *RECOVERABLE, *NON_RECOVERABLE, REJECTED)

RUNNING, STOPPED, STATUS_ERROR = "RUNNING", "STOPPED", "STATUS_ERROR"

_DATA_DIR = Path.cwd() / "_cl_p01_fake_pg_never_created"


def _make_error(kind: str, dwh_target: Any) -> Exception:
    if kind == REJECTED:
        return dwh_target.TargetRejected("HOST_NOT_LOOPBACK_LITERAL")
    cause, detail = RECOVERABLE.get(kind) or NON_RECOVERABLE[kind]
    return dwh_target.DwhTargetError(cause, detail)


# ---------------------------------------------------------------------------
# Fake
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Status:
    state: str

    @property
    def running(self) -> bool:
        return self.state == RUNNING


class _StaleInfo:
    status = "starting"


class _StaleServer:
    _postmaster_info = _StaleInfo()


class _FakeServerClass:
    """Thay ``pgserver.PostgresServer``: cache ``_instances`` riêng cho mỗi kịch bản."""

    def __init__(self) -> None:
        self._instances: dict[Any, Any] = {}


class _ScriptedTarget:
    """Target giả theo kịch bản; ghi lại dãy lời gọi và cache có còn entry cũ lúc ``start``."""

    def __init__(
        self,
        starts: Sequence[str],
        statuses: Sequence[str],
        status_tail: str,
        dwh_target: Any,
        server_cls: _FakeServerClass,
    ) -> None:
        self._starts = list(starts)
        self._statuses = list(statuses)
        self._status_tail = status_tail
        self._dwh_target = dwh_target
        self._server_cls = server_cls
        self.data_dir = _DATA_DIR
        self.events: list[tuple[str, str]] = []
        self.stale_present_at_start: list[bool] = []

    def start(self) -> _Status:
        kind = self._starts.pop(0) if self._starts else OK
        self.events.append(("start", kind))
        self.stale_present_at_start.append(str(_DATA_DIR) in self._server_cls._instances)
        if kind != OK:
            raise _make_error(kind, self._dwh_target)
        return _Status(RUNNING)

    def status(self) -> _Status:
        state = self._statuses.pop(0) if self._statuses else self._status_tail
        self.events.append(("status", state))
        if state == STATUS_ERROR:
            raise RuntimeError("postmaster.pid đang ghi dở")
        return _Status(state)


class _Clock:
    def __init__(self, start: float) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


# ---------------------------------------------------------------------------
# Mô hình tham chiếu
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Expected:
    result: str  # "OK" | "TIMED_OUT" | "MAPPED"
    kind: str  # loại start() quyết định kết quả (lỗi gần nhất khi TIMED_OUT, lỗi gây MAPPED)
    events: tuple[tuple[str, str], ...]
    sleeps: tuple[float, ...]


def _model(
    starts: Sequence[str], statuses: Sequence[str], status_tail: str, limit: float, interval: float, t0: float
) -> _Expected:
    starts_q, statuses_q = list(starts), list(statuses)
    events: list[tuple[str, str]] = []
    sleeps: list[float] = []

    def do_start() -> str:
        kind = starts_q.pop(0) if starts_q else OK
        events.append(("start", kind))
        return kind

    def done(result: str, kind: str) -> _Expected:
        return _Expected(result, kind, tuple(events), tuple(sleeps))

    first = do_start()
    if first == OK:
        return done("OK", OK)
    if first not in RECOVERABLE:
        return done("MAPPED", first)
    last = first
    t = t0
    deadline = t + limit
    while True:
        state = statuses_q.pop(0) if statuses_q else status_tail
        events.append(("status", state))
        if state == RUNNING:
            kind = do_start()
            if kind == OK:
                return done("OK", OK)
            if kind not in RECOVERABLE:
                return done("MAPPED", kind)
            last = kind
        if t >= deadline:
            return done("TIMED_OUT", last)
        sleeps.append(interval)
        t += interval


# ---------------------------------------------------------------------------
# Generator
# ---------------------------------------------------------------------------

_start_kind = st.one_of(
    st.sampled_from((OK, *RECOVERABLE)),  # thiên về kịch bản chờ
    st.sampled_from(START_KINDS),
)
_status_state = st.sampled_from((RUNNING, STOPPED, STOPPED, STATUS_ERROR))
_timing = st.one_of(
    st.just((local_dwh.START_RETRY_TIMEOUT_S, local_dwh.START_POLL_INTERVAL_S)),
    st.tuples(
        st.floats(min_value=0.0, max_value=30.0, allow_nan=False, allow_infinity=False),
        st.floats(min_value=0.5, max_value=7.0, allow_nan=False, allow_infinity=False),
    ),
)


@st.composite
def scenarios(draw: st.DrawFn) -> dict[str, Any]:
    limit, interval = draw(_timing)
    return {
        "starts": draw(st.lists(_start_kind, min_size=1, max_size=12)),
        "statuses": draw(st.lists(_status_state, max_size=40)),
        "status_tail": draw(st.sampled_from((RUNNING, STOPPED))),
        "limit": limit,
        "interval": interval,
        "t0": draw(st.floats(min_value=0.0, max_value=1e6, allow_nan=False, allow_infinity=False)),
    }


# ---------------------------------------------------------------------------
# Property
# ---------------------------------------------------------------------------


@settings(max_examples=100, deadline=None)
@given(sc=scenarios())
def test_open_target_matches_reference_model(sc: dict[str, Any], reused: Any) -> None:
    server_cls = _FakeServerClass()
    server_cls._instances[str(_DATA_DIR)] = _StaleServer()
    target = _ScriptedTarget(sc["starts"], sc["statuses"], sc["status_tail"], reused.dwh_target, server_cls)
    clock = _Clock(sc["t0"])
    deps = LocalDwhDeps(
        load_env=lambda: {},
        target_factory=lambda: target,
        server_class=lambda: server_cls,
        clock=clock,
        sleep=clock.sleep,
        start_retry_timeout_s=sc["limit"],
        start_poll_interval_s=sc["interval"],
        log=lambda _msg: None,
    )
    expected = _model(sc["starts"], sc["statuses"], sc["status_tail"], sc["limit"], sc["interval"], sc["t0"])

    try:
        got: Any = open_target(deps)
    except (DwhStartFailed, Refused) as exc:
        got = exc

    # Kết quả khớp mô hình.
    if expected.result == "OK":
        assert got is target
    elif expected.kind == REJECTED:
        assert isinstance(got, Refused)
        assert got.reason == "NOT_LOOPBACK"
    else:
        assert isinstance(got, DwhStartFailed)
        cause, detail = RECOVERABLE.get(expected.kind) or NON_RECOVERABLE[expected.kind]
        assert (got.cause, got.detail) == (cause, detail)

    # Cùng dãy lời gọi start/status và cùng nhịp ngủ như mô hình.
    assert tuple(target.events) == expected.events
    assert tuple(clock.sleeps) == expected.sleeps

    # Mỗi start() sau lần đầu đứng ngay sau status() báo RUNNING, và entry cũ đã bị bỏ khỏi cache.
    for i, (name, _kind) in enumerate(target.events):
        if name == "start" and i > 0:
            assert target.events[i - 1] == ("status", RUNNING)
    assert target.stale_present_at_start[0] is True
    assert not any(target.stale_present_at_start[1:])

    # Tổng thời gian ngủ không vượt Start_Wait_Limit cộng một khoảng hỏi.
    assert sum(clock.sleeps) <= sc["limit"] + sc["interval"] + 1e-6 * max(1.0, sc["limit"])
