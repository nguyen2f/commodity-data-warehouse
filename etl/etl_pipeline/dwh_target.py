"""DWH_Target_Manager: chọn, khởi chạy và chuẩn bị DWH đích (Design Phase 3, mục 12; D2, D3).

Hai loại đích:

- ``PersistentEmbeddedTarget`` (mặc định, Req 3.1, 17): Embedded_PG **bền** chạy từ ``pgserver`` với
  data dir cố định ``warehouse/local/dwh_pg/`` (Persistent_DWH_Dir, Req 17.2). Khởi chạy qua
  ``dwh_warehouse.embedded_pg.pgserver_factory(data_dir, cleanup_mode=None)`` của Phase 2:

  * ``cleanup_mode=None``: pgserver không dừng server khi tiến trình Python thoát và không bao giờ
    xóa data dir. Server vì vậy sống qua nhiều lệnh CLI (``dwh-start`` → ``run`` → ``dwh-stop``).
  * Data dir đã có ``PG_VERSION`` → pgserver bỏ qua ``initdb``; ``postmaster.pid`` còn sống → pgserver
    dùng lại tiến trình đang chạy thay vì khởi chạy tiến trình thứ hai (Req 17.3).
  * ``stop`` gọi ``pg_ctl -w stop`` (``embedded_pg.pgserver_pg_ctl_stop`` của Phase 2) và chờ
    ``postmaster.pid`` biến mất. Không terminate/kill tiến trình (tránh hỏng dữ liệu bền) và không
    xóa gì trên đĩa (Req 3.3).
  * File đánh dấu ``.dwh_etl_persistent`` (JSON, ``tool = "etl_pipeline"``) được ghi vào data dir
    sau lần ``initdb`` đầu tiên. Thư mục không rỗng mà thiếu file đánh dấu hợp lệ bị từ chối, nên
    ETL_Tool không bao giờ khởi chạy postgres trên một thư mục lạ. Data dir không phải
    ``run-*`` nên ``cleanup`` của Phase 2 không đụng tới.
  * Env_Marker ``.dwh_env.json`` (dwh-env-config, Req 5.6) nằm cạnh ``.dwh_etl_persistent``: trước khi
    khởi chạy postgres, ``environment.marker_decision`` kiểm data dir theo Active_Environment; marker
    của môi trường khác/hỏng → ``DwhTargetError(ENV_*)``, không khởi chạy, không ghi file. Data dir
    mới được đánh dấu sau ``initdb`` lần đầu; data dir ``dev`` cũ chưa có marker được nhận nuôi (chỉ
    ghi thêm ``.dwh_env.json``, mode ``"x"``).
  * Chỉ loopback (Req 3.2): host trong URI của pgserver phải là IP literal loopback
    (``runner.check_target`` của Phase 2, kèm token chỉ đối tượng này biết); sau khi kết nối,
    ``inet_server_addr()`` phải là loopback; ``check_server_info`` của Phase 2 kiểm
    ``listen_addresses`` và mọi dòng ``pg_hba`` loại ``host*`` là loopback và major version 16.
  * Không có mật khẩu: pgserver cấu hình ``trust`` cho loopback; URI có mật khẩu bị
    ``parse_server_uri`` của Phase 2 từ chối (Req 3.9, 17.6).

- ``ExternalTarget`` (Req 3.4): PostgreSQL theo ``DWH_DB_*`` (``config_etl.read_dwh_config``), ví dụ
  ``postgres_dwh`` của Compose_File hoặc server thật. Mật khẩu chỉ nằm trong bộ nhớ và truyền thẳng
  cho ``psycopg2.connect``; không ghi ra file, không đưa vào thông báo lỗi. Major version phải là 16;
  lỗi kết nối là ``CONNECT_FAILED`` với chi tiết chỉ là tên lớp exception.

``make_target(ccp_cfg, dwh_cfg)`` chọn đích theo ``config_etl.choose_target_kind`` và raise
``TargetRejected("SAME_AS_SOURCE")`` khi host:port đích trùng CCP_DB (``config_etl.same_endpoint``,
Req 1.4). Cùng kiểm tra được lặp lại sau khi kết nối (địa chỉ/cổng server quan sát được) và sau khi
Embedded_PG khởi chạy.

``apply_migrations(conn, MIGRATIONS_DIR)`` đọc Migration_Set bằng ``load_migration_set`` và áp dụng
bằng ``MigrationRunner.apply`` của Phase 2 (mỗi file một transaction, dừng ở file lỗi) trên kết nối
đã được target kiểm tra (Req 3.5, 22.4). ``verify_schema(conn, manifest)`` đọc catalog bằng
``catalog.read_catalog`` và so với Schema_Manifest bằng ``manifest.diff`` (Req 3.6).

Thông báo lỗi chỉ chứa mã nguyên nhân và thông tin ngắn (tên lớp exception, phiên bản server, tên
Migration_File); không chứa host, cổng, URI hay mật khẩu.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import secrets
import subprocess
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from .config_etl import choose_target_kind, same_endpoint
from .models import DwhDbConfig
from .paths import ENV_RESOLUTION, MANIFEST_PATH, MIGRATIONS_DIR, PERSISTENT_DWH_DIR, REPO_ROOT
from .paths import environment as _environment

__all__ = [
    "APPLICATION_NAME",
    "CONNECT_TIMEOUT_S",
    "ENV_MARKER_NAME",
    "MARKER_NAME",
    "MARKER_TOOL",
    "PG_MAJOR",
    "STOP_TIMEOUT_S",
    "DwhTargetError",
    "ExternalTarget",
    "PersistentEmbeddedTarget",
    "PreparedTarget",
    "TargetRejected",
    "TargetStatus",
    "apply_migrations",
    "format_diff",
    "make_target",
    "prepare_target",
    "read_server_version",
    "verify_schema",
]

APPLICATION_NAME = "dwh_phase3_etl"
CONNECT_TIMEOUT_S = 10
PG_MAJOR = 16
MARKER_NAME = ".dwh_etl_persistent"
MARKER_TOOL = "etl_pipeline"
MARKER_MAX_BYTES = 4096
# Env_Marker (dwh-env-config, Req 5.6): ``.dwh_env.json`` cạnh ``.dwh_etl_persistent``.
ENV_MARKER_NAME = _environment.MARKER_NAME
# Giá trị mặc định của tham số ``environment``: Active_Environment của Git_Repo (paths.ENV_RESOLUTION).
_ACTIVE_ENV: Any = object()
PG_VERSION_FILE = "PG_VERSION"
PIDFILE_NAME = "postmaster.pid"
STOP_TIMEOUT_S = 30.0
POLL_INTERVAL_S = 0.2

TargetKind = Literal["EMBEDDED", "EXTERNAL"]
TargetState = Literal["RUNNING", "STOPPED", "UNKNOWN", "UNREACHABLE"]

_VERSION_SQL = (
    "SELECT pg_catalog.current_setting('server_version'), "
    "pg_catalog.current_setting('server_version_num')"
)
_SERVER_ENDPOINT_SQL = "SELECT pg_catalog.inet_server_addr(), pg_catalog.inet_server_port()"
# psycopg2.extensions.TRANSACTION_STATUS_IDLE / _UNKNOWN; giá trị khác là đang trong transaction.
_TX_IDLE = 0
_TX_UNKNOWN = 4


# ---------------------------------------------------------------------------
# Lỗi và kết quả
# ---------------------------------------------------------------------------


class DwhTargetError(Exception):
    """DWH_Target không dùng được. ``cause`` là mã nguyên nhân, ``detail`` là thông tin ngắn.

    Mã ``cause``: mã ``ENV_*`` của Env_Marker (``ENV_MARKER_MISMATCH``, ``ENV_MARKER_INVALID``,
    ``ENV_MARKER_MISSING``) hoặc của Env_Resolution, ``DATA_DIR_IS_LINK``, ``DATA_DIR_NOT_DIRECTORY``, ``DATA_DIR_NOT_ETL``,
    ``DATA_DIR_UNREADABLE``, ``START_FAILED``, ``NOT_STARTED``, ``CONNECT_FAILED``, ``MAJOR_VERSION``,
    ``NOT_LOOPBACK``, ``CONNECTION_IN_TRANSACTION``, ``MIGRATION_SET_INVALID``, ``MIGRATION_FAILED``,
    ``SCHEMA_MISMATCH``. ``log_tail``: tối đa 50 dòng cuối log postgres (chỉ để ghi ``run.log``).
    ``details``: danh sách điểm khác biệt (``SCHEMA_MISMATCH``) hoặc mục bổ sung khác.
    """

    def __init__(
        self,
        cause: str,
        detail: str | None = None,
        *,
        log_tail: tuple[str, ...] = (),
        details: tuple[str, ...] = (),
        result: Any = None,
    ) -> None:
        self.cause = cause
        self.detail = detail
        self.log_tail = tuple(log_tail)
        self.details = tuple(details)
        self.result = result
        super().__init__(cause if detail is None else f"{cause}: {detail}")


class TargetRejected(DwhTargetError):
    """Đích bị guard từ chối trước hoặc ngay sau khi kết nối (Req 1.4, 3.2).

    ``reason``: ``SAME_AS_SOURCE`` (trùng host:port CCP_DB) hoặc mã guard loopback của Phase 2
    (``HOST_NOT_LOOPBACK_LITERAL``, ``TOKEN_MISMATCH``...) hoặc ``SERVER_ADDR_NOT_LOOPBACK``.
    """

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__("TARGET_REJECTED", reason)


@dataclass(frozen=True)
class TargetStatus:
    """Trạng thái DWH_Target. Không chứa host, cổng hay mật khẩu.

    ``reused``: ở kết quả ``start`` của Embedded_PG bền, ``True`` khi server đã chạy sẵn và được
    dùng lại (Req 17.3).
    """

    kind: TargetKind
    state: TargetState
    server_version: str | None = None
    server_version_num: int | None = None
    reused: bool = False
    data_dir: str | None = None

    @property
    def running(self) -> bool:
        return self.state == "RUNNING"

    @property
    def major(self) -> int | None:
        return None if self.server_version_num is None else self.server_version_num // 10000


@dataclass(frozen=True)
class PreparedTarget:
    """Kết quả ``prepare_target``: kết nối ghi đã kiểm tra, trạng thái và kết quả Migration_Set."""

    conn: Any
    status: TargetStatus
    apply_result: Any


# ---------------------------------------------------------------------------
# Phụ thuộc Phase 1/Phase 2 (import trễ, không sinh bytecode)
# ---------------------------------------------------------------------------


@lru_cache(maxsize=1)
def _reused() -> Any:
    from .reuse import load_reused_modules  # noqa: PLC0415 - import trễ (đặt sys.path, -B)

    return load_reused_modules()


def _psycopg2_connect(**kwargs: Any) -> Any:
    import psycopg2  # noqa: PLC0415

    return psycopg2.connect(**kwargs)


def _psycopg2_error() -> type[BaseException]:
    import psycopg2  # noqa: PLC0415

    return psycopg2.Error


@contextlib.contextmanager
def _quiet_pgserver_logger() -> Iterator[None]:
    """Tắt tạm logger ``pgserver``: khi lỗi nó in toàn bộ log postgres và dòng lệnh có cổng."""
    logger = logging.getLogger("pgserver")
    old = logger.disabled
    logger.disabled = True
    try:
        yield
    finally:
        logger.disabled = old


def _close_quietly(conn: Any) -> None:
    with contextlib.suppress(Exception):
        conn.close()


def _end_read(conn: Any) -> None:
    """Kết thúc transaction đọc để caller (hoặc Migration_Runner) đặt ``autocommit`` được."""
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


def read_server_version(conn: Any) -> tuple[str, int]:
    """``(server_version, server_version_num)`` của server qua ``conn``; kết thúc transaction đọc."""
    row = _fetchone(conn, _VERSION_SQL)
    _end_read(conn)
    if row is None:
        raise DwhTargetError("CONNECT_FAILED", "SERVER_VERSION_EMPTY")
    return str(row[0]), int(row[1])


def _require_major(server_version: str, server_version_num: int) -> None:
    """Major version phải là 16 (Req 3.7); thông báo ghi phiên bản quan sát được."""
    if server_version_num // 10000 != PG_MAJOR:
        raise DwhTargetError("MAJOR_VERSION", f"expected {PG_MAJOR}, observed {server_version}")


def _endpoint_of(ccp_cfg: Any) -> tuple[str, int] | None:
    """``(host, port)`` của CCP_DB từ ``AppConfig`` (có ``.ccp``), ``DbTarget`` hoặc tuple."""
    if ccp_cfg is None:
        return None
    if isinstance(ccp_cfg, tuple):
        host, port = ccp_cfg
        return str(host), int(port)
    inner = getattr(ccp_cfg, "ccp", None)
    src = inner if inner is not None else ccp_cfg
    return str(src.host), int(src.port)


def _check_not_source(ccp_endpoint: tuple[str, int] | None, host: Any, port: Any) -> None:
    if ccp_endpoint is None or host is None or port is None:
        return
    if same_endpoint(ccp_endpoint[0], ccp_endpoint[1], str(host), int(port)):
        raise TargetRejected("SAME_AS_SOURCE")


def _check_server_endpoint(conn: Any, ccp_endpoint: tuple[str, int] | None) -> Any:
    """Địa chỉ/cổng server thực sự kết nối tới (``None`` với kết nối socket). Trùng CCP → từ chối."""
    row = _fetchone(conn, _SERVER_ENDPOINT_SQL)
    _end_read(conn)
    addr, port = (row[0], row[1]) if row is not None else (None, None)
    if addr is not None:
        addr = str(addr).split("/", 1)[0]
    _check_not_source(ccp_endpoint, addr, port)
    return addr


def _is_link(path: Path) -> bool:
    """Symlink hoặc junction (Windows)."""
    try:
        if os.path.islink(path):
            return True
        is_junction = getattr(path, "is_junction", None)
        return bool(is_junction()) if is_junction is not None else False
    except OSError:
        return True


def _read_marker(data_dir: Path) -> dict[str, Any] | None:
    """Nội dung file đánh dấu nếu là file thường, JSON object, ``tool == MARKER_TOOL``."""
    marker = data_dir / MARKER_NAME
    try:
        if _is_link(marker) or not marker.is_file() or marker.stat().st_size > MARKER_MAX_BYTES:
            return None
        content = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if not isinstance(content, dict) or content.get("tool") != MARKER_TOOL:
        return None
    return content


def _pg_version_major(data_dir: Path) -> int | None:
    try:
        text = (data_dir / PG_VERSION_FILE).read_text(encoding="ascii", errors="replace").strip()
    except OSError:
        return None
    head = text.split(".", 1)[0]
    return int(head) if head.isdigit() else None


def _read_pid(data_dir: Path) -> tuple[bool, int | None]:
    """``(pidfile_tồn_tại, pid)``; pid ``None`` khi file tồn tại nhưng không đọc được."""
    pidfile = data_dir / PIDFILE_NAME
    try:
        text = pidfile.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return False, None
    except OSError:
        return pidfile.exists(), None
    first = text.splitlines()[0].strip() if text.strip() else ""
    return True, int(first) if first.isdigit() else None


# ---------------------------------------------------------------------------
# Embedded_PG bền
# ---------------------------------------------------------------------------


class PersistentEmbeddedTarget:
    """Embedded_PG bền trên một data dir cố định (mặc định ``PERSISTENT_DWH_DIR``).

    ``server_factory(pgdata, cleanup_mode=None)``: mặc định ``embedded_pg.pgserver_factory``.
    ``pg_ctl_stop(pgdata)``: mặc định ``embedded_pg.pgserver_pg_ctl_stop``. ``processes``: mặc định
    ``embedded_pg.PsutilProcesses()`` (chỉ nhận tiến trình tên ``postgres`` là server).
    ``connect``: thay ``psycopg2.connect`` trong test.
    ``environment``: Active_Environment sở hữu data dir (mặc định của ``paths.ENV_RESOLUTION``).
    Trước khi khởi chạy postgres, Env_Marker ``.dwh_env.json`` của data dir được kiểm bằng
    ``environment.marker_decision`` (Req 5.6); ``None`` (môi trường không xác định) → từ chối.
    """

    kind: TargetKind = "EMBEDDED"

    def __init__(
        self,
        data_dir: Path = PERSISTENT_DWH_DIR,
        *,
        environment: str | None = _ACTIVE_ENV,
        ccp_endpoint: tuple[str, int] | None = None,
        server_factory: Callable[..., Any] | None = None,
        pg_ctl_stop: Callable[[Path], None] | None = None,
        processes: Any = None,
        connect: Callable[..., Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        stop_timeout_s: float = STOP_TIMEOUT_S,
    ) -> None:
        self.data_dir = Path(os.path.abspath(Path(data_dir)))
        if environment is _ACTIVE_ENV:
            self.environment: str | None = ENV_RESOLUTION.environment
            self._env_error: str | None = ENV_RESOLUTION.error
        else:
            self.environment = environment
            self._env_error = None
        self._env_marker_pending = False
        self._ccp_endpoint = ccp_endpoint
        self._server_factory = server_factory
        self._pg_ctl_stop = pg_ctl_stop
        self._processes = processes
        self._connect = connect if connect is not None else _psycopg2_connect
        self._clock = clock
        self._sleep = sleep
        self._stop_timeout_s = stop_timeout_s
        self._server: Any = None
        self._target: Any = None  # dwh_warehouse.models.EmbeddedTarget
        self._token: str | None = None
        self.info: Any = None  # dwh_warehouse.models.ServerInfo của lần start gần nhất

    def __repr__(self) -> str:
        return f"PersistentEmbeddedTarget(started={self._target is not None})"

    # -- trạng thái tiến trình -------------------------------------------

    def _process_api(self) -> Any:
        if self._processes is None:
            self._processes = _reused().embedded_pg.PsutilProcesses()
        return self._processes

    def _pid_state(self) -> TargetState:
        exists, pid = _read_pid(self.data_dir)
        if not exists:
            return "STOPPED"
        if pid is None:
            return "UNKNOWN"
        state = self._process_api().state(pid)
        if state == "POSTGRES":
            return "RUNNING"
        if state in ("NONE", "OTHER"):
            return "STOPPED"  # postmaster.pid cũ, hoặc PID đã được cấp cho tiến trình khác
        return "UNKNOWN"

    # -- kiểm tra data dir -----------------------------------------------

    def _check_data_dir(self) -> bool:
        """``True`` khi cần đánh dấu sau lần khởi chạy đầu (data dir mới hoặc rỗng).

        Data dir đã có dữ liệu chỉ được dùng khi có file đánh dấu hợp lệ của ETL_Tool và
        ``PG_VERSION`` cho major 16.
        """
        d = self.data_dir
        if _is_link(d):
            raise DwhTargetError("DATA_DIR_IS_LINK")
        if d.exists() and not d.is_dir():
            raise DwhTargetError("DATA_DIR_NOT_DIRECTORY")
        self._check_env_marker()  # trước mọi thao tác ghi và trước khi khởi chạy postgres
        if not d.exists():
            d.parent.mkdir(parents=True, exist_ok=True)
            if _is_link(d.parent):
                raise DwhTargetError("DATA_DIR_IS_LINK", "parent")
            return True
        try:
            empty = not any(d.iterdir())
        except OSError as exc:
            raise DwhTargetError("DATA_DIR_UNREADABLE", type(exc).__name__) from None
        if empty:
            return True
        if _read_marker(d) is None:
            raise DwhTargetError("DATA_DIR_NOT_ETL", f"missing or invalid {MARKER_NAME}")
        major = _pg_version_major(d)
        if major is None:
            raise DwhTargetError("DATA_DIR_NOT_ETL", f"missing {PG_VERSION_FILE}")
        if major != PG_MAJOR:
            raise DwhTargetError("MAJOR_VERSION", f"expected {PG_MAJOR}, observed data dir {major}")
        return False

    def _write_marker(self) -> None:
        marker = {
            "tool": MARKER_TOOL,
            "purpose": "persistent DWH data dir; never deleted by ETL_Tool",
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        with contextlib.suppress(FileExistsError):
            with open(self.data_dir / MARKER_NAME, "x", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(marker, ensure_ascii=False, sort_keys=True) + "\n")

    # -- Env_Marker (dwh-env-config) -------------------------------------

    def _env_root_text(self) -> str:
        try:
            return self.data_dir.relative_to(REPO_ROOT).as_posix()
        except ValueError:
            return self.data_dir.name

    def _check_env_marker(self) -> None:
        """Kiểm Env_Marker ``.dwh_env.json`` của data dir (Req 5.1–5.6); chỉ đọc.

        ``REFUSE`` → ``DwhTargetError(<mã ENV_*>)`` trước khi khởi chạy postgres, không tạo, ghi hay
        xóa file nào (``.dwh_etl_persistent`` không bị chạm). ``WRITE``/``ADOPT`` → ghi Env_Marker sau
        khi server khởi chạy (``_write_env_marker``). Data dir của ``dev`` là Legacy_Layout nên được
        nhận nuôi khi đã có dữ liệu mà chưa có Env_Marker.
        """
        env = self.environment
        if env is None:
            raise DwhTargetError(self._env_error or _environment.ENV_NAME_INVALID, "environment unresolved")
        try:
            state = _environment.read_root_state(self.data_dir)
            action = _environment.marker_decision(state, env, env == "dev")
        except _environment.EnvError as exc:
            raise DwhTargetError(exc.code, "environment") from None
        except OSError as exc:
            raise DwhTargetError("DATA_DIR_UNREADABLE", type(exc).__name__) from None
        if action.refused:
            code = action.code or _environment.ENV_MARKER_INVALID
            raise DwhTargetError(code, f"root={self._env_root_text()} {action.detail}".strip())
        self._env_marker_pending = action.kind in (_environment.MARKER_WRITE, _environment.MARKER_ADOPT)

    def _write_env_marker(self) -> None:
        """Ghi Env_Marker mode ``"x"`` (không ghi đè) cạnh ``.dwh_etl_persistent``."""
        if not self._env_marker_pending or self.environment is None:
            return
        self._env_marker_pending = False
        with contextlib.suppress(FileExistsError):
            _environment.write_marker(self.data_dir, self.environment)

    # -- start -----------------------------------------------------------

    def start(self) -> TargetStatus:
        """Khởi chạy hoặc dùng lại Embedded_PG bền; kiểm tra loopback, major 16 và nguồn.

        Gọi lại khi đối tượng đã start: kiểm tra lại server và trả trạng thái (``reused=True``).
        """
        m = _reused()
        ep = m.embedded_pg
        was_running = self._pid_state() == "RUNNING"
        if self._server is None:
            needs_marker = self._check_data_dir()
            factory = self._server_factory or ep.pgserver_factory
            try:
                with _quiet_pgserver_logger():
                    server = factory(self.data_dir, cleanup_mode=None)
            except ImportError as exc:
                raise DwhTargetError("START_FAILED", f"IMPORT_ERROR {exc.name or type(exc).__name__}") from None
            except subprocess.CalledProcessError as exc:
                raise DwhTargetError(
                    "START_FAILED", f"START_COMMAND_FAILED returncode={exc.returncode}",
                    log_tail=ep.postgres_log_tail(self.data_dir),
                ) from None
            except subprocess.TimeoutExpired as exc:
                raise DwhTargetError(
                    "START_FAILED", f"START_TIMEOUT timeout={exc.timeout}s",
                    log_tail=ep.postgres_log_tail(self.data_dir),
                ) from None
            except Exception as exc:  # noqa: BLE001 - mọi lỗi khởi chạy đều dừng có nguyên nhân (Req 17.5)
                raise DwhTargetError(
                    "START_FAILED", type(exc).__name__, log_tail=ep.postgres_log_tail(self.data_dir)
                ) from None
            self._server = server
            if needs_marker:
                self._write_marker()
            self._write_env_marker()  # sau initdb lần đầu, hoặc nhận nuôi data dir dev cũ
            try:
                host, port, user, dbname = ep.parse_server_uri(server.get_uri())
            except m.EmbeddedPgUnavailable as exc:
                raise DwhTargetError("START_FAILED", exc.cause) from None
            self._token = secrets.token_hex(16)
            self._target = _embedded_target(host, port, user, dbname, self._token)
        _check_not_source(self._ccp_endpoint, self._target.host, self._target.port)

        conn = self.connect()
        try:
            helper = ep.EmbeddedPgManager(self.data_dir.parent, ep.new_run_id())  # chỉ dùng server_info
            info = helper.server_info(conn)
        except m.EmbeddedPgUnavailable as exc:
            raise DwhTargetError("CONNECT_FAILED", exc.cause) from None
        finally:
            _close_quietly(conn)
        self.info = info
        check = m.check_server_info(info, PG_MAJOR)
        if not check.major_ok:
            raise DwhTargetError("MAJOR_VERSION", f"expected {PG_MAJOR}, observed {info.server_version}")
        if not check.loopback_ok:
            raise DwhTargetError("NOT_LOOPBACK", ",".join(check.problems))
        return TargetStatus(
            kind=self.kind,
            state="RUNNING",
            server_version=info.server_version,
            server_version_num=info.server_version_num,
            reused=was_running,
            data_dir=str(self.data_dir),
        )

    # -- connect ---------------------------------------------------------

    def connect(self, application_name: str = APPLICATION_NAME) -> Any:
        """Kết nối mới tới Embedded_PG đã ``start``; guard loopback trước và sau khi kết nối."""
        if self._target is None or self._token is None:
            raise DwhTargetError("NOT_STARTED")
        m = _reused()
        try:
            m.runner.check_target(self._target, self._token)
        except m.TargetRejected as exc:
            raise TargetRejected(exc.reason) from None
        _check_not_source(self._ccp_endpoint, self._target.host, self._target.port)
        m.runner.scrub_libpq_env()
        t = self._target
        try:
            conn = self._connect(
                host=t.host,
                port=t.port,
                user=t.user,
                dbname=t.dbname,
                connect_timeout=CONNECT_TIMEOUT_S,
                application_name=application_name,
            )
        except Exception as exc:  # noqa: BLE001 - thông báo psycopg2 có thể chứa host/cổng
            raise DwhTargetError("CONNECT_FAILED", type(exc).__name__) from None
        try:
            addr = _check_server_endpoint(conn, self._ccp_endpoint)
            if not m.embedded_pg.is_loopback_address(addr):
                raise TargetRejected("SERVER_ADDR_NOT_LOOPBACK")
        except BaseException:
            _close_quietly(conn)
            raise
        return conn

    # -- status ----------------------------------------------------------

    def status(self) -> TargetStatus:
        """Đang chạy hay đã dừng, và phiên bản server khi đang chạy (Req 17.4). Không khởi chạy."""
        state = self._pid_state()
        version: tuple[str, int] | None = None
        if state == "RUNNING":
            with contextlib.suppress(DwhTargetError):
                version = self._probe_version()
        return TargetStatus(
            kind=self.kind,
            state=state,
            server_version=version[0] if version else None,
            server_version_num=version[1] if version else None,
            data_dir=str(self.data_dir),
        )

    def _probe_version(self) -> tuple[str, int]:
        """Phiên bản server đang chạy. Chưa ``start`` trong tiến trình này thì đọc đích từ
        ``postmaster.pid`` (``pgserver.utils.PostmasterInfo``) mà không khởi chạy server."""
        if self._target is None:
            self._adopt_running()
        conn = self.connect()
        try:
            return read_server_version(conn)
        finally:
            _close_quietly(conn)

    def _adopt_running(self) -> None:
        m = _reused()
        try:
            from pgserver.utils import PostmasterInfo  # noqa: PLC0415

            info = PostmasterInfo.read_from_pgdata(self.data_dir)
            uri = info.get_uri() if info is not None and info.is_running() else None
        except Exception as exc:  # noqa: BLE001 - postmaster.pid đang ghi dở, gói thiếu...
            raise DwhTargetError("CONNECT_FAILED", type(exc).__name__) from None
        if uri is None:
            raise DwhTargetError("NOT_STARTED")
        try:
            host, port, user, dbname = m.embedded_pg.parse_server_uri(uri)
        except m.EmbeddedPgUnavailable as exc:
            raise DwhTargetError("CONNECT_FAILED", exc.cause) from None
        self._token = secrets.token_hex(16)
        self._target = _embedded_target(host, port, user, dbname, self._token)

    # -- stop ------------------------------------------------------------

    def stop(self) -> Any:
        """Dừng Embedded_PG bền bằng ``pg_ctl -w stop``; giữ nguyên data dir (Req 3.3).

        Trả ``embedded_pg.StopResult`` của Phase 2. Không terminate/kill khi ``pg_ctl`` không dừng
        được trong ``stop_timeout_s``: trả ``stopped=False`` để Data_Engineer xử lý.
        """
        m = _reused()
        StopResult = m.embedded_pg.StopResult
        started = self._clock()

        def elapsed() -> float:
            return max(0.0, self._clock() - started)

        server, self._server = self._server, None
        if server is not None:
            # cleanup_mode=None: chỉ nhả handle của tiến trình này (không dừng, không xóa).
            with contextlib.suppress(Exception), _quiet_pgserver_logger():
                server.cleanup()
        self._target = None
        self._token = None

        if self._pid_state() == "STOPPED":
            return StopResult(stopped=True, method="NOT_RUNNING", elapsed_s=elapsed())
        error: str | None = None
        stop_fn = self._pg_ctl_stop or m.embedded_pg.pgserver_pg_ctl_stop
        try:
            with _quiet_pgserver_logger():
                stop_fn(self.data_dir)
        except Exception as exc:  # noqa: BLE001 - vẫn chờ pidfile biến mất
            error = type(exc).__name__
        deadline = self._clock() + self._stop_timeout_s
        while self._pid_state() != "STOPPED":
            if self._clock() >= deadline:
                return StopResult(stopped=False, method="PG_CTL", elapsed_s=elapsed(), error=error)
            self._sleep(POLL_INTERVAL_S)
        return StopResult(stopped=True, method="PG_CTL", elapsed_s=elapsed(), error=error)


def _embedded_target(host: str, port: int, user: str, dbname: str, token: str) -> Any:
    """``dwh_warehouse.models.EmbeddedTarget`` (kiểu mà ``runner.check_target`` chấp nhận)."""
    import importlib  # noqa: PLC0415

    _reused()  # bảo đảm sys.path và dont_write_bytecode
    models = importlib.import_module("dwh_warehouse.models")
    return models.EmbeddedTarget(host=host, port=port, user=user, dbname=dbname, token=token)


# ---------------------------------------------------------------------------
# Đích ngoài (DWH_DB_*)
# ---------------------------------------------------------------------------


class ExternalTarget:
    """PostgreSQL theo ``DWH_DB_*`` (loopback hoặc server thật, khác CCP_DB). ETL_Tool không quản lý
    vòng đời server này.

    Kết nối bằng ``psycopg2.connect`` với ``host``, ``port``, ``dbname``, ``user``, ``password``,
    ``connect_timeout=CONNECT_TIMEOUT_S`` và ``application_name``. Major version phải là 16 (Req 3.7).
    Lỗi kết nối là ``CONNECT_FAILED`` với chi tiết chỉ là tên lớp exception.
    """

    kind: TargetKind = "EXTERNAL"

    def __init__(
        self,
        cfg: DwhDbConfig,
        *,
        ccp_endpoint: tuple[str, int] | None = None,
        connect: Callable[..., Any] | None = None,
    ) -> None:
        _check_not_source(ccp_endpoint, cfg.host, cfg.port)
        self._cfg = cfg
        self._ccp_endpoint = ccp_endpoint
        self._connect = connect if connect is not None else _psycopg2_connect

    def __repr__(self) -> str:
        return "ExternalTarget(<DWH_DB_*>)"

    def connect(self, application_name: str = APPLICATION_NAME) -> Any:
        c = self._cfg
        _check_not_source(self._ccp_endpoint, c.host, c.port)
        try:
            conn = self._connect(
                host=c.host,
                port=c.port,
                dbname=c.dbname,
                user=c.user,
                password=c.password,
                connect_timeout=CONNECT_TIMEOUT_S,
                application_name=application_name,
            )
        except Exception as exc:  # noqa: BLE001 - thông báo psycopg2 có thể chứa host/cổng
            raise DwhTargetError("CONNECT_FAILED", type(exc).__name__) from None
        try:
            _check_server_endpoint(conn, self._ccp_endpoint)
        except BaseException:
            _close_quietly(conn)
            raise
        return conn

    def start(self) -> TargetStatus:
        """Kiểm tra kết nối được và major version là 16 (Req 3.7). Không khởi chạy server nào."""
        conn = self.connect()
        try:
            version, num = read_server_version(conn)
        finally:
            _close_quietly(conn)
        _require_major(version, num)
        return TargetStatus(kind=self.kind, state="RUNNING", server_version=version, server_version_num=num)

    def status(self) -> TargetStatus:
        try:
            conn = self.connect()
        except DwhTargetError:
            return TargetStatus(kind=self.kind, state="UNREACHABLE")
        try:
            version, num = read_server_version(conn)
        except Exception:  # noqa: BLE001
            return TargetStatus(kind=self.kind, state="UNKNOWN")
        finally:
            _close_quietly(conn)
        return TargetStatus(kind=self.kind, state="RUNNING", server_version=version, server_version_num=num)

    def stop(self) -> Any:
        """Không dừng server ngoài; trả ``StopResult(stopped=False, error="NOT_MANAGED")``."""
        StopResult = _reused().embedded_pg.StopResult
        return StopResult(stopped=False, method="NOT_RUNNING", elapsed_s=0.0, error="NOT_MANAGED")


# ---------------------------------------------------------------------------
# Chọn đích
# ---------------------------------------------------------------------------


def make_target(
    ccp_cfg: Any,
    dwh_cfg: DwhDbConfig | None,
    *,
    data_dir: Path = PERSISTENT_DWH_DIR,
    **kwargs: Any,
) -> PersistentEmbeddedTarget | ExternalTarget:
    """Chọn DWH_Target: có ``DWH_DB_*`` → ``ExternalTarget``, không → ``PersistentEmbeddedTarget``.

    ``ccp_cfg``: ``AppConfig`` của Phase 1 (dùng ``.ccp``), ``DbTarget`` hoặc ``(host, port)``; chỉ
    dùng host và cổng để chặn trùng nguồn. Raise ``TargetRejected("SAME_AS_SOURCE")`` trước khi mở bất
    kỳ kết nối nào khi host:port đích trùng CCP_DB (Req 1.4). ``kwargs`` chuyển cho constructor
    (phụ thuộc thay được trong test).
    """
    ccp_endpoint = _endpoint_of(ccp_cfg)
    if choose_target_kind(dwh_cfg) == "EXTERNAL":
        assert dwh_cfg is not None
        return ExternalTarget(dwh_cfg, ccp_endpoint=ccp_endpoint, **kwargs)
    return PersistentEmbeddedTarget(data_dir, ccp_endpoint=ccp_endpoint, **kwargs)


# ---------------------------------------------------------------------------
# Migration_Set và Schema_Manifest
# ---------------------------------------------------------------------------


def _bound_runner_class() -> type:
    """Lớp con của ``MigrationRunner`` (Phase 2) chạy trên một kết nối đã mở sẵn.

    Chỉ thay ``connect`` (trả kết nối do DWH_Target đã kiểm tra) và ``close`` (kết nối thuộc caller);
    ``apply`` của Phase 2 giữ nguyên: mỗi Migration_File một transaction, dừng ở file lỗi.
    Cache theo lớp gốc hiện tại để lớp con luôn khớp module Phase 2 mà ``_reused()`` đang trả
    (nếu module được nạp lại, ``MigrationSet`` mới phải đi cùng ``MigrationRunner`` mới).
    """
    return _make_bound_runner_class(_reused().MigrationRunner)


@lru_cache(maxsize=4)
def _make_bound_runner_class(base: type) -> type:
    class BoundConnectionRunner(base):  # type: ignore[misc, valid-type]
        def __init__(self, conn: Any, *, error_class: type[BaseException] | None = None) -> None:
            super().__init__(target=None, manager=None, connect=None, error_class=error_class)
            self._bound_conn = conn

        def connect(self) -> Any:
            return self._bound_conn

        def close(self) -> None:
            return None

    return BoundConnectionRunner


def _transaction_status(conn: Any) -> int:
    info = getattr(conn, "info", None)
    status = getattr(info, "transaction_status", None)
    if status is None and hasattr(conn, "get_transaction_status"):
        status = conn.get_transaction_status()
    return _TX_IDLE if status is None else int(status)


def apply_migrations(
    conn: Any,
    migrations_dir: Path = MIGRATIONS_DIR,
    *,
    error_class: type[BaseException] | None = None,
) -> Any:
    """Áp dụng toàn bộ Migration_Set của Phase 2 lên ``conn`` (Req 3.5); trả ``ApplyResult``.

    Migration_Set của Phase 2 idempotent (``IF NOT EXISTS``, ``ON CONFLICT DO NOTHING``), nên chạy lại
    không đổi schema. ``conn`` phải đang rỗi (không trong transaction). Raise ``DwhTargetError``:
    ``MIGRATION_SET_INVALID`` (vi phạm tên/mã hóa, không file nào chạy), ``MIGRATION_FAILED`` (tên
    file, SQLSTATE; ``result`` là ``ApplyResult``).
    """
    m = _reused()
    if _transaction_status(conn) not in (_TX_IDLE, _TX_UNKNOWN):
        raise DwhTargetError("CONNECTION_IN_TRANSACTION")
    mset = m.load_migration_set(Path(migrations_dir))
    if mset.violations or not mset.files:
        codes = sorted({v.code for v in mset.violations}) or ["EMPTY"]
        raise DwhTargetError("MIGRATION_SET_INVALID", ",".join(codes))
    runner = _bound_runner_class()(conn, error_class=error_class or _psycopg2_error())
    result = runner.apply(mset)
    if not result.ok:
        failed = result.failed
        detail = "UNKNOWN" if failed is None else f"{failed.name} sqlstate={failed.pgcode}"
        raise DwhTargetError("MIGRATION_FAILED", detail, result=result)
    return result


def format_diff(d: Any) -> str:
    """Một dòng mô tả ``ManifestDiff``: loại, đối tượng, khóa ``schema.table[.x]``, mong đợi/quan sát."""
    text = f"{d.kind} {d.object_type} {d.key}"
    if d.kind == "CHANGED":
        text += f": expected={d.expected!r} observed={d.observed!r}"
    return text


def verify_schema(conn: Any, manifest: Any = MANIFEST_PATH) -> list[str]:
    """Khác biệt giữa catalog của DWH_Target và Schema_Manifest; rỗng khi khớp (Req 3.6).

    ``manifest``: ``SchemaManifest`` hoặc đường dẫn file. Chỉ ``SELECT`` trên ``pg_catalog``;
    kết thúc transaction đọc sau khi đọc.
    """
    m = _reused()
    mf = m.load_manifest(Path(manifest)) if isinstance(manifest, (str, os.PathLike)) else manifest
    try:
        observed = m.read_catalog(conn, mf.schemas)
    finally:
        with contextlib.suppress(Exception):
            _end_read(conn)
    return [format_diff(d) for d in m.manifest_diff(m.to_catalog_shape(mf), observed)]


def prepare_target(
    target: PersistentEmbeddedTarget | ExternalTarget,
    migrations_dir: Path = MIGRATIONS_DIR,
    manifest: Any = MANIFEST_PATH,
) -> PreparedTarget:
    """``start`` → kết nối → áp dụng Migration_Set → so Schema_Manifest (Req 3.5, 3.6, 3.7).

    Thành công: trả kết nối ghi (caller đóng). Lỗi: đóng kết nối và raise ``DwhTargetError``
    (``SCHEMA_MISMATCH`` kèm ``details`` là danh sách khác biệt).
    """
    status = target.start()
    conn = target.connect()
    try:
        result = apply_migrations(conn, migrations_dir)
        diffs = verify_schema(conn, manifest)
        if diffs:
            raise DwhTargetError("SCHEMA_MISMATCH", f"{len(diffs)} difference(s)", details=tuple(diffs))
    except BaseException:
        _close_quietly(conn)
        raise
    return PreparedTarget(conn=conn, status=status, apply_result=result)
