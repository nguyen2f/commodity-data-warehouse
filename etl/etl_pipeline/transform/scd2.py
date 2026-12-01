"""SCD_Type_2 cho ``dwh.dim_member``: quyết định phiên bản và chọn phiên bản theo thời điểm sự kiện.

Hàm thuần, không I/O (D7, D11, D12). Loader (``load/scd2_load.py``) thực hiện quyết định trên DWH.

Quy tắc (Req 11, L8, L8a):

- Thuộc tính theo dõi: ``member_name``, ``company_name``, ``status_code`` (``TRACKED_ATTRIBUTES``).
- ``decide_scd2``: chưa có phiên bản hiện hành → ``NEW_MEMBER``; bộ thuộc tính trùng phiên bản hiện
  hành → ``NO_CHANGE``; khác → ``NEW_VERSION`` (đóng phiên bản cũ tại ``now`` và mở phiên bản mới
  từ ``now``). Nạp lại cùng nguồn sau khi đã ở trạng thái cuối luôn cho ``NO_CHANGE`` (idempotent).
- Quyết định tôn trọng ràng buộc của ``dwh.dim_member``: ``effective_to > effective_from``
  (``ck_dim_member_effective_range``), ``is_current = (effective_to IS NULL)``
  (``ck_dim_member_current_open``), một phiên bản hiện hành cho mỗi mã (``ux_dim_member_current``),
  ``(member_code, effective_from)`` duy nhất.
- ``resolve_member_key``: chọn phiên bản có ``effective_from <= ts < coalesce(effective_to, +∞)``;
  ``ts`` trước phiên bản sớm nhất → phiên bản sớm nhất kèm một ``DqEvent`` có
  ``rule_code = 'MEMBER_BEFORE_FIRST_VERSION'`` và ``record_key`` là khóa nghiệp vụ của dòng Fact
  (Q-P2-03).

Thời điểm: cột của ``dim_member`` là ``timestamp without time zone``. Giá trị có múi giờ được đổi
sang UTC rồi bỏ ``tzinfo`` trước khi so sánh hay trả về, để không so sánh lẫn naive/aware.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Literal

from etl_pipeline.models import DqEvent

__all__ = [
    "ACTIONS",
    "MEMBER_BEFORE_FIRST_VERSION",
    "NEW_MEMBER",
    "NEW_VERSION",
    "NO_CHANGE",
    "TRACKED_ATTRIBUTES",
    "UNKNOWN_MEMBER_KEY",
    "MemberVersion",
    "Scd2Decision",
    "apply_scd2_decision",
    "current_version",
    "decide_scd2",
    "resolve_member_key",
    "tracked_tuple",
]

TRACKED_ATTRIBUTES: tuple[str, str, str] = ("member_name", "company_name", "status_code")

NEW_MEMBER = "NEW_MEMBER"
NO_CHANGE = "NO_CHANGE"
NEW_VERSION = "NEW_VERSION"
ACTIONS: tuple[str, ...] = (NEW_MEMBER, NO_CHANGE, NEW_VERSION)

MEMBER_BEFORE_FIRST_VERSION = "MEMBER_BEFORE_FIRST_VERSION"
UNKNOWN_MEMBER_KEY = -1
DIM_MEMBER_TABLE = "dim_member"

Tracked = tuple[str | None, str | None, str | None]
Action = Literal["NEW_MEMBER", "NO_CHANGE", "NEW_VERSION"]


def _naive(ts: datetime) -> datetime:
    """Đổi thời điểm có múi giờ sang UTC naive; giữ nguyên thời điểm naive."""
    if not isinstance(ts, datetime):
        raise TypeError("thời điểm phải là datetime")
    if ts.tzinfo is not None and ts.utcoffset() is not None:
        return ts.astimezone(timezone.utc).replace(tzinfo=None)
    return ts.replace(tzinfo=None)


def _norm_value(value: Any) -> str | None:
    """Chuẩn hóa một thuộc tính theo dõi về dạng DWH lưu (``varchar``): ``None`` giữ ``None``."""
    if value is None:
        return None
    return value if isinstance(value, str) else str(value)


@dataclass(frozen=True)
class MemberVersion:
    """Một phiên bản ``dim_member`` của một ``member_code``.

    ``effective_to is None`` nghĩa là phiên bản hiện hành (``ck_dim_member_current_open``).
    """

    member_key: int
    effective_from: datetime
    effective_to: datetime | None
    tracked: Tracked

    @property
    def is_current(self) -> bool:
        return self.effective_to is None


@dataclass(frozen=True)
class Scd2Decision:
    """Kết quả ``decide_scd2`` cho một ``member_code``.

    - ``NO_CHANGE``: các trường thời điểm và ``close_member_key`` là ``None``.
    - ``NEW_MEMBER``: ``new_effective_from`` là ``effective_from`` của phiên bản đầu.
    - ``NEW_VERSION``: đóng ``close_member_key`` với ``effective_to = close_effective_to``; mở phiên
      bản mới từ ``new_effective_from`` (bằng ``close_effective_to``, liên tục không khe hở).
    """

    action: Action
    tracked: Tracked
    close_member_key: int | None = None
    close_effective_to: datetime | None = None
    new_effective_from: datetime | None = None


def tracked_tuple(source_row: Mapping[str, Any], columns: Sequence[str] = TRACKED_ATTRIBUTES) -> Tracked:
    """Bộ thuộc tính theo dõi ``(member_name, company_name, status_code)`` của một dòng.

    ``columns`` là tên khóa đọc từ ``source_row`` theo đúng thứ tự trên (mặc định tên cột DWH; Transformer
    truyền tên cột nguồn lấy từ Extract_Plan khi dòng chưa đổi tên). Thiếu khóa → ``KeyError``.
    """
    if len(columns) != len(TRACKED_ATTRIBUTES):
        raise ValueError(f"cần đúng {len(TRACKED_ATTRIBUTES)} cột theo dõi")
    missing = [c for c in columns if c not in source_row]
    if missing:
        raise KeyError(f"dòng thiếu cột theo dõi: {', '.join(missing)}")
    a, b, c = (_norm_value(source_row[col]) for col in columns)
    return (a, b, c)


def _check_tracked(source_tracked: Sequence[Any]) -> Tracked:
    if len(source_tracked) != len(TRACKED_ATTRIBUTES):
        raise ValueError(f"bộ thuộc tính theo dõi phải có {len(TRACKED_ATTRIBUTES)} phần tử")
    a, b, c = (_norm_value(v) for v in source_tracked)
    return (a, b, c)


def decide_scd2(
    current: MemberVersion | None,
    source_tracked: Sequence[Any],
    now: datetime,
    *,
    first_effective_from: datetime | None = None,
) -> Scd2Decision:
    """Quyết định SCD_Type_2 cho một ``member_code`` (Req 11.2, 11.3, 11.4, 11.6).

    ``current`` là phiên bản hiện hành (``effective_to is None``) hoặc ``None``. ``now`` là thời điểm
    nạp. ``first_effective_from`` (tùy chọn) là ``effective_from`` của phiên bản đầu khi
    ``NEW_MEMBER``; mặc định ``now`` (lịch sử bắt đầu từ lần nạp đầu, Req 10.6 Phase 2).

    Raise ``ValueError`` khi ``current`` không phải phiên bản hiện hành, hoặc khi cần ``NEW_VERSION``
    mà ``now <= current.effective_from`` (đóng phiên bản sẽ vi phạm ``effective_to > effective_from``).
    """
    tracked = _check_tracked(source_tracked)
    now_n = _naive(now)
    if current is None:
        start = now_n if first_effective_from is None else _naive(first_effective_from)
        return Scd2Decision(NEW_MEMBER, tracked, new_effective_from=start)
    if not current.is_current:
        raise ValueError("current phải là phiên bản hiện hành (effective_to = NULL)")
    if _check_tracked(current.tracked) == tracked:
        return Scd2Decision(NO_CHANGE, tracked)
    if now_n <= _naive(current.effective_from):
        raise ValueError("thời điểm nạp không sau effective_from của phiên bản hiện hành")
    return Scd2Decision(
        NEW_VERSION,
        tracked,
        close_member_key=current.member_key,
        close_effective_to=now_n,
        new_effective_from=now_n,
    )


def current_version(versions: Sequence[MemberVersion]) -> MemberVersion | None:
    """Phiên bản hiện hành của một ``member_code``; raise ``ValueError`` nếu có nhiều hơn một."""
    cur = [v for v in versions if v.is_current]
    if len(cur) > 1:
        raise ValueError("có nhiều hơn một phiên bản hiện hành")
    return cur[0] if cur else None


def apply_scd2_decision(
    versions: Sequence[MemberVersion],
    decision: Scd2Decision,
    new_member_key: int | None = None,
) -> tuple[MemberVersion, ...]:
    """Áp dụng ``decision`` lên danh sách phiên bản trong bộ nhớ (cùng ngữ nghĩa với Loader).

    ``NO_CHANGE`` trả nguyên danh sách. ``NEW_MEMBER``/``NEW_VERSION`` cần ``new_member_key`` cho
    phiên bản mới. Kết quả sắp theo ``effective_from``.
    """
    if decision.action == NO_CHANGE:
        return tuple(versions)
    if new_member_key is None:
        raise ValueError("cần new_member_key cho phiên bản mới")
    if decision.new_effective_from is None:
        raise ValueError("quyết định thiếu new_effective_from")
    out = list(versions)
    if decision.action == NEW_MEMBER:
        if current_version(out) is not None:
            raise ValueError("NEW_MEMBER nhưng đã có phiên bản hiện hành")
    elif decision.action == NEW_VERSION:
        idx = [i for i, v in enumerate(out) if v.member_key == decision.close_member_key and v.is_current]
        if len(idx) != 1:
            raise ValueError("không tìm thấy phiên bản hiện hành cần đóng")
        out[idx[0]] = replace(out[idx[0]], effective_to=decision.close_effective_to)
    else:
        raise ValueError(f"action không hợp lệ: {decision.action}")
    if any(_naive(v.effective_from) == decision.new_effective_from for v in out):
        raise ValueError("trùng effective_from với phiên bản đã có")
    out.append(MemberVersion(new_member_key, decision.new_effective_from, None, decision.tracked))
    return tuple(sorted(out, key=lambda v: _naive(v.effective_from)))


def resolve_member_key(
    versions: Sequence[MemberVersion],
    event_ts: datetime | None,
    *,
    business_key: str | None = None,
    table_name: str = DIM_MEMBER_TABLE,
) -> tuple[int, DqEvent | None]:
    """Chọn ``member_key`` theo thời điểm sự kiện (L8, L8a; Req 11.7, 9.4).

    ``versions`` là mọi phiên bản của một ``member_code``. Chọn phiên bản muộn nhất có
    ``effective_from <= event_ts``; với chuỗi phiên bản liên tục đó chính là phiên bản có
    ``effective_from <= event_ts < coalesce(effective_to, +∞)``. ``event_ts`` trước phiên bản sớm
    nhất → phiên bản sớm nhất kèm ``DqEvent('MEMBER_BEFORE_FIRST_VERSION')``; ``record_key`` là
    ``business_key`` của dòng Fact, ``table_name`` là bảng Fact gọi tra.

    - ``versions`` rỗng → ``(-1, None)``; việc ghi ``ORPHAN_LOOKUP`` thuộc về ``lookup.py``.
    - ``event_ts`` null → phiên bản hiện hành (hoặc muộn nhất nếu không có), không kèm sự kiện.
    """
    if not versions:
        return UNKNOWN_MEMBER_KEY, None
    ordered = sorted(versions, key=lambda v: _naive(v.effective_from))
    if event_ts is None:
        cur = current_version(ordered)
        return (cur or ordered[-1]).member_key, None
    ts = _naive(event_ts)
    earliest = ordered[0]
    if ts < _naive(earliest.effective_from):
        event = DqEvent(
            rule_code=MEMBER_BEFORE_FIRST_VERSION,
            table_name=table_name,
            record_key=business_key,
            message="thời điểm sự kiện trước phiên bản thành viên sớm nhất; gán phiên bản sớm nhất",
        )
        return earliest.member_key, event
    chosen = earliest
    for v in ordered:
        if _naive(v.effective_from) <= ts:
            chosen = v
        else:
            break
    return chosen.member_key, None
