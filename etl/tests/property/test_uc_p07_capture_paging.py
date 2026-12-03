"""Property 7: Phân trang CAPTURE không sót, không trùng.

# Feature: dwh-etl-update-capture, Property 7: Phân trang CAPTURE không sót, không trùng

*Với mọi* tập dòng nguồn (khóa sắp xếp có thể trùng hoặc null) và mọi ``batch_size`` >= 1, đọc
``CAPTURE`` qua ``fetch_batches`` với FakeSourceReader áp dụng mô hình ``capture_matches`` và keyset
của Phase 3 cho đúng đa tập dòng như lọc một lần bằng ``capture_matches``, theo thứ tự
(Watermark_Column, khóa nghiệp vụ) ``ASC NULLS FIRST``.

**Validates: Requirements 4.6**

Cách dựng:

- ``_CaptureServer`` là ``SourceReader`` thật (thuật toán phân trang ``fetch_batches`` của Phase 3:
  trang ``FIRST``/``AFTER``, nhóm trùng khóa ở biên đọc trọn bằng trang ``TIE``) nhưng không có phiên
  CCP_DB: ``_build`` vẫn dựng câu lệnh thật (phải ở chế độ ``CAPTURE``) rồi gắn mô hình phía server;
  ``_run`` đánh giá mô hình đó trên dòng tổng hợp: ``WHERE`` = ``build_where(...).matches`` (gọi
  ``capture.capture_matches``) và vị từ keyset, ``ORDER BY`` (watermark, khóa nghiệp vụ) ``ASC NULLS
  FIRST``, ``LIMIT``.
- ``_KeysetFakeSourceReader`` mở rộng ``FakeSourceReader`` của ``tests/conftest.py``: ghi lại lời gọi
  ``fetch_batches`` như bản gốc rồi trả batch của ``_CaptureServer``.
- Dòng đi qua ``extractor.extract_table(..., policy, lookback)``: Watermark và Change_Watermark đọc từ
  ``FakeConnection``.

Tên schema/bảng/cột là tên tổng hợp sinh lúc chạy (tiền tố ``s_``, ``t_``, ``c_``).
"""

from __future__ import annotations

import random
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from etl_pipeline.capture import CapturePolicy, capture_matches, capture_policy
from etl_pipeline.extract_plan import SourceColumnPlan, TablePlan
from etl_pipeline.extractor import build_where, extract_table, watermark_sort_key
from etl_pipeline.models import ChangeWatermark, Watermark
from etl_pipeline.source_reader import ExtractStatement, PageSpec, SourceReader, bind_text, order_columns
from tests.conftest import FakeConnection, FakeSourceReader, FetchCall

BASE_TS = datetime(2024, 3, 1, 8, 30, 0)
BASE_DAY = date(2024, 3, 10)

_WM_TYPES = ("TIMESTAMP", "DATE", "NUMERIC")
_TYPE_SQL = {
    "TIMESTAMP": "timestamp without time zone",
    "DATE": "date",
    "NUMERIC": "numeric(18,4)",
}


# ---------------------------------------------------------------------------
# Mô hình phía server và reader giả
# ---------------------------------------------------------------------------


def _norm(value: Any, kind: str | None) -> tuple[Any, ...]:
    """Khóa so sánh ``NULLS FIRST``: null nhỏ nhất; giá trị so theo quy tắc của Extractor."""
    if value is None:
        return (0,)
    return (1, watermark_sort_key(value, kind) if kind is not None else value)


def _order_key(tp: TablePlan, row: dict[str, Any]) -> tuple[Any, ...]:
    kinds = (tp.watermark_type,) + (None,) * len(tp.business_key)
    return tuple(_norm(row.get(c), k) for c, k in zip(order_columns(tp), kinds))


def _page_key(tp: TablePlan, key: tuple[Any, ...]) -> tuple[Any, ...]:
    kinds = (tp.watermark_type,) + (None,) * len(tp.business_key)
    return tuple(_norm(v, k) for v, k in zip(key, kinds))


@dataclass
class _ServerQuery:
    stmt: ExtractStatement
    page: PageSpec
    limit: int | None
    where: Any


class _CaptureServer(SourceReader):
    """``SourceReader`` thật (phân trang Phase 3) trên nguồn mô hình trong bộ nhớ."""

    def __init__(self, rows: list[dict[str, Any]], *, load_start_date: date | None) -> None:
        super().__init__(load_start_date=load_start_date)
        self.rows = rows
        self._session = object()  # không kết nối: _run đánh giá mô hình
        self.pages: list[PageSpec] = []

    def _build(self, tp: TablePlan, *, watermark: Any, date_range: Any, page: PageSpec, limit: int | None,
               policy: Any, lookback: date | None, change_watermark: Any) -> Any:
        stmt = super()._build(tp, watermark=watermark, date_range=date_range, page=page, limit=limit,
                              policy=policy, lookback=lookback, change_watermark=change_watermark)
        assert stmt.mode == "CAPTURE"
        where = build_where(tp, watermark, load_start_date=self.load_start_date, policy=policy,
                            lookback=lookback, change_watermark=change_watermark)
        assert where.mode == "CAPTURE"
        self._tp = tp
        return _ServerQuery(stmt, page, limit, where)

    def _run(self, query: Any) -> list[dict[str, Any]]:
        tp = self._tp
        self.pages.append(query.page)
        out = [r for r in self.rows if query.where.matches(r)]
        if query.page.kind == "AFTER":
            bound = _page_key(tp, query.page.key)
            out = [r for r in out if _order_key(tp, r) > bound]
        elif query.page.kind == "TIE":
            bound = _page_key(tp, query.page.key)
            out = [r for r in out if _order_key(tp, r) == bound]
        out.sort(key=lambda r: _order_key(tp, r))
        if query.limit is not None:
            out = out[: query.limit]
        return [dict(r) for r in out]


class _KeysetFakeSourceReader(FakeSourceReader):
    """``FakeSourceReader`` áp mô hình ``capture_matches`` và keyset qua ``_CaptureServer``."""

    def __init__(self, server: _CaptureServer, logical: str) -> None:
        super().__init__({logical: server.rows})
        self.server = server

    def fetch_batches(self, tp: Any, *, watermark: Any = None, date_range: Any = None, batch_size: int = 1000,
                      policy: Any = None, lookback: Any = None, change_watermark: Any = None) -> Any:
        self.fetch_calls.append(
            FetchCall(str(tp.logical), watermark, date_range, batch_size, policy, lookback, change_watermark)
        )
        if not self.opened or self.closed:
            raise RuntimeError("phiên chưa mở hoặc đã đóng")
        yield from self.server.fetch_batches(tp, watermark=watermark, date_range=date_range,
                                             batch_size=batch_size, policy=policy, lookback=lookback,
                                             change_watermark=change_watermark)


# ---------------------------------------------------------------------------
# Sinh dữ liệu
# ---------------------------------------------------------------------------


def _ident(prefix: str) -> st.SearchStrategy[str]:
    return st.text(alphabet="abcdefghijklmnop", min_size=1, max_size=5).map(lambda s: prefix + s)


@st.composite
def _typed(draw: st.DrawFn, n: int, kind: str) -> Any:
    """Giá trị loại ``kind`` có thứ tự trùng thứ tự của ``n`` (nhiều dạng biểu diễn)."""
    if kind == "TIMESTAMP":
        moment = BASE_TS + timedelta(minutes=17 * n)
        if draw(st.booleans()):
            return moment
        tz = timezone(timedelta(hours=draw(st.integers(-12, 14))))
        return moment.replace(tzinfo=timezone.utc).astimezone(tz)
    if kind == "DATE":
        return BASE_DAY + timedelta(days=n)
    if draw(st.booleans()):
        return Decimal(n).scaleb(-2)
    return Decimal(n * 10).scaleb(-3)


@st.composite
def paging_case(draw: st.DrawFn) -> dict[str, Any]:
    names = draw(st.lists(_ident("c_"), min_size=6, max_size=6, unique=True))
    key_col, key2_col, wm_col, grain_col, chg_col, rid_col = names
    logical = draw(_ident("t_"))
    wm_type = draw(st.sampled_from(_WM_TYPES))
    chg_type = draw(st.sampled_from(_WM_TYPES))
    lookback_days = draw(st.integers(0, 90))
    is_fact = draw(st.booleans())
    has_change = draw(st.booleans())
    if not (has_change or (is_fact and lookback_days > 0)):
        has_change = True  # CAPTURE chỉ dùng khi Capture_Policy bật
    two_keys = draw(st.booleans())

    cols = [
        SourceColumnPlan(name=rid_col, type_sql="integer"),
        SourceColumnPlan(name=key_col, type_sql="text"),
        SourceColumnPlan(name=wm_col, type_sql=_TYPE_SQL[wm_type]),
    ]
    if two_keys:
        cols.append(SourceColumnPlan(name=key2_col, type_sql="integer"))
    if is_fact:
        cols.append(SourceColumnPlan(name=grain_col, type_sql="date"))
    if has_change:
        cols.append(SourceColumnPlan(name=chg_col, type_sql=_TYPE_SQL[chg_type]))
    tp = TablePlan(
        logical=logical,
        schema=draw(_ident("s_")),
        table=logical,
        columns=tuple(cols),
        watermark_column=wm_col,
        watermark_type=wm_type,  # type: ignore[arg-type]
        fact_grain_date=grain_col if is_fact else None,
        business_key=(key_col, key2_col) if two_keys else (key_col,),
        change_column=chg_col if has_change else None,
    )

    # Cột watermark (thuộc khóa sắp xếp) có một dạng biểu diễn cho cả bảng, như driver trả về cho một
    # cột: TIMESTAMP cùng không múi giờ hoặc cùng một múi giờ.
    wm_tz = draw(st.none() | st.integers(-12, 14).map(lambda h: timezone(timedelta(hours=h))))

    def wm_value(n: int) -> Any:
        if wm_type == "TIMESTAMP":
            moment = BASE_TS + timedelta(minutes=17 * n)
            return moment if wm_tz is None else moment.replace(tzinfo=timezone.utc).astimezone(wm_tz)
        return draw(_typed(n, wm_type))

    # Miền giá trị nhỏ để khóa sắp xếp hay trùng (cả khóa đầy đủ) và có null.
    rows: list[dict[str, Any]] = []
    for i in range(draw(st.integers(0, 30))):
        n = draw(st.none() | st.integers(0, 6))
        row: dict[str, Any] = {
            rid_col: i,
            key_col: draw(st.none() | st.sampled_from(["a", "b", "c"])),
            wm_col: None if n is None else wm_value(n),
        }
        if two_keys:
            row[key2_col] = draw(st.none() | st.integers(0, 2))
        if is_fact:
            d = draw(st.none() | st.integers(-6, 6))
            row[grain_col] = None if d is None else BASE_DAY + timedelta(days=d)
        if has_change:
            m = draw(st.none() | st.integers(0, 8))
            row[chg_col] = None if m is None else draw(_typed(m, chg_type))
        rows.append(row)
    random.Random(draw(st.integers(0, 2**16))).shuffle(rows)

    wm_text = bind_text(draw(_typed(draw(st.integers(-1, 7)), wm_type)))
    lb_offset = draw(st.none() | st.integers(-7, 7))
    lsd_offset = draw(st.none() | st.integers(-5, 5))
    cw_form = draw(st.sampled_from(["missing", "match", "match", "other_column"]))
    cw_text = bind_text(draw(_typed(draw(st.integers(-1, 9)), chg_type)))
    return {
        "tp": tp,
        "rid": rid_col,
        "rows": rows,
        "policy": capture_policy(tp, lookback_days),
        "watermark": Watermark(table_name=logical, column=wm_col, value=wm_text, wm_type=wm_type),
        "lookback": None if lb_offset is None else BASE_DAY + timedelta(days=lb_offset),
        "lsd": None if lsd_offset is None else BASE_DAY + timedelta(days=lsd_offset),
        "cw_form": cw_form,
        "cw": ChangeWatermark(
            table_name=logical,
            column=key_col if cw_form == "other_column" else chg_col,
            value=cw_text,
            change_type=chg_type,
        ),
        "batch_size": draw(st.integers(1, 8)),
    }


def _conn(case: dict[str, Any]) -> FakeConnection:
    tp, wm, cw = case["tp"], case["watermark"], case["cw"]

    def results(sql_text: str, params: Any) -> list[tuple[Any, ...]]:
        if "etl_change_watermark" in sql_text:
            if case["cw_form"] == "missing":
                return []
            return [(cw.table_name, cw.column, cw.value, cw.change_type)]
        if "etl_watermark" in sql_text:
            return [(tp.logical, wm.column, wm.value, wm.wm_type)]
        return []

    return FakeConnection(results)


# ---------------------------------------------------------------------------
# Property 7
# ---------------------------------------------------------------------------


@settings(max_examples=300, deadline=None)
@given(paging_case())
def test_uc_p07_capture_paging_no_loss_no_duplicate(case: dict[str, Any]) -> None:
    """Feature: dwh-etl-update-capture, Property 7: Phân trang CAPTURE không sót, không trùng."""
    tp, rows, rid, policy = case["tp"], case["rows"], case["rid"], case["policy"]
    assert isinstance(policy, CapturePolicy) and policy.enabled

    server = _CaptureServer(rows, load_start_date=case["lsd"])
    reader = _KeysetFakeSourceReader(server, tp.logical)
    reader.open()
    ex = extract_table(reader, _conn(case), tp, "INCREMENTAL", load_start_date=case["lsd"],
                       batch_size=case["batch_size"], policy=policy, lookback=case["lookback"])
    assert ex.mode == "CAPTURE" and ex.capture_mode

    batches = list(ex)
    out = [r for batch in batches for r in batch]

    # Lọc một lần bằng capture_matches với đúng tham số hiệu lực.
    usable_cw = case["cw"] if (tp.change_column is not None and case["cw_form"] == "match") else None
    expected = [
        r
        for r in rows
        if capture_matches(
            r,
            tp,
            watermark=case["watermark"],
            lookback=case["lookback"] if policy.lookback_applies else None,
            change_watermark=usable_cw,
            load_start_date=case["lsd"],
        )
    ]

    got_ids = [r[rid] for r in out]
    assert len(got_ids) == len(set(got_ids)), "dòng bị trả trùng"
    assert Counter(got_ids) == Counter(r[rid] for r in expected), "đa tập dòng khác lọc một lần"
    keys = [_order_key(tp, r) for r in out]
    assert keys == sorted(keys), "sai thứ tự (watermark, khóa nghiệp vụ) ASC NULLS FIRST"

    assert all(batches), "batch rỗng"
    assert ex.completed and ex.rows_extracted == len(expected) and ex.rows_excluded == 0
    assert all(p.kind in ("FIRST", "AFTER", "TIE") for p in server.pages)
    call = reader.fetch_calls[0]
    assert call.policy == policy and call.batch_size == case["batch_size"]
    assert (call.change_watermark is not None) == (usable_cw is not None)
