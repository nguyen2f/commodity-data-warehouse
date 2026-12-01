"""Khóa của Core_Tables: tìm Candidate_Business_Key cho bảng không có PK (Req 6.7–6.9, 6.11;
design component 10, D16).

So sánh PK thực tế với Verified_PK_Baseline (``compare_pk_baseline``, Req 6.4, 6.5) nằm ở mục
"So sánh PK baseline" cuối module.

Chọn cột ứng viên (``key_candidate_columns``):

1. Ứng viên = cột thuộc bất kỳ unique index/unique constraint nào ∪ cột có tên (lower-case) chứa
   chuỗi con thuộc ``KEY_NAME_TOKENS``. Chỉ xét cột có thật trong ``table.columns``.
2. Cột có kiểu thuộc ``DISTINCT_UNSUPPORTED`` hoặc kiểu mảng bị loại, ghi riêng với lý do
   ``UNSUPPORTED_REASON``.
3. Thứ tự: cột thuộc unique index trước, trong mỗi nhóm theo ``ordinal_position``.
4. 16 cột đầu (``MAX_KEY_CANDIDATE_COLUMNS``) dùng cho tổ hợp 2–3 cột; phần còn lại là
   ``excluded_columns`` (lý do ``EXCLUDED_REASON``). Kiểm tra đơn lẻ chạy cho **mọi** ứng viên.

Kiểm tra (``find_candidate_keys``, chỉ ``SELECT`` toàn bảng qua Q12):

- Mỗi phép kiểm tra gồm 2 biểu thức: số dòng có null trong tổ hợp và số giá trị/tổ hợp phân biệt
  không null. Hai biểu thức của một phép kiểm tra luôn nằm chung một câu; mỗi câu ≤ 25 biểu thức.
- Mức 1 (đơn lẻ) → mức 2 → mức 3; tổ hợp chứa một khóa đã tìm thấy ở mức thấp hơn bị bỏ
  (không tối thiểu).
- Câu timeout: tách từng biểu thức thành một câu riêng; biểu thức vẫn timeout → phép kiểm tra
  ``timed_out = True``. Không bao giờ dùng ``TABLESAMPLE``: tính duy nhất trên mẫu không chứng
  minh được tính duy nhất toàn bảng (Q12 không có placeholder ``{sample}``).

Module không import ``psycopg2`` ở mức module: ``sql_catalog`` chỉ được import khi gửi truy vấn.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from itertools import combinations
from typing import Any, Literal

from .errors import QueryTimeout
from .models import (
    BaselineStatus,
    CandidateKeySearch,
    ColumnInfo,
    KeyCheckResult,
    PkBaselineDiff,
    TableInfo,
)
from .profiler import distinct_supported, is_array

__all__ = [
    "EXCLUDED_REASON",
    "KEY_NAME_TOKENS",
    "KEY_QID",
    "MAX_EXPRS_PER_STATEMENT",
    "MAX_KEY_ARITY",
    "MAX_KEY_CANDIDATE_COLUMNS",
    "NO_KEY_FOUND_TEXT",
    "UNSUPPORTED_REASON",
    "KeyCandidates",
    "KeyExpr",
    "actual_primary_keys",
    "best_non_key",
    "classify_key_columns",
    "compare_pk_baseline",
    "evaluate_key",
    "find_candidate_keys",
    "has_primary_key",
    "key_candidate_columns",
    "plan_key_batches",
    "plan_key_checks",
    "timed_out_result",
    "unique_index_columns",
]

KEY_QID = "Q12_key_uniqueness"

MAX_KEY_CANDIDATE_COLUMNS = 16
MAX_KEY_ARITY = 3
KEY_NAME_TOKENS: tuple[str, ...] = ("id", "code", "no", "symbol", "date")

# Giữ đồng bộ với sql_catalog.MAX_EXPRS_PER_STATEMENT (test kiểm tra hai giá trị bằng nhau);
# khai báo lại để module không phải import sql_catalog (kéo theo psycopg2).
MAX_EXPRS_PER_STATEMENT = 25

EXCLUDED_REASON = f"vượt giới hạn {MAX_KEY_CANDIDATE_COLUMNS} cột ứng viên"
UNSUPPORTED_REASON = "kiểu không hỗ trợ DISTINCT"
NO_KEY_FOUND_TEXT = "chưa tìm được khóa nghiệp vụ ứng viên"


# ---------------------------------------------------------------------------
# Chọn cột ứng viên (hàm thuần)
# ---------------------------------------------------------------------------


def has_primary_key(table: TableInfo) -> bool:
    return any(c.type == "p" for c in table.constraints)


def unique_index_columns(table: TableInfo) -> set[str]:
    """Cột thuộc unique index (bỏ phần tử biểu thức) hoặc unique constraint của bảng."""
    out: set[str] = set()
    for ix in table.indexes:
        if ix.is_unique:
            out.update(c for c in ix.columns if c is not None)
    for con in table.constraints:
        if con.type == "u":
            out.update(con.columns)
    return out


def _name_matches(name: str) -> bool:
    lowered = name.lower()
    return any(tok in lowered for tok in KEY_NAME_TOKENS)


def _distinct_measurable(col: ColumnInfo) -> bool:
    return distinct_supported(col) and not is_array(col)


@dataclass(frozen=True)
class KeyCandidates:
    """Kết quả chọn cột ứng viên của một bảng."""

    ordered: tuple[str, ...]      # mọi ứng viên đo được, theo thứ tự bước 3
    selected: tuple[str, ...]     # 16 cột đầu, dùng cho tổ hợp 2–3 cột
    excluded: tuple[str, ...]     # từ vị trí 17: chỉ kiểm tra đơn lẻ (Req 6.11)
    unsupported: tuple[str, ...]  # khớp tiêu chí nhưng kiểu không đo được count(DISTINCT)


def classify_key_columns(table: TableInfo) -> KeyCandidates:
    uniq = unique_index_columns(table)
    matched = [c for c in table.columns if c.name in uniq or _name_matches(c.name)]
    matched.sort(key=lambda c: (0 if c.name in uniq else 1, c.ordinal))
    ordered = tuple(c.name for c in matched if _distinct_measurable(c))
    unsupported = tuple(c.name for c in matched if not _distinct_measurable(c))
    return KeyCandidates(
        ordered=ordered,
        selected=ordered[:MAX_KEY_CANDIDATE_COLUMNS],
        excluded=ordered[MAX_KEY_CANDIDATE_COLUMNS:],
        unsupported=unsupported,
    )


def key_candidate_columns(table: TableInfo) -> tuple[list[str], list[str]]:
    """``(được chọn cho tổ hợp, bị loại do vượt giới hạn 16 cột)`` theo thứ tự ứng viên."""
    kc = classify_key_columns(table)
    return list(kc.selected), list(kc.excluded)


def plan_key_checks(
    cols: Sequence[str],
    arity: int,
    known_keys: Iterable[frozenset[str]] = (),
) -> list[tuple[str, ...]]:
    """Tổ hợp ``arity`` cột của ``cols`` (giữ thứ tự), bỏ tổ hợp chứa một khóa đã biết."""
    if not 1 <= arity <= MAX_KEY_ARITY:
        raise ValueError(f"arity phải trong 1..{MAX_KEY_ARITY}")
    known = [k for k in known_keys]
    return [combo for combo in combinations(cols, arity)
            if not any(k <= frozenset(combo) for k in known)]


# ---------------------------------------------------------------------------
# Đánh giá (hàm thuần)
# ---------------------------------------------------------------------------


def evaluate_key(
    total: int,
    null_rows: int,
    distinct: int,
    columns: Sequence[str] = (),
) -> KeyCheckResult:
    """Candidate_Business_Key khi và chỉ khi ``null_rows = 0`` và ``distinct = total > 0``.

    ``duplicate_ratio = (total - distinct) / total``: ``distinct`` chỉ đếm tổ hợp không null nên
    dòng có null được tính là không duy nhất. ``total = 0`` → ``duplicate_ratio = None``.
    """
    is_key = total > 0 and null_rows == 0 and distinct == total
    ratio = (total - distinct) / total if total > 0 else None
    return KeyCheckResult(
        columns=tuple(columns), total=total, distinct=distinct, null_rows=null_rows,
        duplicate_ratio=ratio, is_candidate_key=is_key, timed_out=False,
    )


def timed_out_result(
    columns: Sequence[str],
    *,
    total: int | None = None,
    null_rows: int | None = None,
    distinct: int | None = None,
) -> KeyCheckResult:
    """Kết quả của phép kiểm tra có ít nhất một biểu thức timeout; giữ số đo đã có."""
    return KeyCheckResult(
        columns=tuple(columns), total=total, distinct=distinct, null_rows=null_rows,
        duplicate_ratio=None, is_candidate_key=False, timed_out=True,
    )


def best_non_key(checks: Iterable[KeyCheckResult], order: Sequence[str]) -> KeyCheckResult | None:
    """Tổ hợp có ``duplicate_ratio`` nhỏ nhất; hòa thì ít cột hơn, rồi theo thứ tự cột ứng viên."""
    pos = {name: i for i, name in enumerate(order)}
    pool = [c for c in checks if not c.timed_out and c.duplicate_ratio is not None]
    if not pool:
        return None
    return min(pool, key=lambda c: (c.duplicate_ratio, len(c.columns),
                                    tuple(pos.get(n, len(pos)) for n in c.columns)))


# ---------------------------------------------------------------------------
# Kế hoạch câu lệnh Q12
# ---------------------------------------------------------------------------

KeyExprKind = Literal["NULL_ROWS", "DISTINCT"]


@dataclass(frozen=True)
class KeyExpr:
    """Một biểu thức Q12 (chưa ghép SQL): ``NULL_ROWS`` hoặc ``DISTINCT`` của một tổ hợp."""

    kind: KeyExprKind
    columns: tuple[str, ...]

    def catalog_kind(self) -> str:
        if self.kind == "NULL_ROWS":
            return "NULL_ROWS"
        return "DISTINCT_COUNT" if len(self.columns) == 1 else "DISTINCT_TUPLE"


def _check_exprs(combo: tuple[str, ...]) -> tuple[KeyExpr, KeyExpr]:
    return KeyExpr("NULL_ROWS", combo), KeyExpr("DISTINCT", combo)


def plan_key_batches(
    combos: Sequence[tuple[str, ...]],
    limit: int = MAX_EXPRS_PER_STATEMENT,
) -> list[list[tuple[str, ...]]]:
    """Chia phép kiểm tra thành nhóm sao cho mỗi câu ≤ ``limit`` biểu thức (2 biểu thức/phép)."""
    if not 2 <= limit <= MAX_EXPRS_PER_STATEMENT:
        raise ValueError(f"limit phải trong 2..{MAX_EXPRS_PER_STATEMENT}")
    per = limit // 2
    items = list(combos)
    return [items[i:i + per] for i in range(0, len(items), per)]


# ---------------------------------------------------------------------------
# Thực thi Q12
# ---------------------------------------------------------------------------


def _to_int(value: Any) -> int | None:
    return None if value is None else int(value)


def _run_q12(s: Any, table: TableInfo, exprs: Sequence[KeyExpr]) -> dict[Any, Any]:
    """Chạy một câu Q12 toàn bảng; trả ``{"total": n, KeyExpr: giá trị, ...}``."""
    from . import sql_catalog  # import muộn: chỉ cần khi thực sự gửi truy vấn

    batch = sql_catalog.build_exprs([sql_catalog.Expr(e.catalog_kind(), e.columns) for e in exprs])
    rows = s.query(
        KEY_QID,
        idents={"schema": table.schema, "table": table.name},
        fragments={"exprs": batch.fragment},
    )
    row = rows[0] if rows else {}
    out: dict[Any, Any] = {"total": _to_int(row.get("total"))}
    for alias, e in zip(batch.aliases, exprs):
        out[e] = _to_int(row.get(alias))
    return out


def _result_for(combo: tuple[str, ...], total: int | None, values: Mapping[KeyExpr, Any],
                timed_out: set[KeyExpr]) -> KeyCheckResult:
    e_null, e_dist = _check_exprs(combo)
    null_rows = None if e_null in timed_out else values.get(e_null)
    distinct = None if e_dist in timed_out else values.get(e_dist)
    if total is None or null_rows is None or distinct is None:
        return timed_out_result(combo, total=total, null_rows=null_rows, distinct=distinct)
    return evaluate_key(total, null_rows, distinct, combo)


def _run_level(s: Any, table: TableInfo, combos: Sequence[tuple[str, ...]]) -> list[KeyCheckResult]:
    results: list[KeyCheckResult] = []
    for group in plan_key_batches(combos):
        exprs = [e for combo in group for e in _check_exprs(combo)]
        try:
            res = _run_q12(s, table, exprs)
        except QueryTimeout:
            res = None
        if res is not None:
            results.extend(_result_for(c, res["total"], res, set()) for c in group)
            continue
        # Câu gộp timeout: tách từng biểu thức thành một câu riêng.
        values: dict[KeyExpr, Any] = {}
        timed_out: set[KeyExpr] = set()
        total: int | None = None
        for e in exprs:
            try:
                single = _run_q12(s, table, [e])
            except QueryTimeout:
                timed_out.add(e)
                continue
            values[e] = single[e]
            if total is None:
                total = single["total"]
        results.extend(_result_for(c, total, values, timed_out) for c in group)
    return results


def find_candidate_keys(s: Any, table: TableInfo) -> CandidateKeySearch:
    """Tìm Candidate_Business_Key trên toàn bảng cho ``table`` (bảng không có PK; Req 6.7–6.9).

    ``s`` có API ``query(qid, params, idents, fragments)`` (``ReadOnlySession`` hoặc ``FakeSession``).
    """
    kc = classify_key_columns(table)
    checks: list[KeyCheckResult] = []
    keys: list[frozenset[str]] = []

    for arity in range(1, MAX_KEY_ARITY + 1):
        cols = kc.ordered if arity == 1 else kc.selected
        combos = plan_key_checks(cols, arity, keys)
        if not combos:
            continue
        level = _run_level(s, table, combos)
        checks.extend(level)
        keys.extend(frozenset(r.columns) for r in level if r.is_candidate_key)

    candidate_keys = [r for r in checks if r.is_candidate_key]
    return CandidateKeySearch(
        table=table.name,
        candidate_columns=list(kc.ordered),
        excluded_columns=list(kc.excluded),
        checks=checks,
        candidate_keys=candidate_keys,
        best_non_key=None if candidate_keys else best_non_key(checks, kc.ordered),
        unsupported_columns=list(kc.unsupported),
    )


# ---------------------------------------------------------------------------
# So sánh PK baseline (Req 6.4, 6.5) – bổ sung ở task 20.2
# ---------------------------------------------------------------------------
#
# Mốc PK (Verified_PK_Baseline) chỉ đến từ biến ``PK_BASELINE`` trong ``.env`` (D14), đã parse
# bởi ``config.parse_pk_baseline`` thành ``{bảng: [cột, ...]}`` (``[]`` = bảng không có PK).
# Mã nguồn không chứa giá trị mốc nào.
#
# Quy ước đầu vào ``actual`` (bảng -> PK thực tế lấy từ Q05, ``contype = 'p'``):
# - giá trị là danh sách cột theo thứ tự trong constraint; ``None`` hoặc ``[]`` = bảng có mặt
#   nhưng không có PK;
# - bảng **vắng mặt** khỏi ``actual`` = Core_Tables không có trong ``SOURCE_SCHEMA``.
#
# Kết quả, đúng một ``PkBaselineDiff`` cho mỗi Core_Tables theo thứ tự ``CORE_TABLES``:
# - ``actual``: danh sách cột (``[]`` khi không có PK); ``None`` chỉ khi bảng vắng mặt.
# - ``baseline``: danh sách cột trong mốc; ``None`` khi mốc chưa đặt hoặc không có bảng đó.
# - ``status``:
#   - ``BASELINE_NOT_SET``: mốc chưa đặt hoặc không có bảng (kể cả khi bảng vắng mặt);
#   - ``MATCH``: danh sách cột có thứ tự bằng nhau (gồm trường hợp cả hai phía không có PK);
#   - ``DIFF``: còn lại. Bảng vắng mặt mà mốc có bảng đó cũng là ``DIFF`` (``actual = None``),
#     vì PK không xác minh được; nguyên nhân chi tiết nằm ở risk ``CORE_TABLE_NOT_IN_FCOM``.
# Tên bảng và tên cột so khớp chính xác (identifier PostgreSQL không quote là lower-case).
# Mục trong mốc không thuộc Core_Tables bị bỏ qua.


def actual_primary_keys(tables: Mapping[str, TableInfo]) -> dict[str, list[str]]:
    """PK thực tế của từng bảng từ constraint ``p`` (Q05), giữ thứ tự cột; ``[]`` khi không có PK."""
    out: dict[str, list[str]] = {}
    for name, table in tables.items():
        pk = next((c for c in table.constraints if c.type == "p"), None)
        out[name] = list(pk.columns) if pk is not None else []
    return out


def compare_pk_baseline(
    actual: Mapping[str, Sequence[str] | None],
    baseline: Mapping[str, Sequence[str]] | None,
    core_tables: Sequence[str] | None = None,
) -> list[PkBaselineDiff]:
    """So sánh PK thực tế với Verified_PK_Baseline cho mỗi Core_Tables (Req 6.4, 6.5).

    ``core_tables`` mặc định là ``collectors.CORE_TABLES``. Xem quy ước ở đầu mục.
    """
    if core_tables is None:
        from .collectors import CORE_TABLES  # import muộn, tránh phụ thuộc vòng khi khởi tạo

        core_tables = CORE_TABLES

    results: list[PkBaselineDiff] = []
    seen: set[str] = set()
    for table in core_tables:
        if table in seen:
            continue
        seen.add(table)

        present = table in actual
        act: list[str] | None = list(actual[table] or []) if present else None
        base: list[str] | None = None
        if baseline is not None and table in baseline:
            base = list(baseline[table])

        if base is None:
            status: BaselineStatus = "BASELINE_NOT_SET"
        elif act is not None and act == base:
            status = "MATCH"
        else:
            status = "DIFF"
        results.append(PkBaselineDiff(table=table, actual=act, baseline=base, status=status))
    return results
