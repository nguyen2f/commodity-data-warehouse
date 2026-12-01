"""Unit test cho ``profiler`` (Req 8.1–8.7, 8.10, 13.4, 13.6).

``FakeSession`` dùng responder tính số đo trực tiếp từ dữ liệu in-memory: responder dựng câu Q11
cuối cùng bằng ``sql_catalog.render_preview``, xác nhận SQL guard chấp nhận, rồi đọc danh sách
biểu thức từ fragment ``{exprs}``.
"""

from __future__ import annotations

import re
import subprocess
import sys
from typing import Any, Callable

import pytest

from dwh_discovery import profiler, sql_catalog, sql_guard
from dwh_discovery.errors import QueryTimeout
from dwh_discovery.models import ColumnInfo, ColumnProfile, TableInfo
from dwh_discovery.profiler import (
    EMPTY_SAMPLE_NOTE,
    apply_pg_stats,
    plan_profile,
    profile_table,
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


def _col(name: str, data_type: str = "character varying", ordinal: int = 1, *,
         udt: str | None = None, pii: bool = False) -> ColumnInfo:
    return ColumnInfo(
        name=name, ordinal=ordinal, data_type=data_type, udt_name=udt,
        char_max_len=None, num_precision=None, num_scale=None, is_nullable=True, default=None,
        is_identity=False, comment=None, is_pk=False, is_fk=False, is_pii=pii,
        pii_reason="test" if pii else None, value_class=None, source_tag="LIVE",
        profile=_profile(), meaning=None,
    )


def _table(cols: list[ColumnInfo], *, size_class: str = "SMALL", row_count: int | None = None,
           row_count_method: str = "EXACT", name: str = "t") -> TableInfo:
    return TableInfo(
        schema="s", name=name, comment=None, source_tag="LIVE", size_class=size_class,
        row_count=row_count, row_count_method=row_count_method, columns=cols, attributes=[],
        constraints=[], indexes=[], sequences=[],
    )


_EXPR_RE = re.compile(r'(count\(DISTINCT |count\(|min\(|max\()("(?:[^"]|"")*")\)(?:::text)? AS "(e\d+)"')
_Q11_TEXT = sql_catalog.statements("Q11_column_profile")[0]


def _unquote(ident: str) -> str:
    return ident[1:-1].replace('""', '"')


class DataResponder:
    """Tính kết quả Q11 từ dữ liệu; ``timeout(cols, sampled)`` quyết định câu nào timeout."""

    def __init__(self, rows: list[dict[str, Any]], *, sample_rows: list[dict[str, Any]] | None = None,
                 timeout: Callable[[frozenset[str], bool], bool] | None = None) -> None:
        self.rows = rows
        self.sample_rows = rows if sample_rows is None else sample_rows
        self.timeout = timeout or (lambda cols, sampled: False)
        self.log: list[tuple[frozenset[str], bool]] = []

    def __call__(self, qid: str, params: dict, idents: dict, fragments: dict) -> list[dict[str, Any]]:
        assert qid == "Q11_column_profile"
        final = sql_catalog.render_preview(_Q11_TEXT, params, idents, fragments)
        assert sql_guard.check(final).allowed, final
        sampled = fragments["sample"] == sql_catalog.SAMPLE_SYSTEM
        exprs = [(f, _unquote(c), a) for f, c, a in
                 _EXPR_RE.findall(sql_catalog.render_composable(fragments["exprs"]))]
        cols = frozenset(c for _, c, _ in exprs)
        self.log.append((cols, sampled))
        if self.timeout(cols, sampled):
            raise QueryTimeout(qid)
        data = self.sample_rows if sampled else self.rows
        out: dict[str, Any] = {"total": len(data)}
        for fn, c, alias in exprs:
            vals = [r[c] for r in data if r.get(c) is not None]
            if fn == "count(":
                out[alias] = len(vals)
            elif fn == "count(DISTINCT ":
                out[alias] = len(set(vals))
            elif fn == "min(":
                out[alias] = str(min(vals)) if vals else None
            else:
                out[alias] = str(max(vals)) if vals else None
        return [out]


def _session(responder: DataResponder) -> FakeSession:
    return FakeSession({"Q11_column_profile": responder})


# ---------------------------------------------------------------------------
# plan_profile
# ---------------------------------------------------------------------------


def test_max_exprs_matches_catalog():
    assert profiler.MAX_EXPRS_PER_STATEMENT == sql_catalog.MAX_EXPRS_PER_STATEMENT


def test_plan_minmax_rules():
    t = _table([
        _col("code", "character varying", 1),
        _col("phone", "character varying", 2, pii=True),
        _col("payload", "json", 3, udt="json"),
        _col("doc", "jsonb", 4, udt="jsonb"),
        _col("tags", "ARRAY", 5, udt="_text"),
        _col("flag", "boolean", 6),
        _col("geo", "ARRAY", 7, udt="_point"),
    ])
    plans = {p.column: p for b in plan_profile(t) for p in b.columns}
    kinds = {name: [e.kind for e in p.exprs] for name, p in plans.items()}
    assert kinds["code"] == ["NON_NULL_COUNT", "DISTINCT_COUNT", "MIN_TEXT", "MAX_TEXT"]
    assert plans["phone"].minmax_status == "SKIPPED_PII" and "MIN_TEXT" not in kinds["phone"]
    assert plans["payload"].minmax_status == "N/A" and plans["payload"].distinct_na
    assert kinds["payload"] == ["NON_NULL_COUNT"]
    assert plans["doc"].minmax_status == "N/A" and not plans["doc"].distinct_na
    assert plans["tags"].minmax_status == "N/A" and not plans["tags"].distinct_na  # mảng luôn N/A
    assert plans["flag"].minmax_status == "N/A"
    assert plans["geo"].distinct_na  # mảng xét theo kiểu phần tử


def test_plan_batches_respect_limit_and_keep_columns_whole():
    cols = [_col(f"c{i}", "integer", i) for i in range(1, 31)]  # 30 cột × 4 biểu thức
    batches = plan_profile(_table(cols))
    assert len(batches) > 1
    assert all(len(b.exprs) <= 25 for b in batches)
    names = [n for b in batches for n in b.column_names]
    assert names == [f"c{i}" for i in range(1, 31)]
    for b in batches:
        assert {e.column for e in b.exprs} == set(b.column_names)


# ---------------------------------------------------------------------------
# profile_table
# ---------------------------------------------------------------------------


_ROWS = [
    {"id": 1, "name": "b", "phone": "x1", "note": "free text a"},
    {"id": 2, "name": "a", "phone": "x2", "note": None},
    {"id": 3, "name": None, "phone": "x3", "note": "free text z"},
    {"id": 3, "name": "a", "phone": None, "note": None},
]


def _std_table(**kw: Any) -> TableInfo:
    return _table([
        _col("id", "integer", 1),
        _col("name", "character varying", 2),
        _col("phone", "character varying", 3, pii=True),
        _col("note", "text", 4),
    ], **kw)


def test_full_profile_small_table():
    t = _std_table()
    resp = DataResponder(_ROWS)
    profile_table(_session(resp), t)
    p = {c.name: c.profile for c in t.columns}
    assert all(not sampled for _, sampled in resp.log)
    assert p["id"].method == "FULL" and p["id"].total_rows == 4
    assert (p["id"].null_count, p["id"].distinct_count) == (0, 3)
    assert (p["id"].min_value, p["id"].max_value) == ("1", "3")
    assert p["name"].null_count == 1 and p["name"].null_ratio == pytest.approx(0.25)
    # PII: số đếm có, giá trị không bao giờ có
    assert p["phone"].minmax_status == "SKIPPED_PII"
    assert p["phone"].min_value is None and p["phone"].max_value is None
    assert p["phone"].null_count == 1
    # Free_Text_Column vẫn được đo min/max (chỉ lưu trong snapshot thô)
    assert (p["note"].min_value, p["note"].max_value) == ("free text a", "free text z")
    assert p["note"].minmax_status == "VALUE" and p["note"].note is None


@pytest.mark.parametrize("kw", [{"size_class": "LARGE"}, {"row_count_method": "TIMEOUT", "size_class": "UNKNOWN"}])
def test_large_table_runs_sampled_only(kw):
    t = _std_table(**kw)
    resp = DataResponder(_ROWS, sample_rows=_ROWS[:2])
    profile_table(_session(resp), t)
    assert resp.log and all(sampled for _, sampled in resp.log)
    assert {c.profile.method for c in t.columns} == {"SAMPLED"}
    assert t.columns[0].profile.total_rows == 2


def test_explicit_large_flag_overrides_size_class():
    t = _std_table(size_class="SMALL")
    resp = DataResponder(_ROWS)
    profile_table(_session(resp), t, large=True)
    assert all(sampled for _, sampled in resp.log)


def test_batch_timeout_splits_per_column_fallback_chain():
    t = _std_table()

    def timeout(cols: frozenset[str], sampled: bool) -> bool:
        if len(cols) > 1 and not sampled:
            return True  # câu batch toàn bảng timeout
        if cols == {"name"} and not sampled:
            return True  # FULL của name timeout → SAMPLED
        if cols == {"note"}:
            return True  # note timeout cả FULL lẫn SAMPLED → TIMEOUT
        return False

    resp = DataResponder(_ROWS, timeout=timeout)
    profile_table(_session(resp), t)
    m = {c.name: c.profile.method for c in t.columns}
    assert m == {"id": "FULL", "name": "SAMPLED", "phone": "FULL", "note": "TIMEOUT"}
    note = t.columns[3].profile
    assert note.minmax_status == "TIMEOUT" and note.total_rows is None and note.null_count is None
    assert t.columns[0].profile.distinct_count == 3  # cột khác không bị ảnh hưởng


def test_large_batch_timeout_splits_sampled_per_column():
    t = _std_table(size_class="LARGE")
    resp = DataResponder(_ROWS, timeout=lambda cols, sampled: len(cols) > 1 or cols == {"id"})
    profile_table(_session(resp), t)
    assert all(sampled for _, sampled in resp.log)
    m = {c.name: c.profile.method for c in t.columns}
    assert m == {"id": "TIMEOUT", "name": "SAMPLED", "phone": "SAMPLED", "note": "SAMPLED"}


def test_single_column_batch_timeout_not_rerun_full():
    t = _table([_col("id", "integer", 1)])
    resp = DataResponder(_ROWS, timeout=lambda cols, sampled: not sampled)
    profile_table(_session(resp), t)
    assert resp.log == [(frozenset({"id"}), False), (frozenset({"id"}), True)]
    assert t.columns[0].profile.method == "SAMPLED"


def test_empty_sample_note():
    t = _std_table(size_class="LARGE")
    profile_table(_session(DataResponder(_ROWS, sample_rows=[])), t)
    p = t.columns[0].profile
    assert p.method == "SAMPLED" and p.total_rows == 0 and p.null_ratio is None
    assert p.note == EMPTY_SAMPLE_NOTE


def test_non_timeout_error_is_raised():
    t = _std_table()
    s = FakeSession({"Q11_column_profile": RuntimeError("boom")})
    with pytest.raises(RuntimeError):
        profile_table(s, t)


# ---------------------------------------------------------------------------
# apply_pg_stats
# ---------------------------------------------------------------------------


def test_apply_pg_stats_separate_and_converted():
    t = _std_table(row_count=200)
    t.columns[0].profile.null_count = 7  # số đo Q11 không bị ghi đè
    rows = [
        {"table_name": "t", "column_name": "id", "inherited": False, "null_frac": 0.0,
         "n_distinct": -0.5, "mcv_text": None},
        {"table_name": "t", "column_name": "name", "inherited": True, "null_frac": 0.9,
         "n_distinct": 1.0, "mcv_text": "{zz}"},
        {"table_name": "t", "column_name": "name", "inherited": False, "null_frac": 0.25,
         "n_distinct": 2.0, "mcv_text": '{a,"b c",NULL}'},
        {"table_name": "t", "column_name": "phone", "inherited": False, "null_frac": 0.1,
         "n_distinct": 3.0, "mcv_text": "{x1,x2}"},
        {"table_name": "other", "column_name": "note", "inherited": False, "null_frac": 0.5,
         "n_distinct": 1.0, "mcv_text": "{q}"},
    ]
    apply_pg_stats(t, rows)
    by = {c.name: c.profile for c in t.columns}
    assert by["id"].pg_stats.n_distinct == -0.5 and by["id"].pg_stats.n_distinct_abs == 100.0
    assert by["id"].null_count == 7
    assert by["name"].pg_stats.null_frac == 0.25  # ưu tiên inherited = false
    assert by["name"].pg_stats.most_common_vals == ["a", "b c", None]
    assert by["phone"].pg_stats.most_common_vals is None  # PII: bỏ MCV khi đọc
    assert by["phone"].pg_stats.null_frac == 0.1
    assert by["note"].pg_stats is None  # dòng của bảng khác bị bỏ qua


def test_apply_pg_stats_negative_without_row_count_and_bad_mcv():
    t = _table([_col("a", "text", 1)], row_count=None)
    apply_pg_stats(t, [{"table_name": "t", "column_name": "a", "inherited": False,
                        "null_frac": None, "n_distinct": -1.0, "mcv_text": "not an array"}])
    ps = t.columns[0].profile.pg_stats
    assert ps.n_distinct_abs is None and ps.most_common_vals is None


def test_redact_pii_clears_leftover_values():
    t = _std_table()
    p = t.columns[2].profile
    p.min_value, p.max_value, p.observed_values = "x", "y", ["x"]
    assert profiler.redact_pii(t) == ["phone"]
    assert (p.min_value, p.max_value, p.observed_values, p.minmax_status) == (None, None, None, "SKIPPED_PII")


def test_profiler_imports_without_psycopg2():
    code = (
        "import sys; import dwh_discovery.profiler; "
        "sys.exit(1 if 'psycopg2' in sys.modules else 0)"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                          cwd=str(sql_catalog.SQL_DIR.parent))
    assert proc.returncode == 0, proc.stderr
