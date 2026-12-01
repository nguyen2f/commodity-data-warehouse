"""Property test cho chuỗi Sampling_Fallback FULL → SAMPLED → TIMEOUT (``measure`` + ``profiler``).

Mỗi kịch bản sinh một tập phép đo (cột của một Core_Tables), cờ Large_Table, tập phép đo mà
bước FULL timeout và tập phép đo mà bước SAMPLED timeout. Kịch bản được kiểm ở hai mức:

- ``measure.run_with_fallback`` trực tiếp, mỗi phép đo là một cặp callable (dạng mà orphan check
  và profiling cùng dùng);
- ``profiler.profile_table`` trên ``FakeSession``: responder dựng câu Q11 thật qua ``sql_catalog``,
  xác nhận SQL guard chấp nhận, rồi tính số đo từ dữ liệu in-memory. Một câu Q11 timeout khi nó
  chứa một cột thuộc tập timeout của chế độ tương ứng; câu gộp nhiều cột còn có thể timeout dù
  không cột nào timeout riêng lẻ (cờ ``batch_extra``), mô phỏng câu gộp chậm hơn câu từng cột.

Mô hình tham chiếu cho phương pháp của mỗi phép đo:

- ``FULL``    ⇔ không phải Large_Table và FULL thành công;
- ``SAMPLED`` ⇔ (Large_Table hoặc FULL timeout) và SAMPLED thành công;
- ``TIMEOUT`` trong các trường hợp còn lại.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_discovery import sql_catalog, sql_guard
from dwh_discovery.errors import QueryTimeout
from dwh_discovery.measure import run_with_fallback
from dwh_discovery.models import ColumnInfo, ColumnProfile, TableInfo
from dwh_discovery.profiler import EMPTY_SAMPLE_NOTE, profile_table
from tests.conftest import FakeSession

# ---------------------------------------------------------------------------
# Dựng TableInfo
# ---------------------------------------------------------------------------

# (data_type, udt_name): orderable có min/max; json không có DISTINCT; boolean không có min/max.
COLUMN_TYPES: tuple[tuple[str, str], ...] = (
    ("integer", "int4"),
    ("character varying", "varchar"),
    ("json", "json"),
    ("boolean", "bool"),
)


def _profile() -> ColumnProfile:
    return ColumnProfile(
        total_rows=None, null_count=None, null_ratio=None, distinct_count=None, distinct_na=False,
        min_value=None, max_value=None, minmax_status="VALUE", method="FULL", pg_stats=None,
        observed_values=None, observed_truncated=False,
    )


def _col(name: str, data_type: str, udt: str, ordinal: int) -> ColumnInfo:
    return ColumnInfo(
        name=name, ordinal=ordinal, data_type=data_type, udt_name=udt,
        char_max_len=None, num_precision=None, num_scale=None, is_nullable=True, default=None,
        is_identity=False, comment=None, is_pk=False, is_fk=False, is_pii=False,
        pii_reason=None, value_class=None, source_tag="LIVE", profile=_profile(), meaning=None,
    )


def _table(cols: list[ColumnInfo], large: bool) -> TableInfo:
    return TableInfo(
        schema="fcom", name="t", comment=None, source_tag="LIVE",
        size_class="LARGE" if large else "SMALL", row_count=None,
        row_count_method="ESTIMATE" if large else "EXACT", columns=cols, attributes=[],
        constraints=[], indexes=[], sequences=[],
    )


# ---------------------------------------------------------------------------
# Kịch bản
# ---------------------------------------------------------------------------


@dataclass
class Scenario:
    large: bool
    columns: list[tuple[str, str, str]]          # (name, data_type, udt)
    full_timeout: frozenset[str]
    sampled_timeout: frozenset[str]
    batch_extra: dict[bool, bool]                # sampled? → câu gộp nhiều cột timeout
    rows: list[dict[str, Any]]
    sample_rows: list[dict[str, Any]]


def _value_strategy(data_type: str) -> st.SearchStrategy[Any]:
    if data_type == "integer":
        base: st.SearchStrategy[Any] = st.integers(-5, 5)
    elif data_type == "character varying":
        base = st.text(alphabet="abcxyz", max_size=3)
    elif data_type == "json":
        base = st.sampled_from(["{}", '{"a":1}', "[]"])
    else:
        base = st.booleans()
    return st.one_of(st.none(), base)


@st.composite
def scenarios(draw: st.DrawFn) -> Scenario:
    n = draw(st.integers(1, 12))  # tới 12 cột: đủ để có nhiều batch (≤ 25 biểu thức mỗi batch)
    types = draw(st.lists(st.sampled_from(COLUMN_TYPES), min_size=n, max_size=n))
    names = [f"c{i}" for i in range(1, n + 1)]
    columns = [(nm, dt, udt) for nm, (dt, udt) in zip(names, types)]
    full_timeout = frozenset(draw(st.sets(st.sampled_from(names))))
    sampled_timeout = frozenset(draw(st.sets(st.sampled_from(names))))
    batch_extra = {False: draw(st.booleans()), True: draw(st.booleans())}
    row_strategy = st.fixed_dictionaries({nm: _value_strategy(dt) for nm, dt, _ in columns})
    rows = draw(st.lists(row_strategy, max_size=8))
    keep = draw(st.lists(st.booleans(), min_size=len(rows), max_size=len(rows)))
    sample_rows = [r for r, k in zip(rows, keep) if k]  # có thể rỗng: mẫu theo trang
    return Scenario(draw(st.booleans()), columns, full_timeout, sampled_timeout, batch_extra,
                    rows, sample_rows)


def expected_method(sc: Scenario, column: str) -> str:
    if not sc.large and column not in sc.full_timeout:
        return "FULL"
    if column not in sc.sampled_timeout:
        return "SAMPLED"
    return "TIMEOUT"


# ---------------------------------------------------------------------------
# Responder Q11 tính số đo từ dữ liệu
# ---------------------------------------------------------------------------

_EXPR_RE = re.compile(r'(count\(DISTINCT |count\(|min\(|max\()("(?:[^"]|"")*")\)(?:::text)? AS "(e\d+)"')
_Q11_TEXT = sql_catalog.statements("Q11_column_profile")[0]


def _unquote(ident: str) -> str:
    return ident[1:-1].replace('""', '"')


class Responder:
    def __init__(self, sc: Scenario) -> None:
        self.sc = sc
        self.log: list[tuple[frozenset[str], bool, bool]] = []   # (cột, sampled, timed_out)

    def _times_out(self, cols: frozenset[str], sampled: bool) -> bool:
        bad = self.sc.sampled_timeout if sampled else self.sc.full_timeout
        if cols & bad:
            return True
        return len(cols) > 1 and self.sc.batch_extra[sampled]

    def __call__(self, qid: str, params: dict, idents: dict, fragments: dict) -> list[dict[str, Any]]:
        assert qid == "Q11_column_profile"
        final = sql_catalog.render_preview(_Q11_TEXT, params, idents, fragments)
        assert sql_guard.check(final).allowed, final
        sampled = fragments["sample"] == sql_catalog.SAMPLE_SYSTEM
        exprs = [(f, _unquote(c), a) for f, c, a in
                 _EXPR_RE.findall(sql_catalog.render_composable(fragments["exprs"]))]
        assert exprs, "câu Q11 không có biểu thức"
        cols = frozenset(c for _, c, _ in exprs)
        timed_out = self._times_out(cols, sampled)
        self.log.append((cols, sampled, timed_out))
        if timed_out:
            raise QueryTimeout(qid)
        data = self.sc.sample_rows if sampled else self.sc.rows
        out: dict[str, Any] = {"total": len(data)}
        for fn, c, alias in exprs:
            vals = [r[c] for r in data if r[c] is not None]
            if fn == "count(":
                out[alias] = len(vals)
            elif fn == "count(DISTINCT ":
                out[alias] = len(set(vals))
            elif fn == "min(":
                out[alias] = str(min(vals)) if vals else None
            else:
                out[alias] = str(max(vals)) if vals else None
        return [out]


def _check_values(sc: Scenario, col: ColumnInfo, method: str) -> None:
    """Số đo của phép đo không timeout bằng số đo tính từ dữ liệu của bước đã chạy."""
    p = col.profile
    if method == "TIMEOUT":
        assert (p.total_rows, p.null_count, p.null_ratio, p.distinct_count) == (None,) * 4
        assert p.min_value is None and p.max_value is None
        assert p.minmax_status in {"TIMEOUT", "N/A"}
        return
    data = sc.sample_rows if method == "SAMPLED" else sc.rows
    vals = [r[col.name] for r in data if r[col.name] is not None]
    assert p.total_rows == len(data)
    assert p.null_count == len(data) - len(vals)
    if col.data_type == "json":
        assert p.distinct_na and p.distinct_count is None
    else:
        assert p.distinct_count == len(set(vals))
    if col.data_type in {"integer", "character varying"}:
        assert p.minmax_status == "VALUE"
        assert p.min_value == (str(min(vals)) if vals else None)
        assert p.max_value == (str(max(vals)) if vals else None)
    else:
        assert p.minmax_status == "N/A" and p.min_value is None and p.max_value is None
    assert (p.note == EMPTY_SAMPLE_NOTE) == (method == "SAMPLED" and len(data) == 0)


# ---------------------------------------------------------------------------
# Property 9
# ---------------------------------------------------------------------------


# Feature: dwh-phase1-database-discovery, Property 9: Chuỗi Sampling_Fallback FULL → SAMPLED → TIMEOUT
@settings(max_examples=100, deadline=None)
@given(sc=scenarios())
def test_p09_sampling_fallback_chain(sc: Scenario) -> None:
    """**Validates: Requirements 7.5, 8.6, 8.7**"""
    names = [nm for nm, _, _ in sc.columns]

    # Mức 1: run_with_fallback cho từng phép đo (dạng dùng chung với orphan check).
    for nm in names:
        calls: list[str] = []

        def full() -> str:
            calls.append("FULL")
            if nm in sc.full_timeout:
                raise QueryTimeout("Q13_orphan")
            return f"full:{nm}"

        def sampled() -> str:
            calls.append("SAMPLED")
            if nm in sc.sampled_timeout:
                raise QueryTimeout("Q13_orphan")
            return f"sampled:{nm}"

        result, method = run_with_fallback(None if sc.large else full, sampled)
        want = expected_method(sc, nm)
        assert method == want
        assert result == {"FULL": f"full:{nm}", "SAMPLED": f"sampled:{nm}", "TIMEOUT": None}[want]
        if sc.large:
            assert "FULL" not in calls            # Large_Table không bao giờ chạy FULL
        if want == "FULL":
            assert calls == ["FULL"]              # FULL thành công thì không lấy mẫu

    # Mức 2: profile_table (batch → từng cột FULL → SAMPLED → TIMEOUT); không được raise.
    cols = [_col(nm, dt, udt, i) for i, (nm, dt, udt) in enumerate(sc.columns, start=1)]
    table = _table(cols, sc.large)
    responder = Responder(sc)
    profile_table(FakeSession({"Q11_column_profile": responder}), table)

    assert responder.log, "profile_table không gửi câu Q11 nào"
    if sc.large:
        assert all(sampled for _, sampled, _ in responder.log)
    for col in table.columns:
        want = expected_method(sc, col.name)
        assert col.profile.method == want, (col.name, want, responder.log)
        _check_values(sc, col, want)
