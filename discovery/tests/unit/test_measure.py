"""Unit test cho ``measure.run_with_fallback`` (Req 7.5, 8.6, 8.7)."""

from __future__ import annotations

import subprocess
import sys

import pytest

from dwh_discovery import connection
from dwh_discovery.errors import QueryTimeout
from dwh_discovery.measure import run_with_fallback


class _Call:
    def __init__(self, result=None, exc: BaseException | None = None) -> None:
        self.result = result
        self.exc = exc
        self.calls = 0

    def __call__(self):
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return self.result


def _timeout() -> QueryTimeout:
    return QueryTimeout("Q11")


def test_full_success_does_not_run_sampled():
    full, sampled = _Call("f"), _Call("s")
    assert run_with_fallback(full, sampled) == ("f", "FULL")
    assert (full.calls, sampled.calls) == (1, 0)


def test_full_none_runs_sampled():
    sampled = _Call("s")
    assert run_with_fallback(None, sampled) == ("s", "SAMPLED")
    assert sampled.calls == 1


def test_full_timeout_falls_back_to_sampled():
    full, sampled = _Call(exc=_timeout()), _Call("s")
    assert run_with_fallback(full, sampled) == ("s", "SAMPLED")
    assert (full.calls, sampled.calls) == (1, 1)


def test_lock_timeout_also_falls_back():
    full, sampled = _Call(exc=QueryTimeout("Q13", kind="LOCK")), _Call("s")
    assert run_with_fallback(full, sampled) == ("s", "SAMPLED")


def test_both_timeout_returns_timeout():
    full, sampled = _Call(exc=_timeout()), _Call(exc=_timeout())
    assert run_with_fallback(full, sampled) == (None, "TIMEOUT")


def test_large_table_sampled_timeout_returns_timeout():
    assert run_with_fallback(None, _Call(exc=_timeout())) == (None, "TIMEOUT")


def test_falsy_result_is_kept():
    # Kết quả "rỗng" (ví dụ mẫu TABLESAMPLE rỗng) vẫn là kết quả hợp lệ, không phải timeout.
    assert run_with_fallback(_Call({}), _Call("s")) == ({}, "FULL")
    assert run_with_fallback(None, _Call(0)) == (0, "SAMPLED")


@pytest.mark.parametrize("exc", [RuntimeError("boom"), ValueError("x")])
def test_other_error_in_full_is_raised_without_sampling(exc):
    sampled = _Call("s")
    with pytest.raises(type(exc)):
        run_with_fallback(_Call(exc=exc), sampled)
    assert sampled.calls == 0


def test_other_error_in_sampled_is_raised():
    with pytest.raises(RuntimeError):
        run_with_fallback(_Call(exc=_timeout()), _Call(exc=RuntimeError("boom")))


def test_guard_violation_is_not_swallowed():
    from dwh_discovery.sql_guard import GuardViolation

    with pytest.raises(GuardViolation):
        run_with_fallback(None, _Call(exc=GuardViolation("FORBIDDEN_KEYWORD:INSERT")))


def test_connection_reexports_same_query_timeout():
    assert connection.QueryTimeout is QueryTimeout


def test_measure_imports_without_psycopg2():
    code = (
        "import sys; import dwh_discovery.measure; "
        "sys.exit(1 if 'psycopg2' in sys.modules else 0)"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
