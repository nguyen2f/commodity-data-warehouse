"""Generator Hypothesis của property test tính năng dwh-dashboard-ui.

- ``ranges()``: đầu vào của ``prev_range``: ``Range`` có ``lo <= hi`` (năm 1900–2100), ``lo > hi``,
  ``lo``/``hi`` null, và ``INVALID``.
- ``valid_ranges()``: chỉ ``Range`` (gồm ``lo``/``hi`` null, ``include_unknown`` đúng/sai), dùng cho
  ``close_series``.
- ``num_or_none()``: ``None`` hoặc số hữu hạn (0, số âm, số nhỏ, số lớn tới ``1e12``).
- ``tick_max()``: đầu vào ``m`` của ``nice_ticks``: ``m <= 0`` hoặc ``1e-9 <= m < 1e15``.
- ``ohlc_sets()``: danh sách dòng ``ohlc`` theo cột của Dashboard_Data (``date_key, contract_idx,
  open, high, low, close, match_qty, trade_row_count``), gồm ``date_key = -1``, giá NULL, ngày trùng,
  nhiều hợp đồng; ``contract_indices()`` sinh chỉ số hợp đồng tương ứng (gồm ``None``).
- ``marked_dashboard_data()``: Dashboard_Data hợp lệ (từ ``strategies_hd.dashboard_data`` với chuỗi
  hiểm) trong đó mọi chuỗi dữ liệu khác rỗng mang tiền tố ``MARK_PREFIX`` + 6 chữ số hex.
- ``environments()``: giá trị của khóa tùy chọn ``environment``: ``ENV_ABSENT`` (không có khóa),
  ``None``, số, chuỗi rỗng, ``dev``/``STG``/``uat``, chuỗi Unicode dài; ``with_environment`` gắn vào
  Dashboard_Data.

Generator chỉ dựa vào hình dạng đầu vào của design (mục 4, Data Models); không gọi Display_Function.
Mọi mã và tên được sinh lúc chạy; file không chứa tên nguồn, giá trị mã, host hay IP.
"""

from __future__ import annotations

import copy
import string
from datetime import date
from typing import Any

from hypothesis import strategies as st

from dwh_analytics.dashboard_model import INVALID, Range
from tests.property.strategies_hd import dashboard_data, date_key_of, finite_floats, hostile_text

__all__ = [
    "ENV_ABSENT",
    "MARK_PREFIX",
    "UNKNOWN_DATE_KEY",
    "contract_indices",
    "environments",
    "is_marked",
    "marked_dashboard_data",
    "num_or_none",
    "ohlc_sets",
    "ranges",
    "tick_max",
    "valid_ranges",
    "with_environment",
]

UNKNOWN_DATE_KEY = -1

#: Tiền tố đánh dấu chuỗi dữ liệu (Property 10): ``MARK_PREFIX`` + 6 chữ số hex thường.
MARK_PREFIX = "ZQ"

_YEAR_MIN, _YEAR_MAX = 1900, 2100
_DATE_MIN, _DATE_MAX = date(_YEAR_MIN, 1, 1), date(_YEAR_MAX, 12, 31)

# ---------------------------------------------------------------------------
# Khoảng ngày
# ---------------------------------------------------------------------------

_date_keys = st.dates(min_value=_DATE_MIN, max_value=_DATE_MAX).map(date_key_of)
_edge_keys = st.sampled_from((
    date_key_of(_DATE_MIN), date_key_of(_DATE_MAX),
    20240228, 20240229, 20240301, 20231231, 20240101, 20000229, 21000228, 21000301,
))
_any_key = st.one_of(_date_keys, _edge_keys)


@st.composite
def _ordered_range(draw: st.DrawFn) -> Range:
    a, b = sorted((draw(_any_key), draw(_any_key)))
    if draw(st.booleans()):
        b = a  # khoảng một ngày
    return Range(a, b, draw(st.booleans()))


@st.composite
def _reversed_range(draw: st.DrawFn) -> Range:
    a, b = sorted(draw(st.lists(_any_key, min_size=2, max_size=2, unique=True)))
    return Range(b, a, draw(st.booleans()))


_open_range = st.builds(
    Range,
    st.one_of(st.none(), _any_key),
    st.one_of(st.none(), _any_key),
    st.booleans(),
).filter(lambda r: r.lo is None or r.hi is None)


def ranges() -> st.SearchStrategy[Range | str]:
    """``Range`` có ``lo <= hi`` (đa số), ``lo > hi``, ``lo``/``hi`` null, hoặc ``INVALID``."""
    return st.one_of(
        _ordered_range(), _ordered_range(), _ordered_range(),
        _reversed_range(), _open_range, st.just(INVALID),
    )


def valid_ranges() -> st.SearchStrategy[Range]:
    """``Range`` (không có ``INVALID``) cho ``close_series``; gồm khoảng mở và ``include_unknown``."""
    return st.one_of(_ordered_range(), _open_range, st.just(Range(None, None, True)))


# ---------------------------------------------------------------------------
# Số
# ---------------------------------------------------------------------------

_NUM_EDGES = (0.0, 1.0, -1.0, 0.5, -0.5, 1e-6, -1e-6, 100.0, 1e12, -1e12)


def num_or_none() -> st.SearchStrategy[float | None]:
    """``None`` hoặc số thực hữu hạn trong ``[-1e12, 1e12]`` (gồm 0, số âm, giá trị biên)."""
    return st.one_of(st.none(), st.sampled_from(_NUM_EDGES), finite_floats())


def tick_max() -> st.SearchStrategy[float]:
    """``m <= 0`` hoặc ``1e-9 <= m < 1e15`` (gồm lũy thừa 10 và bội 1/2/2,5/5)."""
    return st.one_of(
        st.sampled_from((0.0, -1.0, -1e12)),
        st.floats(min_value=-1e12, max_value=0.0, allow_nan=False, allow_infinity=False),
        st.floats(min_value=1e-9, max_value=1e15, exclude_max=True, allow_nan=False, allow_infinity=False),
        st.integers(min_value=1, max_value=10**14).map(float),
        st.sampled_from((1e-9, 1.0, 2.0, 2.5, 5.0, 10.0, 25.0, 100.0, 999.0, 1000.0, 1e14, 9.99e14)),
    )


# ---------------------------------------------------------------------------
# OHLC
# ---------------------------------------------------------------------------

_N_CONTRACTS = 4
_price = st.one_of(st.none(), finite_floats(0, 10**7))


@st.composite
def ohlc_sets(draw: st.DrawFn, max_rows: int = 20) -> list[list[Any]]:
    """Dòng ``ohlc`` của Dashboard_Data; ``contract_idx`` trong ``[0, 4)``; ngày trùng và ``-1`` có thể có.

    Thứ tự dòng ngẫu nhiên (không sắp) để kiểm sắp ổn định theo ``date_key``.
    """
    keys = draw(st.lists(st.one_of(_any_key, st.just(UNKNOWN_DATE_KEY)), min_size=1, max_size=6))
    row = st.tuples(
        st.sampled_from(keys),
        st.integers(min_value=0, max_value=_N_CONTRACTS - 1),
        _price, _price, _price, _price,
        finite_floats(0, 10**9),
        st.integers(min_value=0, max_value=1000),
    ).map(list)
    return draw(st.lists(row, max_size=max_rows))


def contract_indices() -> st.SearchStrategy[int | None]:
    """Chỉ số hợp đồng của ``ohlc_sets`` (``None`` = không chọn; ``4`` = không có dòng nào)."""
    return st.one_of(st.none(), st.integers(min_value=0, max_value=_N_CONTRACTS))


# ---------------------------------------------------------------------------
# Dashboard_Data có chuỗi đánh dấu
# ---------------------------------------------------------------------------


def is_marked(s: str) -> bool:
    """Chuỗi bắt đầu bằng ``MARK_PREFIX`` + 6 chữ số hex thường."""
    tag = s[len(MARK_PREFIX):len(MARK_PREFIX) + 6]
    return s.startswith(MARK_PREFIX) and len(tag) == 6 and all(c in "0123456789abcdef" for c in tag)


class _Marker:
    """Cấp tiền tố tăng dần; thứ tự tiền tố bằng thứ tự cấp nên giữ thứ tự đã sắp của từ điển."""

    def __init__(self) -> None:
        self.n = 0

    def __call__(self, s: str) -> str:
        self.n += 1
        return "%s%06x%s" % (MARK_PREFIX, self.n, s)


@st.composite
def marked_dashboard_data(draw: st.DrawFn, max_rows: int = 15) -> dict[str, Any]:
    """Dashboard_Data hợp lệ, mọi chuỗi dữ liệu khác rỗng mang tiền tố đánh dấu theo sau chuỗi hiểm.

    Chuỗi được đánh dấu: mã/tên thành viên, mã nhóm, mã/tên hợp đồng, mã hàng hóa, ``side_labels``,
    ``all.cards``. Mã rỗng (Unknown_Member, hợp đồng không xác định) giữ rỗng. Tiền tố cấp theo thứ tự
    hiện có nên ``members``/``groups`` vẫn sắp theo đơn vị mã UTF-16 và mã vẫn duy nhất. Giá trị liệt kê
    (``status``, ``warnings``, mốc thời gian) không đổi.
    """
    data = copy.deepcopy(draw(dashboard_data(max_rows=max_rows, text=hostile_text())))
    mark = _Marker()

    def m(s: Any) -> Any:
        return mark(s) if isinstance(s, str) and s != "" else s

    for row in data["members"]:  # đã sắp theo mã; "" (Unknown_Member) đứng đầu và giữ nguyên
        row[0] = m(row[0])
    for row in data["members"]:
        row[1] = m(row[1])
    data["groups"] = [m(g) for g in data["groups"]]  # None giữ ở cuối
    marked_cmd = {c: m(c) for c in sorted({r[3] for r in data["contracts"] if isinstance(r[3], str)})}
    for row in data["contracts"]:
        row[1] = m(row[1])
        row[2] = m(row[2])
        row[3] = marked_cmd.get(row[3], row[3])
    data["side_labels"] = [m(s) for s in data["side_labels"]]
    data["all"]["cards"] = {k: m(v) for k, v in data["all"]["cards"].items()}
    return data


# ---------------------------------------------------------------------------
# environment
# ---------------------------------------------------------------------------


class _Absent:
    def __repr__(self) -> str:
        return "ENV_ABSENT"


#: Giá trị đặc biệt: Dashboard_Data không có khóa ``environment``.
ENV_ABSENT: Any = _Absent()


def environments() -> st.SearchStrategy[Any]:
    """``ENV_ABSENT``, ``None``, số, chuỗi rỗng/khoảng trắng, ``dev``/``STG``/``uat``, chuỗi khác, Unicode dài."""
    return st.one_of(
        st.just(ENV_ABSENT),
        st.none(),
        st.integers(min_value=-10, max_value=10),
        st.floats(allow_nan=False, allow_infinity=False),
        st.booleans(),
        st.sampled_from(("", " ", "dev", "DEV", "STG", "stg", "uat", "Uat", "prod", "local")),
        st.text(alphabet=string.ascii_letters + string.digits + "-_", min_size=1, max_size=12),
        st.text(min_size=17, max_size=40),
        hostile_text(),
    )


def with_environment(data: dict[str, Any], env: Any) -> dict[str, Any]:
    """Bản sao ``data`` có khóa ``environment = env`` (``ENV_ABSENT``: không có khóa)."""
    out = dict(data)
    out.pop("environment", None)
    if env is not ENV_ABSENT:
        out["environment"] = env
    return out
