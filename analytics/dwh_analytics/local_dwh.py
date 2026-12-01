"""Persistent_DWH: chặn đích External, khởi chạy, ``mart-apply`` và phiên read-only (design mục 7).

- ``refuse_external(env)`` (Req 1.3): ``env`` là mapping biến ``DWH_DB_*`` đã đọc sẵn. Khi
  ``config_etl.read_dwh_config`` của Phase 3 chọn đích External (``DWH_DB_HOST`` đã đặt, kể cả khi
  cấu hình thiếu biến khác), raise ``Refused("EXTERNAL_TARGET_REFUSED")`` trước khi mở kết nối.
  Không in, không log giá trị nào của ``env``.
- ``open_target(deps)`` (Req 1.1, 10.8): ``refuse_external`` rồi ``PersistentEmbeddedTarget.start``
  của Phase 3 (guard loopback, major 16, khóa data dir). Recoverable_Start_Error (EV4-9; cập nhật
  2026-11-30 theo dwh-cleanup-start-fix): ``START_FAILED`` với chi tiết ``START_TIMEOUT...`` hoặc
  ``AssertionError`` (pgserver gặp server đang khôi phục WAL sau tắt máy không sạch). Khi đó hỏi
  ``status()`` mỗi 2 giây tới 180 giây (Start_Wait_Limit); mỗi lần ``RUNNING`` bỏ Stale_Server_Entry
  (handle pgserver chưa ``ready``) khỏi cache ``PostgresServer._instances`` (``evict_stale_server``)
  rồi gọi ``start()`` lần nữa để dùng lại server, lại gặp lỗi recoverable thì chờ tiếp. Lỗi khác hoặc
  hết hạn → ``DwhStartFailed`` với thông báo đã qua ``mask`` và đã che host/cổng. Không xóa, không đổi
  data dir, không dừng ``postgres``.
- ``mart_apply(target, deps)`` (Req 10.1, 10.2): đếm dòng mọi bảng Schema_Manifest
  (``catalog.row_counts``) → ``apply_migrations`` (Phase 3) → ``verify_schema`` → ``read_view_catalog``
  + ``diff_views`` → đếm lại; ghi ``analytics/local/mart_apply.json``. Số dòng đổi, file migration lỗi,
  khác biệt Schema_Manifest hay View_Manifest → ``status = FAILED``.
- ``open_read_only(target)`` (Req 10.3): ``set_session(readonly=True)`` rồi ``SHOW
  transaction_read_only`` phải là ``on``; ngược lại đóng kết nối và raise ``Refused("NOT_READ_ONLY")``.
- ``endpoint(conn)``: ``inet_server_addr``/``inet_server_port``/``current_database``/``current_user``;
  host phải là IP loopback, ngược lại ``Refused("NOT_LOOPBACK")``. Chỉ dùng cho Local_Power_BI_Guide.

Thông báo lỗi và ``mart_apply.json`` không chứa host, cổng, URI hay mật khẩu. Module không kết nối
CCP_DB và không import lớp kết nối nguồn của Phase 1/3 (Req 1.2).
"""

from __future__ import annotations

import atexit
import contextlib
import ipaddress
import json
import os
import re
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .models import Endpoint, MartApplyResult
from .paths import (
    ENV_PATH,
    MANIFEST_PATH,
    MART_APPLY_PATH,
    MIGRATIONS_DIR,
    PERSISTENT_DWH_DIR,
    VIEW_MANIFEST_PATH,
)
from .reuse import reused
from .view_catalog import diff_views, read_view_catalog
from .view_manifest import ViewManifest, load_view_manifest

__all__ = [
    "APPLICATION_NAME",
    "DwhStartFailed",
    "LocalDwhDeps",
    "Refused",
    "START_POLL_INTERVAL_S",
    "START_RETRY_TIMEOUT_S",
    "default_local_deps",
    "endpoint",
    "evict_stale_server",
    "is_loopback_host",
    "mart_apply",
    "mart_apply_to_dict",
    "open_read_only",
    "open_target",
    "read_env",
    "refuse_external",
    "safe_message",
    "schema_manifest_tables",
]

APPLICATION_NAME = "dwh_phase4_analytics"
START_RETRY_TIMEOUT_S = 180.0  # Start_Wait_Limit (dwh-cleanup-start-fix PA-CL-15)
START_POLL_INTERVAL_S = 2.0
# Chi tiết ``START_FAILED`` (tên lớp exception do Phase 3 bọc) coi là "server đang khởi chạy/khôi phục".
_RECOVERING_DETAILS = ("AssertionError",)

_SHOW_READ_ONLY_SQL = "SHOW transaction_read_only"
_ENDPOINT_SQL = (
    "SELECT pg_catalog.inet_server_addr(), pg_catalog.inet_server_port(), "
    "pg_catalog.current_database(), CURRENT_USER"
)

# Mẫu che host/cổng trong thông báo lỗi (không chứa giá trị thật nào).
_IPV4_RE = re.compile(r"(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?![\d.])")
_IPV6_RE = re.compile(
    r"\[[0-9A-Fa-f:.%]+\]"
    r"|(?<![\w:])[0-9A-Fa-f:]*::[0-9A-Fa-f:]*(?![\w:])"
    r"|(?<![\w:])(?:[0-9A-Fa-f]{1,4}:){7}[0-9A-Fa-f]{1,4}(?![\w:])"
)
_HOSTNAME_RE = re.compile(r"\blocal" r"host\b", re.IGNORECASE)
_PORT_RE = re.compile(r"(?i)\b(port\s*[=:]?\s*)\d{2,5}\b")
_HOST_PORT_RE = re.compile(r"(<host>):\d{2,5}\b")
_URI_RE = re.compile(r"\b[a-z][a-z0-9+.-]*://\S+", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Lỗi
# ---------------------------------------------------------------------------


class Refused(Exception):
    """Analytics_Tool từ chối chạy (mã thoát 3).

    ``reason``: ``EXTERNAL_TARGET_REFUSED``, ``NOT_LOOPBACK``, ``MART_NOT_APPLIED``, ``NOT_READ_ONLY``.
    ``detail``: thông tin ngắn không chứa host, cổng hay mật khẩu.
    """

    def __init__(self, reason: str, detail: str | None = None) -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(reason if not detail else f"{reason}: {detail}")


class DwhStartFailed(Exception):
    """Persistent_DWH không khởi chạy hoặc không kết nối được (mã thoát 6).

    ``cause``/``detail`` lấy từ ``DwhTargetError`` của Phase 3, đã qua ``mask`` và đã che host/cổng.
    ``log_tail``: dòng cuối log postgres (đã che), chỉ để ghi ``run.log``.
    """

    def __init__(self, cause: str, detail: str | None = None, *, log_tail: tuple[str, ...] = ()) -> None:
        self.cause = cause
        self.detail = detail
        self.log_tail = tuple(log_tail)
        super().__init__(cause if not detail else f"{cause}: {detail}")


# ---------------------------------------------------------------------------
# Phụ thuộc thay được trong test
# ---------------------------------------------------------------------------


def _default_target_factory() -> Any:
    return reused().PersistentEmbeddedTarget(PERSISTENT_DWH_DIR)


def _default_server_class() -> Any:
    """Lớp ``PostgresServer`` của pgserver nếu gói đã được nạp trong tiến trình; không tự import.

    Lần ``start()`` đầu của Phase 3 đã import pgserver; khi chưa nạp thì không có cache để dọn.
    """
    module = sys.modules.get("pgserver")
    return getattr(module, "PostgresServer", None) if module is not None else None


def _default_write_text(path: Path, text: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def read_env(env_path: Path = ENV_PATH, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Biến ``DWH_DB_*`` từ Env_File, ghi đè bởi biến môi trường đã đặt (cùng thứ tự với Phase 3).

    Chỉ giữ các biến ``DWH_DB_*`` trong bộ nhớ; không in, không log, không ghi. Thiếu Env_File → chỉ
    dùng biến môi trường.
    """
    r = reused()
    config_etl = r.config_etl
    names: Sequence[str] = config_etl.DWH_VARS
    merged: dict[str, str] = {}
    path = Path(env_path)
    if path.is_file():
        parsed = r.parse_env_file(path.read_text(encoding="utf-8-sig"))
        merged.update({k: parsed[k] for k in names if k in parsed})
    env = os.environ if environ is None else environ
    for k in names:
        if not config_etl.is_unset(env.get(k)):
            merged[k] = env[k]
    return merged


@dataclass
class LocalDwhDeps:
    """Phụ thuộc I/O của module (mặc định: Persistent_DWH thật, đồng hồ và file thật).

    Test thay ``target_factory`` (FakeTarget), ``clock``/``sleep`` (FakeClock), ``write_text`` và các
    hàm Phase 2/3 bằng fake. ``secrets``: giá trị cần che trong thông báo (Persistent_DWH không có
    mật khẩu nên mặc định rỗng).
    """

    load_env: Callable[[], Mapping[str, str]] = read_env
    target_factory: Callable[[], Any] = _default_target_factory
    server_class: Callable[[], Any] = _default_server_class
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    start_retry_timeout_s: float = START_RETRY_TIMEOUT_S
    start_poll_interval_s: float = START_POLL_INTERVAL_S
    migrations_dir: Path = MIGRATIONS_DIR
    manifest_path: Path = MANIFEST_PATH
    mart_apply_path: Path = MART_APPLY_PATH
    load_view_manifest: Callable[[], ViewManifest] = lambda: load_view_manifest(VIEW_MANIFEST_PATH)
    write_text: Callable[[Path, str], None] = _default_write_text
    apply_migrations: Callable[..., Any] | None = None
    verify_schema: Callable[..., list[str]] | None = None
    row_counts: Callable[..., dict[str, int]] | None = None
    read_view_catalog: Callable[..., Any] = read_view_catalog
    diff_views: Callable[..., list[str]] = diff_views
    log: Callable[[str], None] = lambda _msg: None
    secrets: tuple[str, ...] = field(default_factory=tuple)
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)

    def _apply(self) -> Callable[..., Any]:
        return self.apply_migrations or reused().apply_migrations

    def _verify(self) -> Callable[..., list[str]]:
        return self.verify_schema or reused().verify_schema

    def _counts(self) -> Callable[..., dict[str, int]]:
        return self.row_counts or reused().row_counts


def default_local_deps() -> LocalDwhDeps:
    return LocalDwhDeps()


# ---------------------------------------------------------------------------
# Tiện ích
# ---------------------------------------------------------------------------


def safe_message(text: Any, secrets: Sequence[str | None] = ()) -> str:
    """Văn bản đã qua ``mask`` (Phase 1) và đã che URI, IP literal, tên host loopback và cổng."""
    out = "" if text is None else str(text)
    if not out:
        return out
    with contextlib.suppress(Exception):
        out = reused().mask(out, [s for s in secrets if s])
    out = _URI_RE.sub("<uri>", out)
    out = _IPV4_RE.sub("<host>", out)
    out = _IPV6_RE.sub("<host>", out)
    out = _HOSTNAME_RE.sub("<host>", out)
    out = _HOST_PORT_RE.sub(r"\1:<port>", out)
    out = _PORT_RE.sub(r"\1<port>", out)
    return out


def is_loopback_host(value: Any) -> bool:
    """``True`` khi ``value`` là IP literal loopback (``inet`` có thể kèm ``/mask``)."""
    if value is None:
        return False
    text = str(value).strip().split("/", 1)[0].strip("[]").split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_loopback


def _close_quietly(conn: Any) -> None:
    with contextlib.suppress(Exception):
        conn.close()


def _end_read(conn: Any) -> None:
    if not getattr(conn, "autocommit", False):
        conn.rollback()


def _fetchone(conn: Any, query: str) -> Any:
    cur = conn.cursor()
    try:
        cur.execute(query)
        return cur.fetchone()
    finally:
        with contextlib.suppress(Exception):
            cur.close()


def _is_recoverable_start_error(exc: BaseException) -> bool:
    """Recoverable_Start_Error (PA-CL-14): ``START_FAILED`` với chi tiết bắt đầu bằng ``START_TIMEOUT``
    (``pg_ctl`` quá hạn, EV-CL-4) hoặc đúng bằng ``AssertionError`` (pgserver gặp ``postmaster.pid``
    trạng thái ``starting`` hoặc đang ghi dở khi server còn khôi phục, EV-CL-2/EV-CL-3)."""
    if getattr(exc, "cause", None) != "START_FAILED":
        return False
    detail = str(getattr(exc, "detail", "") or "")
    return detail.startswith("START_TIMEOUT") or detail in _RECOVERING_DETAILS


def _short(exc: BaseException, secrets: Sequence[str]) -> str:
    """``cause`` và ``detail`` của lỗi khởi chạy, đã qua ``safe_message``."""
    cause = getattr(exc, "cause", None) or type(exc).__name__
    detail = getattr(exc, "detail", None)
    text = str(cause) if detail is None else f"{cause} {detail}"
    return safe_message(text, secrets)


def _is_loopback_rejection(exc: BaseException) -> bool:
    return getattr(exc, "cause", None) in ("TARGET_REJECTED", "NOT_LOOPBACK")


def _to_start_failed(exc: BaseException, secrets: Sequence[str]) -> DwhStartFailed:
    cause = getattr(exc, "cause", None)
    if not isinstance(cause, str) or not cause:
        return DwhStartFailed("START_FAILED", type(exc).__name__)
    detail = getattr(exc, "detail", None)
    tail = tuple(safe_message(line, secrets) for line in (getattr(exc, "log_tail", ()) or ()))
    return DwhStartFailed(
        safe_message(cause, secrets),
        None if detail is None else safe_message(detail, secrets),
        log_tail=tail,
    )


def _map_target_error(exc: BaseException, secrets: Sequence[str]) -> Exception:
    """``DwhTargetError``/``TargetRejected`` của Phase 3 → ``Refused`` hoặc ``DwhStartFailed``."""
    if _is_loopback_rejection(exc):
        reason = getattr(exc, "reason", None) or getattr(exc, "detail", None)
        return Refused("NOT_LOOPBACK", None if reason is None else safe_message(reason, secrets))
    return _to_start_failed(exc, secrets)


def _connect(target: Any, secrets: Sequence[str]) -> Any:
    try:
        return target.connect(application_name=APPLICATION_NAME)
    except (Refused, DwhStartFailed):
        raise
    except Exception as exc:  # noqa: BLE001 - thông báo gốc có thể chứa host/cổng
        raise _map_target_error(exc, secrets) from None


# ---------------------------------------------------------------------------
# Guard External
# ---------------------------------------------------------------------------


def refuse_external(env: Mapping[str, str]) -> None:
    """Raise ``Refused("EXTERNAL_TARGET_REFUSED")`` khi ``env`` chọn đích External của Phase 3.

    ``read_dwh_config`` trả cấu hình (``DWH_DB_HOST`` đã đặt) hoặc raise ``DwhConfigError`` (đã đặt
    ``DWH_DB_HOST`` nhưng thiếu/sai biến khác): cả hai đều bị từ chối. Chi tiết chỉ có tên biến.
    """
    r = reused()
    try:
        cfg = r.read_dwh_config(env)
    except r.config_etl.DwhConfigError:
        raise Refused("EXTERNAL_TARGET_REFUSED", r.config_etl.DWH_HOST_VAR) from None
    if cfg is not None:
        raise Refused("EXTERNAL_TARGET_REFUSED", r.config_etl.DWH_HOST_VAR)


# ---------------------------------------------------------------------------
# Khởi chạy Persistent_DWH
# ---------------------------------------------------------------------------


def _status_running(target: Any) -> bool:
    try:
        return bool(target.status().running)
    except Exception:  # noqa: BLE001 - postmaster.pid đang ghi dở...
        return False


_MISSING = object()


def _resolved(path: Any) -> Path | None:
    try:
        return Path(path).expanduser().resolve()
    except (TypeError, ValueError, OSError):
        return None


def _is_stale_entry(server: Any) -> bool:
    """Stale_Server_Entry: ``_postmaster_info`` là ``None`` hoặc có ``status`` khác ``ready``.

    Thiếu thuộc tính ``_postmaster_info``, hoặc ``_postmaster_info`` không có ``status`` (cấu trúc
    lạ; ``PostmasterInfo`` của pgserver 0.1.4 luôn có ``status``) → ``False``, không đụng tới entry.
    """
    info = getattr(server, "_postmaster_info", _MISSING)
    if info is _MISSING:
        return False
    if info is None:
        return True
    status = getattr(info, "status", _MISSING)
    if status is _MISSING:
        return False
    return status != "ready"


def evict_stale_server(server_cls: Any, data_dir: Any) -> int:
    """Bỏ Stale_Server_Entry của ``data_dir`` khỏi cache ``server_cls._instances``.

    pgserver 0.1.4 ghi ``PostgresServer._instances[pgdata] = self`` trước khi server sẵn sàng
    (EV-CL-1). Handle còn lại sau lần khởi chạy hỏng vẫn nằm trong cache và ``get_server`` lần sau
    trả lại nó: ``_postmaster_info is None`` khi ``pg_ctl`` quá hạn hoặc ``postmaster.pid`` đang ghi
    dở (EV-CL-3), hoặc ``_postmaster_info.status == "starting"`` khi server còn khôi phục WAL
    (EV-CL-2). Chỉ bỏ entry có khóa trùng ``data_dir`` (so sau ``expanduser().resolve()`` như
    ``get_server``) và là Stale_Server_Entry (``_is_stale_entry``); entry ``ready`` giữ nguyên. Hủy
    ``atexit`` của handle đó (nó chưa đăng ký PID nên ``_cleanup`` không có việc gì). Không đụng tới
    data dir, không dừng server. Thuộc tính hoặc cấu trúc không như mong đợi → không làm gì. Trả số
    entry đã bỏ.
    """
    instances = getattr(server_cls, "_instances", None) if server_cls is not None else None
    want = _resolved(data_dir) if data_dir is not None else None
    if not isinstance(instances, dict) or want is None:
        return 0
    evicted = 0
    for key, server in list(instances.items()):
        if _resolved(key) != want:
            continue
        if not _is_stale_entry(server):
            continue
        if instances.get(key) is server:
            del instances[key]
            evicted += 1
            cleanup = getattr(server, "_cleanup", None)
            if cleanup is not None:
                with contextlib.suppress(Exception):
                    atexit.unregister(cleanup)
    return evicted


def open_target(deps: LocalDwhDeps | None = None) -> Any:
    """Từ chối External, rồi khởi chạy (hoặc dùng lại) Persistent_DWH; trả target đã ``start``.

    Khi ``start()`` raise Recoverable_Start_Error (``START_TIMEOUT`` hoặc ``AssertionError`` lúc
    server đang khôi phục, ``_is_recoverable_start_error``): ghi log nguyên nhân đã che, rồi lặp:
    hỏi ``status()``; khi ``RUNNING`` bỏ Stale_Server_Entry của data dir khỏi cache pgserver
    (``evict_stale_server``) và ``start()`` lại. Lần sau lại là Recoverable_Start_Error thì chờ tiếp.
    Chưa thành công thì ngủ ``start_poll_interval_s`` (mặc định 2 giây) tới
    ``start_retry_timeout_s`` (Start_Wait_Limit, mặc định 180 giây); hết hạn → ``DwhStartFailed`` từ
    lỗi recoverable gần nhất. Lỗi không recoverable → ánh xạ ``_map_target_error`` ngay. Không xóa
    data dir, không dừng tiến trình ``postgres``.

    Raise ``Refused`` (``EXTERNAL_TARGET_REFUSED``, ``NOT_LOOPBACK``) hoặc ``DwhStartFailed``.
    """
    deps = deps or default_local_deps()
    refuse_external(deps.load_env())
    target = deps.target_factory()
    try:
        target.start()
        return target
    except Exception as exc:  # noqa: BLE001
        if not _is_recoverable_start_error(exc):
            raise _map_target_error(exc, deps.secrets) from None
        last: BaseException = exc
    deps.log(f"persistent_dwh: {_short(last, deps.secrets)}, server đang khởi chạy/khôi phục, chờ")
    deadline = deps.clock() + deps.start_retry_timeout_s
    while True:
        if _status_running(target):
            if evict_stale_server(_server_class(deps), getattr(target, "data_dir", None)):
                deps.log("persistent_dwh: bỏ handle pgserver chưa sẵn sàng khỏi cache")
            try:
                target.start()
            except Exception as exc:  # noqa: BLE001
                if not _is_recoverable_start_error(exc):
                    raise _map_target_error(exc, deps.secrets) from None
                last = exc
                deps.log(f"persistent_dwh: {_short(last, deps.secrets)}, server vẫn đang khôi phục, chờ tiếp")
            else:
                deps.log("persistent_dwh: RUNNING sau khi chờ, dùng lại server")
                return target
        if deps.clock() >= deadline:
            raise _to_start_failed(last, deps.secrets)
        deps.sleep(deps.start_poll_interval_s)


def _server_class(deps: LocalDwhDeps) -> Any:
    try:
        return deps.server_class()
    except Exception:  # noqa: BLE001 - không có cache thì không cần dọn
        return None


# ---------------------------------------------------------------------------
# mart-apply
# ---------------------------------------------------------------------------


def schema_manifest_tables(manifest_path: Path = MANIFEST_PATH) -> tuple[str, ...]:
    """Khóa ``schema.table`` của mọi bảng trong Schema_Manifest, theo thứ tự file."""
    raw = json.loads(Path(manifest_path).read_text(encoding="utf-8-sig"))
    tables = raw.get("tables") if isinstance(raw, Mapping) else None
    if not isinstance(tables, list) or not tables:
        raise ValueError("Schema_Manifest: $.tables phải là list không rỗng")
    out: list[str] = []
    for i, t in enumerate(tables):
        if not isinstance(t, Mapping) or not isinstance(t.get("schema"), str) or not isinstance(t.get("name"), str):
            raise ValueError(f"Schema_Manifest: $.tables[{i}] thiếu schema/name")
        out.append(f"{t['schema']}.{t['name']}")
    return tuple(out)


def mart_apply_to_dict(result: MartApplyResult, *, error: str | None, generated_at: str) -> dict[str, Any]:
    """Nội dung ``mart_apply.json`` (không host, cổng hay mật khẩu)."""
    return {
        "generated_at": generated_at,
        "status": result.status,
        "error": error,
        "files": [{"name": n, "status": s} for n, s in result.files],
        "schema_diff": list(result.schema_diff),
        "view_diff": list(result.view_diff),
        "counts_before": dict(result.counts_before),
        "counts_after": dict(result.counts_after),
        "counts_changed": list(result.counts_changed),
    }


def _files_of(apply_result: Any) -> tuple[tuple[str, str], ...]:
    files = getattr(apply_result, "files", None) or ()
    return tuple((str(f.name), str(f.status)) for f in files)


def mart_apply(target: Any, deps: LocalDwhDeps | None = None) -> MartApplyResult:
    """Áp dụng Migration_Set (gồm View_Migration) lên ``target`` và kiểm chứng; ghi ``mart_apply.json``.

    Thứ tự: đếm dòng → ``apply_migrations`` → ``verify_schema`` → catalog view + ``diff_views`` → đếm
    lại. Lỗi ở bước nào thì các bước sau không chạy, ``status = FAILED`` và ``error`` ghi mã ngắn.
    Raise ``Refused``/``DwhStartFailed`` khi không kết nối được (khi đó không ghi file).
    """
    deps = deps or default_local_deps()
    secrets = deps.secrets
    vm = deps.load_view_manifest()
    tables = schema_manifest_tables(deps.manifest_path)

    files: tuple[tuple[str, str], ...] = ()
    schema_diff: tuple[str, ...] = ()
    view_diff: tuple[str, ...] = ()
    before: dict[str, int] = {}
    after: dict[str, int] = {}
    error: str | None = None
    step = "COUNT_BEFORE"

    conn = _connect(target, secrets)
    try:
        try:
            before = dict(deps._counts()(conn, tables))
            _end_read(conn)

            step = "APPLY"
            try:
                apply_result = deps._apply()(conn, deps.migrations_dir)
            except Exception as exc:  # noqa: BLE001 - DwhTargetError MIGRATION_* của Phase 3
                files = _files_of(getattr(exc, "result", None))
                cause = getattr(exc, "cause", None) or type(exc).__name__
                detail = getattr(exc, "detail", None)
                error = safe_message(cause if detail is None else f"{cause} {detail}", secrets)
                with contextlib.suppress(Exception):
                    _end_read(conn)
            else:
                files = _files_of(apply_result)
                if not getattr(apply_result, "ok", True):
                    error = "MIGRATION_FAILED"

            if error is None:
                step = "VERIFY_SCHEMA"
                schema_diff = tuple(safe_message(d, secrets) for d in deps._verify()(conn, deps.manifest_path))
                step = "VIEW_CATALOG"
                catalog = deps.read_view_catalog(conn, vm.schema)
                _end_read(conn)
                view_diff = tuple(safe_message(d, secrets) for d in deps.diff_views(vm, catalog))
                step = "COUNT_AFTER"
                after = dict(deps._counts()(conn, tables))
                _end_read(conn)
        except Exception as exc:  # noqa: BLE001 - lỗi PostgreSQL khi đọc catalog/đếm dòng
            error = f"{step}_FAILED {type(exc).__name__}"
            with contextlib.suppress(Exception):
                _end_read(conn)
    finally:
        _close_quietly(conn)

    provisional = MartApplyResult(
        status="FAILED",
        files=files,
        schema_diff=schema_diff,
        view_diff=view_diff,
        counts_before=before,
        counts_after=after,
    )
    if error is None and (schema_diff or view_diff):
        error = "MANIFEST_MISMATCH"
    if error is None and provisional.counts_changed:
        error = "ROW_COUNT_CHANGED"
    status = "SUCCEEDED" if error is None else "FAILED"
    result = MartApplyResult(
        status=status,
        files=files,
        schema_diff=schema_diff,
        view_diff=view_diff,
        counts_before=before,
        counts_after=after,
    )
    payload = mart_apply_to_dict(result, error=error, generated_at=deps.now().isoformat(timespec="seconds"))
    deps.write_text(deps.mart_apply_path, json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n")
    deps.log(f"mart-apply: {status}" + ("" if error is None else f" {error}"))
    return result


# ---------------------------------------------------------------------------
# Phiên read-only và endpoint
# ---------------------------------------------------------------------------


def open_read_only(target: Any, secrets: Sequence[str] = ()) -> Any:
    """Kết nối read-only tới ``target``: ``set_session(readonly=True)``, ``transaction_read_only = on``.

    Trả kết nối (caller đóng), không còn transaction mở. Raise ``Refused("NOT_READ_ONLY")`` (đã đóng
    kết nối) khi server không xác nhận ``on``.
    """
    conn = _connect(target, secrets)
    try:
        _end_read(conn)
        conn.set_session(readonly=True)
        row = _fetchone(conn, _SHOW_READ_ONLY_SQL)
        value = None if row is None else str(row[0]).strip().lower()
        _end_read(conn)
    except Exception as exc:  # noqa: BLE001
        _close_quietly(conn)
        raise Refused("NOT_READ_ONLY", type(exc).__name__) from None
    if value != "on":
        _close_quietly(conn)
        raise Refused("NOT_READ_ONLY", "transaction_read_only")
    return conn


def endpoint(conn: Any) -> Endpoint:
    """Endpoint đang kết nối (host loopback, cổng, database, user). Raise ``Refused("NOT_LOOPBACK")``."""
    row = _fetchone(conn, _ENDPOINT_SQL)
    with contextlib.suppress(Exception):
        _end_read(conn)
    if row is None:
        raise Refused("NOT_LOOPBACK", "endpoint")
    addr, port, dbname, user = row[0], row[1], row[2], row[3]
    if not is_loopback_host(addr) or port is None:
        raise Refused("NOT_LOOPBACK", "inet_server_addr")
    host = str(addr).strip().split("/", 1)[0]
    return Endpoint(host=host, port=int(port), dbname=str(dbname), user=str(user))
