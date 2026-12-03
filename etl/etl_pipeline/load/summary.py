"""Tổng hợp ``dwh.fact_daily_trading_summary`` theo tổ hợp bị ảnh hưởng (DP-11, D9, PA3-05; Req 13).

Hạt: một dòng cho mỗi tổ hợp (``summary_date_key``, ``contract_key``, ``member_key``) với
``summary_date_key`` là ``trade_date_key`` của ``fact_orders``/``fact_trades`` (L3).

- ``order_count``: số dòng ``fact_orders`` của tổ hợp.
- ``trade_row_count``: số dòng ``fact_trades`` của tổ hợp.
- ``buy_match_qty`` / ``sell_match_qty``: tổng ``fact_trades.match_qty`` có ``side_code`` bằng mã
  Mua / mã Bán (``match_qty`` null không góp; tổ hợp không có dòng khớp → ``0``).

Mã Mua/Bán là tham số bắt buộc (``buy_code``, ``sell_code``) chứ không viết cứng: giá trị mã
thuộc Allcode_Table và chỉ đọc lúc chạy từ Local_Only_Artifact (Req 18).

Tính lại (``rebuild_summary``), trong transaction của Pipeline:

1. ``DELETE`` chỉ các tổ hợp trong ``affected_keys`` (không bao giờ ``TRUNCATE``/``DROP``,
   Req 15.4).
2. ``INSERT ... SELECT`` tính lại các tổ hợp đó từ ``fact_orders`` và ``fact_trades`` hiện có.

Vì giá trị tính từ toàn bộ dòng Fact của tổ hợp, chạy lại cho cùng kết quả (Req 13.3). Tổ hợp bị
ảnh hưởng gồm tổ hợp cũ của dòng Fact sắp bị cập nhật và tổ hợp mới trong Staging_Table:
``collect_affected_keys`` đọc cả hai, phải gọi **trước** upsert Fact.

``aggregate_summary`` là mô hình thuần cùng ngữ nghĩa với câu ``INSERT ... SELECT`` (Property 9).

Dọn tổ hợp mồ côi (PA-UC-15, dwh-etl-update-capture): ``delete_orphan_summary`` chạy một lần mỗi
Job_Run trong transaction của ``fact_daily_trading_summary``, sau ``rebuild_summary``, và xóa mọi
dòng tổng hợp mà tổ hợp của nó không còn dòng ``fact_orders`` nào và không còn dòng ``fact_trades``
nào. Trường hợp cần: dòng Fact đổi tổ hợp (ví dụ ``contract_key`` từ ``-1`` sang hợp đồng thật) ở
một Job_Run đã commit bảng Fact rồi ``FAILED`` trước bước tổng hợp; tổ hợp cũ không còn được dòng
Fact nào tham chiếu nên ``collect_affected_keys`` của các lần sau không bao giờ thấy lại nó. Câu
lệnh chỉ xóa dòng có 0 dòng Fact, đúng loại dòng ``rebuild_summary`` không bao giờ chèn, nên không
xóa nhầm dòng hợp lệ và chạy lại cho cùng kết quả. ``apply_summary_rebuild`` là mô hình thuần của
cả hai bước (Property 9b).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from psycopg2 import sql

from .common import SUMMARY_KEY, SUMMARY_TABLE, Statement, dwh_table
from .staging import row_values, staging_identifier, staging_name

__all__ = [
    "FACT_ORDERS",
    "FACT_TRADES",
    "SUMMARY_SOURCES",
    "SummaryRow",
    "aggregate_summary",
    "apply_summary_rebuild",
    "build_affected_keys",
    "build_delete_orphan_summary",
    "build_delete_summary",
    "build_insert_summary",
    "collect_affected_keys",
    "delete_orphan_summary",
    "rebuild_summary",
]

FACT_ORDERS = "fact_orders"
FACT_TRADES = "fact_trades"
SUMMARY_SOURCES: tuple[str, str] = (FACT_ORDERS, FACT_TRADES)
# Cột ngày tổng hợp, hợp đồng, thành viên trên hai Fact nguồn của tổng hợp.
_GROUP_COLUMNS: tuple[str, str, str] = ("trade_date_key", "contract_key", "member_key")
_FACT_BUSINESS_KEYS: Mapping[str, str] = {FACT_ORDERS: "order_id", FACT_TRADES: "trade_id"}

SummaryKey = tuple[int, int, int]


@dataclass(frozen=True)
class SummaryRow:
    order_count: int = 0
    trade_row_count: int = 0
    buy_match_qty: Decimal = Decimal(0)
    sell_match_qty: Decimal = Decimal(0)


def _check_codes(buy_code: Any, sell_code: Any) -> None:
    if not isinstance(buy_code, str) or not isinstance(sell_code, str) or not buy_code or not sell_code:
        raise ValueError("buy_code và sell_code phải là chuỗi khác rỗng")
    if buy_code == sell_code:
        raise ValueError("buy_code và sell_code phải khác nhau")


def _fact_of(item: Any) -> tuple[str, Mapping[str, Any]]:
    table = getattr(item, "fact_table", None)
    if isinstance(table, str):
        return table, row_values(item)
    if isinstance(item, tuple) and len(item) == 2 and isinstance(item[0], str):
        return item[0], row_values(item[1])
    raise TypeError("dòng phải là FactRow hoặc (tên Fact, giá trị)")


def _qty(value: Any) -> Decimal:
    if value is None:
        return Decimal(0)
    return value if isinstance(value, Decimal) else Decimal(str(value))


def aggregate_summary(
    fact_rows: Iterable[Any], *, buy_code: str, sell_code: str
) -> dict[SummaryKey, SummaryRow]:
    """Tổng hợp ngày từ các dòng ``fact_orders``/``fact_trades`` (thuần, Req 13.1, 13.2).

    ``fact_rows``: ``FactRow`` hoặc ``(tên Fact, Mapping giá trị)``. Trả tổ hợp → ``SummaryRow``;
    chỉ tổ hợp có ít nhất một dòng Fact mới xuất hiện.
    """
    _check_codes(buy_code, sell_code)
    acc: dict[SummaryKey, list[Any]] = {}
    for item in fact_rows:
        table, v = _fact_of(item)
        if table not in SUMMARY_SOURCES:
            raise ValueError(f"{table} không phải nguồn của {SUMMARY_TABLE}")
        key = tuple(int(v[c]) for c in _GROUP_COLUMNS)
        cell = acc.setdefault(key, [0, 0, Decimal(0), Decimal(0)])  # type: ignore[arg-type]
        if table == FACT_ORDERS:
            cell[0] += 1
        else:
            cell[1] += 1
            side = v.get("side_code")
            if side == buy_code:
                cell[2] += _qty(v.get("match_qty"))
            elif side == sell_code:
                cell[3] += _qty(v.get("match_qty"))
    return {k: SummaryRow(c[0], c[1], c[2], c[3]) for k, c in acc.items()}  # type: ignore[misc]


def apply_summary_rebuild(
    summary: Mapping[SummaryKey, SummaryRow],
    fact_rows: Iterable[Any],
    affected_keys: Iterable[Sequence[Any]],
    *,
    buy_code: str,
    sell_code: str,
) -> dict[SummaryKey, SummaryRow]:
    """Mô hình thuần của ``rebuild_summary`` rồi ``delete_orphan_summary`` (PA-UC-15).

    ``summary``: nội dung bảng tổng hợp trước bước tổng hợp; ``fact_rows``: toàn bộ dòng
    ``fact_orders``/``fact_trades`` sau khi nạp Fact. Trả nội dung bảng tổng hợp sau bước tổng hợp.
    """
    rows = list(fact_rows)
    keys = set(_normalize_keys(affected_keys))
    full = aggregate_summary(rows, buy_code=buy_code, sell_code=sell_code)
    out = {k: v for k, v in summary.items() if k not in keys}
    out.update({k: v for k, v in full.items() if k in keys})
    # Dọn mồ côi: tổ hợp không còn dòng Fact nào.
    return {k: v for k, v in out.items() if k in full}


# ---------------------------------------------------------------------------
# Builder câu lệnh (thuần)
# ---------------------------------------------------------------------------


def _normalize_keys(affected_keys: Iterable[Sequence[Any]]) -> list[SummaryKey]:
    out: dict[SummaryKey, None] = {}
    for k in affected_keys:
        t = tuple(k)
        if len(t) != 3 or any(x is None for x in t):
            raise ValueError("tổ hợp tổng hợp phải gồm 3 khóa khác null")
        out[(int(t[0]), int(t[1]), int(t[2]))] = None
    return sorted(out)


def _key_params(keys: Sequence[SummaryKey]) -> dict[str, list[int]]:
    return {
        "date_keys": [k[0] for k in keys],
        "contract_keys": [k[1] for k in keys],
        "member_keys": [k[2] for k in keys],
    }


_AFFECTED_CTE = (
    "affected AS (SELECT DISTINCT a.d, a.c, a.m FROM unnest("
    "CAST(%(date_keys)s AS integer[]), CAST(%(contract_keys)s AS bigint[]), CAST(%(member_keys)s AS bigint[])"
    ") AS a(d, c, m))"
)


def build_delete_summary(affected_keys: Iterable[Sequence[Any]]) -> Statement:
    """``DELETE`` chỉ các tổ hợp trong ``affected_keys`` (Req 13.3, 15.4)."""
    keys = _normalize_keys(affected_keys)
    sd, ck, mk = (sql.Identifier(c) for c in SUMMARY_KEY)
    query = sql.SQL(
        "WITH " + _AFFECTED_CTE + " "
        "DELETE FROM {t} AS s USING affected "
        "WHERE s.{sd} = affected.d AND s.{ck} = affected.c AND s.{mk} = affected.m"
    ).format(t=dwh_table(SUMMARY_TABLE), sd=sd, ck=ck, mk=mk)
    return Statement(query, _key_params(keys))


def build_insert_summary(
    affected_keys: Iterable[Sequence[Any]], job_id: int, *, buy_code: str, sell_code: str
) -> Statement:
    """``INSERT ... SELECT`` tính lại các tổ hợp trong ``affected_keys`` từ hai Fact."""
    _check_codes(buy_code, sell_code)
    if isinstance(job_id, bool) or not isinstance(job_id, int) or job_id < 1:
        raise ValueError("job_id phải là số nguyên dương")
    keys = _normalize_keys(affected_keys)
    query = sql.SQL(
        "WITH " + _AFFECTED_CTE + ", "
        "o AS (SELECT f.trade_date_key AS d, f.contract_key AS c, f.member_key AS m, count(*) AS n "
        "FROM {orders} AS f JOIN affected ON f.trade_date_key = affected.d "
        "AND f.contract_key = affected.c AND f.member_key = affected.m GROUP BY 1, 2, 3), "
        "t AS (SELECT f.trade_date_key AS d, f.contract_key AS c, f.member_key AS m, count(*) AS n, "
        "COALESCE(sum(f.match_qty) FILTER (WHERE f.side_code = %(buy_code)s), 0) AS buy, "
        "COALESCE(sum(f.match_qty) FILTER (WHERE f.side_code = %(sell_code)s), 0) AS sell "
        "FROM {trades} AS f JOIN affected ON f.trade_date_key = affected.d "
        "AND f.contract_key = affected.c AND f.member_key = affected.m GROUP BY 1, 2, 3) "
        "INSERT INTO {summary} ({sd}, {ck}, {mk}, order_count, trade_row_count, buy_match_qty, "
        "sell_match_qty, dwh_job_id) "
        "SELECT COALESCE(o.d, t.d), COALESCE(o.c, t.c), COALESCE(o.m, t.m), COALESCE(o.n, 0), "
        "COALESCE(t.n, 0), COALESCE(t.buy, 0), COALESCE(t.sell, 0), %(job_id)s "
        "FROM o FULL JOIN t ON o.d = t.d AND o.c = t.c AND o.m = t.m"
    ).format(
        orders=dwh_table(FACT_ORDERS),
        trades=dwh_table(FACT_TRADES),
        summary=dwh_table(SUMMARY_TABLE),
        sd=sql.Identifier(SUMMARY_KEY[0]),
        ck=sql.Identifier(SUMMARY_KEY[1]),
        mk=sql.Identifier(SUMMARY_KEY[2]),
    )
    params: dict[str, Any] = _key_params(keys)
    params.update({"buy_code": buy_code, "sell_code": sell_code, "job_id": job_id})
    return Statement(query, params)


def build_delete_orphan_summary() -> Statement:
    """``DELETE`` dòng tổng hợp không còn dòng ``fact_orders`` và ``fact_trades`` nào (PA-UC-15)."""
    sd, ck, mk = (sql.Identifier(c) for c in SUMMARY_KEY)
    d, c, m = (sql.Identifier(x) for x in _GROUP_COLUMNS)
    query = sql.SQL(
        "DELETE FROM {summary} AS s "
        "WHERE NOT EXISTS (SELECT 1 FROM {orders} AS o "
        "WHERE o.{d} = s.{sd} AND o.{c} = s.{ck} AND o.{m} = s.{mk}) "
        "AND NOT EXISTS (SELECT 1 FROM {trades} AS t "
        "WHERE t.{d} = s.{sd} AND t.{c} = s.{ck} AND t.{m} = s.{mk})"
    ).format(
        summary=dwh_table(SUMMARY_TABLE),
        orders=dwh_table(FACT_ORDERS),
        trades=dwh_table(FACT_TRADES),
        sd=sd, ck=ck, mk=mk, d=d, c=c, m=m,
    )
    return Statement(query, None)


def build_affected_keys(fact_table: str) -> Statement:
    """Tổ hợp bị ảnh hưởng khi upsert Staging_Table của ``fact_table``: tổ hợp mới trong staging
    hợp với tổ hợp hiện tại của các dòng đích cùng Business_Key (dòng sắp bị cập nhật)."""
    if fact_table not in SUMMARY_SOURCES:
        raise ValueError(f"{fact_table} không phải nguồn của {SUMMARY_TABLE}")
    d, c, m = (sql.Identifier(x) for x in _GROUP_COLUMNS)
    bk = sql.Identifier(_FACT_BUSINESS_KEYS[fact_table])
    query = sql.SQL(
        "SELECT s.{d}, s.{c}, s.{m} FROM {stg} AS s "
        "UNION SELECT f.{d}, f.{c}, f.{m} FROM {target} AS f JOIN {stg} AS s2 ON f.{bk} = s2.{bk}"
    ).format(d=d, c=c, m=m, bk=bk, stg=staging_identifier(staging_name(fact_table)), target=dwh_table(fact_table))
    return Statement(query, None)


# ---------------------------------------------------------------------------
# Executor
# ---------------------------------------------------------------------------


def collect_affected_keys(conn: Any, fact_table: str) -> set[SummaryKey]:
    """Đọc tổ hợp bị ảnh hưởng từ Staging_Table của ``fact_table`` (gọi trước upsert Fact)."""
    stmt = build_affected_keys(fact_table)
    with conn.cursor() as cur:
        cur.execute(stmt.query, stmt.params)
        rows = cur.fetchall()
    out: set[SummaryKey] = set()
    for r in rows:
        vals = tuple(r.values()) if isinstance(r, Mapping) else tuple(r)
        if any(v is None for v in vals):
            continue
        out.add((int(vals[0]), int(vals[1]), int(vals[2])))
    return out


def rebuild_summary(
    conn: Any,
    affected_keys: Iterable[Sequence[Any]],
    job_id: int,
    *,
    buy_code: str,
    sell_code: str,
) -> int:
    """Xóa rồi tính lại các tổ hợp bị ảnh hưởng; trả số dòng tổng hợp đã chèn (Req 13.1–13.4)."""
    keys = _normalize_keys(affected_keys)
    insert = build_insert_summary(keys, job_id, buy_code=buy_code, sell_code=sell_code)
    if not keys:
        return 0
    delete = build_delete_summary(keys)
    with conn.cursor() as cur:
        cur.execute(delete.query, delete.params)
        cur.execute(insert.query, insert.params)
        n = getattr(cur, "rowcount", -1)
    return max(int(n), 0)


def delete_orphan_summary(conn: Any) -> int:
    """Xóa dòng tổng hợp mồ côi (PA-UC-15); trả số dòng đã xóa. Không commit."""
    stmt = build_delete_orphan_summary()
    with conn.cursor() as cur:
        cur.execute(stmt.query, stmt.params)
        n = getattr(cur, "rowcount", -1)
    return max(int(n), 0)
