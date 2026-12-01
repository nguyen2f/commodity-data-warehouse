"""Unit test thứ tự truy vấn ``allcode`` của ``code_values`` (Req 10.1; task 15.4).

- ``FakeSession`` ghi lại lời gọi: xác nhận Q15 → Q16 → Q17 → Q18 rồi mới tới Q14.
- Q17/Q18 chỉ dùng cột kỳ vọng tồn tại LIVE theo Q16.
- Mọi lời gọi được dựng thành SQL cuối cùng bằng ``sql_catalog.preview`` và phải qua
  ``sql_guard.check``; tên bảng ``allcode`` chỉ đi qua bind param (Q15/Q16) hoặc identifier
  (Q17/Q18), không nằm trong string literal của file SQL.

Toàn bộ schema, tên cột và giá trị mã trong file này là giá trị bịa, không lấy từ DB.
"""

from __future__ import annotations

import re
from typing import Any

import pytest

from dwh_discovery import code_values, sql_catalog, sql_guard
from dwh_discovery.code_values import (
    OBSERVED_LIMIT,
    QID_ALLCODE_COLUMNS,
    QID_ALLCODE_NAMES,
    QID_ALLCODE_VALUES,
    QID_DISTINCT_VALUES,
    QID_FIND_ALLCODE,
    collect_code_values,
)
from dwh_discovery.models import ColumnInfo, ColumnProfile, TableInfo
from tests.conftest import FakeSession

SCHEMA = "zz_src"
OTHER_SCHEMA = "zz_elsewhere"
RELNAME = "ALLCODE"  # chữ hoa: Q15 so khớp không phân biệt hoa thường
ALLCODE_QIDS = (QID_FIND_ALLCODE, QID_ALLCODE_COLUMNS, QID_ALLCODE_NAMES, QID_ALLCODE_VALUES)

# ---------------------------------------------------------------------------
# Helpers dựng model
# ---------------------------------------------------------------------------


def _profile(distinct: int | None = None) -> ColumnProfile:
    return ColumnProfile(
        total_rows=None, null_count=None, null_ratio=None, distinct_count=distinct, distinct_na=False,
        min_value=None, max_value=None, minmax_status="VALUE", method="FULL", pg_stats=None,
        observed_values=None, observed_truncated=False,
    )


def _col(name: str, ordinal: int, data_type: str = "character varying", *, char_len: int | None = 8,
         pk: bool = False, pii: bool = False, distinct: int | None = None) -> ColumnInfo:
    return ColumnInfo(
        name=name, ordinal=ordinal, data_type=data_type, udt_name=None,
        char_max_len=char_len, num_precision=None, num_scale=None, is_nullable=True, default=None,
        is_identity=False, comment=None, is_pk=pk, is_fk=False, is_pii=pii,
        pii_reason="test" if pii else None, value_class=None, source_tag="LIVE",
        profile=_profile(distinct), meaning=None,
    )


def _table(cols: list[ColumnInfo], *, name: str = "zz_orders", size_class: str = "SMALL") -> TableInfo:
    return TableInfo(
        schema=SCHEMA, name=name, comment=None, source_tag="LIVE", size_class=size_class,
        row_count=10, row_count_method="EXACT", columns=cols, attributes=[],
        constraints=[], indexes=[], sequences=[],
    )


def _core_table() -> TableInfo:
    return _table([
        _col("zz_id", 1, "integer", char_len=None, pk=True),
        _col("zz_side", 2, distinct=2),            # khớp cdname ZZ_SIDE (một cdtype) → MAPPED
        _col("zz_kind", 3, distinct=3),            # khớp cdname ZZ_KIND (hai cdtype) → AMBIGUOUS
        _col("misc_flag", 4, distinct=60),         # không khớp, hậu tố flag → UNMAPPED_CODE
        _col("contact_status", 5, pii=True),       # PII: không xét, không chạy Q14
    ])


# ---------------------------------------------------------------------------
# Responder: dựng SQL cuối cùng, kiểm guard, trả dòng giả
# ---------------------------------------------------------------------------

FULL_Q16 = ["CDTYPE", "CDNAME", "CDVAL", "CDCONTENT", "LSTODR", "EN_CDCONTENT", "ZZ_EXTRA"]


def _q15_rows(*, in_schema: bool = True) -> list[dict[str, Any]]:
    rows = [{"schema_name": OTHER_SCHEMA, "rel_name": "allcode", "relkind": "r"}]
    if in_schema:
        rows.insert(0, {"schema_name": SCHEMA, "rel_name": RELNAME, "relkind": "r"})
    return rows


def _q16_rows(columns: list[str]) -> list[dict[str, Any]]:
    # Trả ngược thứ tự để xác nhận code tự sắp theo ordinal_position.
    rows = [
        {"table_name": RELNAME, "column_name": c, "ordinal_position": i, "data_type": "character varying"}
        for i, c in enumerate(columns, start=1)
    ]
    return list(reversed(rows))


Q17_ROWS = [
    {"cdtype": "ZT", "cdname": "ZZ_SIDE"},
    {"cdtype": "ZT", "cdname": "ZZ_KIND"},
    {"cdtype": "ZU", "cdname": "ZZ_KIND"},
    {"cdtype": "ZT", "cdname": "ZZ_UNUSED"},
]


def _q18_rows(present: set[str]) -> list[dict[str, Any]]:
    base = [
        {"CDTYPE": "ZT", "CDNAME": "ZZ_KIND", "CDVAL": "K1", "CDCONTENT": "Kind one",
         "LSTODR": 1, "EN_CDCONTENT": "Kind one en"},
        {"CDTYPE": "ZT", "CDNAME": "ZZ_SIDE", "CDVAL": "A", "CDCONTENT": "Side a",
         "LSTODR": 1, "EN_CDCONTENT": "Side a en"},
    ]
    return [{k: v for k, v in r.items() if k in present} for r in base]


Q14_VALUES = {"zz_side": ["A", "Q"], "zz_kind": ["K1", "K9"], "misc_flag": [f"F{i:02d}" for i in range(50)]}


class Recorder:
    """Responder cho ``FakeSession``: render mỗi lời gọi bằng ``sql_catalog.preview``,
    xác nhận ``sql_guard.check`` chấp nhận, lưu SQL đã render rồi trả dòng giả."""

    def __init__(self, rows: dict[str, Any]) -> None:
        self.rows = rows
        self.rendered: list[tuple[str, list[str]]] = []

    def __call__(self, qid: str, params: dict, idents: dict, fragments: dict) -> list[dict[str, Any]]:
        stmts = sql_catalog.preview(qid, params or None, idents or None, fragments or None)
        for s in stmts:
            decision = sql_guard.check(s)
            assert decision.allowed, (qid, decision.reason, s)
        self.rendered.append((qid, stmts))
        resp = self.rows.get(qid, [])
        return resp(idents) if callable(resp) else resp

    def sql_for(self, qid: str) -> list[str]:
        return [s for q, stmts in self.rendered if q == qid for s in stmts]


def _session(*, q15: list[dict[str, Any]] | None = None, q16_cols: list[str] | None = None,
             q17: list[dict[str, Any]] | None = None) -> tuple[FakeSession, Recorder]:
    cols = FULL_Q16 if q16_cols is None else q16_cols
    present = {c for c in cols}
    rec = Recorder({
        QID_FIND_ALLCODE: _q15_rows() if q15 is None else q15,
        QID_ALLCODE_COLUMNS: _q16_rows(cols),
        QID_ALLCODE_NAMES: Q17_ROWS if q17 is None else q17,
        QID_ALLCODE_VALUES: _q18_rows(present),
        QID_DISTINCT_VALUES: lambda idents: [{"v": v} for v in Q14_VALUES.get(idents["col"], [])],
    })
    s = FakeSession({q: rec for q in (*ALLCODE_QIDS, QID_DISTINCT_VALUES)})
    return s, rec


def _first_index(qids: list[str], qid: str) -> int:
    return qids.index(qid)


# ---------------------------------------------------------------------------
# Thứ tự truy vấn
# ---------------------------------------------------------------------------


def test_query_order_q15_q16_q17_q18_then_q14() -> None:
    s, _ = _session()
    collect_code_values(s, SCHEMA, [_core_table()])

    allcode_part = [q for q in s.qids if q in ALLCODE_QIDS]
    assert allcode_part == list(ALLCODE_QIDS)  # mỗi truy vấn allcode đúng một lần, đúng thứ tự
    assert s.qids[:4] == list(ALLCODE_QIDS)
    assert all(q == QID_DISTINCT_VALUES for q in s.qids[4:])
    # Q16 (cấu trúc cột) đi trước mọi truy vấn dữ liệu của allcode (Req 10.1).
    assert _first_index(s.qids, QID_ALLCODE_COLUMNS) < _first_index(s.qids, QID_ALLCODE_NAMES)


def test_q15_q16_target_allcode_in_source_schema() -> None:
    s, _ = _session()
    result = collect_code_values(s, SCHEMA, [_core_table()])

    (q15,) = s.calls_for(QID_FIND_ALLCODE)
    assert q15.params == {"name": "allcode", "schema": SCHEMA}
    assert q15.idents == {} and q15.fragments == {}
    (q16,) = s.calls_for(QID_ALLCODE_COLUMNS)
    assert q16.params == {"schema": SCHEMA, "tables": [RELNAME]}
    assert result.allcode.location == (SCHEMA, RELNAME)
    assert result.allcode.columns == FULL_Q16  # theo ordinal_position
    assert result.allcode.note is None


def test_q17_q18_use_live_column_names_only() -> None:
    s, rec = _session()
    result = collect_code_values(s, SCHEMA, [_core_table()])

    (q17,) = s.calls_for(QID_ALLCODE_NAMES)
    assert q17.params == {} and q17.fragments == {}
    assert q17.idents == {"schema": SCHEMA, "allcode_table": RELNAME, "cdtype": "CDTYPE", "cdname": "CDNAME"}

    (q18,) = s.calls_for(QID_ALLCODE_VALUES)
    assert q18.params == {"names": ["ZZ_KIND", "ZZ_SIDE"]}  # chỉ cdname khớp, upper-case, sắp xếp
    assert q18.idents == {"schema": SCHEMA, "allcode_table": RELNAME, "cdname": "CDNAME", "cdval": "CDVAL"}
    (sql18,) = rec.sql_for(QID_ALLCODE_VALUES)
    assert sql18.startswith(
        'SELECT "CDTYPE", "CDNAME", "CDVAL", "CDCONTENT", "LSTODR", "EN_CDCONTENT" FROM "zz_src"."ALLCODE"'
    )
    assert "ZZ_EXTRA" not in sql18  # cột LIVE ngoài ALLCODE_EXPECTED không được chọn

    by_col = {m.column: m for m in result.mappings}
    assert by_col["zz_side"].status == "MAPPED" and by_col["zz_side"].cdtypes == ["ZT"]
    assert by_col["zz_kind"].status == "AMBIGUOUS" and by_col["zz_kind"].cdtypes == ["ZT", "ZU"]
    assert by_col["misc_flag"].status == "UNMAPPED_CODE"
    assert "contact_status" not in by_col
    assert {(v.cdname, v.cdval) for v in result.allcode.values} == {("ZZ_KIND", "K1"), ("ZZ_SIDE", "A")}


@pytest.mark.parametrize(
    "live_cols",
    [
        ["cdname", "cdval"],
        ["CdName", "CDVAL", "cdcontent"],
        ["cdtype", "cdname", "cdval", "lstodr"],
        ["cdname", "cdval", "en_cdcontent", "zz_extra"],
    ],
)
def test_q18_cols_contain_only_present_expected_columns(live_cols: list[str]) -> None:
    s, rec = _session(q16_cols=live_cols)
    result = collect_code_values(s, SCHEMA, [_core_table()])

    (q18,) = s.calls_for(QID_ALLCODE_VALUES)
    rendered_cols = sql_catalog.render_composable(q18.fragments["cols"])
    lower = {c.lower(): c for c in live_cols}
    expected = [lower[e] for e in code_values.ALLCODE_EXPECTED if e in lower]
    assert rendered_cols == ", ".join(sql_catalog.quote_ident(c) for c in expected)
    (sql18,) = rec.sql_for(QID_ALLCODE_VALUES)
    assert sql18.startswith(f"SELECT {rendered_cols} FROM ")

    # Q17 chỉ dùng cột LIVE; thiếu cdtype → dùng cột cdname cho placeholder {cdtype}.
    (q17,) = s.calls_for(QID_ALLCODE_NAMES)
    assert q17.idents["cdname"] == lower["cdname"]
    assert q17.idents["cdtype"] == lower.get("cdtype", lower["cdname"])
    if "cdtype" not in lower:
        assert {t for t, _ in result.allcode.names} == {""}
        assert result.allcode.note is not None and "cdtype" in result.allcode.note
    for qid in (QID_ALLCODE_NAMES, QID_ALLCODE_VALUES):
        call = s.calls_for(qid)[0]
        for key in ("cdtype", "cdname", "cdval"):
            if key in call.idents:
                assert call.idents[key] in live_cols


def test_q18_skipped_when_no_cdname_matches() -> None:
    s, _ = _session(q17=[{"cdtype": "ZT", "cdname": "ZZ_UNUSED"}])
    result = collect_code_values(s, SCHEMA, [_core_table()])

    assert s.qids[:3] == [QID_FIND_ALLCODE, QID_ALLCODE_COLUMNS, QID_ALLCODE_NAMES]
    assert QID_ALLCODE_VALUES not in s.qids
    assert result.allcode.values == []
    assert all(m.status == "UNMAPPED_CODE" for m in result.mappings)


# ---------------------------------------------------------------------------
# allcode vắng mặt / thiếu cột bắt buộc
# ---------------------------------------------------------------------------


def test_allcode_absent_skips_q16_to_q18_with_note() -> None:
    s, _ = _session(q15=_q15_rows(in_schema=False))
    result = collect_code_values(s, SCHEMA, [_core_table()])

    assert s.qids[0] == QID_FIND_ALLCODE
    assert not set(s.qids) & {QID_ALLCODE_COLUMNS, QID_ALLCODE_NAMES, QID_ALLCODE_VALUES}
    assert all(q == QID_DISTINCT_VALUES for q in s.qids[1:]) and len(s.qids) > 1  # Q14 vẫn chạy
    snap = result.allcode
    assert snap.location is None and snap.columns == [] and snap.names == [] and snap.values == []
    assert snap.note is not None
    assert "allcode" in snap.note and SCHEMA in snap.note and OTHER_SCHEMA in snap.note
    assert result.mappings and all(m.status == "UNMAPPED_CODE" for m in result.mappings)
    assert {m.column for m in result.mappings} == {"zz_side", "zz_kind", "misc_flag"}


def test_allcode_absent_everywhere_note_without_other_schema() -> None:
    s, _ = _session(q15=[])
    result = collect_code_values(s, SCHEMA, [_core_table()])

    assert QID_ALLCODE_COLUMNS not in s.qids
    assert result.allcode.note is not None and OTHER_SCHEMA not in result.allcode.note


@pytest.mark.parametrize(
    ("live_cols", "missing"),
    [
        (["cdtype", "cdname", "cdcontent"], ["cdval"]),
        (["cdtype", "cdval", "cdcontent"], ["cdname"]),
        (["cdtype", "lstodr"], ["cdname", "cdval"]),
    ],
)
def test_missing_required_column_skips_q17_q18_with_note(live_cols: list[str], missing: list[str]) -> None:
    s, _ = _session(q16_cols=live_cols)
    result = collect_code_values(s, SCHEMA, [_core_table()])

    assert s.qids[:2] == [QID_FIND_ALLCODE, QID_ALLCODE_COLUMNS]
    assert not set(s.qids) & {QID_ALLCODE_NAMES, QID_ALLCODE_VALUES}
    assert all(q == QID_DISTINCT_VALUES for q in s.qids[2:]) and len(s.qids) > 2
    snap = result.allcode
    assert snap.location == (SCHEMA, RELNAME)
    assert snap.columns == live_cols
    assert snap.names == [] and snap.values == []
    assert snap.note is not None
    for name in missing:
        assert name in snap.note
    for name in {"cdname", "cdval"} - set(missing):
        assert name not in snap.note
    assert all(m.status == "UNMAPPED_CODE" for m in result.mappings)


# ---------------------------------------------------------------------------
# Tên bảng allcode qua bind param / identifier; SQL qua guard
# ---------------------------------------------------------------------------

_LITERAL_RE = re.compile(r"'((?:[^']|'')*)'")


def _string_literals(sql: str) -> list[str]:
    return [t.value for t in sql_guard.tokenize(sql) if t.kind == "STRING"]


def test_allcode_name_never_inlined_as_string_literal_in_templates() -> None:
    for qid in ALLCODE_QIDS:
        for text in sql_catalog.statements(qid):
            literals = [m.group(1).replace("''", "'") for m in _LITERAL_RE.finditer(text)]
            assert not any("allcode" in lit.lower() for lit in literals), (qid, literals)
    # Q15/Q16 nhận tên bảng bằng bind param.
    assert "name" in sql_catalog.entry(QID_FIND_ALLCODE).bind_params
    assert "tables" in sql_catalog.entry(QID_ALLCODE_COLUMNS).bind_params
    # Q17/Q18 nhận tên bảng bằng identifier placeholder.
    for qid in (QID_ALLCODE_NAMES, QID_ALLCODE_VALUES):
        assert "allcode_table" in sql_catalog.entry(qid).placeholders


def test_every_call_renders_and_passes_guard() -> None:
    s, rec = _session()
    collect_code_values(s, SCHEMA, [_core_table()])

    assert [q for q, _ in rec.rendered] == s.qids  # Recorder đã render + check guard từng lời gọi
    # Q15/Q16: 'allcode' chỉ xuất hiện dưới dạng literal do bind param ghép vào.
    (sql15,) = rec.sql_for(QID_FIND_ALLCODE)
    assert "'allcode'" in sql15 and f"'{SCHEMA}'" in sql15
    (sql16,) = rec.sql_for(QID_ALLCODE_COLUMNS)
    assert f"ARRAY['{RELNAME}']" in sql16
    # Q17/Q18: tên bảng là quoted identifier, không có string literal chứa allcode.
    for qid in (QID_ALLCODE_NAMES, QID_ALLCODE_VALUES):
        (text,) = rec.sql_for(qid)
        assert f'"{SCHEMA}"."{RELNAME}"' in text
        assert not any("allcode" in lit.lower() for lit in _string_literals(text)), (qid, text)
    (sql17,) = rec.sql_for(QID_ALLCODE_NAMES)
    assert sql17 == f'SELECT DISTINCT "CDTYPE"::text AS cdtype, "CDNAME"::text AS cdname FROM "{SCHEMA}"."{RELNAME}"'


# ---------------------------------------------------------------------------
# Q14: LIMIT 50 và observed_truncated
# ---------------------------------------------------------------------------


def test_q14_limit_50_and_observed_values() -> None:
    table = _core_table()
    s, rec = _session()
    result = collect_code_values(s, SCHEMA, [table])

    q14_calls = s.calls_for(QID_DISTINCT_VALUES)
    assert {c.idents["col"] for c in q14_calls} == {"zz_side", "zz_kind", "misc_flag"}  # không có cột PII
    for c in q14_calls:
        assert c.params == {"limit": OBSERVED_LIMIT} == {"limit": 50}
        assert c.idents["schema"] == SCHEMA and c.idents["table"] == "zz_orders"
    for text in rec.sql_for(QID_DISTINCT_VALUES):
        assert text.endswith("LIMIT 50")
        assert "TABLESAMPLE" not in text  # bảng SMALL: chạy FULL

    assert result.observed_methods == {
        "zz_orders.zz_side": "FULL", "zz_orders.zz_kind": "FULL", "zz_orders.misc_flag": "FULL",
    }
    by_col = {m.column: m for m in result.mappings}
    assert by_col["zz_side"].observed_values == ["A", "Q"]
    assert by_col["zz_side"].observed_unmapped == ["Q"]
    assert by_col["zz_kind"].observed_unmapped == ["K9"]
    assert by_col["misc_flag"].observed_unmapped is None

    cols = {c.name: c for c in table.columns}
    assert cols["zz_side"].profile.observed_truncated is False      # distinct 2 ≤ 50
    assert cols["misc_flag"].profile.observed_truncated is True     # distinct 60 > 50
    assert cols["contact_status"].profile.observed_values is None   # PII


def test_q14_truncated_when_distinct_unknown_and_limit_reached() -> None:
    table = _table([_col("misc_flag", 1, distinct=None), _col("zz_side", 2, distinct=None)])
    s, _ = _session(q15=[])
    collect_code_values(s, SCHEMA, [table])

    cols = {c.name: c for c in table.columns}
    assert len(cols["misc_flag"].profile.observed_values or []) == 50
    assert cols["misc_flag"].profile.observed_truncated is True
    assert cols["zz_side"].profile.observed_truncated is False


def test_q14_large_table_runs_sampled_directly() -> None:
    table = _table([_col("zz_side", 1, distinct=2)], size_class="LARGE")
    s, rec = _session(q15=[])
    result = collect_code_values(s, SCHEMA, [table])

    (text,) = rec.sql_for(QID_DISTINCT_VALUES)
    assert "TABLESAMPLE SYSTEM (1)" in text and text.endswith("LIMIT 50")
    assert result.observed_methods == {"zz_orders.zz_side": "SAMPLED"}
