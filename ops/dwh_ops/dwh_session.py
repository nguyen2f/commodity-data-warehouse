"""Khởi chạy/dùng lại Persistent_DWH và mở phiên DWH read-only (Req 1.2, 1.3; PA5-06, PA5-08; design D14).

Dùng nguyên ``local_dwh`` của Phase 4:

- ``refuse_external``: Env_File hoặc biến môi trường đặt ``DWH_DB_*`` → ``Refused``
  (``EXTERNAL_TARGET_REFUSED``) **trước** khi tạo target hay mở kết nối (Req 1.3).
- ``open_target``: khởi chạy hoặc dùng lại Persistent_DWH (loopback). Khi server đang khởi chạy hoặc
  khôi phục sau tắt máy không sạch, ``start()`` báo ``START_FAILED`` với chi tiết ``START_TIMEOUT``
  hoặc ``AssertionError`` (Recoverable_Start_Error, dwh-cleanup-start-fix PA-CL-14): hỏi ``status()``
  mỗi 2 giây, khi ``RUNNING`` bỏ Stale_Server_Entry của data dir khỏi cache pgserver rồi ``start()``
  lại, tới Start_Wait_Limit 180 giây (``LocalDwhDeps.start_retry_timeout_s``, PA-CL-15); quá hạn →
  ``DwhStartFailed``. Không xóa data dir, không dừng server.
- ``open_read_only``: ``set_session(readonly=True)`` và xác nhận ``transaction_read_only = on``
  (Req 1.2).

Lệnh ``dwh-ensure``: mã thoát 0 khi Persistent_DWH chạy, 3 khi bị từ chối, 7 khi không khởi chạy được.
Thông báo đi qua ``mask_output`` (không host, cổng hay Secret).
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from typing import Any

from .exit_codes import EXIT_DWH_UNAVAILABLE, EXIT_GUARD, EXIT_OK
from .masking_ops import mask_output

__all__ = ["close_quietly", "cmd_dwh_ensure", "dwh_read_only", "ensure_dwh"]


def _r(reused_ns: Any | None) -> Any:
    if reused_ns is not None:
        return reused_ns
    from .reuse import reused  # import trễ

    return reused()


def _deps(local_deps: Any | None, r: Any) -> Any:
    return local_deps if local_deps is not None else r.default_local_deps()


def ensure_dwh(local_deps: Any | None = None, *, reused_ns: Any | None = None) -> Any:
    """``refuse_external`` rồi ``local_dwh.open_target``; trả target đã ``start``.

    Raise ``Refused`` hoặc ``DwhStartFailed`` của Phase 4.
    """
    r = _r(reused_ns)
    deps = _deps(local_deps, r)
    r.refuse_external(deps.load_env())
    return r.open_target(deps)


def dwh_read_only(local_deps: Any | None = None, *, reused_ns: Any | None = None) -> tuple[Any, Any]:
    """``(target, conn)``: Persistent_DWH đã chạy và kết nối read-only đã xác nhận; caller đóng ``conn``."""
    r = _r(reused_ns)
    deps = _deps(local_deps, r)
    target = ensure_dwh(deps, reused_ns=r)
    conn = r.open_read_only(target, tuple(getattr(deps, "secrets", ()) or ()))
    return target, conn


def close_quietly(conn: Any) -> None:
    """Đóng kết nối, bỏ qua lỗi."""
    if conn is not None:
        with contextlib.suppress(Exception):
            conn.close()


def _reason(exc: BaseException) -> str:
    for attr in ("reason", "cause"):
        value = getattr(exc, attr, None)
        if isinstance(value, str) and value:
            detail = getattr(exc, "detail", None)
            return value if not detail else f"{value}: {detail}"
    return type(exc).__name__


def cmd_dwh_ensure(
    local_deps: Any | None = None,
    *,
    out: Callable[[str], None] = print,
    reused_ns: Any | None = None,
) -> int:
    """Lệnh ``dwh-ensure``: 0 RUNNING; 3 ``Refused``; 7 ``DwhStartFailed`` (thông báo đã che)."""
    r = _r(reused_ns)
    deps = _deps(local_deps, r)
    secrets = tuple(getattr(deps, "secrets", ()) or ())

    def say(text: str) -> None:
        out(mask_output(text, secrets))

    try:
        ensure_dwh(deps, reused_ns=r)
    except r.Refused as exc:
        say(f"dwh-ensure: REFUSED {_reason(exc)}")
        return EXIT_GUARD
    except r.DwhStartFailed as exc:
        say(f"dwh-ensure: DWH_UNAVAILABLE {_reason(exc)}")
        return EXIT_DWH_UNAVAILABLE
    say("dwh-ensure: persistent_dwh RUNNING")
    return EXIT_OK
