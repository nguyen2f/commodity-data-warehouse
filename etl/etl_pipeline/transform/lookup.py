"""Tra Surrogate_Key cho khóa ngoại của Fact (L4, Requirement 9). Hàm thuần, không I/O.

Quy tắc:

- Khóa nguồn null hoặc chuỗi rỗng là thiếu khóa: trả ``-1`` và không sinh sự kiện chất lượng (Req 9.2).
- Khóa nguồn khác rỗng tra được trong Dimension: trả Surrogate_Key tương ứng (Req 9.1).
- Khóa nguồn khác rỗng không có trong Dimension là orphan: trả ``-1`` kèm đúng một
  ``DqEvent('ORPHAN_LOOKUP')`` có ``record_key`` là khóa nghiệp vụ của dòng Fact (Req 9.3, 9.6, 12.2).
- ``member_key`` của ``fact_orders``/``fact_order_events`` tra qua mã thành viên của tài khoản rồi chọn
  phiên bản ``dim_member`` theo thời điểm sự kiện (Req 9.4, PA3-03).
- ``commodity_key`` của ``fact_trades`` lấy từ ``dim_contract.commodity_key`` của ``contract_key`` đã tra
  (Req 9.5).

``DqEvent.message`` chỉ nêu Dimension và tên khóa, không chứa giá trị cột nguồn (L9).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from types import MappingProxyType
from typing import Any

from etl_pipeline.models import DqEvent

__all__ = [
    "ORPHAN_LOOKUP",
    "UNKNOWN_KEY",
    "UNKNOWN_NATURAL_KEY",
    "DimIndex",
    "is_missing_key",
    "lookup_commodity_via_contract",
    "lookup_key",
    "lookup_member_via_account",
    "normalize_natural_key",
]

UNKNOWN_KEY = -1
UNKNOWN_NATURAL_KEY = ""
ORPHAN_LOOKUP = "ORPHAN_LOOKUP"


def normalize_natural_key(value: Any) -> str | None:
    """Đưa giá trị khóa nguồn về chuỗi để so với Natural_Key; ``None`` giữ ``None``."""
    if value is None:
        return None
    return value if isinstance(value, str) else str(value)


def is_missing_key(value: Any) -> bool:
    """Đúng khi khóa nguồn null hoặc chuỗi rỗng (thiếu khóa theo L4)."""
    return value is None or normalize_natural_key(value) == UNKNOWN_NATURAL_KEY


def _freeze_index(mapping: Mapping[Any, int]) -> Mapping[str, int]:
    frozen: dict[str, int] = {}
    for natural_key, surrogate_key in mapping.items():
        nk = normalize_natural_key(natural_key)
        if nk is None:
            raise ValueError("Natural_Key của DimIndex không được null")
        frozen[nk] = int(surrogate_key)
    # Unknown_Member luôn có mặt: Natural_Key rỗng ánh xạ tới -1 như dòng -1 của Phase 2.
    frozen[UNKNOWN_NATURAL_KEY] = UNKNOWN_KEY
    return MappingProxyType(frozen)


@dataclass(frozen=True)
class DimIndex:
    """Chỉ mục một Dimension SCD1: Natural_Key → Surrogate_Key; luôn có ``""`` → ``-1``."""

    by_natural_key: Mapping[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "by_natural_key", _freeze_index(self.by_natural_key))

    @classmethod
    def from_pairs(cls, pairs: Iterable[tuple[Any, int]]) -> DimIndex:
        """Dựng từ các cặp (Natural_Key, Surrogate_Key), ví dụ kết quả đọc Dimension đích."""
        return cls(dict(pairs))

    @property
    def surrogate_keys(self) -> frozenset[int]:
        """Tập Surrogate_Key hợp lệ của Dimension (gồm ``-1``)."""
        return frozenset(self.by_natural_key.values())

    def __len__(self) -> int:
        return len(self.by_natural_key)

    def __contains__(self, natural_value: object) -> bool:
        return normalize_natural_key(natural_value) in self.by_natural_key


def _orphan_event(table_name: str, business_key: Any, dim_name: str, key_name: str | None) -> DqEvent:
    what = f"khóa {key_name}" if key_name else "khóa nguồn"
    return DqEvent(
        rule_code=ORPHAN_LOOKUP,
        table_name=table_name,
        record_key=normalize_natural_key(business_key),
        message=f"Không tìm thấy bản ghi cha trong {dim_name} cho {what}; gán Surrogate_Key -1",
    )


def lookup_key(
    dim: DimIndex,
    natural_value: Any,
    *,
    business_key: Any,
    dim_name: str,
    table_name: str | None = None,
    key_name: str | None = None,
) -> tuple[int, DqEvent | None]:
    """Tra Surrogate_Key của một khóa ngoại Fact (L4).

    ``business_key`` là khóa nghiệp vụ của dòng Fact (đưa vào ``record_key``). ``table_name`` là bảng
    chứa dòng vi phạm (bảng Fact); mặc định dùng ``dim_name`` khi không truyền. ``key_name`` chỉ dùng
    trong ``message``.
    """
    nk = normalize_natural_key(natural_value)
    if nk is None or nk == UNKNOWN_NATURAL_KEY:
        return UNKNOWN_KEY, None
    surrogate = dim.by_natural_key.get(nk)
    if surrogate is not None:
        return surrogate, None
    return UNKNOWN_KEY, _orphan_event(table_name or dim_name, business_key, dim_name, key_name)


def _current_or_latest(versions: Sequence[Any]) -> int:
    for version in versions:
        if version.effective_to is None:
            return int(version.member_key)
    return int(max(versions, key=lambda v: v.effective_from).member_key)


def lookup_member_via_account(
    acct_index: Mapping[str, str | None],
    member_scd: Mapping[str, Sequence[Any]],
    acctno: Any,
    event_ts: datetime | None,
    business_key: Any,
    *,
    table_name: str = "",
) -> tuple[int, DqEvent | None]:
    """Tra ``member_key`` qua tài khoản: ``acctno`` → mã thành viên → phiên bản ``dim_member`` (Req 9.4).

    - ``acct_index``: số tài khoản → mã thành viên quản lý (cột ``member_code`` của ``dim_account``).
    - ``member_scd``: mã thành viên → các phiên bản ``MemberVersion`` (``member_key``, ``effective_from``,
      ``effective_to``) của ``dim_member``.

    Kết quả:

    - ``acctno`` null/rỗng, hoặc không có trong ``acct_index`` → ``(-1, None)``. Tài khoản orphan đã được
      ghi nhận một lần ở lần tra ``account_key``; không ghi lặp ở đây.
    - Mã thành viên của tài khoản null/rỗng → ``(-1, None)`` (thiếu khóa, L4).
    - Mã thành viên khác rỗng không có phiên bản nào trong ``dim_member`` → ``(-1, ORPHAN_LOOKUP)``.
    - Có phiên bản: chọn theo ``event_ts`` bằng ``scd2.resolve_member_key`` (L8/L8a); sự kiện
      ``MEMBER_BEFORE_FIRST_VERSION`` (nếu có) được gắn ``record_key`` là khóa nghiệp vụ của dòng Fact.
      ``event_ts`` null → phiên bản hiện hành (hoặc mới nhất), không sinh sự kiện.
    """
    acct = normalize_natural_key(acctno)
    if acct is None or acct == UNKNOWN_NATURAL_KEY or acct not in acct_index:
        return UNKNOWN_KEY, None
    member_code = normalize_natural_key(acct_index[acct])
    if member_code is None or member_code == UNKNOWN_NATURAL_KEY:
        return UNKNOWN_KEY, None
    versions = member_scd.get(member_code)
    if not versions:
        return UNKNOWN_KEY, _orphan_event(table_name or "dim_member", business_key, "dim_member", "member_code")
    if event_ts is None:
        return _current_or_latest(versions), None

    # Import trễ: scd2 là module anh em; tránh phụ thuộc vòng khi nạp package.
    from etl_pipeline.transform.scd2 import resolve_member_key

    member_key, event = resolve_member_key(versions, event_ts)
    if event is not None:
        event = replace(
            event,
            table_name=table_name or event.table_name,
            record_key=normalize_natural_key(business_key),
        )
    return int(member_key), event


def lookup_commodity_via_contract(
    contract_commodity: Mapping[int, int],
    contract_key: int,
) -> int:
    """``commodity_key`` của ``fact_trades`` qua ``dim_contract.commodity_key`` (Req 9.5).

    ``contract_key`` ``-1`` hoặc không có trong chỉ mục → ``-1``. Không sinh sự kiện: orphan hợp đồng
    đã được ghi nhận ở lần tra ``contract_key``.
    """
    if contract_key == UNKNOWN_KEY:
        return UNKNOWN_KEY
    return int(contract_commodity.get(contract_key, UNKNOWN_KEY))
