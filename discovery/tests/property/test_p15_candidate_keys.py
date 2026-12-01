"""Property test cho tìm Candidate_Business_Key (``keys.find_candidate_keys``).

Mỗi ví dụ sinh một bảng in-memory không có PK: tên cột có/không chứa token
``id|code|no|symbol|date`` (hoa/thường ngẫu nhiên), kiểu cột đo được hoặc không đo được
``count(DISTINCT)`` (``json``, mảng), unique index/unique constraint ngẫu nhiên (kể cả phần tử
biểu thức), và dữ liệu dòng có null và trùng lặp.

``DataResponder`` thay DB: dựng câu Q12 cuối cùng bằng ``sql_catalog.render_preview``, xác nhận SQL
guard chấp nhận, đọc biểu thức từ fragment rồi tính ``count(*)``, ``count(*) FILTER (WHERE ... IS
NULL ...)`` và ``count(DISTINCT ...) FILTER (...)`` trực tiếp từ dữ liệu.

Mô hình tham chiếu tính bằng brute force theo Req 6.7–6.9, 6.11:

- ứng viên = cột thuộc unique index/unique constraint ∪ cột có tên chứa token, bỏ kiểu không đo
  được; thứ tự: cột thuộc unique index trước, rồi theo ``ordinal_position``;
- 16 cột đầu dùng cho tổ hợp 2–3 cột, phần còn lại là ``excluded_columns``; kiểm tra đơn lẻ cho mọi
  ứng viên;
- khóa = tổ hợp (đơn lẻ trên mọi ứng viên, 2–3 cột trên 16 cột đầu) không có null, số tổ hợp phân
  biệt bằng số dòng (> 0), và không có tập con thực sự nào là khóa;
- không có khóa → tổ hợp có ``duplicate_ratio`` nhỏ nhất; hòa thì ít cột hơn, rồi theo thứ tự ứng
  viên.

Phần "``excluded_columns`` được liệt kê trong ``DATABASE_DISCOVERY.md``" thuộc docgen (task sau) và
không được kiểm ở đây.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from itertools import combinations
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_discovery import keys, sql_catalog, sql_guard
from dwh_discovery.keys import MAX_KEY_CANDIDATE_COLUMNS, find_candidate_keys
from dwh_discovery.models import (
    ColumnInfo,
    ColumnProfile,
    ConstraintInfo,
    IndexInfo,
    TableInfo,
)
from tests.conftest import FakeSession

KEY_TOKENS = ("id", "code", "no", "symbol", "date")

# (data_type, udt_name, đo được count(DISTINCT) hay không)
COLUMN_TYPES: tuple[tuple[str, str, bool], ...] = (
    ("character varying", "varchar", True),
    ("integer", "int4", True),
    ("date", "date", True),
    ("json", "json", False),
    ("ARRAY", "_int4", False),
)
MEASURABLE_TYPES = tuple(t for t in COLUMN_TYPES if t[2])


# ---------------------------------------------------------------------------
# Dựng TableInfo
# ---------------------------------------------------------------------------


def _profile() -> ColumnProfile:
    return ColumnProfile(
        total_rows=None, null_count=None, null_ratio=None, distinct_count=None, distinct_na=False,
        min_value=None, max_value=None, minmax_status="VALUE", method="FULL", pg_stats=None,
        observed_values=None, observed_truncated=False,
    )


def _col(name: str, ordinal: int, data_type: str, udt: str) -> ColumnInfo:
    return ColumnInfo(
        name=name, ordinal=ordinal, data_type=data_type, udt_name=udt,
        char_max_len=None, num_precision=None, num_scale=None, is_nullable=True, default=None,
        is_identity=False, comment=None, is_pk=False, is_fk=False, is_pii=False, pii_reason=None,
        value_class=None, source_tag="LIVE", profile=_profile(), meaning=None,
    )


@dataclass
class ColSpec:
    name: str
    ordinal: int
    data_type: str
    udt: str
    measurable: bool


@dataclass
class TableSpec:
    columns: list[ColSpec]
    unique_indexes: list[list[str | None]]
    unique_constraints: list[list[str]]
    rows: list[dict[str, Any]]

    def table(self) -> TableInfo:
        cols = [_col(c.name, c.ordinal, c.data_type, c.udt) for c in self.columns]
        indexes = [
            IndexInfo(name=f"ux{i}", columns=list(ix), n_key_columns=len(ix), is_unique=True,
                      is_primary=False, method="btree", definition="-", constraint_name=None)
            for i, ix in enumerate(self.unique_indexes)
        ]
        constraints = [
            ConstraintInfo(f"uc{i}", "u", list(cs), "UNIQUE (...)", None, None, [])
            for i, cs in enumerate(self.unique_constraints)
        ]
        return TableInfo(
            schema="fcom", name="t", comment=None, source_tag="LIVE", size_class="SMALL",
            row_count=None, row_count_method="EXACT", columns=cols, attributes=[],
            constraints=constraints, indexes=indexes, sequences=[],
        )


def _value_strategy(mode: str, nullable: bool, row: int) -> st.SearchStrategy[Any]:
    if mode == "unique":
        base: st.SearchStrategy[Any] = st.just(row)
    elif mode == "low":
        base = st.integers(0, 1)
    else:
        base = st.integers(0, 3)
    return st.one_of(st.none(), base) if nullable else base


@st.composite
def table_specs(draw: st.DrawFn) -> TableSpec:
    wide = draw(st.integers(0, 4)) == 0  # ~20%: vượt giới hạn 16 cột ứng viên
    n = draw(st.integers(17, 19)) if wide else draw(st.integers(1, 7))
    columns: list[ColSpec] = []
    for i in range(1, n + 1):
        matches = True if wide else draw(st.booleans())
        if matches:
            tok = draw(st.sampled_from(KEY_TOKENS))
            if draw(st.booleans()):
                tok = tok.upper()
            name = draw(st.sampled_from([f"v{i}_{tok}", f"{tok}_v{i}", f"v{i}{tok}"]))
        else:
            name = f"v{i}"
        # Bảng rộng: chủ yếu kiểu đo được để thực sự có > 16 ứng viên.
        dt, udt, measurable = draw(st.sampled_from(MEASURABLE_TYPES if wide and i > 2 else COLUMN_TYPES))
        columns.append(ColSpec(name, i, dt, udt, measurable))

    names = [c.name for c in columns]
    unique_indexes: list[list[str | None]] = []
    for _ in range(draw(st.integers(0, 2))):
        ix = draw(st.lists(st.one_of(st.sampled_from(names), st.none()), min_size=1, max_size=3))
        unique_indexes.append(ix)
    unique_constraints = [
        draw(st.lists(st.sampled_from(names), min_size=1, max_size=2, unique=True))
        for _ in range(draw(st.integers(0, 1)))
    ]

    n_rows = draw(st.integers(0, 10))
    modes = {c.name: draw(st.sampled_from(["unique", "low", "mid"])) for c in columns}
    nullable = {c.name: draw(st.booleans()) for c in columns}
    rows: list[dict[str, Any]] = []
    for r in range(n_rows):
        row: dict[str, Any] = {}
        for c in columns:
            if c.measurable:
                row[c.name] = draw(_value_strategy(modes[c.name], nullable[c.name], r))
            else:
                row[c.name] = "{}"  # không bao giờ được truy vấn
        rows.append(row)
    return TableSpec(columns, unique_indexes, unique_constraints, rows)


# ---------------------------------------------------------------------------
# Responder Q12 tính số đo từ dữ liệu in-memory
# ---------------------------------------------------------------------------

_IDENT = r'"(?:[^"]|"")*"'
_NULL_RE = re.compile(rf'count\(\*\) FILTER \(WHERE ((?:{_IDENT} IS NULL(?: OR )?)+)\) AS "(e\d+)"')
_DIST1_RE = re.compile(rf'count\(DISTINCT ({_IDENT})\) AS "(e\d+)"')
_DISTN_RE = re.compile(
    rf'count\(DISTINCT \(((?:{_IDENT}(?:, )?)+)\)\) FILTER \(WHERE ((?:{_IDENT} IS NOT NULL(?: AND )?)+)\) AS "(e\d+)"'
)
_IDENT_RE = re.compile(r'"((?:[^"]|"")*)"')
_Q12_TEXT = sql_catalog.statements(keys.KEY_QID)[0]


def _names(text: str) -> tuple[str, ...]:
    return tuple(m.replace('""', '"') for m in _IDENT_RE.findall(text))


def _measure(rows: list[dict[str, Any]], combo: tuple[str, ...]) -> tuple[int, int, int]:
    """(total, null_rows, distinct không null) tính trực tiếp từ dữ liệu."""
    total = len(rows)
    null_rows = sum(1 for r in rows if any(r[c] is None for c in combo))
    distinct = len({tuple(r[c] for c in combo) for r in rows if all(r[c] is not None for c in combo)})
    return total, null_rows, distinct


class DataResponder:
    def __init__(self, rows: list[dict[str, Any]], measurable: set[str]) -> None:
        self.rows = rows
        self.measurable = measurable
        self.statements: list[str] = []
        self.expr_counts: list[int] = []

    def __call__(self, qid: str, params: dict, idents: dict, fragments: dict) -> list[dict[str, Any]]:
        assert qid == keys.KEY_QID
        assert "sample" not in fragments
        final = sql_catalog.render_preview(_Q12_TEXT, params, idents, fragments)
        assert sql_guard.check(final).allowed, final
        self.statements.append(final)
        frag = sql_catalog.render_composable(fragments["exprs"])
        exprs: list[tuple[str, tuple[str, ...], str]] = []
        exprs += [("NULL", _names(c), a) for c, a in _NULL_RE.findall(frag)]
        exprs += [("DIST", _names(c), a) for c, a in _DIST1_RE.findall(frag)]
        for c, filt, a in _DISTN_RE.findall(frag):
            cols = _names(c)
            assert _names(filt) == cols, frag  # FILTER đúng các cột của tổ hợp
            exprs.append(("DIST", cols, a))
        assert len(exprs) == frag.count(" AS "), frag
        self.expr_counts.append(len(exprs))
        out: dict[str, Any] = {"total": len(self.rows)}
        for kind, cols, alias in exprs:
            assert set(cols) <= self.measurable, cols  # không đo cột kiểu không hỗ trợ
            _, null_rows, distinct = _measure(self.rows, cols)
            out[alias] = null_rows if kind == "NULL" else distinct
        return [out]


# ---------------------------------------------------------------------------
# Mô hình tham chiếu
# ---------------------------------------------------------------------------


@dataclass
class Reference:
    ordered: list[str]
    selected: list[str]
    excluded: list[str]
    unsupported: list[str]
    checked: set[tuple[str, ...]]
    keys: set[tuple[str, ...]]
    best: tuple[str, ...] | None
    measures: dict[tuple[str, ...], tuple[int, int, int]]


def reference(spec: TableSpec) -> Reference:
    uniq = {c for ix in spec.unique_indexes for c in ix if c is not None}
    uniq |= {c for cs in spec.unique_constraints for c in cs}
    matched = [c for c in spec.columns
               if c.name in uniq or any(t in c.name.lower() for t in KEY_TOKENS)]
    matched.sort(key=lambda c: (0 if c.name in uniq else 1, c.ordinal))
    ordered = [c.name for c in matched if c.measurable]
    unsupported = [c.name for c in matched if not c.measurable]
    selected = ordered[:MAX_KEY_CANDIDATE_COLUMNS]
    excluded = ordered[MAX_KEY_CANDIDATE_COLUMNS:]

    combos = [(c,) for c in ordered]
    combos += list(combinations(selected, 2)) + list(combinations(selected, 3))
    measures = {c: _measure(spec.rows, c) for c in combos}

    def is_key(c: tuple[str, ...]) -> bool:
        total, null_rows, distinct = measures[c]
        return total > 0 and null_rows == 0 and distinct == total

    def proper_subsets(c: tuple[str, ...]) -> list[tuple[str, ...]]:
        return [s for k in range(1, len(c)) for s in combinations(c, k)]

    checked = {c for c in combos if not any(is_key(s) for s in proper_subsets(c))}
    found = {c for c in checked if is_key(c)}

    best: tuple[str, ...] | None = None
    if not found and spec.rows:
        pos = {n: i for i, n in enumerate(ordered)}

        def rank(c: tuple[str, ...]) -> tuple[float, int, tuple[int, ...]]:
            total, _, distinct = measures[c]
            return ((total - distinct) / total, len(c), tuple(pos[n] for n in c))

        best = min(combos, key=rank) if combos else None
    return Reference(ordered, selected, excluded, unsupported, checked, found, best, measures)


# ---------------------------------------------------------------------------
# Property 15
# ---------------------------------------------------------------------------


# Feature: dwh-phase1-database-discovery, Property 15: Candidate_Business_Key khớp mô hình tham chiếu
@settings(max_examples=100, deadline=None)
@given(spec=table_specs())
def test_p15_candidate_keys_match_reference(spec: TableSpec) -> None:
    """**Validates: Requirements 6.7, 6.8, 6.9, 6.11**"""
    ref = reference(spec)
    measurable = {c.name for c in spec.columns if c.measurable}
    responder = DataResponder(spec.rows, measurable)
    session = FakeSession({keys.KEY_QID: responder})

    res = find_candidate_keys(session, spec.table())

    # (a) tập cột ứng viên, thứ tự, excluded_columns, cột kiểu không hỗ trợ
    assert res.candidate_columns == ref.ordered
    assert res.excluded_columns == ref.excluded
    assert res.unsupported_columns == ref.unsupported
    checked = [r.columns for r in res.checks]
    assert len(checked) == len(set(checked)), "một tổ hợp bị kiểm tra nhiều lần"
    assert {c for c in checked if len(c) == 1} == {(n,) for n in ref.ordered}
    selected = set(ref.selected)
    assert all(set(c) <= selected for c in checked if len(c) > 1)
    assert all(len(c) <= keys.MAX_KEY_ARITY for c in checked)
    assert set(checked) == ref.checked  # bỏ đúng các tổ hợp không tối thiểu

    # mọi phép kiểm tra có số đo bằng brute force
    for r in res.checks:
        total, null_rows, distinct = ref.measures[r.columns]
        assert not r.timed_out
        assert (r.total, r.null_rows, r.distinct) == (total, null_rows, distinct), r.columns
        assert r.is_candidate_key == (total > 0 and null_rows == 0 and distinct == total)

    # (b) tập Candidate_Business_Key = tổ hợp tối thiểu brute force xác nhận
    assert {r.columns for r in res.candidate_keys} == ref.keys
    assert all(r.is_candidate_key for r in res.candidate_keys)

    # (c) tag INFERRED; total/distinct/null_rows của khóa bằng số đo brute force
    assert res.source_tag == "INFERRED"
    for r in res.candidate_keys:
        total, null_rows, distinct = ref.measures[r.columns]
        assert (r.total, r.distinct, r.null_rows) == (total, distinct, null_rows) == (total, total, 0)

    # (d) không có khóa → best_non_key theo quy tắc hòa
    if ref.keys:
        assert res.best_non_key is None
    elif ref.best is None:
        assert res.best_non_key is None
    else:
        assert res.best_non_key is not None
        assert res.best_non_key.columns == ref.best
        total, _, distinct = ref.measures[ref.best]
        assert res.best_non_key.duplicate_ratio == (total - distinct) / total

    # (e) không câu nào dùng TABLESAMPLE; mỗi câu ≤ 25 biểu thức; chỉ Q12 được gửi
    assert set(session.qids) <= {keys.KEY_QID}
    assert not any("TABLESAMPLE" in s.upper() for s in responder.statements)
    assert all(n <= sql_catalog.MAX_EXPRS_PER_STATEMENT for n in responder.expr_counts)
