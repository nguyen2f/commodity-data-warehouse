"""Unit test cho phần tìm Candidate_Business_Key của ``keys`` (Req 6.7–6.9, 6.11).

``KeyDataResponder`` tính kết quả Q12 trực tiếp từ dữ liệu in-memory: dựng câu Q12 cuối cùng bằng
``sql_catalog.render_preview``, xác nhận SQL guard chấp nhận, rồi đọc biểu thức từ fragment.
"""

from __future__ import annotations

import re
import subprocess
import sys
from typing import Any, Callable

import pytest

from dwh_discovery import keys, sql_catalog, sql_guard
from dwh_discovery.errors import QueryTimeout
from dwh_discovery.keys import (
    EXCLUDED_REASON,
    MAX_KEY_CANDIDATE_COLUMNS,
    best_non_key,
    classify_key_columns,
    evaluate_key,
    find_candidate_keys,
    key_candidate_columns,
    plan_key_batches,
    plan_key_checks,
)
from dwh_discovery.models import (
    CandidateKeySearch,
    ColumnInfo,
    ColumnProfile,
    ConstraintInfo,
    IndexInfo,
    TableInfo,
    from_json,
    to_json,
)
from tests.conftest import FakeSession

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _profile() -> ColumnProfile:
    return ColumnProfile(
        total_rows=None, null_count=None, null_ratio=None, distinct_count=None, distinct_na=False,
        min_value=None, max_value=None, minmax_status="VALUE", method="FULL", pg_stats=None,
        observed_values=None, observed_truncated=False,
    )


def _col(name: str, ordinal: int, data_type: str = "character varying", udt: str | None = None) -> ColumnInfo:
    return ColumnInfo(
        name=name, ordinal=ordinal, data_type=data_type, udt_name=udt,
        char_max_len=None, num_precision=None, num_scale=None, is_nullable=True, default=None,
        is_identity=False, comment=None, is_pk=False, is_fk=False, is_pii=False, pii_reason=None,
        value_class=None, source_tag="LIVE", profile=_profile(), meaning=None,
    )


def _uidx(name: str, cols: list[str | None]) -> IndexInfo:
    return IndexInfo(name=name, columns=cols, n_key_columns=len(cols), is_unique=True,
                     is_primary=False, method="btree", definition="-", constraint_name=None)


def _table(cols: list[ColumnInfo], indexes: list[IndexInfo] | None = None,
           constraints: list[ConstraintInfo] | None = None) -> TableInfo:
    return TableInfo(
        schema="s", name="t", comment=None, source_tag="LIVE", size_class="SMALL",
        row_count=None, row_count_method="EXACT", columns=cols, attributes=[],
        constraints=constraints or [], indexes=indexes or [], sequences=[],
    )


_IDENT = r'"(?:[^"]|"")*"'
_NULL_RE = re.compile(rf'count\(\*\) FILTER \(WHERE ((?:{_IDENT} IS NULL(?: OR )?)+)\) AS "(e\d+)"')
_DIST1_RE = re.compile(rf'count\(DISTINCT ({_IDENT})\) AS "(e\d+)"')
_DISTN_RE = re.compile(rf'count\(DISTINCT \(((?:{_IDENT}(?:, )?)+)\)\) FILTER \(WHERE [^)]*\) AS "(e\d+)"')
_IDENT_RE = re.compile(r'"((?:[^"]|"")*)"')
_Q12_TEXT = sql_catalog.statements(keys.KEY_QID)[0]


def _names(text: str) -> tuple[str, ...]:
    return tuple(m.replace('""', '"') for m in _IDENT_RE.findall(text))


class KeyDataResponder:
    """Tính ``count(*)``, số dòng có null và số tổ hợp phân biệt không null từ ``rows``."""

    def __init__(self, rows: list[dict[str, Any]],
                 timeout: Callable[[list[tuple[str, tuple[str, ...]]]], bool] | None = None) -> None:
        self.rows = rows
        self.timeout = timeout or (lambda exprs: False)
        self.statements: list[str] = []
        self.expr_counts: list[int] = []

    def __call__(self, qid: str, params: dict, idents: dict, fragments: dict) -> list[dict[str, Any]]:
        assert qid == keys.KEY_QID
        final = sql_catalog.render_preview(_Q12_TEXT, params, idents, fragments)
        assert sql_guard.check(final).allowed, final
        self.statements.append(final)
        frag = sql_catalog.render_composable(fragments["exprs"])
        exprs: list[tuple[str, tuple[str, ...], str]] = []
        exprs += [("NULL", _names(c), a) for c, a in _NULL_RE.findall(frag)]
        exprs += [("DIST", _names(c), a) for c, a in _DIST1_RE.findall(frag)]
        exprs += [("DIST", _names(c), a) for c, a in _DISTN_RE.findall(frag)]
        assert len(exprs) == frag.count(" AS "), frag
        self.expr_counts.append(len(exprs))
        if self.timeout([(k, c) for k, c, _ in exprs]):
            raise QueryTimeout(qid)
        out: dict[str, Any] = {"total": len(self.rows)}
        for kind, cols, alias in exprs:
            if kind == "NULL":
                out[alias] = sum(1 for r in self.rows if any(r[c] is None for c in cols))
            else:
                out[alias] = len({tuple(r[c] for c in cols) for r in self.rows
                                  if all(r[c] is not None for c in cols)})
        return [out]


def _session(responder: KeyDataResponder) -> FakeSession:
    return FakeSession({keys.KEY_QID: responder})


# ---------------------------------------------------------------------------
# key_candidate_columns
# ---------------------------------------------------------------------------


def test_candidates_union_order_and_unsupported():
    cols = [
        _col("orderid", 1), _col("status", 2), _col("side", 3), _col("price", 4, "numeric"),
        _col("payload_id", 5, "json"), _col("tag_codes", 6, "ARRAY", "_varchar"),
        _col("seq", 7, "integer"), _col("txdate", 8, "date"),
    ]
    t = _table(cols, indexes=[_uidx("ux", ["seq", None])],
               constraints=[ConstraintInfo("uc", "u", ["status"], "UNIQUE (status)", None, None, [])])
    kc = classify_key_columns(t)
    # unique index/constraint trước (theo ordinal), rồi cột khớp tên (side chứa "id")
    assert kc.ordered == ("status", "seq", "orderid", "side", "txdate")
    assert kc.unsupported == ("payload_id", "tag_codes")
    assert kc.excluded == ()
    assert "price" not in kc.ordered


def test_candidates_beyond_16_are_excluded():
    cols = [_col(f"c{i:02d}_id", i) for i in range(1, 21)]
    selected, excluded = key_candidate_columns(_table(cols))
    assert len(selected) == MAX_KEY_CANDIDATE_COLUMNS
    assert selected == [f"c{i:02d}_id" for i in range(1, 17)]
    assert excluded == [f"c{i:02d}_id" for i in range(17, 21)]
    assert EXCLUDED_REASON == "vượt giới hạn 16 cột ứng viên"


# ---------------------------------------------------------------------------
# plan_key_checks, plan_key_batches, evaluate_key, best_non_key
# ---------------------------------------------------------------------------


def test_plan_key_checks_skips_non_minimal():
    cols = ["a", "b", "c", "d"]
    assert plan_key_checks(cols, 1) == [("a",), ("b",), ("c",), ("d",)]
    two = plan_key_checks(cols, 2, [frozenset({"a"})])
    assert all("a" not in c for c in two) and len(two) == 3
    three = plan_key_checks(cols, 3, [frozenset({"b", "c"})])
    assert three == [("a", "b", "d"), ("a", "c", "d")]
    with pytest.raises(ValueError):
        plan_key_checks(cols, 4)


def test_plan_key_batches_respects_expr_limit():
    combos = [(f"c{i}",) for i in range(30)]
    batches = plan_key_batches(combos)
    assert all(2 * len(b) <= sql_catalog.MAX_EXPRS_PER_STATEMENT for b in batches)
    assert [c for b in batches for c in b] == combos
    assert keys.MAX_EXPRS_PER_STATEMENT == sql_catalog.MAX_EXPRS_PER_STATEMENT


def test_evaluate_key_rules():
    r = evaluate_key(10, 0, 10, ("a",))
    assert r.is_candidate_key and r.duplicate_ratio == 0.0 and not r.timed_out
    assert not evaluate_key(10, 1, 9, ("a",)).is_candidate_key
    assert evaluate_key(10, 1, 9).duplicate_ratio == pytest.approx(0.1)
    assert not evaluate_key(10, 0, 8).is_candidate_key
    empty = evaluate_key(0, 0, 0)
    assert not empty.is_candidate_key and empty.duplicate_ratio is None


def test_best_non_key_tie_break():
    order = ["a", "b", "c"]
    checks = [
        evaluate_key(10, 0, 8, ("b", "c")),
        evaluate_key(10, 0, 8, ("c",)),
        evaluate_key(10, 0, 8, ("b",)),
        evaluate_key(10, 0, 5, ("a",)),
        keys.timed_out_result(("a", "b")),
    ]
    best = best_non_key(checks, order)
    assert best is not None and best.columns == ("b",)
    assert best_non_key([keys.timed_out_result(("a",))], order) is None


# ---------------------------------------------------------------------------
# find_candidate_keys
# ---------------------------------------------------------------------------

_ROWS = [
    {"acct_no": "A1", "symbol": "X", "txdate": "d1", "note": "n"},
    {"acct_no": "A1", "symbol": "Y", "txdate": "d1", "note": "n"},
    {"acct_no": "A2", "symbol": "X", "txdate": "d1", "note": None},
    {"acct_no": "A2", "symbol": "Y", "txdate": "d2", "note": "n"},
]


def _rows_table() -> TableInfo:
    return _table([_col("acct_no", 1), _col("symbol", 2), _col("txdate", 3), _col("note", 4)])


def test_find_composite_key_and_minimality():
    responder = KeyDataResponder(_ROWS)
    res = find_candidate_keys(_session(responder), _rows_table())
    assert isinstance(res, CandidateKeySearch) and res.source_tag == "INFERRED"
    assert res.candidate_columns == ["acct_no", "symbol", "txdate", "note"]
    found = [r.columns for r in res.candidate_keys]
    assert ("acct_no", "symbol") in found
    # không có khóa nào chứa (acct_no, symbol) ở mức 3
    assert not any(set(("acct_no", "symbol")) < set(c) for c in found)
    key = next(r for r in res.candidate_keys if r.columns == ("acct_no", "symbol"))
    assert (key.total, key.distinct, key.null_rows) == (4, 4, 0)
    assert res.best_non_key is None
    # mỗi cột ứng viên có kiểm tra đơn lẻ
    assert {r.columns for r in res.checks if len(r.columns) == 1} == {(c,) for c in res.candidate_columns}
    assert all(n <= sql_catalog.MAX_EXPRS_PER_STATEMENT for n in responder.expr_counts)
    assert not any("TABLESAMPLE" in s.upper() for s in responder.statements)


def test_no_key_reports_best_non_key():
    rows = [{"code": "A", "flag_no": 1}, {"code": "A", "flag_no": 1}, {"code": "B", "flag_no": 2}]
    t = _table([_col("code", 1), _col("flag_no", 2, "integer")])
    res = find_candidate_keys(_session(KeyDataResponder(rows)), t)
    assert res.candidate_keys == []
    assert res.best_non_key is not None and res.best_non_key.columns == ("code",)
    assert res.best_non_key.duplicate_ratio == pytest.approx(1 / 3)


def test_excluded_columns_only_checked_singly():
    cols = [_col(f"c{i:02d}_id", i) for i in range(1, 19)]
    rows = [{c.name: (1 if c.name != "c18_id" else r) for c in cols} for r in range(3)]
    res = find_candidate_keys(_session(KeyDataResponder(rows)), _table(cols))
    assert res.excluded_columns == ["c17_id", "c18_id"]
    assert [r.columns for r in res.candidate_keys] == [("c18_id",)]
    multi = [r for r in res.checks if len(r.columns) > 1]
    assert multi and not any(set(r.columns) & {"c17_id", "c18_id"} for r in multi)


def test_batch_timeout_splits_per_expression():
    def timeout(exprs: list[tuple[str, tuple[str, ...]]]) -> bool:
        if len(exprs) > 1:
            return True  # mọi câu gộp đều timeout
        kind, cols = exprs[0]
        return kind == "DIST" and cols == ("note",)

    responder = KeyDataResponder(_ROWS, timeout=timeout)
    res = find_candidate_keys(_session(responder), _rows_table())
    note = next(r for r in res.checks if r.columns == ("note",))
    assert note.timed_out and not note.is_candidate_key and note.null_rows == 1
    assert note.distinct is None and note.duplicate_ratio is None
    assert ("acct_no", "symbol") in [r.columns for r in res.candidate_keys]
    assert max(responder.expr_counts) > 1 and 1 in responder.expr_counts


def test_unsupported_columns_roundtrip_json():
    res = find_candidate_keys(_session(KeyDataResponder([{"doc_id": None}])),
                              _table([_col("doc_id", 1, "json")]))
    assert res.unsupported_columns == ["doc_id"] and res.checks == []
    assert from_json(CandidateKeySearch, to_json(res)) == res


def test_keys_imports_without_psycopg2():
    code = (
        "import sys; import dwh_discovery.keys; "
        "sys.exit(1 if 'psycopg2' in sys.modules else 0)"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                          cwd=str(sql_catalog.SQL_DIR.parent))
    assert proc.returncode == 0, proc.stderr
