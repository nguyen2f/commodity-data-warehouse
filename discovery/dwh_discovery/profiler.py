"""Profiling cột của Core_Tables (Req 8.1–8.7, 8.10, 13.4, 13.6; design component 9, D10).

Số đo mỗi cột (Q11): số dòng null, tỷ lệ null, số giá trị phân biệt, ``min``/``max``, kèm
Profiling_Method ``FULL``/``SAMPLED``/``TIMEOUT``. Thống kê planner ``pg_stats`` (Q09) được lưu
riêng trong ``ColumnProfile.pg_stats``, không ghi đè số đo toàn bảng.

Kế hoạch (``plan_profile``, hàm thuần):

- Mọi cột có ``count(col)`` (suy ra số null = ``total - count``).
- ``count(DISTINCT col)`` trừ kiểu thuộc ``DISTINCT_UNSUPPORTED`` (mảng xét theo kiểu phần tử);
  cột đó có ``distinct_na = True``.
- ``min(col)::text``/``max(col)::text`` chỉ khi kiểu thuộc ``ORDERABLE_TYPES``, không phải mảng
  và cột không PII. Cột PII → ``SKIPPED_PII``; kiểu khác hoặc mảng → ``N/A``.
- Biểu thức của một cột luôn nằm chung một batch; mỗi batch ≤ ``MAX_EXPRS_PER_STATEMENT`` (25).

Thực thi (``profile_table``):

- Bảng không phải Large_Table: batch chạy toàn bảng (``FULL``). Large_Table (hoặc Core_Tables có
  ``row_count_method = TIMEOUT``, xem ``is_large_table``) chạy thẳng trên mẫu
  ``TABLESAMPLE SYSTEM (1)`` (``SAMPLED``).
- Batch timeout: tách từng cột, mỗi cột một câu Q11 chỉ gồm biểu thức của cột đó, chạy qua
  ``measure.run_with_fallback``: FULL → SAMPLED → TIMEOUT. Cột timeout không làm dừng cột khác.
- Mẫu rỗng (``SAMPLED`` với ``total = 0``) được ghi ``note = "mẫu rỗng"``.

Free_Text_Column (Req 13.6): cột text không PII vẫn được đo ``min``/``max``; giá trị chỉ được
lưu trong snapshot thô (``discovery/output/ccp_snapshot.json``). Việc xác định Free_Text_Column
và hiển thị ``LOCAL_ONLY`` thuộc bước phân tích/docgen, không thuộc module này.

PII (Req 8.10, 13.4): không phát biểu thức ``min``/``max`` cho cột PII, bỏ MCV của cột PII ngay
khi đọc Q09, và ``redact_pii`` xóa mọi giá trị còn sót trước khi kết quả được lưu.

Module không import ``psycopg2`` ở mức module: phần dựng fragment SQL (``sql_catalog``) chỉ được
import khi thực sự chạy truy vấn, nên phần logic thuần dùng được mà không cần driver.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from .errors import QueryTimeout
from .measure import run_with_fallback
from .models import ColumnInfo, ColumnProfile, MinMaxStatus, PgStatsInfo, ProfilingMethod, TableInfo
from .pg_array import PgArrayError, parse_pg_array

__all__ = [
    "DISTINCT_UNSUPPORTED",
    "EMPTY_SAMPLE_NOTE",
    "MAX_EXPRS_PER_STATEMENT",
    "ORDERABLE_TYPES",
    "PROFILE_QID",
    "PG_STATS_QID",
    "ColumnPlan",
    "ProfileBatch",
    "ProfileExpr",
    "apply_pg_stats",
    "column_plan",
    "distinct_supported",
    "is_array",
    "is_large_table",
    "minmax_plan_status",
    "plan_profile",
    "profile_table",
    "redact_pii",
]

PROFILE_QID = "Q11_column_profile"
PG_STATS_QID = "Q09_pg_stats"

# Giữ đồng bộ với sql_catalog.MAX_EXPRS_PER_STATEMENT (test kiểm tra hai giá trị bằng nhau);
# khai báo lại ở đây để module không phải import sql_catalog (kéo theo psycopg2).
MAX_EXPRS_PER_STATEMENT = 25

EMPTY_SAMPLE_NOTE = "mẫu rỗng"

ORDERABLE_TYPES: frozenset[str] = frozenset({
    "smallint", "integer", "bigint", "numeric", "real", "double precision",
    "character varying", "character", "text", "date",
    "timestamp without time zone", "timestamp with time zone",
    "time without time zone", "interval",
})

DISTINCT_UNSUPPORTED: frozenset[str] = frozenset({
    "json", "xml", "point", "line", "lseg", "box", "path", "polygon", "circle",
})

ProfileExprKind = Literal["NON_NULL_COUNT", "DISTINCT_COUNT", "MIN_TEXT", "MAX_TEXT"]


# ---------------------------------------------------------------------------
# Kế hoạch (hàm thuần)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ProfileExpr:
    """Một biểu thức Q11 dựng từ template cố định của ``sql_catalog`` (chưa ghép SQL)."""

    kind: ProfileExprKind
    column: str


@dataclass(frozen=True)
class ColumnPlan:
    column: str
    exprs: tuple[ProfileExpr, ...]
    distinct_na: bool
    minmax_status: MinMaxStatus  # "VALUE" khi có min/max trong kế hoạch, ngược lại N/A hoặc SKIPPED_PII

    @property
    def has_minmax(self) -> bool:
        return self.minmax_status == "VALUE"


@dataclass(frozen=True)
class ProfileBatch:
    """Một câu Q11: biểu thức của các cột trọn vẹn, tổng ≤ ``MAX_EXPRS_PER_STATEMENT``."""

    columns: tuple[ColumnPlan, ...]

    @property
    def exprs(self) -> tuple[ProfileExpr, ...]:
        return tuple(e for c in self.columns for e in c.exprs)

    @property
    def column_names(self) -> tuple[str, ...]:
        return tuple(c.column for c in self.columns)


def is_array(col: ColumnInfo) -> bool:
    return col.data_type.upper() == "ARRAY" or (col.udt_name or "").startswith("_")


def _element_type(col: ColumnInfo) -> str:
    """Kiểu phần tử của cột mảng theo ``udt_name`` (``_json`` → ``json``)."""
    udt = col.udt_name or ""
    return udt[1:] if udt.startswith("_") else udt


def distinct_supported(col: ColumnInfo) -> bool:
    if col.data_type.lower() in DISTINCT_UNSUPPORTED:
        return False
    if is_array(col) and _element_type(col).lower() in DISTINCT_UNSUPPORTED:
        return False
    return True


def minmax_plan_status(col: ColumnInfo) -> MinMaxStatus:
    """``SKIPPED_PII`` cho cột PII; ``N/A`` cho mảng hoặc kiểu ngoài ``ORDERABLE_TYPES``; còn lại ``VALUE``."""
    if col.is_pii:
        return "SKIPPED_PII"
    if is_array(col) or col.data_type.lower() not in ORDERABLE_TYPES:
        return "N/A"
    return "VALUE"


def column_plan(col: ColumnInfo) -> ColumnPlan:
    exprs: list[ProfileExpr] = [ProfileExpr("NON_NULL_COUNT", col.name)]
    distinct_na = not distinct_supported(col)
    if not distinct_na:
        exprs.append(ProfileExpr("DISTINCT_COUNT", col.name))
    status = minmax_plan_status(col)
    if status == "VALUE":
        exprs.append(ProfileExpr("MIN_TEXT", col.name))
        exprs.append(ProfileExpr("MAX_TEXT", col.name))
    return ColumnPlan(col.name, tuple(exprs), distinct_na, status)


def plan_profile(table: TableInfo, limit: int = MAX_EXPRS_PER_STATEMENT) -> list[ProfileBatch]:
    """Chia cột của bảng (theo ``ordinal``) thành batch ≤ ``limit`` biểu thức, không tách cột."""
    if not 1 <= limit <= MAX_EXPRS_PER_STATEMENT:
        raise ValueError(f"limit phải trong 1..{MAX_EXPRS_PER_STATEMENT}")
    batches: list[ProfileBatch] = []
    current: list[ColumnPlan] = []
    size = 0
    for col in sorted(table.columns, key=lambda c: c.ordinal):
        plan = column_plan(col)
        n = len(plan.exprs)
        if n > limit:  # chỉ xảy ra khi limit < 4: mỗi cột tối đa 4 biểu thức
            raise ValueError(f"cột cần {n} biểu thức, vượt limit {limit}")
        if current and size + n > limit:
            batches.append(ProfileBatch(tuple(current)))
            current, size = [], 0
        current.append(plan)
        size += n
    if current:
        batches.append(ProfileBatch(tuple(current)))
    return batches


def is_large_table(table: TableInfo) -> bool:
    """Bảng được profiling như Large_Table: ``size_class = LARGE`` hoặc Q10 đã timeout."""
    return table.size_class == "LARGE" or table.row_count_method == "TIMEOUT"


# ---------------------------------------------------------------------------
# Thực thi Q11
# ---------------------------------------------------------------------------


def _to_int(value: Any) -> int | None:
    if value is None:
        return None
    return int(value)


def _to_text(value: Any) -> str | None:
    if value is None:
        return None
    return value if isinstance(value, str) else str(value)


def _run_q11(s: Any, table: TableInfo, exprs: Sequence[ProfileExpr], sampled: bool) -> dict[Any, Any]:
    """Chạy một câu Q11; trả ``{"total": n, ProfileExpr: giá trị, ...}``."""
    from . import sql_catalog  # import muộn: chỉ cần khi thực sự gửi truy vấn

    batch = sql_catalog.build_exprs([sql_catalog.Expr(e.kind, (e.column,)) for e in exprs])
    rows = s.query(
        PROFILE_QID,
        idents={"schema": table.schema, "table": table.name},
        fragments={
            "exprs": batch.fragment,
            "sample": sql_catalog.SAMPLE_SYSTEM if sampled else sql_catalog.SAMPLE_NONE,
        },
    )
    row = rows[0] if rows else {}
    out: dict[Any, Any] = {"total": _to_int(row.get("total"))}
    for alias, e in zip(batch.aliases, exprs):
        out[e] = row.get(alias)
    return out


def _apply_result(
    col: ColumnInfo,
    plan: ColumnPlan,
    result: Mapping[Any, Any] | None,
    method: ProfilingMethod,
) -> None:
    p = col.profile
    p.method = method
    p.distinct_na = plan.distinct_na
    p.note = None
    if result is None:  # TIMEOUT
        p.total_rows = None
        p.null_count = None
        p.null_ratio = None
        p.distinct_count = None
        p.min_value = None
        p.max_value = None
        p.minmax_status = "TIMEOUT" if plan.has_minmax else plan.minmax_status
        return
    total = result.get("total")
    non_null = _to_int(result.get(ProfileExpr("NON_NULL_COUNT", plan.column)))
    p.total_rows = total
    p.null_count = None if total is None or non_null is None else total - non_null
    p.null_ratio = (p.null_count / total) if total and p.null_count is not None else None
    p.distinct_count = None if plan.distinct_na else _to_int(result.get(ProfileExpr("DISTINCT_COUNT", plan.column)))
    p.minmax_status = plan.minmax_status
    if plan.has_minmax:
        p.min_value = _to_text(result.get(ProfileExpr("MIN_TEXT", plan.column)))
        p.max_value = _to_text(result.get(ProfileExpr("MAX_TEXT", plan.column)))
    else:
        p.min_value = None
        p.max_value = None
    if method == "SAMPLED" and total == 0:
        p.note = EMPTY_SAMPLE_NOTE


def _attempt(fn: Callable[[], Any]) -> tuple[bool, Any]:
    try:
        return True, fn()
    except QueryTimeout:
        return False, None


def profile_table(s: Any, table: TableInfo, *, large: bool | None = None) -> None:
    """Profiling mọi cột của ``table`` qua Q11 (Req 8.1, 8.2, 8.5–8.7).

    ``s`` có API ``query(qid, params, idents, fragments)`` (``ReadOnlySession`` hoặc ``FakeSession``).
    ``large`` mặc định theo ``is_large_table(table)``; caller (pipeline) có thể truyền tường minh
    khi đã xác định Large_Table từ inventory.
    """
    large = is_large_table(table) if large is None else large
    by_name = {c.name: c for c in table.columns}

    for batch in plan_profile(table):
        ok, result = _attempt(lambda b=batch: _run_q11(s, table, b.exprs, sampled=large))
        if ok:
            method: ProfilingMethod = "SAMPLED" if large else "FULL"
            for plan in batch.columns:
                _apply_result(by_name[plan.column], plan, result, method)
            continue

        single = len(batch.columns) == 1
        for plan in batch.columns:
            def full_fn(pl: ColumnPlan = plan) -> Any:
                return _run_q11(s, table, pl.exprs, sampled=False)

            def sampled_fn(pl: ColumnPlan = plan) -> Any:
                return _run_q11(s, table, pl.exprs, sampled=True)

            if single and large:
                # Câu của cột trùng với câu batch đã timeout trên mẫu: không chạy lại.
                res, m = None, "TIMEOUT"
            elif single or large:
                # FULL của cột đã timeout (câu batch trùng câu cột) hoặc bảng là Large_Table.
                res, m = run_with_fallback(None, sampled_fn)
            else:
                res, m = run_with_fallback(full_fn, sampled_fn)
            _apply_result(by_name[plan.column], plan, res, m)

    redact_pii(table)


# ---------------------------------------------------------------------------
# pg_stats (Q09)
# ---------------------------------------------------------------------------


def _to_float(value: Any) -> float | None:
    if value is None:
        return None
    return float(value)


def _parse_mcv(text: Any) -> list[str | None] | None:
    if text is None:
        return None
    try:
        return parse_pg_array(str(text))
    except (PgArrayError, ValueError, TypeError):
        return None


def apply_pg_stats(table: TableInfo, rows: Iterable[Mapping[str, Any]]) -> None:
    """Gắn ``pg_stats`` (Q09) vào ``ColumnProfile.pg_stats`` của các cột của ``table`` (Req 8.4).

    - Chỉ lấy dòng có ``table_name`` bằng tên bảng. Có cả dòng ``inherited = false`` và ``true``
      thì ưu tiên ``false`` (thống kê của chính bảng); bảng partition chỉ có ``true``.
    - ``n_distinct`` âm được quy đổi ``-n_distinct × row_count`` vào ``n_distinct_abs``
      (``None`` khi chưa có số dòng); ``n_distinct`` gốc được giữ để docgen ghi chú.
    - ``most_common_vals`` parse bằng ``parse_pg_array``; cột PII luôn bị bỏ MCV ngay khi đọc.
    - Cột không có dòng ``pg_stats`` giữ ``pg_stats = None``. Số đo Q11 không bị đổi.
    """
    chosen: dict[str, Mapping[str, Any]] = {}
    for row in rows:
        if row.get("table_name") != table.name:
            continue
        name = row.get("column_name")
        if not isinstance(name, str):
            continue
        prev = chosen.get(name)
        if prev is None or (bool(prev.get("inherited")) and not bool(row.get("inherited"))):
            chosen[name] = row

    for col in table.columns:
        row = chosen.get(col.name)
        if row is None:
            continue
        n_distinct = _to_float(row.get("n_distinct"))
        if n_distinct is None:
            n_abs = None
        elif n_distinct < 0:
            n_abs = float(round(-n_distinct * table.row_count)) if table.row_count is not None else None
        else:
            n_abs = n_distinct
        col.profile.pg_stats = PgStatsInfo(
            null_frac=_to_float(row.get("null_frac")),
            n_distinct=n_distinct,
            n_distinct_abs=n_abs,
            most_common_vals=None if col.is_pii else _parse_mcv(row.get("mcv_text")),
        )

    redact_pii(table)


# ---------------------------------------------------------------------------
# PII
# ---------------------------------------------------------------------------


def redact_pii(table: TableInfo) -> list[str]:
    """Xóa mọi giá trị dữ liệu của cột PII (Req 8.10, 13.4); trả tên các cột đã xử lý.

    Giữ số đếm (null, distinct) vì không phải giá trị dữ liệu. ``minmax_status`` thành
    ``SKIPPED_PII``.
    """
    done: list[str] = []
    for col in table.columns:
        if not col.is_pii:
            continue
        p = col.profile
        p.min_value = None
        p.max_value = None
        p.minmax_status = "SKIPPED_PII"
        p.observed_values = None
        p.observed_truncated = False
        if p.pg_stats is not None:
            p.pg_stats.most_common_vals = None
        done.append(col.name)
    return done
