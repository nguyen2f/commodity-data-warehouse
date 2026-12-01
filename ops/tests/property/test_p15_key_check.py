# Feature: dwh-phase5-operations, Property 15: Phân loại SOURCE_DELETED ở mức khóa
"""Property test cho ``compute_key_check`` + ``evaluate_table`` (PA5-20), hàm thuần.

Với mọi tập dòng nguồn (khóa phân biệt, số đo) và mọi tập dòng DWH dựng từ một tập con khóa nguồn
cộng các khóa chỉ có ở DWH (dòng đã xóa ở nguồn), có thể đổi số đo của một số dòng chung, và với khóa
so dưới dạng text hoặc numeric (nguồn trả text như ``CAST(k AS text)``, DWH trả ``Decimal`` có thể khác
scale), ``compute_key_check`` cho đúng số khóa hai phía, số khóa nguồn thiếu trong DWH và số khóa đã
xóa ở nguồn theo phép toán tập hợp; và ``evaluate_table`` (aggregate dựng nhất quán từ cùng các dòng,
không Late_Row) cho ``SOURCE_DELETED`` khi và chỉ khi DWH nhiều dòng hơn, mọi khóa nguồn có trong DWH
và tổng số đo DWH trên khóa chung bằng tổng nguồn; ngược lại ``FAIL`` với lý do
``SOURCE_KEYS_MISSING_IN_DWH`` hoặc ``MEASURE_MISMATCH``; kiểm bị bỏ qua → ``FAIL``
``KEY_CHECK_SKIPPED``. Kết quả ghi file không chứa giá trị khóa.

Mô hình tham chiếu (phép toán tập hợp) viết riêng trong file này.

**Validates: Requirements 9.8, 9.10, 9.14, 9.16**
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_ops.recon_compare import compute_key_check, evaluate_table, key_check_skipped, key_normalizer
from dwh_ops.recon_manifest import ReconTable

_MEASURES = ("q_a", "q_b")
_DEC = st.decimals(min_value=-1000, max_value=1000, places=2, allow_nan=False, allow_infinity=False)


@dataclass(frozen=True)
class _Src:
    scope_rows: int
    before_lsd_rows: int
    empty_key_rows: int
    distinct_keys: int
    late_rows: int
    measures: dict[str, Decimal] = field(default_factory=dict)


@dataclass(frozen=True)
class _Dwh:
    rows: int
    distinct_keys: int
    measures: dict[str, Decimal] = field(default_factory=dict)


@st.composite
def scenarios(draw: Any) -> dict[str, Any]:
    kind = draw(st.sampled_from(("FACT", "DIM")))
    numeric = draw(st.booleans())
    measures = _MEASURES if kind == "FACT" else ()
    universe = draw(st.lists(st.integers(0, 10**6), unique=True, min_size=0, max_size=25))
    split = draw(st.integers(0, len(universe)))
    src_keys, dwh_only = universe[:split], universe[split:]
    # Khóa nguồn không có trong DWH (chưa nạp) – đôi khi.
    missing = set(draw(st.lists(st.sampled_from(src_keys), unique=True, max_size=3))) if src_keys and draw(st.booleans()) else set()
    src_rows = {k: {m: draw(_DEC) for m in measures} for k in src_keys}
    dwh_rows: list[tuple[int, dict[str, Decimal]]] = []
    for k in src_keys:
        if k in missing:
            continue
        values = dict(src_rows[k])
        if measures and draw(st.integers(0, 9)) == 0:
            values[measures[0]] = values[measures[0]] + Decimal("0.01")
        dwh_rows.append((k, values))
    for k in dwh_only:
        dwh_rows.append((k, {m: draw(_DEC) for m in measures}))
    order = draw(st.permutations(range(len(dwh_rows))))
    return {
        "table": ReconTable(dwh_table="t_k", kind=kind, key="k_x", surrogate_key="sk_x", measures=measures),
        "numeric": numeric,
        "src_rows": src_rows,
        "dwh_rows": [dwh_rows[i] for i in order],
    }


def _as_source_key(k: int, numeric: bool) -> str:
    # CAST(k AS text): numeric nguồn có thể mang scale (ví dụ "12.00").
    return f"{k}.00" if numeric and k % 2 else str(k)


def _as_dwh_key(k: int, numeric: bool) -> Any:
    return Decimal(k) if numeric else str(k)


@settings(max_examples=100, deadline=None)
@given(sc=scenarios(), skipped=st.integers(0, 9))
def test_key_level_classification(sc: dict[str, Any], skipped: int) -> None:
    table: ReconTable = sc["table"]
    numeric: bool = sc["numeric"]
    src_rows: dict[int, dict[str, Decimal]] = sc["src_rows"]
    dwh_rows: list[tuple[int, dict[str, Decimal]]] = sc["dwh_rows"]
    measures = table.measures

    source_keys = [_as_source_key(k, numeric) for k in src_rows]
    dwh_input = [(_as_dwh_key(k, numeric), v) for k, v in dwh_rows]
    kc = compute_key_check(source_keys, dwh_input, measures, normalize=key_normalizer(numeric))

    # Mô hình tập hợp.
    s_set = set(src_rows)
    d_set = {k for k, _ in dwh_rows}
    common_model = {m: sum((v[m] for k, v in dwh_rows if k in s_set), Decimal(0)) for m in measures}
    assert kc.ran
    assert kc.source_keys == len(s_set)
    assert kc.dwh_keys == len(d_set)
    assert kc.missing_in_dwh == len(s_set - d_set)
    assert kc.source_deleted_keys == len(d_set - s_set)
    assert dict(kc.common_measures) == common_model

    src_sums = {m: sum((v[m] for v in src_rows.values()), Decimal(0)) for m in measures}
    src = _Src(scope_rows=len(s_set), before_lsd_rows=0, empty_key_rows=0, distinct_keys=len(s_set),
               late_rows=0, measures=src_sums)
    dwh = _Dwh(rows=len(dwh_rows), distinct_keys=len(d_set),
               measures={m: sum((v[m] for _, v in dwh_rows), Decimal(0)) for m in measures})
    use = key_check_skipped("KEY_LIMIT") if skipped == 0 else kc
    res = evaluate_table(table, src, dwh, True, {}, key_check=use)

    if len(dwh_rows) > len(s_set):
        if skipped == 0:
            expected = ("FAIL", "KEY_CHECK_SKIPPED")
        elif s_set - d_set:
            expected = ("FAIL", "SOURCE_KEYS_MISSING_IN_DWH")
        elif table.kind == "FACT" and common_model != src_sums:
            expected = ("FAIL", "MEASURE_MISMATCH")
        else:
            expected = ("SOURCE_DELETED", "SOURCE_ROWS_DELETED")
        assert (res.status, res.reason) == expected
        if res.status == "SOURCE_DELETED":
            assert res.source_deleted_keys == len(d_set - s_set) == res.difference
    else:
        assert res.status != "SOURCE_DELETED"
        assert res.key_check is None

    # Kết quả ghi file chỉ có số đếm và tổng số đo (chuỗi), không có danh sách khóa.
    payload = res.as_dict()
    json.dumps(payload)
    kd = payload.get("key_check")
    if kd is not None:
        assert set(kd) <= {"status", "skip_reason", "source_keys", "dwh_keys", "missing_in_dwh",
                           "source_deleted_keys", "common_measures"}
        for name in ("source_keys", "dwh_keys", "missing_in_dwh", "source_deleted_keys"):
            assert name not in kd or isinstance(kd[name], int)
