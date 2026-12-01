"""Kết nối read-only tới CCP_DB (Req 2.1–2.8, 3.2, 3.3; design D2, D3, D17).

Các lớp bảo vệ (design D2):

1. Tham số session qua ``options``: ``default_transaction_read_only=on``,
   ``statement_timeout=30s``, ``lock_timeout=5s``; ``application_name`` qua tham số libpq.
2. ``conn.set_session(readonly=True, autocommit=True)`` (D3: mỗi câu lệnh là một
   transaction read-only riêng, không giữ snapshot/lock lâu).
3. Chạy các câu ``SHOW`` của Q00 và xác nhận ``transaction_read_only = on`` **trước** truy vấn
   khám phá đầu tiên; khác ``on`` thì đóng kết nối và raise ``SourceUnavailable``.
4. ``GuardedCursor``: mọi câu lệnh được ``mogrify`` thành chuỗi cuối cùng, kiểm tra bằng
   ``sql_guard`` rồi mới gửi đúng chuỗi đó tới driver. ``executemany``, ``callproc``,
   ``copy_*`` luôn bị từ chối.
5. Collector chỉ gọi ``ReadOnlySession.query``; identifier động đi qua ``sql.Identifier``,
   giá trị qua bind param, đoạn SQL động phải là ``sql.Composable`` (Req 3.3).

Không nhánh nào phụ thuộc ``is_superuser`` (Req 2.7); giá trị chỉ được ghi nhận (Req 2.8).

Kiểm tra thêm ``standard_conforming_strings``: tokenizer của ``sql_guard`` giả định
``standard_conforming_strings = on`` (trong ``'...'`` dấu ``\\`` là ký tự thường). Nếu server
trả giá trị khác ``on``, hoặc Q00 không có câu ``SHOW standard_conforming_strings``, phiên
không đạt điều kiện mà guard đã được kiểm chứng; tool đóng kết nối và raise
``SourceUnavailable("READONLY_NOT_CONFIRMED")`` (exit 6) thay vì chạy tiếp. Đây là lựa chọn
fail-closed: không có câu lệnh khám phá nào được chạy trên phiên chưa xác nhận đủ điều kiện.

Nguồn SQL (``SqlSource``) được inject: ``SqlSource(qid) -> list[str]`` trả các câu lệnh
(chưa ghép identifier) của ``qid``. Mặc định là ``default_sql_source``, ủy quyền cho
``dwh_discovery.sql_catalog.statements(qid)`` (nạp file lúc chạy). Các câu Q00 được nạp
**trước** khi mở kết nối, nên thiếu catalog không bao giờ để lại kết nối mở.
``ReadOnlySession.query`` kiểm tra lời gọi bằng ``sql_catalog.validate_call`` (placeholder,
fragment cố định, bind param) trước khi ghép và gửi qua ``GuardedCursor``.

Chế độ ``--docs-only`` không được import module này (module import ``psycopg2`` ở mức module).
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import psycopg2
import psycopg2.extensions
from psycopg2 import errors as pg_errors
from psycopg2 import sql

from . import sql_catalog
from .errors import QueryTimeout
from .masking import mask
from .models import DbStatus, DbTarget
from .sql_guard import GuardTokenizeError, GuardViolation, assert_allowed, tokenize

__all__ = [
    "APPLICATION_NAME",
    "CONNECT_TIMEOUT_SECONDS",
    "LOCK_TIMEOUT",
    "QID_SESSION_CHECKS",
    "QID_VERSION",
    "REQUIRED_SESSION_VALUES",
    "SESSION_OPTIONS",
    "STATEMENT_TIMEOUT",
    "GuardedCursor",
    "GuardedCursorProxy",
    "QueryError",
    "QueryTimeout",
    "ReadOnlySession",
    "SessionInfo",
    "SourceUnavailable",
    "SqlSource",
    "SqlSourceUnavailable",
    "classify_connect_error",
    "compose_statement",
    "connect_kwargs",
    "default_sql_source",
    "guarded_execute",
    "open_readonly",
]

# ---------------------------------------------------------------------------
# Hằng số phiên (Req 2.2, 2.6)
# ---------------------------------------------------------------------------

APPLICATION_NAME = "dwh_phase1_discovery"
CONNECT_TIMEOUT_SECONDS = 15
STATEMENT_TIMEOUT = "30s"
LOCK_TIMEOUT = "5s"
SESSION_OPTIONS = (
    f"-c default_transaction_read_only=on -c statement_timeout={STATEMENT_TIMEOUT} "
    f"-c lock_timeout={LOCK_TIMEOUT}"
)
# Mã hóa client cố định để chuỗi sau ``mogrify`` luôn decode được bằng UTF-8 trong guard.
CLIENT_ENCODING = "UTF8"

QID_SESSION_CHECKS = "Q00_session_checks"
QID_VERSION = "Q00_version"

# Tham số phải có trong Q00 và giá trị bắt buộc (so sánh lower-case sau strip).
# transaction_read_only luôn được kiểm tra đầu tiên.
REQUIRED_SESSION_VALUES: dict[str, str] = {
    "transaction_read_only": "on",
    "standard_conforming_strings": "on",
}

_FORBIDDEN_METHOD = "FORBIDDEN_CURSOR_METHOD"

# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class SourceUnavailable(Exception):
    """CCP_DB không dùng được: ``UNREACHABLE``, ``CONNECT_FAILED``, ``READONLY_NOT_CONFIRMED``.

    ``detail_masked`` đã đi qua ``mask()``; không bao giờ chứa password.
    """

    def __init__(self, status: DbStatus, detail_masked: str | None = None) -> None:
        if status not in ("UNREACHABLE", "CONNECT_FAILED", "READONLY_NOT_CONFIRMED"):
            raise ValueError(f"status không hợp lệ cho SourceUnavailable: {status}")
        self.status: DbStatus = status
        self.detail_masked = detail_masked
        msg = f"CCP_DB {status}"
        if detail_masked:
            msg += f": {detail_masked}"
        super().__init__(msg)


# ``QueryTimeout`` được định nghĩa trong ``errors.py`` (không phụ thuộc psycopg2) và
# re-export ở đây; xem import ở đầu module.


class QueryError(Exception):
    """Lỗi DB khác khi chạy một query (không phải timeout, không phải mất kết nối)."""

    def __init__(self, qid: str, detail_masked: str | None = None) -> None:
        self.qid = qid
        self.detail_masked = detail_masked
        super().__init__(f"{qid} lỗi" + (f": {detail_masked}" if detail_masked else ""))


class SqlSourceUnavailable(RuntimeError):
    """Không nạp được SQL cho một qid (catalog chưa có hoặc qid không tồn tại)."""


# ---------------------------------------------------------------------------
# Guarded execution
# ---------------------------------------------------------------------------


def guarded_execute(
    mogrify: Callable[[Any, Any], Any],
    execute: Callable[[Any], Any],
    query: Any,
    vars: Any = None,
    secrets: Iterable[str] = (),
) -> Any:
    """``mogrify`` → ``sql_guard`` → ``execute(chuỗi đã kiểm)``.

    Chuỗi gửi tới driver chính là chuỗi đã được guard kiểm tra; ``execute`` được gọi không
    kèm tham số nên driver không ghép thêm gì. Bị từ chối thì raise ``GuardViolation`` và
    ``execute`` không được gọi.
    """
    final = mogrify(query, vars)
    assert_allowed(final, secrets)
    return execute(final)


class _GuardMixin:
    """Các method luôn bị từ chối, dùng chung cho cursor thật và proxy."""

    def executemany(self, *args: Any, **kwargs: Any) -> Any:
        raise GuardViolation(f"{_FORBIDDEN_METHOD}:executemany")

    def callproc(self, *args: Any, **kwargs: Any) -> Any:
        raise GuardViolation(f"{_FORBIDDEN_METHOD}:callproc")

    def copy_from(self, *args: Any, **kwargs: Any) -> Any:
        raise GuardViolation(f"{_FORBIDDEN_METHOD}:copy_from")

    def copy_to(self, *args: Any, **kwargs: Any) -> Any:
        raise GuardViolation(f"{_FORBIDDEN_METHOD}:copy_to")

    def copy_expert(self, *args: Any, **kwargs: Any) -> Any:
        raise GuardViolation(f"{_FORBIDDEN_METHOD}:copy_expert")


class GuardedCursor(_GuardMixin, psycopg2.extensions.cursor):
    """Cursor psycopg2 chỉ gửi Allowed_Statement (Req 3.1, 3.2).

    Dùng qua ``psycopg2.connect(..., cursor_factory=GuardedCursor)``.
    """

    def execute(self, query: Any, vars: Any = None) -> None:  # type: ignore[override]
        guarded_execute(
            self.mogrify,
            lambda final: psycopg2.extensions.cursor.execute(self, final),
            query,
            vars,
        )


class GuardedCursorProxy(_GuardMixin):
    """Bọc một cursor bất kỳ có ``mogrify``/``execute`` (ví dụ ``FakeDriverCursor``).

    Dùng cho test không có driver thật, và làm lớp bảo vệ dự phòng khi ``conn.cursor()`` không
    trả ``GuardedCursor``. Chỉ ``execute`` được chuyển tiếp sau khi qua guard; các thuộc tính
    đọc kết quả (``description``, ``fetchall``...) được chuyển tiếp nguyên vẹn.
    """

    def __init__(self, inner: Any, secrets: Iterable[str] = ()) -> None:
        self._inner = inner
        self._secrets = tuple(s for s in secrets if s)

    def execute(self, query: Any, vars: Any = None) -> Any:
        return guarded_execute(self._inner.mogrify, self._inner.execute, query, vars, self._secrets)

    def __getattr__(self, name: str) -> Any:
        if name in ("executemany", "callproc", "copy_from", "copy_to", "copy_expert"):
            raise GuardViolation(f"{_FORBIDDEN_METHOD}:{name}")  # pragma: no cover - mixin bắt trước
        return getattr(self._inner, name)


# ---------------------------------------------------------------------------
# Nguồn SQL và ghép câu lệnh
# ---------------------------------------------------------------------------

SqlSource = Callable[[str], Sequence[str]]


def default_sql_source(qid: str) -> list[str]:
    """Nạp câu lệnh của ``qid`` từ file ``discovery/sql/<qid>.sql`` qua ``sql_catalog``."""
    return sql_catalog.statements(qid)


def _load(source: SqlSource, qid: str) -> list[str]:
    try:
        stmts = [s for s in source(qid) if s and s.strip()]
    except SqlSourceUnavailable:
        raise
    except Exception as exc:  # qid không tồn tại, lỗi đọc file...
        raise SqlSourceUnavailable(f"không nạp được SQL cho {qid}: {type(exc).__name__}") from exc
    if not stmts:
        raise SqlSourceUnavailable(f"không có câu lệnh nào cho {qid}")
    return stmts


def _as_identifier(name: str, value: Any) -> sql.Composable:
    if isinstance(value, sql.Identifier):
        return value
    if isinstance(value, str):
        return sql.Identifier(value)
    if isinstance(value, tuple) and value and all(isinstance(p, str) for p in value):
        return sql.Identifier(*value)
    raise TypeError(f"identifier '{name}' phải là str, tuple[str, ...] hoặc sql.Identifier")


def compose_statement(
    text: str,
    idents: Mapping[str, Any] | None = None,
    fragments: Mapping[str, Any] | None = None,
) -> sql.Composed:
    """Ghép ``{placeholder}`` của ``text`` (Req 3.3).

    - ``idents``: tên → ``sql.Identifier`` (chuỗi được quote bằng cơ chế của psycopg2).
    - ``fragments``: tên → ``sql.Composable`` (đoạn SQL dựng từ hằng cố định của
      ``sql_catalog``); chuỗi thô bị từ chối để không có đường ghép văn bản tự do.
    - Bind param ``%(name)s`` được giữ nguyên để driver ghép khi ``mogrify``.
    """
    idents = dict(idents or {})
    fragments = dict(fragments or {})
    overlap = set(idents) & set(fragments)
    if overlap:
        raise ValueError(f"placeholder trùng giữa idents và fragments: {sorted(overlap)}")
    args: dict[str, sql.Composable] = {k: _as_identifier(k, v) for k, v in idents.items()}
    for k, v in fragments.items():
        if not isinstance(v, sql.Composable):
            raise TypeError(f"fragment '{k}' phải là psycopg2.sql.Composable")
        args[k] = v
    return sql.SQL(text).format(**args)


# ---------------------------------------------------------------------------
# Kết nối
# ---------------------------------------------------------------------------


def connect_kwargs(target: DbTarget) -> dict[str, Any]:
    """Tham số ``psycopg2.connect`` (Req 2.2, 2.6). Chứa password: không log."""
    return {
        "host": target.host,
        "port": target.port,
        "dbname": target.dbname,
        "user": target.user,
        "password": target.password,
        "connect_timeout": CONNECT_TIMEOUT_SECONDS,
        "application_name": APPLICATION_NAME,
        "options": SESSION_OPTIONS,
        "client_encoding": CLIENT_ENCODING,
        "cursor_factory": GuardedCursor,
    }


_UNREACHABLE_MARKERS = (
    "timeout expired",
    "timed out",
    "could not connect to server",
    "connection refused",
    "no route to host",
    "network is unreachable",
    "could not translate host name",
    "name or service not known",
    "nodename nor servname",
    "unknown host",
    "host is down",
)


def classify_connect_error(exc: BaseException, elapsed: float | None = None) -> DbStatus:
    """Timeout/không tới được host → ``UNREACHABLE``; xác thực/lỗi khác → ``CONNECT_FAILED``."""
    if elapsed is not None and elapsed >= CONNECT_TIMEOUT_SECONDS - 0.5:
        return "UNREACHABLE"
    if isinstance(exc, (TimeoutError, ConnectionRefusedError)):
        return "UNREACHABLE"
    text = str(exc).lower()
    if any(m in text for m in _UNREACHABLE_MARKERS):
        return "UNREACHABLE"
    return "CONNECT_FAILED"


def _detail(exc: BaseException, secrets: Iterable[str]) -> str:
    text = str(exc).strip() or type(exc).__name__
    return mask(f"{type(exc).__name__}: {text}", secrets)


def _safe_close(conn: Any) -> None:
    try:
        conn.close()
    except Exception:
        pass


def _is_timeout(exc: BaseException) -> str | None:
    if isinstance(exc, pg_errors.QueryCanceled):
        return "STATEMENT"
    if isinstance(exc, pg_errors.LockNotAvailable):
        return "LOCK"
    return None


def _show_param(stmt: str) -> str:
    """Tên tham số của câu ``SHOW <param>[;]`` (raise ``SqlSourceUnavailable`` nếu không phải)."""
    try:
        tokens = tokenize(stmt)
    except GuardTokenizeError as exc:
        raise SqlSourceUnavailable(f"{QID_SESSION_CHECKS}: câu lệnh không tokenize được") from exc
    if tokens and tokens[-1].is_punct(";"):
        tokens = tokens[:-1]
    if len(tokens) != 2 or not tokens[0].is_word("show") or tokens[1].kind != "WORD":
        raise SqlSourceUnavailable(f"{QID_SESSION_CHECKS}: chỉ được chứa câu SHOW <param>")
    return tokens[1].folded


@dataclass
class SessionInfo:
    """Thông tin phiên ghi nhận sau khi xác nhận read-only (Req 2.5, 2.8)."""

    dbname: str | None
    server_version: str | None
    version: str | None
    discovered_at: Any  # datetime từ now()
    is_superuser: bool | None  # chỉ ghi nhận, không có nhánh nào dựa vào giá trị này
    session_settings: dict[str, str] = field(default_factory=dict)


def _parse_on_off(value: str | None) -> bool | None:
    if value is None:
        return None
    v = value.strip().lower()
    if v == "on":
        return True
    if v == "off":
        return False
    return None


class ReadOnlySession:
    """Phiên read-only đã xác nhận. ``query`` là API duy nhất cho collector.

    Tạo bằng ``open_readonly``. Hỗ trợ kết nối lại **một lần** cho cả phiên khi mất kết nối;
    lần kết nối lại lặp lại toàn bộ bước xác nhận read-only.
    """

    MAX_RECONNECTS = 1

    def __init__(
        self,
        target: DbTarget,
        *,
        secrets: Iterable[str] = (),
        sql_source: SqlSource | None = None,
        connect: Callable[..., Any] | None = None,
    ) -> None:
        self._target = target
        self._secrets: tuple[str, ...] = tuple(
            dict.fromkeys(s for s in (target.password, *secrets) if s)
        )
        self._sql_source: SqlSource = sql_source or default_sql_source
        self._connect = connect or psycopg2.connect
        self._conn: Any = None
        self._reconnects_left = self.MAX_RECONNECTS
        self.info: SessionInfo | None = None
        self.timings: list[tuple[str, float]] = []  # (qid, giây) cho mỗi lần query thành công

    # -- vòng đời ---------------------------------------------------------

    @property
    def secrets(self) -> tuple[str, ...]:
        return self._secrets

    @property
    def reconnects_used(self) -> int:
        return self.MAX_RECONNECTS - self._reconnects_left

    def establish(self) -> SessionInfo:
        """Mở kết nối và xác nhận read-only (Req 2.2–2.6, 2.8). Raise ``SourceUnavailable``."""
        # Nạp SQL trước khi kết nối: thiếu catalog thì không mở kết nối nào.
        check_stmts = _load(self._sql_source, QID_SESSION_CHECKS)
        version_stmts = _load(self._sql_source, QID_VERSION)
        if len(version_stmts) != 1:
            raise SqlSourceUnavailable(f"{QID_VERSION} phải có đúng một câu lệnh")
        ordered = self._order_checks(check_stmts)

        started = time.monotonic()
        try:
            conn = self._connect(**connect_kwargs(self._target))
        except Exception as exc:
            elapsed = time.monotonic() - started
            raise SourceUnavailable(
                classify_connect_error(exc, elapsed), _detail(exc, self._secrets)
            ) from None

        try:
            conn.set_session(readonly=True, autocommit=True)
            settings = self._run_session_checks(conn, ordered)
            rows = self._rows(conn, version_stmts[0], None)
        except (SourceUnavailable, SqlSourceUnavailable):
            _safe_close(conn)
            raise
        except GuardViolation as exc:
            _safe_close(conn)
            raise GuardViolation(exc.reason, exc.sql, self._secrets) from None
        except Exception as exc:
            _safe_close(conn)
            raise SourceUnavailable("CONNECT_FAILED", _detail(exc, self._secrets)) from None

        row = rows[0] if rows else {}
        self._conn = conn
        self.info = SessionInfo(
            dbname=_str_or_none(row.get("db_name")),
            server_version=settings.get("server_version"),
            version=_str_or_none(row.get("version")),
            discovered_at=row.get("discovered_at"),
            is_superuser=_parse_on_off(settings.get("is_superuser")),
            session_settings=settings,
        )
        return self.info

    def close(self) -> None:
        if self._conn is not None:
            _safe_close(self._conn)
            self._conn = None

    def __enter__(self) -> "ReadOnlySession":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # -- query ------------------------------------------------------------

    def query(
        self,
        qid: str,
        params: Mapping[str, Any] | None = None,
        idents: Mapping[str, Any] | None = None,
        fragments: Mapping[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Chạy câu lệnh duy nhất của ``qid`` qua ``GuardedCursor``; trả list dict theo tên cột.

        Raise ``QueryTimeout`` (QueryCanceled/LockNotAvailable), ``QueryError`` (lỗi DB khác),
        ``GuardViolation`` (câu lệnh bị từ chối, SQL đã mask), ``SourceUnavailable`` (mất kết nối
        và kết nối lại không thành công hoặc đã dùng hết lượt).
        """
        if self._conn is None:
            raise RuntimeError("ReadOnlySession chưa được mở (gọi open_readonly)")
        statement, bind = self.prepare(qid, params, idents, fragments)

        while True:
            started = time.perf_counter()
            try:
                rows = self._rows(self._conn, statement, bind)
            except GuardViolation as exc:
                raise GuardViolation(exc.reason, exc.sql, self._secrets) from None
            except Exception as exc:
                kind = _is_timeout(exc)
                if kind is not None:
                    raise QueryTimeout(qid, _detail(exc, self._secrets), kind=kind) from None
                if not self._connection_lost(exc):
                    raise QueryError(qid, _detail(exc, self._secrets)) from None
                if self._reconnects_left <= 0:
                    self.close()
                    raise SourceUnavailable("UNREACHABLE", _detail(exc, self._secrets)) from None
                self._reconnects_left -= 1
                self.close()
                self.establish()  # lặp lại xác nhận read-only; lỗi → SourceUnavailable
                continue
            self.timings.append((qid, time.perf_counter() - started))
            return rows

    def prepare(
        self,
        qid: str,
        params: Mapping[str, Any] | None = None,
        idents: Mapping[str, Any] | None = None,
        fragments: Mapping[str, Any] | None = None,
    ) -> tuple[sql.Composable, dict[str, Any] | None]:
        """Nạp câu lệnh của ``qid`` từ nguồn SQL, kiểm tra lời gọi và ghép placeholder.

        Trả ``(statement, bind)`` để ``GuardedCursor.execute`` mogrify + guard. Không cần kết nối.
        ``CatalogError`` (placeholder/fragment/bind param không khớp) được raise nguyên vẹn.
        """
        stmts = _load(self._sql_source, qid)
        if len(stmts) != 1:
            raise SqlSourceUnavailable(f"{qid} phải có đúng một câu lệnh cho query()")
        text = stmts[0]
        sql_catalog.validate_call(text, params, idents, fragments)
        statement: sql.Composable = compose_statement(text, idents, fragments)
        bind = dict(params) if params else None
        if bind is not None:
            # Driver diễn giải '%' sau khi ghép: escape '%' nằm trong identifier.
            statement = sql_catalog.escape_percent_in_identifiers(statement)
        return statement, bind

    # -- nội bộ -----------------------------------------------------------

    def _connection_lost(self, exc: BaseException) -> bool:
        if isinstance(exc, psycopg2.InterfaceError):
            return True
        if isinstance(exc, psycopg2.OperationalError):
            return bool(getattr(self._conn, "closed", 0))
        return False

    @staticmethod
    def _order_checks(stmts: list[str]) -> list[tuple[str, str]]:
        """(param, câu lệnh); ``transaction_read_only`` đứng đầu, còn lại giữ thứ tự catalog."""
        pairs = [(_show_param(s), s) for s in stmts]
        params = [p for p, _ in pairs]
        missing = [p for p in REQUIRED_SESSION_VALUES if p not in params]
        if missing:
            # Fail-closed: không kiểm tra được điều kiện bắt buộc thì không mở phiên.
            raise SourceUnavailable(
                "READONLY_NOT_CONFIRMED",
                f"{QID_SESSION_CHECKS} thiếu SHOW cho: {', '.join(missing)}",
            )
        first = [pr for pr in pairs if pr[0] == "transaction_read_only"][:1]
        rest = [pr for pr in pairs if pr is not first[0]]
        return first + rest

    def _run_session_checks(self, conn: Any, ordered: list[tuple[str, str]]) -> dict[str, str]:
        settings: dict[str, str] = {}
        for param, stmt in ordered:
            rows = self._rows(conn, stmt, None)
            value = _first_value(rows)
            settings[param] = value if value is not None else ""
            expected = REQUIRED_SESSION_VALUES.get(param)
            if expected is not None and (value or "").strip().lower() != expected:
                # Req 2.4: đóng kết nối (caller đóng) và dừng với lý do rõ ràng.
                raise SourceUnavailable(
                    "READONLY_NOT_CONFIRMED",
                    f"SHOW {param} trả '{mask(value or '', self._secrets)}', yêu cầu '{expected}'",
                )
        return settings

    def _cursor(self, conn: Any) -> Any:
        cur = conn.cursor()
        if isinstance(cur, (GuardedCursor, GuardedCursorProxy)):
            return cur
        # Lớp dự phòng: cursor không phải GuardedCursor vẫn phải qua guard.
        return GuardedCursorProxy(cur, self._secrets)

    def _rows(self, conn: Any, statement: Any, params: Any) -> list[dict[str, Any]]:
        cur = self._cursor(conn)
        try:
            cur.execute(statement, params)
            description = cur.description
            if description is None:
                return []
            names = [d[0] for d in description]
            return [dict(zip(names, r)) if not isinstance(r, Mapping) else dict(r)
                    for r in cur.fetchall()]
        finally:
            try:
                cur.close()
            except Exception:
                pass


def _first_value(rows: list[dict[str, Any]]) -> str | None:
    if not rows:
        return None
    values = list(rows[0].values())
    if not values or values[0] is None:
        return None
    return str(values[0])


def _str_or_none(value: Any) -> str | None:
    return None if value is None else str(value)


def open_readonly(
    target: DbTarget,
    *,
    secrets: Iterable[str] = (),
    sql_source: SqlSource | None = None,
    connect: Callable[..., Any] | None = None,
) -> ReadOnlySession:
    """Mở ``ReadOnlySession`` tới CCP_DB (target duy nhất của Phase 1, Req 2.1).

    Thứ tự: nạp Q00 → ``connect`` (``connect_kwargs``) → ``set_session(readonly=True,
    autocommit=True)`` → ``SHOW transaction_read_only`` (phải ``on``) → các ``SHOW`` còn lại
    của Q00 (gồm ``is_superuser``, ``server_version``, ``standard_conforming_strings``) →
    ``Q00_version``. Raise ``SourceUnavailable`` với thông điệp đã mask.

    ``secrets``: Secret bổ sung cần mask (ví dụ ``AppConfig.secrets``); password của
    ``target`` luôn được mask. ``connect`` mặc định là ``psycopg2.connect`` (test inject fake).
    """
    session = ReadOnlySession(target, secrets=secrets, sql_source=sql_source, connect=connect)
    session.establish()
    return session
