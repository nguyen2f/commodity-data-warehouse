"""Property 5: Khử trùng ``commodity`` cho kết quả duy nhất, không phụ thuộc thứ tự.

*Với mọi* tập dòng ``commodity`` nguồn (có thể trùng ``uacode``), kết quả giữ lại đúng một dòng cho mỗi
``uacode``, là dòng lớn nhất theo thứ tự (``lastchange`` giảm dần, rồi ``logtime`` giảm dần, rồi bộ giá
trị các cột được ánh xạ tăng dần theo thứ tự văn bản với null sau cùng); số sự kiện
``DUPLICATE_SOURCE_KEY`` bằng số dòng bị bỏ; và kết quả không đổi khi hoán vị thứ tự các dòng đầu vào
(confluence).

**Validates: Requirements 10.5**

Tên cột là tên tổng hợp (không phải tên nguồn thật); tiêu chí truyền tường minh qua ``DedupSpec`` nên
test không đọc Source_Mapping_File.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from etl_pipeline.transform.rows import (
    DIM_COMMODITY_TABLE,
    DUPLICATE_SOURCE_KEY,
    DedupSpec,
    dedup_commodity,
)

KEY = "nk_s"
WATERMARK = "chg_s"
FALLBACK = "lt_s"
VALUE_COLS = ("nm_s", "lot_s")
EXTRA = "note_s"  # cột không được ánh xạ: chỉ tham gia bước phân xử cuối (cả dòng)

_T = [datetime(2026, 1, 1), datetime(2026, 1, 1, 12), datetime(2026, 2, 1)]
# Tập nhỏ để có nhiều dòng hòa ở từng tiêu chí; "10" < "2" và "B" < "a" theo thứ tự văn bản.
timestamps = st.sampled_from([None, *_T])
names = st.sampled_from([None, "a", "B", "10", "9"])
lots = st.sampled_from([None, 1, 2, 10])
notes = st.sampled_from([None, "p", "q"])
present_keys = st.sampled_from(["K1", "K2", "K3", " K1"])
missing_keys = st.sampled_from([None, ""])

specs = st.sampled_from(
    [
        DedupSpec(DIM_COMMODITY_TABLE, KEY, (WATERMARK, FALLBACK), VALUE_COLS),
        DedupSpec(DIM_COMMODITY_TABLE, KEY, (WATERMARK,), VALUE_COLS),
    ]
)


@st.composite
def source_row(draw: st.DrawFn) -> dict[str, Any]:
    key = draw(st.one_of(present_keys, present_keys, present_keys, missing_keys))
    return {
        KEY: key,
        WATERMARK: draw(timestamps),
        FALLBACK: draw(timestamps),
        VALUE_COLS[0]: draw(names),
        VALUE_COLS[1]: draw(lots),
        EXTRA: draw(notes),
    }


rows_strategy = st.lists(source_row(), max_size=12)


def _text(value: Any) -> tuple[int, str]:
    """Khóa sắp xếp văn bản tăng dần, null sau cùng (oracle độc lập)."""
    return (1, "") if value is None else (0, str(value))


def _best(group: list[dict[str, Any]], spec: DedupSpec) -> list[dict[str, Any]]:
    """Các dòng hòa ở vị trí lớn nhất theo Q-P2-05 (trước bước phân xử cả dòng)."""
    cands = list(group)
    for col in spec.desc_columns:
        non_null = [r[col] for r in cands if r[col] is not None]
        if non_null:
            top = max(non_null)
            cands = [r for r in cands if r[col] == top]
    best_vals = min(tuple(_text(r[c]) for c in spec.value_columns) for r in cands)
    return [r for r in cands if tuple(_text(r[c]) for c in spec.value_columns) == best_vals]


def _whole_row(row: dict[str, Any]) -> tuple[tuple[int, str], ...]:
    return tuple(_text(row[c]) for c in sorted(row))


@settings(max_examples=400)
@given(rows=rows_strategy, spec=specs, data=st.data())
def test_dedup_keeps_one_max_row_per_key_and_is_order_independent(
    rows: list[dict[str, Any]], spec: DedupSpec, data: st.DataObject
) -> None:
    kept, events = dedup_commodity(rows, spec=spec)

    groups: dict[str, list[dict[str, Any]]] = {}
    empty: list[dict[str, Any]] = []
    for r in rows:
        if r[KEY] is None or r[KEY] == "":
            empty.append(r)
        else:
            groups.setdefault(r[KEY], []).append(r)

    kept_keyed = [r for r in kept if r[KEY] not in (None, "")]
    kept_empty = [r for r in kept if r[KEY] in (None, "")]

    # Đúng một dòng cho mỗi Natural_Key, theo thứ tự Natural_Key; dòng khóa rỗng đi qua nguyên vẹn.
    assert [r[KEY] for r in kept_keyed] == sorted(groups)
    assert Counter(_whole_row(r) for r in kept_empty) == Counter(_whole_row(r) for r in empty)
    assert len(kept) == len(groups) + len(empty)

    # Dòng giữ lại là dòng lớn nhất theo watermark↓, dự phòng↓, giá trị ánh xạ↑ (null sau cùng);
    # hòa hết thì phân xử theo bộ giá trị cả dòng tăng dần.
    for row in kept_keyed:
        cands = _best(groups[row[KEY]], spec)
        assert row in cands
        assert _whole_row(row) == min(_whole_row(c) for c in cands)

    # Mỗi dòng bị bỏ → đúng một DUPLICATE_SOURCE_KEY gắn Natural_Key, bảng dim_commodity.
    assert len(events) == sum(len(g) for g in groups.values()) - len(groups)
    assert {e.rule_code for e in events} <= {DUPLICATE_SOURCE_KEY}
    assert {e.table_name for e in events} <= {DIM_COMMODITY_TABLE}
    assert Counter(e.record_key for e in events) == Counter(
        {k: len(g) - 1 for k, g in groups.items() if len(g) > 1}
    )

    # Confluence: hoán vị đầu vào không đổi kết quả (dòng giữ lại và sự kiện).
    shuffled = data.draw(st.permutations(rows), label="shuffled")
    kept2, events2 = dedup_commodity(shuffled, spec=spec)
    assert kept2 == kept
    assert events2 == events
    # Đầu vào không bị sửa.
    assert all(r is not k for r in rows for k in kept)
