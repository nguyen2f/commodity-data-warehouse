"""Unit test cho ``keys.compare_pk_baseline`` và ``keys.actual_primary_keys`` (Req 6.4, 6.5).

Tên bảng/cột là giả lập (``tbl_a``, ``col_x``...), không phải Verified_PK_Baseline thật: mốc chỉ
đến từ ``.env`` (D14).
"""

from __future__ import annotations

from dwh_discovery import collectors
from dwh_discovery.config import parse_pk_baseline
from dwh_discovery.keys import actual_primary_keys, compare_pk_baseline
from dwh_discovery.models import ConstraintInfo, TableInfo

CORE = ("tbl_a", "tbl_b", "tbl_c", "tbl_d", "tbl_e")


def _con(name: str, ctype: str, cols: list[str]) -> ConstraintInfo:
    return ConstraintInfo(name=name, type=ctype, columns=cols, definition="-",  # type: ignore[arg-type]
                          ref_schema=None, ref_table=None, ref_columns=[])


def _table(name: str, constraints: list[ConstraintInfo]) -> TableInfo:
    return TableInfo(
        schema="s", name=name, comment=None, source_tag="LIVE", size_class="SMALL",
        row_count=None, row_count_method="EXACT", columns=[], attributes=[],
        constraints=constraints, indexes=[], sequences=[],
    )


def _by_table(diffs):
    return {d.table: d for d in diffs}


def test_actual_primary_keys_keeps_constraint_order_and_ignores_non_pk():
    tables = {
        "tbl_a": _table("tbl_a", [_con("u1", "u", ["col_z"]), _con("pk_a", "p", ["col_y", "col_x"])]),
        "tbl_b": _table("tbl_b", [_con("u2", "u", ["col_q"]), _con("c1", "c", ["col_q"])]),
    }
    assert actual_primary_keys(tables) == {"tbl_a": ["col_y", "col_x"], "tbl_b": []}


def test_statuses_match_diff_not_set_and_missing_table():
    actual = {
        "tbl_a": ["col_x"],            # khớp
        "tbl_b": ["col_y", "col_x"],   # khác thứ tự -> DIFF
        "tbl_c": None,                 # không có PK, mốc cũng không có -> MATCH
        "tbl_d": [],                   # không có PK, mốc không có bảng -> BASELINE_NOT_SET
        # tbl_e vắng mặt khỏi schema
    }
    baseline = parse_pk_baseline("tbl_a:col_x;tbl_b:col_x,col_y;tbl_c:;tbl_e:col_k;tbl_other:col_o")

    diffs = compare_pk_baseline(actual, baseline, CORE)

    assert [d.table for d in diffs] == list(CORE)  # một kết quả mỗi Core_Tables, bỏ tbl_other
    by = _by_table(diffs)
    assert (by["tbl_a"].status, by["tbl_a"].actual, by["tbl_a"].baseline) == ("MATCH", ["col_x"], ["col_x"])
    assert (by["tbl_b"].status, by["tbl_b"].actual, by["tbl_b"].baseline) == (
        "DIFF", ["col_y", "col_x"], ["col_x", "col_y"])
    assert (by["tbl_c"].status, by["tbl_c"].actual, by["tbl_c"].baseline) == ("MATCH", [], [])
    assert (by["tbl_d"].status, by["tbl_d"].actual, by["tbl_d"].baseline) == ("BASELINE_NOT_SET", [], None)
    # Bảng vắng mặt: actual = None; mốc có bảng -> DIFF (PK không xác minh được).
    assert (by["tbl_e"].status, by["tbl_e"].actual, by["tbl_e"].baseline) == ("DIFF", None, ["col_k"])


def test_pk_present_but_baseline_says_no_pk_is_diff():
    diffs = compare_pk_baseline({"tbl_a": ["col_x"]}, {"tbl_a": []}, ("tbl_a",))
    assert diffs[0].status == "DIFF" and diffs[0].actual == ["col_x"] and diffs[0].baseline == []


def test_baseline_not_set_for_every_table():
    diffs = compare_pk_baseline({"tbl_a": ["col_x"]}, None, CORE)
    assert [d.status for d in diffs] == ["BASELINE_NOT_SET"] * len(CORE)
    assert all(d.baseline is None for d in diffs)
    assert _by_table(diffs)["tbl_a"].actual == ["col_x"]
    assert _by_table(diffs)["tbl_b"].actual is None


def test_default_core_tables_and_inputs_not_aliased():
    cols = ["col_x"]
    diffs = compare_pk_baseline({}, {}, None)
    assert [d.table for d in diffs] == list(collectors.CORE_TABLES)
    assert all(d.status == "BASELINE_NOT_SET" and d.actual is None for d in diffs)

    diffs = compare_pk_baseline({"tbl_a": cols}, {"tbl_a": cols}, ("tbl_a", "tbl_a"))
    assert len(diffs) == 1
    diffs[0].actual.append("mutated")
    assert cols == ["col_x"]
