"""Property 12: Kiểm tra số dòng.

**Validates: Requirements 1.5, 4.4**

Sinh ánh xạ số dòng quan sát ngẫu nhiên trên các bảng của Schema_Manifest (``warehouse/schema_manifest.json``
thật, hoặc bản sao có ``expected_rows`` ngẫu nhiên). Mỗi bảng của manifest nhận một trong ba trạng
thái: đúng ``expected_rows``, lệch (số nguyên >= 0 khác ``expected_rows``) hoặc vắng mặt trong
ánh xạ; có thể thêm bảng không thuộc manifest. Kiểm tra:

- ``check_row_counts`` trả một ``CheckResult`` cho mỗi bảng manifest theo thứ tự manifest, rồi một
  kết quả cho mỗi bảng thừa theo thứ tự tên;
- kết quả của bảng manifest ``FAILED`` đúng khi số dòng khác ``expected_rows`` hoặc vắng mặt
  (``observed = None``), kèm ``expected`` = ``expected_rows`` và ``observed`` = giá trị quan sát;
- bảng thừa luôn ``FAILED`` với ``expected = None``;
- ``aggregate("V07_ROW_COUNTS", ...)`` ``PASSED`` khi và chỉ khi không có bảng nào lệch, và chi tiết
  của nó liệt kê đúng các bảng lệch với giá trị mong đợi và quan sát;
- ``expected_rows`` của manifest thật: mọi ``fact_*`` và bảng ``etl`` = 0, Dimension nghiệp vụ = 1,
  ``dim_date`` = 3653, ``dim_time`` = 86401;
- hàm không thay đổi ánh xạ đầu vào.

Hàm thuần, không I/O ngoài việc đọc Schema_Manifest thật một lần khi import.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_warehouse.checks import aggregate, check_row_counts
from dwh_warehouse.manifest import SchemaManifest, load_manifest

REAL_MANIFEST_PATH = Path(__file__).resolve().parents[2] / "schema_manifest.json"
REAL_MANIFEST = load_manifest(REAL_MANIFEST_PATH)

CHECK_ID = "V07_ROW_COUNTS"
BUSINESS_DIMENSIONS = frozenset({"dim_commodity", "dim_contract", "dim_member", "dim_account"})
EXACT, WRONG, ABSENT = "EXACT", "WRONG", "ABSENT"
MAX_COUNT = 200_000


def _design_expected_rows(schema: str, name: str) -> int:
    """Số dòng mong đợi theo design (độc lập với manifest)."""
    if schema == "etl" or name.startswith("fact_"):
        return 0
    if name in BUSINESS_DIMENSIONS:
        return 1
    return {"dim_date": 3653, "dim_time": 86401}[name]


# ---------------------------------------------------------------------------
# Strategies
# ---------------------------------------------------------------------------


@st.composite
def manifests(draw: st.DrawFn) -> SchemaManifest:
    """Manifest thật, hoặc bản sao có ``expected_rows`` ngẫu nhiên cho mỗi bảng."""
    if draw(st.booleans()):
        return REAL_MANIFEST
    tables = tuple(
        dataclasses.replace(t, expected_rows=draw(st.integers(min_value=0, max_value=MAX_COUNT)))
        for t in REAL_MANIFEST.tables
    )
    return dataclasses.replace(REAL_MANIFEST, tables=tables)


@st.composite
def wrong_count(draw: st.DrawFn, expected: int) -> int:
    """Số nguyên >= 0 khác ``expected``: lệch nhỏ quanh giá trị mong đợi hoặc giá trị bất kỳ."""
    if draw(st.booleans()):
        delta = draw(st.integers(min_value=1, max_value=3))
        if expected - delta >= 0 and draw(st.booleans()):
            return expected - delta
        return expected + delta
    return draw(st.integers(min_value=0, max_value=MAX_COUNT).filter(lambda v: v != expected))


_extra_names = st.from_regex(r"\A(dwh|etl|zz)\.zz_[a-z]{1,8}\Z", fullmatch=True)


@st.composite
def scenarios(draw: st.DrawFn) -> tuple[SchemaManifest, dict[str, str], dict[str, int], dict[str, int]]:
    """``(manifest, trạng thái theo bảng, counts, bảng thừa)``."""
    m = draw(manifests())
    states: dict[str, str] = {}
    counts: dict[str, int] = {}
    for t in m.tables:
        state = draw(st.sampled_from((EXACT, EXACT, WRONG, ABSENT)))
        states[t.key] = state
        if state == EXACT:
            counts[t.key] = t.expected_rows
        elif state == WRONG:
            counts[t.key] = draw(wrong_count(t.expected_rows))
    extras = draw(st.dictionaries(_extra_names, st.integers(min_value=0, max_value=MAX_COUNT), max_size=3))
    counts.update(extras)
    # Thứ tự khóa trong ánh xạ không được ảnh hưởng kết quả.
    keys = draw(st.permutations(list(counts)))
    return m, states, {k: counts[k] for k in keys}, extras


# ---------------------------------------------------------------------------
# Properties
# ---------------------------------------------------------------------------


def test_real_manifest_expected_rows_match_design() -> None:
    for t in REAL_MANIFEST.tables:
        assert t.expected_rows == _design_expected_rows(t.schema, t.name), t.key


@settings(max_examples=300, deadline=None)
@given(scenarios())
def test_row_count_results(scenario: tuple[SchemaManifest, dict[str, str], dict[str, int], dict[str, int]]) -> None:
    m, states, counts, extras = scenario
    before = dict(counts)

    results = check_row_counts(counts, m)

    assert counts == before and list(counts) == list(before)
    assert len(results) == len(m.tables) + len(extras)

    for t, r in zip(m.tables, results):
        assert r.check_id == CHECK_ID
        assert r.details[0]["table"] == t.key
        assert r.expected == t.expected_rows
        assert r.observed == counts.get(t.key)
        if states[t.key] == ABSENT:
            assert r.observed is None
        assert r.status == ("PASSED" if states[t.key] == EXACT else "FAILED"), (t.key, states[t.key])

    extra_results = results[len(m.tables):]
    assert [r.details[0]["table"] for r in extra_results] == sorted(extras)
    for r in extra_results:
        key = r.details[0]["table"]
        assert r.check_id == CHECK_ID
        assert r.status == "FAILED"
        assert r.expected is None
        assert r.observed == extras[key]

    deviating = {k for k, s in states.items() if s != EXACT} | set(extras)
    agg = aggregate(CHECK_ID, results)
    assert agg.check_id == CHECK_ID
    assert agg.status == ("PASSED" if not deviating else "FAILED")
    assert agg.expected == len(results)
    assert agg.observed == len(results) - len(deviating)
    reported = {d["details"][0]["table"]: (d["expected"], d["observed"]) for d in agg.details}
    assert set(reported) == deviating
    for key, (exp, obs) in reported.items():
        t = m.table(key)
        assert exp == (t.expected_rows if t is not None else None)
        assert obs == counts.get(key)


@settings(max_examples=100, deadline=None)
@given(manifests())
def test_exact_counts_pass(m: SchemaManifest) -> None:
    counts = {t.key: t.expected_rows for t in m.tables}
    results = check_row_counts(counts, m)
    assert [r.status for r in results] == ["PASSED"] * len(m.tables)
    assert aggregate(CHECK_ID, results).status == "PASSED"


def test_empty_counts_fail_every_table() -> None:
    results = check_row_counts({}, REAL_MANIFEST)
    assert len(results) == len(REAL_MANIFEST.tables)
    assert all(r.status == "FAILED" and r.observed is None for r in results)
    agg = aggregate(CHECK_ID, results)
    assert agg.status == "FAILED"
    assert agg.observed == 0
