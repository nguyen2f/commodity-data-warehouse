# Feature: dwh-phase5-operations, Property 7: Gán Recon_Status đúng thứ tự ưu tiên
"""Property test cho ``dwh_ops.recon_compare.evaluate_table``.

Với mọi SourceAggregate hợp lệ (``empty_key_rows + distinct_keys ≤ scope_rows``), DwhAggregate và cờ
watermark, ``evaluate_table`` trả ``NOT_LOADED`` khi và chỉ khi không có watermark; ngược lại ``DRIFT``
khi và chỉ khi ``late_rows > 0``; ngược lại ``PASS`` khi và chỉ khi ``distinct_keys == dwh.rows`` và
(bảng không phải ``FACT``, hoặc có khóa trùng nên ``measure_check = SKIPPED_DUPLICATE_KEY``, hoặc mọi
tổng số đo bằng nhau tuyệt đối); ``SOURCE_DELETED`` (PA5-20) khi và chỉ khi ``dwh.rows > distinct_keys``,
kiểm mức khóa đã chạy, nhất quán với số đếm, không thiếu khóa nguồn trong DWH, số khóa đã xóa bằng
chênh lệch và (khi so số đo) tổng trên khóa chung bằng tổng nguồn; ``FAIL`` trong trường hợp còn lại
với ``reason`` đúng chiều lệch hoặc lý do kiểm mức khóa;
``measure_check = SKIPPED_DUPLICATE_KEY`` khi và chỉ khi bảng ``FACT`` có
``scope_rows − empty_key_rows > distinct_keys``.

Mô hình tham chiếu viết riêng trong file này. Số đếm không nhất quán phải raise ``ValueError``.

**Validates: Requirements 9.8, 9.9, 9.14**
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_ops.recon_compare import KeyCheck, evaluate_table
from dwh_ops.recon_manifest import ReconTable

_COLS = ("m_a", "m_b", "m_c")


@dataclass(frozen=True)
class _Src:
    scope_rows: int
    before_lsd_rows: int
    empty_key_rows: int
    distinct_keys: int
    late_rows: int
    measures: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class _Dwh:
    rows: int
    distinct_keys: int
    measures: Mapping[str, Any] = field(default_factory=dict)


@st.composite
def recon_tables(draw: Any) -> ReconTable:
    kind = draw(st.sampled_from(("DIM", "DIM_SCD2", "FACT")))
    measures = tuple(draw(st.lists(st.sampled_from(_COLS), unique=True, max_size=3))) if kind == "FACT" else ()
    return ReconTable(dwh_table="t_x", kind=kind, key="k_x", surrogate_key="sk_x", measures=measures)


# Giá trị nhỏ để các tổng hay trùng nhau; Decimal("1.0") == Decimal("1") kiểm so sánh tuyệt đối theo giá trị.
_DEC = st.one_of(
    st.sampled_from((Decimal("0"), Decimal("1"), Decimal("1.0"), Decimal("2.5"), Decimal("-3"))),
    st.decimals(min_value=-10**6, max_value=10**6, places=4, allow_nan=False, allow_infinity=False),
)
_SMALL = st.integers(min_value=0, max_value=6)


@st.composite
def valid_sources(draw: Any, table: ReconTable) -> _Src:
    empty = draw(_SMALL)
    distinct = draw(_SMALL)
    dup = draw(st.one_of(st.just(0), _SMALL))
    src_m: dict[str, Any] = {}
    for col in table.measures:
        if draw(st.integers(0, 9)) > 0:  # đôi khi thiếu tổng (None) -> không bằng
            src_m[col] = draw(_DEC)
    return _Src(
        scope_rows=empty + distinct + dup,
        before_lsd_rows=draw(_SMALL),
        empty_key_rows=empty,
        distinct_keys=distinct,
        late_rows=draw(st.one_of(st.just(0), _SMALL)),
        measures=src_m,
    )


@st.composite
def dwh_aggs(draw: Any, table: ReconTable, src: _Src | None) -> _Dwh:
    if src is not None and draw(st.booleans()):
        rows = src.distinct_keys
    else:
        rows = draw(_SMALL)
    dwh_m: dict[str, Any] = {}
    for col in table.measures:
        choice = draw(st.integers(0, 9))
        if src is not None and col in src.measures and choice < 6:
            dwh_m[col] = src.measures[col]
        elif choice < 9:
            dwh_m[col] = draw(_DEC)
    return _Dwh(rows=rows, distinct_keys=rows, measures=dwh_m)


def _model(table: ReconTable, src: _Src, dwh: _Dwh, wm: bool, kc: KeyCheck | None = None) -> tuple[str, str, str]:
    """(status, reason, measure_check) theo đặc tả Property 7 (gồm SOURCE_DELETED của PA5-20)."""
    is_fact = table.kind == "FACT"
    has_dup = src.scope_rows - src.empty_key_rows > src.distinct_keys
    if not is_fact:
        mcheck = "NOT_APPLICABLE"
    elif has_dup:
        mcheck = "SKIPPED_DUPLICATE_KEY"
    else:
        mcheck = "COMPARED"
    sums_equal = all(
        src.measures.get(c) is not None
        and dwh.measures.get(c) is not None
        and Decimal(src.measures[c]) == Decimal(dwh.measures[c])
        for c in table.measures
    )
    if not wm:
        return "NOT_LOADED", "NO_WATERMARK", mcheck
    if src.late_rows > 0:
        return "DRIFT", "LATE_ROWS", mcheck
    rows_ok = src.distinct_keys == dwh.rows
    if rows_ok and (not is_fact or mcheck == "SKIPPED_DUPLICATE_KEY" or sums_equal):
        return "PASS", "", mcheck
    if not rows_ok:
        if dwh.rows > src.distinct_keys and kc is not None:
            return (*_model_deleted(table, src, dwh, mcheck, kc), mcheck)
        return "FAIL", ("DWH_GREATER" if dwh.rows > src.distinct_keys else "SOURCE_GREATER"), mcheck
    return "FAIL", "MEASURE_MISMATCH", mcheck


def _model_deleted(table: ReconTable, src: _Src, dwh: _Dwh, mcheck: str, kc: KeyCheck) -> tuple[str, str]:
    """PA5-20: bảng FAIL/DWH_GREATER theo số dòng, có kiểm mức khóa."""
    if not kc.ran:
        return "FAIL", "KEY_CHECK_SKIPPED"
    if kc.source_keys != src.distinct_keys or kc.dwh_keys != dwh.rows:
        return "FAIL", "KEY_CHECK_INCONSISTENT"
    if kc.missing_in_dwh > 0:
        return "FAIL", "SOURCE_KEYS_MISSING_IN_DWH"
    if kc.source_deleted_keys != dwh.rows - src.distinct_keys:
        return "FAIL", "DELETED_COUNT_MISMATCH"
    if mcheck == "COMPARED":
        for c in table.measures:
            s, d = src.measures.get(c), kc.common_measures.get(c)
            if s is None or d is None or Decimal(s) != Decimal(d):
                return "FAIL", "MEASURE_MISMATCH"
    return "SOURCE_DELETED", "SOURCE_ROWS_DELETED"


@st.composite
def key_checks(draw: Any, table: ReconTable, src: _Src, dwh: _Dwh) -> KeyCheck | None:
    """Kiểm mức khóa: không có, bị bỏ qua, hoặc đã chạy (thường nhất quán với số đếm để phủ SOURCE_DELETED)."""
    kind = draw(st.sampled_from(("none", "skipped", "ran", "ran", "ran")))
    if kind == "none":
        return None
    if kind == "skipped":
        return KeyCheck(ran=False, skip_reason="KEY_LIMIT")
    consistent = draw(st.integers(0, 9)) < 7
    diff = max(dwh.rows - src.distinct_keys, 0)
    common: dict[str, Any] = {}
    for col in table.measures:
        if consistent and col in src.measures and draw(st.integers(0, 9)) < 7:
            common[col] = src.measures[col]
        elif draw(st.booleans()):
            common[col] = draw(_DEC)
    return KeyCheck(
        ran=True,
        source_keys=src.distinct_keys if consistent or draw(st.booleans()) else draw(_SMALL),
        dwh_keys=dwh.rows if consistent or draw(st.booleans()) else draw(_SMALL),
        missing_in_dwh=0 if consistent or draw(st.booleans()) else draw(st.integers(1, 3)),
        source_deleted_keys=diff if consistent or draw(st.booleans()) else draw(_SMALL),
        common_measures=common,
    )


@settings(max_examples=300, deadline=None)
@given(data=st.data())
def test_evaluate_table_priority_order(data: st.DataObject) -> None:
    table = data.draw(recon_tables(), label="table")
    src = data.draw(valid_sources(table), label="source")
    dwh = data.draw(dwh_aggs(table, src), label="dwh")
    wm = data.draw(st.booleans(), label="watermark_present")
    dq = data.draw(st.dictionaries(st.sampled_from(("R1", "R2")), st.integers(0, 50)), label="dq")
    kc = data.draw(key_checks(table, src, dwh), label="key_check")

    res = evaluate_table(table, src, dwh, wm, dq, key_check=kc)
    status, reason, mcheck = _model(table, src, dwh, wm, kc)

    assert res.status == status
    assert res.reason == reason
    assert res.measure_check == mcheck
    # SOURCE_DELETED chỉ xuất hiện khi DWH lớn hơn, không có Late_Row và kiểm mức khóa đã chạy.
    if res.status == "SOURCE_DELETED":
        assert wm and src.late_rows == 0 and dwh.rows > src.distinct_keys and kc is not None and kc.ran
        assert res.source_deleted_keys == dwh.rows - src.distinct_keys
    # key_check chỉ được ghi vào kết quả ở nhánh DWH_GREATER.
    used = wm and src.late_rows == 0 and dwh.rows > src.distinct_keys and kc is not None
    assert (res.key_check is not None) == used
    # SKIPPED_DUPLICATE_KEY khi và chỉ khi FACT có khóa trùng.
    assert (res.measure_check == "SKIPPED_DUPLICATE_KEY") == (
        table.kind == "FACT" and src.scope_rows - src.empty_key_rows > src.distinct_keys
    )
    assert res.expected_rows == src.distinct_keys
    assert res.dwh_rows == dwh.rows
    assert res.exclusions == {
        "BEFORE_LOAD_START": src.before_lsd_rows,
        "EMPTY_KEY": src.empty_key_rows,
        "DUPLICATE_KEY": src.scope_rows - src.empty_key_rows - src.distinct_keys,
    }
    assert res.dq == dict(dq)
    assert set(res.measures) == set(table.measures)


@settings(max_examples=300, deadline=None)
@given(data=st.data())
def test_evaluate_table_source_missing(data: st.DataObject) -> None:
    table = data.draw(recon_tables(), label="table")
    dwh = data.draw(dwh_aggs(table, None), label="dwh")
    wm = data.draw(st.booleans(), label="watermark_present")
    if wm:
        with pytest.raises(ValueError):
            evaluate_table(table, None, dwh, True, {})
    else:
        res = evaluate_table(table, None, dwh, False, {})
        assert res.status == "NOT_LOADED"
        assert res.expected_rows is None
        assert res.measure_check == "NOT_APPLICABLE"


@settings(max_examples=300, deadline=None)
@given(data=st.data())
def test_evaluate_table_rejects_inconsistent_counts(data: st.DataObject) -> None:
    table = data.draw(recon_tables(), label="table")
    empty = data.draw(_SMALL)
    distinct = data.draw(_SMALL)
    scope = data.draw(st.integers(min_value=0, max_value=empty + distinct - 1)) if empty + distinct > 0 else None
    negative = data.draw(st.sampled_from(("scope_rows", "before_lsd_rows", "empty_key_rows", "distinct_keys", "late_rows")))
    if scope is None or data.draw(st.booleans()):
        base = _Src(scope_rows=empty + distinct, before_lsd_rows=0, empty_key_rows=empty,
                    distinct_keys=distinct, late_rows=0)
        src = _Src(**{**base.__dict__, negative: -1 - data.draw(_SMALL)})
    else:
        src = _Src(scope_rows=scope, before_lsd_rows=0, empty_key_rows=empty, distinct_keys=distinct, late_rows=0)
    dwh = _Dwh(rows=0, distinct_keys=0)
    with pytest.raises(ValueError):
        evaluate_table(table, src, dwh, data.draw(st.booleans()), {})
