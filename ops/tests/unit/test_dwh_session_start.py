"""Unit test mã thoát ``dwh-ensure`` khi Persistent_DWH đang khôi phục (dwh-cleanup-start-fix task 4.5).

- ``open_target`` giả raise ``DwhStartFailed("START_FAILED", "AssertionError")`` → mã 7; thông báo
  không chứa host hay cổng giả.
- ``open_target`` giả thành công sau khi chờ → mã 0.
- ``open_target`` thật của Phase 4 với FakeTarget và FakeClock: ``AssertionError`` rồi ``RUNNING`` →
  mã 0; ``AssertionError`` không hết tới Start_Wait_Limit → mã 7.

Không chạm Persistent_DWH: ``target_factory`` và ``server_class`` là giả, ``load_env`` trả dict rỗng.
Host, IP và cổng giả được ghép lúc chạy.

**Validates: Requirements 5.6, 6.10**
"""

from __future__ import annotations

import secrets
from types import SimpleNamespace
from typing import Any

from dwh_ops import dwh_session
from dwh_ops.exit_codes import EXIT_DWH_UNAVAILABLE, EXIT_OK
from tests.conftest import FakeClock, FakeTarget


def _host_port() -> tuple[str, str, str]:
    ip = ".".join(str(secrets.randbelow(200) + 20) for _ in range(4))
    host = "h" + secrets.token_hex(4) + ".invalid"
    port = str(40000 + secrets.randbelow(9999))
    return ip, host, port


def _ns(reused: Any, open_target: Any) -> Any:
    ns = SimpleNamespace(**{f: getattr(reused, f) for f in reused.__dataclass_fields__})
    ns.open_target = open_target
    return ns


def _deps(reused: Any, target: Any, clock: FakeClock, *, secret_values: tuple[str, ...] = ()) -> Any:
    return reused.LocalDwhDeps(
        load_env=lambda: {},
        target_factory=lambda: target,
        server_class=lambda: None,
        clock=clock,
        sleep=clock.sleep,
        secrets=secret_values,
    )


def test_fake_open_target_assertion_error_is_7_and_masked(reused):
    ip, host, port = _host_port()
    calls: list[Any] = []

    def fake_open_target(deps: Any) -> Any:
        calls.append(deps)
        raise reused.DwhStartFailed("START_FAILED", "AssertionError", log_tail=(f"{host} {ip}:{port}",))

    clock = FakeClock()
    out: list[str] = []
    deps = _deps(reused, FakeTarget(), clock, secret_values=(host,))
    code = dwh_session.cmd_dwh_ensure(deps, out=out.append, reused_ns=_ns(reused, fake_open_target))
    assert code == EXIT_DWH_UNAVAILABLE == 7
    assert len(calls) == 1
    assert len(out) == 1
    assert "DWH_UNAVAILABLE" in out[0] and "START_FAILED" in out[0] and "AssertionError" in out[0]
    for value in (ip, host, port):
        assert value not in out[0]


def test_fake_open_target_success_after_wait_is_0(reused):
    clock = FakeClock()
    target = FakeTarget()

    def fake_open_target(deps: Any) -> Any:
        deps.sleep(2.0)
        deps.sleep(2.0)
        target.start()
        return target

    out: list[str] = []
    code = dwh_session.cmd_dwh_ensure(
        _deps(reused, target, clock), out=out.append, reused_ns=_ns(reused, fake_open_target)
    )
    assert code == EXIT_OK == 0
    assert clock.sleeps == [2.0, 2.0]
    assert out == ["dwh-ensure: persistent_dwh RUNNING"]


def test_real_open_target_recovers_after_assertion_error_is_0(reused):
    clock = FakeClock()
    err = reused.DwhTargetError("START_FAILED", "AssertionError")
    target = FakeTarget(start_outcomes=[err, None], status_states=["STOPPED", "RUNNING"])
    out: list[str] = []
    code = dwh_session.cmd_dwh_ensure(_deps(reused, target, clock), out=out.append, reused_ns=reused)
    assert code == EXIT_OK == 0
    assert target.start_calls == 2
    assert target.stop_calls == 0
    assert clock.elapsed < 180.0
    assert out == ["dwh-ensure: persistent_dwh RUNNING"]


def test_real_open_target_assertion_error_past_limit_is_7(reused):
    ip, _host, port = _host_port()
    clock = FakeClock()
    errors = [reused.DwhTargetError("START_FAILED", "AssertionError") for _ in range(500)]
    target = FakeTarget(start_outcomes=errors, status_states=["RUNNING"] * 500)
    out: list[str] = []
    deps = _deps(reused, target, clock)
    assert deps.start_retry_timeout_s == 180.0
    code = dwh_session.cmd_dwh_ensure(deps, out=out.append, reused_ns=reused)
    assert code == EXIT_DWH_UNAVAILABLE == 7
    assert clock.elapsed >= 180.0
    assert target.start_calls > 2 and target.stop_calls == 0
    assert len(out) == 1 and "DWH_UNAVAILABLE" in out[0] and "AssertionError" in out[0]
    assert ip not in out[0] and port not in out[0]
