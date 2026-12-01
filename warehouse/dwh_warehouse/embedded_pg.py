"""Embedded_PG_Manager: vòng đời PostgreSQL tạm thời chạy từ gói ``pgserver`` (Requirement 17).

Mỗi lần chạy dùng một thư mục mới ``<pg_root>/run-<run_id>/`` gồm file đánh dấu
``.dwh_embedded_pg`` (ghi trước) và data dir ``data/``. Chỉ thư mục có file đánh dấu hợp lệ mới
được xóa (``safe_to_delete``), và chỉ sau khi ``stop`` xác nhận không còn tiến trình postgres.

- Không có mật khẩu: pgserver cấu hình ``trust`` chỉ cho loopback; URI có mật khẩu bị từ chối
  (``PASSWORD_IN_URI``) nên không bao giờ phải lưu mật khẩu (Req 17.11).
- Không đọc file cấu hình môi trường của repo, không đọc biến môi trường cấu hình nguồn, không
  import ``hygiene``.
- Không xóa lockfile của pgserver trong thư mục tạm của người dùng.
- Log postgres chỉ được trích tối đa ``LOG_TAIL_LINES`` dòng cuối (để pipeline ghi vào ``run.log``);
  logger ``pgserver`` bị tắt tạm trong lúc khởi chạy/dừng vì nó in toàn bộ log khi lỗi.
- Thông báo lỗi chỉ chứa mã nguyên nhân và thông tin ngắn (exit code, timeout), không chứa URI,
  cổng hay dòng lệnh.
"""

from __future__ import annotations

import contextlib
import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import stat
import subprocess
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit

from .models import EmbeddedTarget, ServerInfo

__all__ = [
    "LOG_TAIL_LINES",
    "MARKER_NAME",
    "MARKER_TOOL",
    "RUN_DIR_RE",
    "RUN_ID_RE",
    "STOP_TIMEOUT_S",
    "DeleteDecision",
    "DeleteResult",
    "EmbeddedPgManager",
    "EmbeddedPgUnavailable",
    "ServerCheck",
    "StopResult",
    "check_server_info",
    "is_loopback_address",
    "new_run_id",
    "parse_server_uri",
    "pgserver_factory",
    "postgres_log_tail",
    "safe_to_delete",
]

MARKER_NAME = ".dwh_embedded_pg"
MARKER_TOOL = "dwh_warehouse"
MARKER_MAX_BYTES = 4096
DATA_DIR_NAME = "data"
PIDFILE_NAME = "postmaster.pid"
POSTGRES_LOG_NAME = "log"  # pgserver chạy pg_ctl với ``-l <pgdata>/log``
STOP_TIMEOUT_S = 30
KILL_WAIT_S = 5
POLL_INTERVAL_S = 0.2
LOG_TAIL_LINES = 50
PG_MAJOR = 16

RUN_ID_RE = re.compile(r"^[0-9TZ]+-[0-9a-f]{8}$")
RUN_DIR_RE = re.compile(r"^run-[0-9TZ]+-[0-9a-f]{8}$")
_URI_SCHEMES = frozenset({"postgresql", "postgres"})
_POSTGRES_PROCESS_NAMES = frozenset({"postgres", "postgres.exe"})

StopMethod = Literal["PG_CTL", "TERMINATE", "KILL", "NOT_RUNNING"]
PidState = Literal["NONE", "POSTGRES", "OTHER", "UNKNOWN"]


# ---------------------------------------------------------------------------
# Kết quả và lỗi
# ---------------------------------------------------------------------------


class EmbeddedPgUnavailable(Exception):
    """Embedded_PG không khởi chạy được hoặc không dùng được (exit 6).

    ``cause``: mã nguyên nhân (``IMPORT_ERROR``, ``START_COMMAND_FAILED``, ``START_TIMEOUT``,
    ``START_FAILED``, ``PASSWORD_IN_URI``, ``BAD_URI``, ``RUN_DIR_EXISTS``, ``ALREADY_STARTED``).
    ``detail``: thông tin ngắn không chứa URI, cổng, dòng lệnh hay mật khẩu.
    ``log_tail``: tối đa ``LOG_TAIL_LINES`` dòng cuối log postgres (chỉ để ghi vào ``run.log``).
    """

    def __init__(self, cause: str, detail: str | None = None, log_tail: tuple[str, ...] = ()) -> None:
        self.cause = cause
        self.detail = detail
        self.log_tail = tuple(log_tail[-LOG_TAIL_LINES:])
        super().__init__(cause if detail is None else f"{cause}: {detail}")


@dataclass(frozen=True)
class StopResult:
    stopped: bool
    method: StopMethod
    elapsed_s: float
    error: str | None = None  # tên lớp exception khi lệnh dừng lỗi


@dataclass(frozen=True)
class DeleteDecision:
    allowed: bool
    reason: str  # "OK" hoặc mã lý do từ chối
    target: Path | None = None  # đường dẫn đã resolve được phép xóa


@dataclass(frozen=True)
class DeleteResult:
    path: str
    deleted: bool
    kept: bool = False
    reason: str | None = None
    stop: StopResult | None = None  # chỉ có ở ``cleanup_all`` khi phải dừng server cũ


@dataclass(frozen=True)
class ServerCheck:
    major_ok: bool
    loopback_ok: bool
    problems: tuple[str, ...] = field(default=())

    @property
    def ok(self) -> bool:
        return self.major_ok and self.loopback_ok


# ---------------------------------------------------------------------------
# Hàm thuần / tiện ích
# ---------------------------------------------------------------------------


def new_run_id(now: datetime | None = None, token_hex: Callable[[int], str] = secrets.token_hex) -> str:
    """``YYYYMMDDTHHMMSS-<8 hex>`` theo giờ UTC."""
    moment = now or datetime.now(timezone.utc)
    return f"{moment.strftime('%Y%m%dT%H%M%S')}-{token_hex(4)}"


def is_loopback_address(value: str | None) -> bool:
    """IP literal hoặc mạng CIDR nằm trọn trong dải loopback. Hostname (kể cả ``localhost``),
    ``*``, ``all``, chuỗi rỗng hay ``None`` đều không đạt."""
    if value is None:
        return False
    text = value.strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    if not text:
        return False
    try:
        if "/" in text:
            return ipaddress.ip_network(text, strict=False).is_loopback
        return ipaddress.ip_address(text).is_loopback
    except ValueError:
        return False


def _netmask_prefix(netmask: str) -> int | None:
    """Độ dài prefix của netmask liên tục (IPv4 hoặc IPv6); ``None`` nếu không hợp lệ."""
    try:
        mask = ipaddress.ip_address(netmask.strip())
    except ValueError:
        return None
    bits = mask.max_prefixlen
    value = int(mask)
    prefix = bin(value).count("1")
    expected = ((1 << prefix) - 1) << (bits - prefix) if prefix else 0
    return prefix if value == expected else None


def _hba_address(address: str | None, netmask: str | None) -> str | None:
    """Ghép ``address``/``netmask`` của ``pg_hba_file_rules`` thành ``<ip>/<prefix>``.

    Netmask bắt buộc tính vào: ``127.0.0.1`` với netmask ``0.0.0.0`` mở cho mọi địa chỉ.
    Trả nguyên ``address`` khi không phải IP (``all``, ``samenet``, hostname) để kiểm tra loopback
    từ chối; ``None`` khi netmask không hợp lệ.
    """
    if address is None:
        return None
    if not netmask:
        return address
    prefix = _netmask_prefix(netmask)
    if prefix is None:
        return None
    return f"{address}/{prefix}"


def check_server_info(info: ServerInfo, expected_major: int = PG_MAJOR) -> ServerCheck:
    """Major version phải bằng 16; mọi ``listen_addresses`` và mọi địa chỉ hba loại ``host*``
    phải là loopback (Req 17.3, 17.5). ``hba_addresses`` chỉ chứa dòng loại ``host*``."""
    problems: list[str] = []
    major_ok = info.server_version_num // 10000 == expected_major
    if not major_ok:
        problems.append("MAJOR_VERSION")
    listen_ok = all(is_loopback_address(a) for a in info.listen_addresses)
    if not listen_ok:
        problems.append("LISTEN_NOT_LOOPBACK")
    hba_ok = all(is_loopback_address(a) for a in info.hba_addresses)
    if not hba_ok:
        problems.append("HBA_NOT_LOOPBACK")
    return ServerCheck(major_ok=major_ok, loopback_ok=listen_ok and hba_ok, problems=tuple(problems))


def parse_server_uri(uri: str) -> tuple[str, int, str, str]:
    """Tách ``(host, port, user, dbname)`` từ URI của pgserver bằng ``urlsplit``.

    URI có mật khẩu khác rỗng → ``EmbeddedPgUnavailable("PASSWORD_IN_URI")``. Thông báo lỗi không
    chứa URI.
    """
    try:
        parts = urlsplit(uri)
        port = parts.port
    except ValueError:
        raise EmbeddedPgUnavailable("BAD_URI", "unparsable") from None
    if parts.password not in (None, ""):
        raise EmbeddedPgUnavailable("PASSWORD_IN_URI")
    if parts.scheme.lower() not in _URI_SCHEMES:
        raise EmbeddedPgUnavailable("BAD_URI", "scheme")
    host = parts.hostname
    if not host:
        raise EmbeddedPgUnavailable("BAD_URI", "no TCP host")
    if port is None:
        raise EmbeddedPgUnavailable("BAD_URI", "no port")
    user = parts.username or ""
    if not user:
        raise EmbeddedPgUnavailable("BAD_URI", "no user")
    dbname = parts.path.lstrip("/") or user
    return host, port, user, dbname


def postgres_log_tail(data_dir: Path, max_lines: int = LOG_TAIL_LINES) -> tuple[str, ...]:
    """Tối đa ``max_lines`` dòng cuối của log postgres trong data dir (rỗng nếu không đọc được)."""
    log_path = Path(data_dir) / POSTGRES_LOG_NAME
    try:
        if not log_path.is_file() or log_path.is_symlink():
            return ()
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ()
    return tuple(lines[-max_lines:]) if max_lines > 0 else ()


def _is_link(path: Path) -> bool:
    """Symlink hoặc junction (Windows)."""
    try:
        if os.path.islink(path):
            return True
        is_junction = getattr(path, "is_junction", None)
        return bool(is_junction()) if is_junction is not None else False
    except OSError:
        return True


def safe_to_delete(path: Path, pg_root: Path, expected_run_id: str | None) -> DeleteDecision:
    """Có được phép xóa ``path`` không (Req 17.10). Không thay đổi gì trên đĩa.

    Cho phép khi và chỉ khi: ``path`` không phải link/junction; sau ``resolve()`` nằm trực tiếp dưới
    ``pg_root.resolve()``; tên khớp ``^run-[0-9TZ]+-[0-9a-f]{8}$``; là thư mục; ``data/`` (nếu có)
    không phải link/junction; file đánh dấu là file thường, JSON object hợp lệ với
    ``tool == "dwh_warehouse"``; và ``run_id`` bằng ``expected_run_id`` khi được chỉ định.
    """
    try:
        raw = Path(path)
        lexical = Path(os.path.abspath(raw))
        if _is_link(raw) or _is_link(lexical):
            return DeleteDecision(False, "IS_LINK")
        root = Path(pg_root).resolve()
        target = raw.resolve()
        if target.parent != root:
            return DeleteDecision(False, "NOT_DIRECT_CHILD")
        if not RUN_DIR_RE.match(target.name):
            return DeleteDecision(False, "BAD_NAME")
        if _is_link(target):
            return DeleteDecision(False, "IS_LINK")
        if not target.is_dir():
            return DeleteDecision(False, "NOT_DIRECTORY")
        data = target / DATA_DIR_NAME
        if _is_link(data):
            return DeleteDecision(False, "DATA_IS_LINK")
        marker = target / MARKER_NAME
        try:
            st = os.lstat(marker)
        except FileNotFoundError:
            return DeleteDecision(False, "MARKER_MISSING")
        if not stat.S_ISREG(st.st_mode) or _is_link(marker):
            return DeleteDecision(False, "MARKER_NOT_REGULAR_FILE")
        if st.st_size > MARKER_MAX_BYTES:
            return DeleteDecision(False, "MARKER_TOO_LARGE")
        try:
            content = json.loads(marker.read_text(encoding="utf-8"))
        except (UnicodeDecodeError, ValueError):
            return DeleteDecision(False, "MARKER_INVALID_JSON")
        if not isinstance(content, dict):
            return DeleteDecision(False, "MARKER_INVALID_JSON")
        if content.get("tool") != MARKER_TOOL:
            return DeleteDecision(False, "MARKER_WRONG_TOOL")
        if expected_run_id is not None and content.get("run_id") != expected_run_id:
            return DeleteDecision(False, "RUN_ID_MISMATCH")
        return DeleteDecision(True, "OK", target)
    except OSError as exc:
        return DeleteDecision(False, f"OS_ERROR:{type(exc).__name__}")


# ---------------------------------------------------------------------------
# Phụ thuộc I/O (thay được trong test)
# ---------------------------------------------------------------------------


def pgserver_factory(pgdata: Path | str, cleanup_mode: str | None = "stop") -> Any:
    """``pgserver.get_server``; import trễ để thiếu gói thành ``EmbeddedPgUnavailable``."""
    import pgserver  # noqa: PLC0415 - import trễ có chủ đích

    return pgserver.get_server(pgdata, cleanup_mode=cleanup_mode)


def pgserver_pg_ctl_stop(pgdata: Path) -> None:
    """``pg_ctl -w stop`` từ bản PostgreSQL của pgserver (cho server không còn handle)."""
    import pgserver  # noqa: PLC0415

    pgserver.pg_ctl(["-w", "stop"], pgdata=pgdata, timeout=STOP_TIMEOUT_S)


class ProcessApi(Protocol):
    def state(self, pid: int) -> PidState: ...
    def terminate(self, pid: int) -> None: ...
    def kill(self, pid: int) -> None: ...


class PsutilProcesses:
    """Thao tác tiến trình qua ``psutil`` (phụ thuộc có sẵn của pgserver).

    Chỉ terminate/kill tiến trình có tên ``postgres``: PID trong ``postmaster.pid`` cũ có thể đã
    được hệ điều hành cấp lại cho tiến trình khác.
    """

    def state(self, pid: int) -> PidState:
        try:
            import psutil  # noqa: PLC0415
        except ImportError:
            return "UNKNOWN"
        try:
            proc = psutil.Process(pid)
            if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
                return "NONE"
            name = proc.name().lower()
        except psutil.NoSuchProcess:
            return "NONE"
        except (psutil.AccessDenied, OSError):
            return "UNKNOWN"
        return "POSTGRES" if name in _POSTGRES_PROCESS_NAMES else "OTHER"

    def _signal(self, pid: int, action: str) -> None:
        import psutil  # noqa: PLC0415

        try:
            proc = psutil.Process(pid)
            if proc.name().lower() not in _POSTGRES_PROCESS_NAMES:
                return
            getattr(proc, action)()
        except psutil.NoSuchProcess:
            return

    def terminate(self, pid: int) -> None:
        self._signal(pid, "terminate")

    def kill(self, pid: int) -> None:
        self._signal(pid, "kill")


@contextlib.contextmanager
def _quiet_pgserver_logger() -> Iterator[None]:
    """Tắt tạm logger ``pgserver`` (khi lỗi nó in toàn bộ log postgres và dòng lệnh có cổng)."""
    logger = logging.getLogger("pgserver")
    old_disabled = logger.disabled
    logger.disabled = True
    try:
        yield
    finally:
        logger.disabled = old_disabled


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
    try:
        return True, int(first)
    except ValueError:
        return True, None


# ---------------------------------------------------------------------------
# Embedded_PG_Manager
# ---------------------------------------------------------------------------


class EmbeddedPgManager:
    """Quản lý một Embedded_PG cho một lần chạy (``run_id``) dưới ``pg_root``.

    Trình tự dùng: ``start`` → (runner kết nối) ``server_info`` + ``check_server_info`` → ...
    → ``stop`` (luôn trong ``finally``) → ``delete`` (khi không giữ data dir).
    """

    def __init__(
        self,
        pg_root: Path,
        run_id: str,
        server_factory: Callable[..., Any] = pgserver_factory,
        clock: Callable[[], float] = time.monotonic,
        *,
        sleep: Callable[[float], None] = time.sleep,
        processes: ProcessApi | None = None,
        pg_ctl_stop: Callable[[Path], None] = pgserver_pg_ctl_stop,
        stop_timeout_s: float = STOP_TIMEOUT_S,
        kill_wait_s: float = KILL_WAIT_S,
    ) -> None:
        if not RUN_ID_RE.match(run_id):
            raise ValueError("run_id không đúng định dạng YYYYMMDDTHHMMSS-<8 hex>")
        self.pg_root = Path(pg_root)
        self.run_id = run_id
        self.run_dir = self.pg_root / f"run-{run_id}"
        self.data_dir = self.run_dir / DATA_DIR_NAME
        self._server_factory = server_factory
        self._clock = clock
        self._sleep = sleep
        self._processes: ProcessApi = processes if processes is not None else PsutilProcesses()
        self._pg_ctl_stop = pg_ctl_stop
        self._stop_timeout_s = stop_timeout_s
        self._kill_wait_s = kill_wait_s
        self._server: Any = None
        self._token: str | None = None
        self._start_attempted = False
        self._run_dir_created = False
        self._stop_confirmed = False
        self.last_stop: StopResult | None = None
        self.info: ServerInfo | None = None

    def __repr__(self) -> str:
        return f"EmbeddedPgManager(run_id={self.run_id!r}, running={self._server is not None})"

    # -- trạng thái ------------------------------------------------------

    @property
    def token(self) -> str | None:
        """Token của ``EmbeddedTarget`` đang hiệu lực (``None`` khi chưa start hoặc đã stop)."""
        return self._token

    @property
    def is_running(self) -> bool:
        return self._server is not None

    @property
    def run_dir_created(self) -> bool:
        return self._run_dir_created

    def log_tail(self, max_lines: int = LOG_TAIL_LINES) -> tuple[str, ...]:
        return postgres_log_tail(self.data_dir, min(max_lines, LOG_TAIL_LINES))

    # -- start -----------------------------------------------------------

    def start(self) -> EmbeddedTarget:
        if self._start_attempted:
            raise EmbeddedPgUnavailable("ALREADY_STARTED")
        self._start_attempted = True

        self.pg_root.mkdir(parents=True, exist_ok=True)
        try:
            self.run_dir.mkdir(exist_ok=False)
        except FileExistsError:
            raise EmbeddedPgUnavailable("RUN_DIR_EXISTS") from None
        self._run_dir_created = True

        marker = {
            "tool": MARKER_TOOL,
            "run_id": self.run_id,
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        # File đánh dấu được ghi trước khi data dir tồn tại (Req 17.10).
        with open(self.run_dir / MARKER_NAME, "x", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(marker, ensure_ascii=False, sort_keys=True) + "\n")

        try:
            with _quiet_pgserver_logger():
                server = self._server_factory(self.data_dir, cleanup_mode="stop")
        except ImportError as exc:
            raise EmbeddedPgUnavailable("IMPORT_ERROR", exc.name or type(exc).__name__) from None
        except subprocess.CalledProcessError as exc:
            raise EmbeddedPgUnavailable(
                "START_COMMAND_FAILED", f"returncode={exc.returncode}", self.log_tail()
            ) from None
        except subprocess.TimeoutExpired as exc:
            raise EmbeddedPgUnavailable("START_TIMEOUT", f"timeout={exc.timeout}s", self.log_tail()) from None
        except Exception as exc:  # noqa: BLE001 - mọi lỗi khởi chạy đều là exit 6
            raise EmbeddedPgUnavailable("START_FAILED", type(exc).__name__, self.log_tail()) from None
        self._server = server

        # Server đã chạy: lỗi URI để lại ``self._server`` cho ``stop`` trong ``finally``.
        host, port, user, dbname = parse_server_uri(server.get_uri())
        self._token = secrets.token_hex(16)
        return EmbeddedTarget(host=host, port=port, user=user, dbname=dbname, token=self._token)

    # -- server_info -----------------------------------------------------

    def server_info(self, conn: Any) -> ServerInfo:
        """Đọc phiên bản, ``listen_addresses`` và địa chỉ hba loại ``host*`` qua ``conn``.

        Kết thúc transaction đọc (``rollback``) để runner đặt ``autocommit`` được sau đó.
        """
        cur = conn.cursor()
        try:
            cur.execute(
                "SELECT pg_catalog.version(), pg_catalog.current_setting('server_version'), "
                "pg_catalog.current_setting('server_version_num'), "
                "pg_catalog.current_setting('listen_addresses')"
            )
            row = cur.fetchone()
            if row is None:
                raise EmbeddedPgUnavailable("SERVER_INFO_EMPTY")
            version, server_version, version_num, listen = row
            cur.execute(
                "SELECT type, address, netmask, error FROM pg_catalog.pg_hba_file_rules ORDER BY line_number"
            )
            hba_rows = cur.fetchall()
        finally:
            with contextlib.suppress(Exception):
                cur.close()
        if not getattr(conn, "autocommit", False):
            conn.rollback()

        hba: list[str | None] = []
        for hba_type, address, netmask, error in hba_rows:
            if error is not None:
                hba.append(None)  # dòng hba lỗi: không xác nhận được, coi là không loopback
            elif hba_type is not None and str(hba_type).startswith("host"):
                hba.append(_hba_address(address, netmask))
        listen_text = str(listen or "")
        info = ServerInfo(
            version=str(version),
            server_version=str(server_version),
            server_version_num=int(version_num),
            listen_addresses=tuple(a.strip() for a in listen_text.split(",") if a.strip()),
            hba_addresses=tuple(hba),
        )
        self.info = info
        return info

    # -- stop ------------------------------------------------------------

    def stop(self) -> StopResult:
        """Dừng Embedded_PG (idempotent). Lần gọi sau khi đã dừng trả ``NOT_RUNNING``."""
        if self._stop_confirmed:
            return StopResult(stopped=True, method="NOT_RUNNING", elapsed_s=0.0)
        if not self._run_dir_created:
            result = StopResult(stopped=True, method="NOT_RUNNING", elapsed_s=0.0)
        else:
            result = self._stop_pgdata(self.data_dir, self._server)
        if result.stopped:
            self._stop_confirmed = True
            self._server = None
            self._token = None
        self.last_stop = result
        return result

    def _pid_alive(self, data_dir: Path) -> bool:
        exists, pid = _read_pid(data_dir)
        if not exists:
            return False
        if pid is None:
            return True  # không xác nhận được: coi như còn chạy (không xóa)
        return self._processes.state(pid) in ("POSTGRES", "UNKNOWN")

    def _wait_stopped(self, data_dir: Path, timeout_s: float) -> bool:
        deadline = self._clock() + timeout_s
        while True:
            if not self._pid_alive(data_dir):
                return True
            if self._clock() >= deadline:
                return False
            self._sleep(POLL_INTERVAL_S)

    def _stop_pgdata(self, data_dir: Path, server: Any) -> StopResult:
        started = self._clock()

        def elapsed() -> float:
            return max(0.0, self._clock() - started)

        if server is None and not self._pid_alive(data_dir):
            return StopResult(stopped=True, method="NOT_RUNNING", elapsed_s=elapsed())

        error: str | None = None
        try:
            with _quiet_pgserver_logger():
                if server is not None:
                    server.cleanup()
                else:
                    self._pg_ctl_stop(data_dir)
        except Exception as exc:  # noqa: BLE001 - vẫn chờ rồi terminate/kill
            error = type(exc).__name__

        if self._wait_stopped(data_dir, self._stop_timeout_s):
            return StopResult(stopped=True, method="PG_CTL", elapsed_s=elapsed(), error=error)

        _, pid = _read_pid(data_dir)
        if pid is None or self._processes.state(pid) != "POSTGRES":
            # Không xác định được tiến trình postgres để dừng: không terminate tiến trình lạ.
            return StopResult(stopped=False, method="PG_CTL", elapsed_s=elapsed(), error=error)
        try:
            self._processes.terminate(pid)
        except Exception as exc:  # noqa: BLE001
            error = type(exc).__name__
        if self._wait_stopped(data_dir, self._kill_wait_s):
            return StopResult(stopped=True, method="TERMINATE", elapsed_s=elapsed(), error=error)
        try:
            self._processes.kill(pid)
        except Exception as exc:  # noqa: BLE001
            error = type(exc).__name__
        stopped = self._wait_stopped(data_dir, self._kill_wait_s)
        return StopResult(stopped=stopped, method="KILL", elapsed_s=elapsed(), error=error)

    # -- delete ----------------------------------------------------------

    def delete(self) -> DeleteResult:
        """Xóa run dir của lần chạy này, chỉ khi ``stop`` đã xác nhận và ``safe_to_delete`` cho phép."""
        path = str(self.run_dir)
        if not self._run_dir_created:
            return DeleteResult(path=path, deleted=False, reason="NOT_CREATED")
        if not self._stop_confirmed:
            return DeleteResult(path=path, deleted=False, reason="NOT_STOPPED")
        decision = safe_to_delete(self.run_dir, self.pg_root, self.run_id)
        if not decision.allowed or decision.target is None:
            return DeleteResult(path=path, deleted=False, reason=decision.reason)
        return _rmtree(decision.target, path)

    # -- cleanup_all -----------------------------------------------------

    def cleanup_all(self) -> list[DeleteResult]:
        """Lệnh ``cleanup``: với mỗi ``pg_root/run-*`` có file đánh dấu hợp lệ, dừng server nếu còn
        chạy rồi xóa. Thư mục không có file đánh dấu hợp lệ được liệt kê và giữ nguyên."""
        results: list[DeleteResult] = []
        if not self.pg_root.is_dir():
            return results
        for entry in sorted(self.pg_root.iterdir(), key=lambda p: p.name):
            if not entry.name.startswith("run-"):
                continue
            path = str(entry)
            decision = safe_to_delete(entry, self.pg_root, None)
            if not decision.allowed or decision.target is None:
                results.append(DeleteResult(path=path, deleted=False, reason=decision.reason))
                continue
            stop = self._stop_pgdata(decision.target / DATA_DIR_NAME, None)
            if not stop.stopped:
                results.append(DeleteResult(path=path, deleted=False, reason="NOT_STOPPED", stop=stop))
                continue
            result = _rmtree(decision.target, path)
            results.append(
                DeleteResult(path=result.path, deleted=result.deleted, reason=result.reason, stop=stop)
            )
        return results


def _rmtree(target: Path, path: str) -> DeleteResult:
    try:
        shutil.rmtree(target)
    except OSError as exc:
        return DeleteResult(path=path, deleted=False, reason=f"RMTREE_ERROR:{type(exc).__name__}")
    return DeleteResult(path=path, deleted=not target.exists(), reason=None)
