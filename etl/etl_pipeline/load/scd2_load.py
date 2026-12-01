"""Nạp ``dwh.dim_member`` theo SCD_Type_2 (DP-5, DP-10, D11; Req 11.1–11.6).

Quy trình cho mỗi ``member_code`` của nguồn:

1. ``read_member_versions(conn)`` đọc mọi phiên bản hiện có (trừ Unknown_Member ``-1``).
2. ``plan_scd2(rows, versions, now)`` (thuần) gọi ``transform.scd2.decide_scd2`` với phiên bản
   hiện hành và bộ thuộc tính theo dõi (``member_name``, ``company_name``, ``status_code``):
   ``NEW_MEMBER`` / ``NO_CHANGE`` / ``NEW_VERSION``.
3. ``apply_scd2(conn, changes, job_id)`` thực hiện bằng SQL, theo đúng thứ tự:
   - ``NEW_VERSION``: **đóng** phiên bản hiện hành trước (``effective_to = now``,
     ``is_current = false``), rồi **mở** phiên bản mới (``effective_from = now``,
     ``effective_to = NULL``, ``is_current = true``). Đóng trước để partial unique index
     ``ux_dim_member_current`` không bao giờ thấy hai phiên bản hiện hành. Câu đóng phải chạm đúng
     một dòng, nếu không thì raise (phiên bản đã đổi ngoài dự kiến).
   - ``NEW_MEMBER``: mở phiên bản đầu. ``effective_from`` = ``source_created_at`` của nguồn khi có
     và không muộn hơn ``now``, ngược lại ``now`` (D11: thời điểm nạp đầu hoặc ngày tạo nguồn).
   - ``NO_CHANGE``: không tạo phiên bản (Req 11.4, 11.6). Cột không theo dõi (ví dụ
     ``source_last_change``) của phiên bản hiện hành được ghi đè tại chỗ chỉ khi giá trị khác.

Mỗi lần nạp vì thế giữ bất biến một phiên bản hiện hành cho mỗi mã (Req 11.5) và tôn trọng
``ck_dim_member_effective_range``, ``ck_dim_member_current_open``,
``uq_dim_member_code_effective_from``. Executor không commit; Pipeline bọc cả bảng trong một
transaction (Req 15.1).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from psycopg2 import sql

from ..transform.scd2 import (
    NEW_MEMBER,
    NEW_VERSION,
    NO_CHANGE,
    TRACKED_ATTRIBUTES,
    MemberVersion,
    Scd2Decision,
    current_version,
    decide_scd2,
)
from .common import AUDIT_COLUMNS, DIM_MEMBER, UNKNOWN_KEY, Statement, check_identifiers, dwh_table
from .staging import row_values

__all__ = [
    "FIRST_FROM_COLUMN",
    "MEMBER_KEY_COLUMN",
    "SCD2_COLUMNS",
    "MemberChange",
    "Scd2Counts",
    "apply_scd2",
    "build_close_version",
    "build_open_version",
    "build_read_versions",
    "build_refresh_current",
    "plan_scd2",
    "read_member_versions",
]

MEMBER_KEY_COLUMN = "member_key"
MEMBER_CODE_COLUMN = "member_code"
FIRST_FROM_COLUMN = "source_created_at"
# Cột SCD2 do Loader quản lý; không lấy từ dòng nguồn.
SCD2_COLUMNS: tuple[str, str, str] = ("effective_from", "effective_to", "is_current")
_MANAGED = frozenset((MEMBER_KEY_COLUMN, *SCD2_COLUMNS, *AUDIT_COLUMNS))


@dataclass(frozen=True)
class MemberChange:
    """Một quyết định SCD2 kèm giá trị cột ``dim_member`` của nguồn (không gồm cột quản lý).

    ``current_member_key``: Surrogate_Key của phiên bản hiện hành lúc lập kế hoạch (``None`` khi
    ``NEW_MEMBER``); dùng để ghi đè cột không theo dõi khi ``NO_CHANGE``.
    """

    member_code: str
    decision: Scd2Decision
    values: Mapping[str, Any] = field(default_factory=dict)
    current_member_key: int | None = None


@dataclass(frozen=True)
class Scd2Counts:
    new_members: int = 0
    new_versions: int = 0
    closed: int = 0
    unchanged: int = 0
    refreshed: int = 0

    @property
    def inserted(self) -> int:
        return self.new_members + self.new_versions


# ---------------------------------------------------------------------------
# Đọc phiên bản hiện có
# ---------------------------------------------------------------------------


def build_read_versions() -> Statement:
    query = sql.SQL(
        "SELECT member_key, member_code, effective_from, effective_to, {tracked} "
        "FROM {t} WHERE member_key <> %(unknown)s ORDER BY member_code, effective_from"
    ).format(
        tracked=sql.SQL(", ").join(sql.Identifier(c) for c in TRACKED_ATTRIBUTES),
        t=dwh_table(DIM_MEMBER),
    )
    return Statement(query, {"unknown": UNKNOWN_KEY})


def read_member_versions(conn: Any) -> dict[str, list[MemberVersion]]:
    """``member_code`` → các ``MemberVersion`` (sắp theo ``effective_from``), trừ dòng ``-1``."""
    stmt = build_read_versions()
    with conn.cursor() as cur:
        cur.execute(stmt.query, stmt.params)
        rows = cur.fetchall()
    out: dict[str, list[MemberVersion]] = {}
    for r in rows:
        vals = tuple(r.values()) if isinstance(r, Mapping) else tuple(r)
        key, code, eff_from, eff_to, a, b, c = vals
        out.setdefault(str(code), []).append(MemberVersion(int(key), eff_from, eff_to, (a, b, c)))
    return out


# ---------------------------------------------------------------------------
# Lập kế hoạch (thuần)
# ---------------------------------------------------------------------------


def _source_values(row: Any) -> dict[str, Any]:
    v = dict(row_values(row))
    managed = sorted(c for c in v if c in _MANAGED)
    if managed:
        raise ValueError(f"dòng dim_member chứa cột do Loader quản lý: {', '.join(managed)}")
    missing = [c for c in (MEMBER_CODE_COLUMN, *TRACKED_ATTRIBUTES) if c not in v]
    if missing:
        raise ValueError(f"dòng dim_member thiếu cột: {', '.join(missing)}")
    check_identifiers(list(v))
    return v


def _naive_utc(ts: datetime) -> datetime:
    if ts.tzinfo is not None and ts.utcoffset() is not None:
        return ts.astimezone(timezone.utc).replace(tzinfo=None)
    return ts.replace(tzinfo=None)


def _first_from(values: Mapping[str, Any], now: datetime, column: str | None) -> datetime:
    """``effective_from`` của phiên bản đầu: ngày tạo nguồn nếu có và không sau ``now``, ngược lại ``now``."""
    created = values.get(column) if column else None
    now_n = _naive_utc(now)
    if isinstance(created, datetime):
        created_n = _naive_utc(created)
        return created_n if created_n <= now_n else now_n
    return now_n


def plan_scd2(
    rows: Iterable[Any],
    versions: Mapping[str, Sequence[MemberVersion]],
    now: datetime,
    *,
    first_from_column: str | None = FIRST_FROM_COLUMN,
) -> list[MemberChange]:
    """Quyết định SCD2 cho từng dòng ``dim_member`` của nguồn (``DimRow`` hoặc ``Mapping``).

    ``versions``: kết quả ``read_member_versions``. Mã thành viên trùng giữa các dòng hoặc rỗng →
    ``ValueError`` (Transformer đã loại mã rỗng, L6).
    """
    changes: list[MemberChange] = []
    seen: set[str] = set()
    for row in rows:
        v = _source_values(row)
        code = v[MEMBER_CODE_COLUMN]
        if not isinstance(code, str) or code == "":
            raise ValueError("member_code null hoặc rỗng")
        if code in seen:
            raise ValueError("member_code trùng trong dòng cần nạp")
        seen.add(code)
        current = current_version(list(versions.get(code, ())))
        tracked = tuple(v[c] for c in TRACKED_ATTRIBUTES)
        decision = decide_scd2(
            current,
            tracked,
            now,
            first_effective_from=_first_from(v, now, first_from_column) if current is None else None,
        )
        changes.append(MemberChange(code, decision, v, None if current is None else current.member_key))
    return changes


# ---------------------------------------------------------------------------
# Builder câu lệnh (thuần)
# ---------------------------------------------------------------------------


def _check_job_id(job_id: Any) -> int:
    if isinstance(job_id, bool) or not isinstance(job_id, int) or job_id < 1:
        raise ValueError("job_id phải là số nguyên dương")
    return job_id


def build_close_version(member_key: int, member_code: str, effective_to: datetime, job_id: int) -> Statement:
    """Đóng phiên bản hiện hành ``member_key``: ``effective_to``, ``is_current = false``."""
    query = sql.SQL(
        "UPDATE {t} SET effective_to = %(effective_to)s, is_current = false, "
        "dwh_updated_at = now(), dwh_job_id = %(job_id)s "
        "WHERE member_key = %(member_key)s AND member_code = %(member_code)s AND is_current "
        "AND effective_from < %(effective_to)s"
    ).format(t=dwh_table(DIM_MEMBER))
    return Statement(
        query,
        {
            "effective_to": effective_to,
            "job_id": _check_job_id(job_id),
            "member_key": member_key,
            "member_code": member_code,
        },
    )


def build_open_version(change: MemberChange, job_id: int) -> Statement:
    """Chèn phiên bản hiện hành mới (``effective_to = NULL``, ``is_current = true``)."""
    d = change.decision
    if d.action not in (NEW_MEMBER, NEW_VERSION) or d.new_effective_from is None:
        raise ValueError("chỉ mở phiên bản cho NEW_MEMBER/NEW_VERSION có new_effective_from")
    values = dict(change.values)
    values[MEMBER_CODE_COLUMN] = change.member_code
    for col, val in zip(TRACKED_ATTRIBUTES, d.tracked):
        values[col] = val  # bộ thuộc tính đã chuẩn hóa của quyết định
    cols = check_identifiers(list(values))
    params: dict[str, Any] = {f"v{i}": values[c] for i, c in enumerate(cols)}
    params.update({"effective_from": d.new_effective_from, "job_id": _check_job_id(job_id)})
    query = sql.SQL(
        "INSERT INTO {t} ({cols}, effective_from, effective_to, is_current, dwh_job_id) "
        "VALUES ({vals}, %(effective_from)s, NULL, true, %(job_id)s) RETURNING member_key"
    ).format(
        t=dwh_table(DIM_MEMBER),
        cols=sql.SQL(", ").join(sql.Identifier(c) for c in cols),
        vals=sql.SQL(", ").join(sql.Placeholder(f"v{i}") for i in range(len(cols))),
    )
    return Statement(query, params)


def build_refresh_current(change: MemberChange, member_key: int, job_id: int) -> Statement | None:
    """Ghi đè cột không theo dõi của phiên bản hiện hành khi khác (``NO_CHANGE``); ``None`` nếu không có cột."""
    cols = [c for c in change.values if c != MEMBER_CODE_COLUMN and c not in TRACKED_ATTRIBUTES]
    if not cols:
        return None
    cols_t = check_identifiers(cols)
    params: dict[str, Any] = {f"v{i}": change.values[c] for i, c in enumerate(cols_t)}
    params.update({"member_key": member_key, "job_id": _check_job_id(job_id)})
    query = sql.SQL(
        "UPDATE {t} SET {sets}, dwh_updated_at = now(), dwh_job_id = %(job_id)s "
        "WHERE member_key = %(member_key)s AND is_current AND ROW({old}) IS DISTINCT FROM ROW({new})"
    ).format(
        t=dwh_table(DIM_MEMBER),
        sets=sql.SQL(", ").join(
            sql.SQL("{} = {}").format(sql.Identifier(c), sql.Placeholder(f"v{i}")) for i, c in enumerate(cols_t)
        ),
        old=sql.SQL(", ").join(sql.Identifier(c) for c in cols_t),
        new=sql.SQL(", ").join(
            sql.SQL("CAST({} AS {})").format(sql.Placeholder(f"v{i}"), sql.SQL(_pg_type_of(c)))
            for i, c in enumerate(cols_t)
        ),
    )
    return Statement(query, params)


# Kiểu cột không theo dõi của dim_member (002_create_dimensions.sql), dùng để ép kiểu bind param khi
# so sánh IS DISTINCT FROM.
_MEMBER_TYPES: Mapping[str, str] = {
    "member_name": "varchar",
    "company_name": "varchar",
    "status_code": "varchar",
    "source_created_at": "timestamp",
    "source_last_change": "timestamp",
}


def _pg_type_of(column: str) -> str:
    try:
        return _MEMBER_TYPES[column]
    except KeyError:
        raise ValueError(f"cột dim_member không hỗ trợ: {column}") from None


# ---------------------------------------------------------------------------
# Executor
# ---------------------------------------------------------------------------


def _run(conn: Any, stmt: Statement) -> tuple[int, Any]:
    with conn.cursor() as cur:
        cur.execute(stmt.query, stmt.params)
        row = cur.fetchone() if getattr(cur, "description", None) is not None else None
        return getattr(cur, "rowcount", -1), row


def apply_scd2(conn: Any, decisions: Sequence[MemberChange], job_id: int) -> Scd2Counts:
    """Thực hiện các ``MemberChange`` trên ``dwh.dim_member`` (đóng trước, mở sau)."""
    _check_job_id(job_id)
    new_members = new_versions = closed = unchanged = refreshed = 0
    for ch in decisions:
        d = ch.decision
        if d.action == NO_CHANGE:
            unchanged += 1
            if ch.current_member_key is not None:
                stmt = build_refresh_current(ch, ch.current_member_key, job_id)
                if stmt is not None:
                    n, _ = _run(conn, stmt)
                    refreshed += max(n, 0)
            continue
        if d.action == NEW_VERSION:
            if d.close_member_key is None or d.close_effective_to is None:
                raise ValueError("NEW_VERSION thiếu phiên bản cần đóng")
            n, _ = _run(conn, build_close_version(d.close_member_key, ch.member_code, d.close_effective_to, job_id))
            if n != 1:
                raise RuntimeError("không đóng được đúng một phiên bản hiện hành của dim_member")
            closed += 1
        elif d.action != NEW_MEMBER:
            raise ValueError(f"action không hợp lệ: {d.action}")
        _run(conn, build_open_version(ch, job_id))
        if d.action == NEW_MEMBER:
            new_members += 1
        else:
            new_versions += 1
    return Scd2Counts(new_members, new_versions, closed, unchanged, refreshed)
