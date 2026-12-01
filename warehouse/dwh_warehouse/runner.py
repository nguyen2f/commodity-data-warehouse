"""Migration_Runner: áp dụng Migration_Set lên Embedded_PG (Requirement 18).

- Chỉ nhận ``EmbeddedTarget`` do Embedded_PG_Manager tạo: token phải khớp token của manager
  đang chạy, host phải là IP literal loopback. Mọi hostname (kể cả ``localhost``) bị từ chối
  trước khi gọi ``connect`` (``TargetRejected``, exit 3).
- Trước khi kết nối, xóa mọi biến môi trường libpq (tên bắt đầu bằng ``PG``) khỏi môi trường của
  chính tiến trình; tham số kết nối truyền tường minh. Sau khi kết nối, ``inet_server_addr()``
  phải là loopback.
- Mỗi Migration_File chạy trong một transaction: ``autocommit = False``, ``SESSION_SQL``, một
  ``execute`` cho cả file (không truyền tham số), ``commit``. Lỗi PostgreSQL → ``rollback``, ghi
  ``FAILED`` kèm SQLSTATE và ``message_primary``, các file sau ``NOT_RUN``.
- Thông báo lỗi chỉ chứa mã lý do, không chứa host, cổng hay URI.
"""

# Module này không import ``hygiene``, không mở file cấu hình môi trường của repo và không đọc
# biến cấu hình kết nối của database nguồn (Req 18.3). Unit test kiểm tra bằng AST, nên các
# tên đó chỉ được nhắc trong comment, không nằm trong chuỗi literal nào.

from __future__ import annotations

import contextlib
import ipaddress
import os
import secrets
from collections.abc import Callable, Iterable, MutableMapping
from dataclasses import dataclass
from typing import Any

from .migrations import MigrationSet
from .models import AppliedFile, EmbeddedTarget, MigrationFile

__all__ = [
    "APPLICATION_NAME",
    "CONNECT_TIMEOUT_S",
    "LIBPQ_ENV_PREFIX",
    "MESSAGE_MAX_CHARS",
    "SESSION_SQL",
    "ApplyResult",
    "MigrationRunner",
    "TargetRejected",
    "check_target",
    "is_loopback_literal",
    "scrub_libpq_env",
]

LIBPQ_ENV_PREFIX = "PG"
SESSION_SQL = (
    "SET LOCAL search_path = ''",
    "SET LOCAL statement_timeout = '60s'",
    "SET LOCAL lock_timeout = '10s'",
    "SET LOCAL client_min_messages = warning",
)
CONNECT_TIMEOUT_S = 10
APPLICATION_NAME = "dwh_phase2_verify"
SERVER_ADDR_SQL = "SELECT pg_catalog.inet_server_addr()"
MESSAGE_MAX_CHARS = 500


# ---------------------------------------------------------------------------
# Lỗi và kết quả
# ---------------------------------------------------------------------------


class TargetRejected(Exception):
    """Đích kết nối bị guard từ chối (exit 3). ``reason`` là mã lý do, không chứa host."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True)
class ApplyResult:
    """Kết quả áp dụng Migration_Set, một ``AppliedFile`` cho mỗi file theo thứ tự ``NNN``."""

    files: tuple[AppliedFile, ...]

    @property
    def ok(self) -> bool:
        return bool(self.files) and all(f.status == "APPLIED" for f in self.files)

    @property
    def failed(self) -> AppliedFile | None:
        return next((f for f in self.files if f.status == "FAILED"), None)


# ---------------------------------------------------------------------------
# Hàm thuần
# ---------------------------------------------------------------------------


def is_loopback_literal(host: str) -> bool:
    """``True`` khi và chỉ khi ``host`` là IP literal loopback (IPv6 có thể nằm trong ``[]``).

    Hostname (kể cả ``localhost``), chuỗi rỗng, CIDR, khoảng trắng thừa hay kiểu khác ``str``
    đều trả ``False``: hostname có thể bị file hosts hoặc DNS chuyển hướng.
    """
    if not isinstance(host, str):
        return False
    text = host
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    if not text:
        return False
    try:
        return ipaddress.ip_address(text).is_loopback
    except ValueError:
        return False


def check_target(target: EmbeddedTarget, manager_token: str | None) -> None:
    """Guard thuần trước khi kết nối; raise ``TargetRejected`` khi đích không hợp lệ.

    Chấp nhận khi và chỉ khi ``target`` là ``EmbeddedTarget``, token khác rỗng và bằng token của
    manager, host là IP literal loopback, port trong 1..65535, user và dbname khác rỗng.
    """
    if not isinstance(target, EmbeddedTarget):
        raise TargetRejected("NOT_EMBEDDED_TARGET")
    token = target.token
    if not isinstance(manager_token, str) or not manager_token:
        raise TargetRejected("MANAGER_NOT_RUNNING")
    if not isinstance(token, str) or not token:
        raise TargetRejected("TOKEN_MISSING")
    if not secrets.compare_digest(token.encode("utf-8"), manager_token.encode("utf-8")):
        raise TargetRejected("TOKEN_MISMATCH")
    if not is_loopback_literal(target.host):
        raise TargetRejected("HOST_NOT_LOOPBACK_LITERAL")
    port = target.port
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise TargetRejected("BAD_PORT")
    if not isinstance(target.user, str) or not target.user:
        raise TargetRejected("BAD_USER")
    if not isinstance(target.dbname, str) or not target.dbname:
        raise TargetRejected("BAD_DBNAME")


def scrub_libpq_env(environ: MutableMapping[str, str] | None = None) -> list[str]:
    """Xóa mọi khóa bắt đầu bằng ``PG`` (không phân biệt hoa thường, vì tên biến môi trường trên
    Windows không phân biệt hoa thường) khỏi ``environ`` (mặc định: môi trường của tiến trình).

    Chỉ duyệt tên khóa, không đọc giá trị của khóa nào. Trả danh sách tên đã xóa (đã sắp xếp).
    """
    env = os.environ if environ is None else environ
    names = sorted(k for k in list(env) if k.upper().startswith(LIBPQ_ENV_PREFIX))
    for name in names:
        with contextlib.suppress(KeyError):
            del env[name]
    return names


def _server_addr_is_loopback(value: Any) -> bool:
    """Giá trị ``inet_server_addr()``: ``None`` (kết nối socket) hoặc không phải IP → ``False``."""
    if value is None:
        return False
    text = str(value).strip()
    if not text:
        return False
    try:
        if "/" in text:
            return ipaddress.ip_interface(text).ip.is_loopback
        return ipaddress.ip_address(text).is_loopback
    except ValueError:
        return False


def _short_message(exc: BaseException) -> str:
    """``diag.message_primary`` (không dùng ``diag.context`` vì có thể chứa câu lệnh dài);
    thiếu thì dùng tên lớp exception."""
    diag = getattr(exc, "diag", None)
    message = getattr(diag, "message_primary", None) if diag is not None else None
    if not message:
        message = type(exc).__name__
    message = str(message)
    return message if len(message) <= MESSAGE_MAX_CHARS else message[: MESSAGE_MAX_CHARS - 1] + "…"


def _pgcode(exc: BaseException) -> str | None:
    code = getattr(exc, "pgcode", None)
    return str(code) if code else None


# ---------------------------------------------------------------------------
# Phụ thuộc psycopg2 (import trễ: libpq chỉ được nạp sau khi môi trường đã được dọn)
# ---------------------------------------------------------------------------


def _psycopg2_connect(**kwargs: Any) -> Any:
    import psycopg2  # noqa: PLC0415 - import trễ có chủ đích

    return psycopg2.connect(**kwargs)


def _psycopg2_error() -> type[BaseException]:
    import psycopg2  # noqa: PLC0415

    return psycopg2.Error


def _ordered_files(mset: MigrationSet | Iterable[MigrationFile]) -> list[MigrationFile]:
    if isinstance(mset, MigrationSet):
        if mset.violations:
            raise ValueError("Migration_Set có vi phạm tên hoặc mã hóa; không file nào được áp dụng")
        files = list(mset.files)
    else:
        files = list(mset)
    return sorted(files, key=lambda f: f.number)


# ---------------------------------------------------------------------------
# Migration_Runner
# ---------------------------------------------------------------------------


class MigrationRunner:
    """Áp dụng Migration_Set lên Embedded_PG qua đúng một connection.

    ``manager``: đối tượng có thuộc tính ``token`` (``EmbeddedPgManager``); token được đọc lại ở
    mỗi lần ``connect`` nên sau khi manager dừng, mọi kết nối mới bị từ chối.
    ``connect``: thay ``psycopg2.connect`` trong test. ``environ``: môi trường cần dọn biến libpq
    (mặc định: môi trường của tiến trình tại thời điểm gọi).
    """

    def __init__(
        self,
        target: EmbeddedTarget,
        manager: Any,
        connect: Callable[..., Any] | None = None,
        *,
        environ: MutableMapping[str, str] | None = None,
        error_class: type[BaseException] | None = None,
    ) -> None:
        self._target = target
        self._manager = manager
        self._connect = connect if connect is not None else _psycopg2_connect
        self._environ = environ
        self._error_class = error_class
        self._conn: Any = None
        self.scrubbed_env: list[str] = []

    def __repr__(self) -> str:
        return f"MigrationRunner(connected={self._conn is not None})"

    @property
    def connection(self) -> Any:
        return self._conn

    def _pg_error(self) -> type[BaseException]:
        if self._error_class is None:
            self._error_class = _psycopg2_error()
        return self._error_class

    # -- connect ---------------------------------------------------------

    def connect(self) -> Any:
        """Guard → dọn biến libpq → kết nối tường minh → ``inet_server_addr()`` phải loopback.

        Gọi lại khi đã kết nối thì trả connection hiện có. Kết thúc transaction đọc (``rollback``)
        để ``apply`` đặt ``autocommit`` được.
        """
        if self._conn is not None:
            return self._conn
        check_target(self._target, getattr(self._manager, "token", None))
        self.scrubbed_env = scrub_libpq_env(self._environ)
        t = self._target
        conn = self._connect(
            host=t.host,
            port=t.port,
            user=t.user,
            dbname=t.dbname,
            connect_timeout=CONNECT_TIMEOUT_S,
            application_name=APPLICATION_NAME,
        )
        try:
            cur = conn.cursor()
            try:
                cur.execute(SERVER_ADDR_SQL)
                row = cur.fetchone()
            finally:
                with contextlib.suppress(Exception):
                    cur.close()
            if not getattr(conn, "autocommit", False):
                conn.rollback()
            if row is None or not _server_addr_is_loopback(row[0]):
                raise TargetRejected("SERVER_ADDR_NOT_LOOPBACK")
        except BaseException:
            with contextlib.suppress(Exception):
                conn.close()
            raise
        self._conn = conn
        return conn

    def close(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()

    # -- apply -----------------------------------------------------------

    def apply(self, mset: MigrationSet | Iterable[MigrationFile]) -> ApplyResult:
        """Áp dụng các file theo ``NNN`` tăng dần, mỗi file một transaction; dừng ở file lỗi."""
        files = _ordered_files(mset)
        conn = self.connect()
        pg_error = self._pg_error()
        results: list[AppliedFile] = []
        failed = False
        for f in files:
            if failed:
                results.append(AppliedFile(f.name, f.sha256, "NOT_RUN", None, None))
                continue
            try:
                self._apply_one(conn, f)
            except pg_error as exc:
                with contextlib.suppress(Exception):
                    conn.rollback()
                results.append(AppliedFile(f.name, f.sha256, "FAILED", _pgcode(exc), _short_message(exc)))
                failed = True
            except BaseException:
                with contextlib.suppress(Exception):
                    conn.rollback()
                raise
            else:
                results.append(AppliedFile(f.name, f.sha256, "APPLIED", None, None))
        return ApplyResult(tuple(results))

    @staticmethod
    def _apply_one(conn: Any, f: MigrationFile) -> None:
        conn.autocommit = False
        cur = conn.cursor()
        try:
            for stmt in SESSION_SQL:
                cur.execute(stmt)
            # Không truyền tham số: psycopg2 không xử lý ``%`` trong văn bản file.
            cur.execute(f.sql)
        finally:
            with contextlib.suppress(Exception):
                cur.close()
        conn.commit()
