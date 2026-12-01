# Feature: dwh-phase5-operations, Property 8: Kế toán Documented_Exclusion và tính bất biến khi thêm dòng bị loại trừ
"""Property test cho kế toán Documented_Exclusion của ``dwh_ops.recon_compare.evaluate_table``.

Mô hình tổng hợp Python trong file này tính lại đúng các cột mà khung
``ops/dwh_ops/sql/recon_source_aggregate.sql`` tính trên một bảng nguồn:

- ``in_scope`` = Load_Start_Date null, hoặc Fact_Grain_Date null, hoặc Fact_Grain_Date >= Load_Start_Date;
- ``scope_rows`` / ``before_lsd_rows`` = số dòng trong / ngoài phạm vi;
- ``empty_key_rows`` = dòng trong phạm vi có khóa null hoặc text độ dài 0;
- ``distinct_keys`` = số khóa phân biệt (khác rỗng) trong phạm vi;
- ``late_rows`` = dòng trong phạm vi có watermark lớn hơn watermark đã lưu (null so sánh ra null -> không đếm);
- tổng số đo = ``coalesce(sum(round(m, scale)) FILTER (in_scope AND khóa khác rỗng), 0)``, null bị bỏ qua.

Với mọi tập dòng nguồn tổng hợp và DWH khớp (DWH dựng từ cùng mô hình), ``scope_rows = expected_rows +
EMPTY_KEY + DUPLICATE_KEY`` và trạng thái là ``PASS``; khi thêm dòng trước Load_Start_Date, dòng khóa
null/rỗng, hoặc bản sao khóa đã có (bảng Dimension), ``expected_rows`` và Recon_Status không đổi, đúng
một loại Documented_Exclusion tăng đúng bằng số dòng thêm; khi thêm một Late_Row, trạng thái thành ``DRIFT``.

**Validates: Requirements 9.5, 9.8, 9.10**
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_ops.recon_compare import (
    EXCL_BEFORE_LOAD_START,
    EXCL_DUPLICATE_KEY,
    EXCL_EMPTY_KEY,
    MEASURE_SKIPPED_DUPLICATE_KEY,
    STATUS_DRIFT,
    STATUS_PASS,
    evaluate_table,
)
from dwh_ops.recon_dwh import DwhAggregate
from dwh_ops.recon_manifest import ReconTable
from dwh_ops.recon_source import SourceAggregate

# ---------------------------------------------------------------------------
# Dòng nguồn tổng hợp và mô hình tổng hợp
# ---------------------------------------------------------------------------

_BASE_DAY = date(2026, 1, 1)


@dataclass(frozen=True)
class Row:
    key: Any                       # str | int | None
    w: int | None                  # cột watermark (giá trị so sánh được)
    g: date | None                 # Fact_Grain_Date
    m: tuple[Decimal | None, ...]  # số đo theo thứ tự ReconTable.measures


@dataclass(frozen=True)
class Table:
    spec: ReconTable
    key_type: str                  # "text" hoặc "numeric"
    scales: tuple[int | None, ...]
    lsd: date | None
    wm: int                        # watermark đã lưu (bảng đã nạp)


def _is_empty(key: Any) -> bool:
    return key is None or len(str(key)) == 0


def _in_scope(row: Row, lsd: date | None) -> bool:
    return lsd is None or row.g is None or row.g >= lsd


def _round(value: Decimal, scale: int | None) -> Decimal:
    if scale is None:
        return value
    return value.quantize(Decimal(1).scaleb(-scale), rounding=ROUND_HALF_UP)


def model_aggregate(table: Table, rows: list[Row]) -> SourceAggregate:
    """Mô hình Python của recon_source_aggregate.sql (viết độc lập với mã được kiểm)."""
    scope = [r for r in rows if _in_scope(r, table.lsd)]
    keyed = [r for r in scope if not _is_empty(r.key)]
    measures: dict[str, Decimal] = {}
    for i, col in enumerate(table.spec.measures):
        total = Decimal(0)
        for r in keyed:
            if r.m[i] is not None:
                total += _round(r.m[i], table.scales[i])
        measures[col] = total
    return SourceAggregate(
        scope_rows=len(scope),
        before_lsd_rows=len(rows) - len(scope),
        empty_key_rows=len(scope) - len(keyed),
        distinct_keys=len({r.key for r in keyed}),
        late_rows=sum(1 for r in scope if r.w is not None and r.w > table.wm),
        measures=measures,
    )


def matching_dwh(src: SourceAggregate) -> DwhAggregate:
    """DWH đã nạp khớp nguồn: một dòng mỗi khóa phân biệt, tổng số đo bằng tổng nguồn."""
    return DwhAggregate(rows=src.distinct_keys, distinct_keys=src.distinct_keys, measures=dict(src.measures))


def evaluate(table: Table, src: SourceAggregate, dwh: DwhAggregate) -> Any:
    return evaluate_table(table.spec, src, dwh, True, {})


# ---------------------------------------------------------------------------
# Generator
# ---------------------------------------------------------------------------

_MEASURE_NAMES = ("order_qty", "exec_qty", "cancel_qty")
_measure_values = st.one_of(
    st.none(),
    st.decimals(min_value=Decimal("-1000"), max_value=Decimal("100000"), places=4, allow_nan=False),
)


@st.composite
def tables(draw: Any, *, need_lsd: bool = False, kinds: tuple[str, ...] = ("DIM", "DIM_SCD2", "FACT")) -> Table:
    kind = draw(st.sampled_from(kinds))
    n_measures = draw(st.integers(min_value=1, max_value=3)) if kind == "FACT" else 0
    measures = _MEASURE_NAMES[:n_measures]
    spec = ReconTable(dwh_table="t_" + kind.lower(), kind=kind, key="k", surrogate_key="sk", measures=measures)
    scales = tuple(draw(st.sampled_from((0, 2, 4, None))) for _ in measures)
    lsd = _BASE_DAY if need_lsd else draw(st.one_of(st.none(), st.just(_BASE_DAY)))
    return Table(
        spec=spec,
        key_type=draw(st.sampled_from(("text", "numeric"))),
        scales=scales,
        lsd=lsd,
        wm=draw(st.integers(min_value=-1000, max_value=1000)),
    )


def _keys(table: Table) -> st.SearchStrategy[Any]:
    if table.key_type == "text":
        return st.text(alphabet="ABCxyz01 ", min_size=1, max_size=4)
    return st.integers(min_value=-50, max_value=50)


def _empty_keys(table: Table) -> st.SearchStrategy[Any]:
    return st.sampled_from((None, "")) if table.key_type == "text" else st.none()


def _grains_in_scope(table: Table) -> st.SearchStrategy[date | None]:
    days = st.integers(min_value=0, max_value=60).map(lambda d: _BASE_DAY + timedelta(days=d))
    return st.one_of(st.none(), days)


def _grains_before(table: Table) -> st.SearchStrategy[date]:
    assert table.lsd is not None
    return st.integers(min_value=1, max_value=60).map(lambda d: table.lsd - timedelta(days=d))


def _w_not_late(table: Table) -> st.SearchStrategy[int | None]:
    return st.one_of(st.none(), st.integers(min_value=table.wm - 500, max_value=table.wm))


def _w_late(table: Table) -> st.SearchStrategy[int]:
    return st.integers(min_value=table.wm + 1, max_value=table.wm + 500)


def _w_any(table: Table) -> st.SearchStrategy[int | None]:
    return st.one_of(_w_not_late(table), _w_late(table))


def _m(table: Table) -> st.SearchStrategy[tuple[Decimal | None, ...]]:
    return st.tuples(*(_measure_values for _ in table.spec.measures))


@st.composite
def base_rows(draw: Any, table: Table) -> list[Row]:
    """Dòng nguồn đã nạp đầy đủ: không có Late_Row; có thể có dòng ngoài phạm vi, khóa rỗng, khóa trùng.

    Luôn có ít nhất một dòng trong phạm vi với khóa khác rỗng (để có khóa đã có cho bản sao).
    """
    anchor = Row(draw(_keys(table)), draw(_w_not_late(table)), draw(_grains_in_scope(table)), draw(_m(table)))
    in_scope_row = st.builds(
        Row,
        key=st.one_of(_keys(table), _empty_keys(table)),
        w=_w_not_late(table),
        g=_grains_in_scope(table),
        m=_m(table),
    )
    rows = [anchor] + draw(st.lists(in_scope_row, max_size=15))
    if table.lsd is not None:
        out_of_scope = st.builds(Row, key=st.one_of(_keys(table), _empty_keys(table)), w=_w_any(table),
                                 g=_grains_before(table), m=_m(table))
        rows += draw(st.lists(out_of_scope, max_size=5))
    return draw(st.permutations(rows))


# ---------------------------------------------------------------------------
# Property
# ---------------------------------------------------------------------------


def _check_accounting(table: Table, src: SourceAggregate, result: Any) -> None:
    ex = result.exclusions
    assert set(ex) == {EXCL_BEFORE_LOAD_START, EXCL_EMPTY_KEY, EXCL_DUPLICATE_KEY}
    assert all(v >= 0 for v in ex.values())
    assert result.expected_rows == src.distinct_keys
    assert src.scope_rows == result.expected_rows + ex[EXCL_EMPTY_KEY] + ex[EXCL_DUPLICATE_KEY]
    assert ex[EXCL_BEFORE_LOAD_START] == src.before_lsd_rows
    if table.spec.kind == "FACT" and ex[EXCL_DUPLICATE_KEY] > 0:
        assert result.measure_check == MEASURE_SKIPPED_DUPLICATE_KEY


_MUTATIONS = ("before_lsd", "empty_key", "duplicate_key", "late_row")


@settings(max_examples=100, deadline=None)
@given(data=st.data())
def test_documented_exclusion_accounting_and_invariance(data: st.DataObject) -> None:
    mutation = data.draw(st.sampled_from(_MUTATIONS), label="mutation")
    kinds = ("DIM", "DIM_SCD2") if mutation == "duplicate_key" else ("DIM", "DIM_SCD2", "FACT")
    table = data.draw(tables(need_lsd=mutation == "before_lsd", kinds=kinds), label="table")
    rows = data.draw(base_rows(table), label="rows")

    # DWH đã nạp khớp nguồn -> kế toán đúng và PASS.
    src = model_aggregate(table, rows)
    dwh = matching_dwh(src)
    base = evaluate(table, src, dwh)
    _check_accounting(table, src, base)
    assert base.status == STATUS_PASS, base.reason

    n = data.draw(st.integers(min_value=1, max_value=5), label="n")
    if mutation == "before_lsd":
        extra = data.draw(st.lists(st.builds(Row, key=st.one_of(_keys(table), _empty_keys(table)),
                                             w=_w_any(table), g=_grains_before(table), m=_m(table)),
                                   min_size=n, max_size=n), label="extra")
        changed = EXCL_BEFORE_LOAD_START
    elif mutation == "empty_key":
        extra = data.draw(st.lists(st.builds(Row, key=_empty_keys(table), w=_w_not_late(table),
                                             g=_grains_in_scope(table), m=_m(table)),
                                   min_size=n, max_size=n), label="extra")
        changed = EXCL_EMPTY_KEY
    elif mutation == "duplicate_key":
        existing = sorted({r.key for r in rows if _in_scope(r, table.lsd) and not _is_empty(r.key)}, key=repr)
        extra = data.draw(st.lists(st.builds(Row, key=st.sampled_from(existing), w=_w_not_late(table),
                                             g=_grains_in_scope(table), m=_m(table)),
                                   min_size=n, max_size=n), label="extra")
        changed = EXCL_DUPLICATE_KEY
    else:
        late = data.draw(st.builds(Row, key=st.one_of(_keys(table), _empty_keys(table)), w=_w_late(table),
                                   g=_grains_in_scope(table), m=_m(table)), label="late")
        extra = [late]
        changed = None

    pos = data.draw(st.integers(min_value=0, max_value=len(rows)), label="pos")
    mutated_rows = rows[:pos] + extra + rows[pos:]
    src2 = model_aggregate(table, mutated_rows)
    # DWH không đổi: dòng thêm vào không được nạp (bị loại trừ hoặc chưa tới watermark).
    after = evaluate(table, src2, dwh)
    _check_accounting(table, src2, after)

    if changed is None:
        assert src2.late_rows >= 1
        assert after.status == STATUS_DRIFT
        return

    assert after.expected_rows == base.expected_rows
    assert after.status == base.status == STATUS_PASS
    for name, value in after.exclusions.items():
        delta = value - base.exclusions[name]
        assert delta == (n if name == changed else 0), (name, delta)
    # Dòng bị loại trừ không đóng góp vào tổng số đo của nguồn.
    assert src2.measures == src.measures


def test_model_example_counts() -> None:
    """Ví dụ cố định: kiểm mô hình tổng hợp khớp ngữ nghĩa khung SQL."""
    spec = ReconTable(dwh_table="t_fact", kind="FACT", key="k", surrogate_key="sk", measures=("order_qty",))
    table = Table(spec=spec, key_type="text", scales=(0,), lsd=_BASE_DAY, wm=10)
    before = _BASE_DAY - timedelta(days=1)
    rows = [
        Row("A", 5, _BASE_DAY, (Decimal("1.5"),)),   # làm tròn half-up -> 2
        Row("B", None, None, (None,)),               # grain null -> trong phạm vi; số đo null bỏ qua
        Row("", 1, _BASE_DAY, (Decimal("7"),)),      # khóa rỗng: không vào tổng
        Row(None, 11, _BASE_DAY, (Decimal("7"),)),   # khóa null nhưng là Late_Row
        Row("C", 99, before, (Decimal("9"),)),       # ngoài phạm vi: không late, không vào tổng
    ]
    agg = model_aggregate(table, rows)
    assert agg == SourceAggregate(scope_rows=4, before_lsd_rows=1, empty_key_rows=2, distinct_keys=2,
                                  late_rows=1, measures={"order_qty": Decimal("2")})
    result = evaluate(table, replace(agg, late_rows=0), matching_dwh(agg))
    assert result.status == STATUS_PASS
    assert result.exclusions == {EXCL_BEFORE_LOAD_START: 1, EXCL_EMPTY_KEY: 2, EXCL_DUPLICATE_KEY: 0}
