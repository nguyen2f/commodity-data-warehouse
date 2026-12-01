"""Unit test Confirmed_Meanings_File sai định dạng (Req 17.6, 17.8; task 19.3).

Mọi tên bảng/cột, người xác nhận và chuỗi ``meaning`` trong file này là giá trị bịa ra để
minh họa, không lấy từ DB. Các chuỗi ``meaning`` dùng tiền tố ``SECRET_MEANING`` để kiểm tra
rằng thông điệp lỗi/cảnh báo không bao giờ chứa giá trị Data_Engineer điền.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone

import pytest

from dwh_discovery import models as m
from dwh_discovery.confirmed_meanings import (
    FORMAT_ID,
    ConfirmedMeaningsError,
    apply,
    parse,
)

MEANING_A = "SECRET_MEANING_A9f3 Mã nội bộ giả định của lệnh"
MEANING_B = "SECRET_MEANING_B71q Ghi chú bịa ra cho test"
MEANINGS = (MEANING_A, MEANING_B)


def _doc(**top: object) -> dict:
    """Tài liệu hợp lệ; ``top`` ghi đè/thêm trường cấp file (giá trị ``...`` = xóa trường)."""
    doc: dict = {
        "format": FORMAT_ID,
        "version": 1,
        "confirmed_by": "de_test",
        "confirmed_at": "2026-01-15",
        "columns": {
            "orders.note": {"meaning": MEANING_A, "is_pii": False},
            "orders.status": {"meaning": MEANING_B, "is_pii": False},
        },
    }
    for k, v in top.items():
        if v is ...:
            doc.pop(k, None)
        else:
            doc[k] = v
    return doc


def _with_entry(key: str, entry: dict) -> str:
    doc = _doc()
    doc["columns"][key] = entry
    return json.dumps(doc, ensure_ascii=False)


def _parse_error(text: str) -> ConfirmedMeaningsError:
    with pytest.raises(ConfirmedMeaningsError) as info:
        parse(text)
    err = info.value
    for meaning in MEANINGS:
        assert meaning not in str(err)
        assert meaning not in err.reason
    return err


# ---------------------------------------------------------------------------
# Hợp lệ (đối chứng)
# ---------------------------------------------------------------------------


def test_valid_document_parses():
    cm = parse(json.dumps(_doc(), ensure_ascii=False))
    assert set(cm.columns) == {"orders.note", "orders.status"}
    assert cm.columns["orders.note"].meaning == MEANING_A
    assert cm.warnings == []


# ---------------------------------------------------------------------------
# Lỗi cấp file
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["dwh-phase1-confirmed-meaning", "", 1, None, [FORMAT_ID]])
def test_wrong_format(bad):
    err = _parse_error(json.dumps(_doc(format=bad), ensure_ascii=False))
    assert err.path_in_json == "$.format"


@pytest.mark.parametrize("bad", [2, 0, True, False, "1", 1.5, None])
def test_wrong_version(bad):
    err = _parse_error(json.dumps(_doc(version=bad), ensure_ascii=False))
    assert err.path_in_json == "$.version"


@pytest.mark.parametrize("name", ["format", "version", "confirmed_by", "confirmed_at", "columns"])
def test_missing_top_level_field(name):
    err = _parse_error(json.dumps(_doc(**{name: ...}), ensure_ascii=False))
    assert err.path_in_json == f"$.{name}"
    assert "thiếu" in err.reason


@pytest.mark.parametrize("bad", ["", "   ", 7, None])
def test_invalid_file_confirmed_by(bad):
    err = _parse_error(json.dumps(_doc(confirmed_by=bad), ensure_ascii=False))
    assert err.path_in_json == "$.confirmed_by"


@pytest.mark.parametrize("bad", ["15/01/2026", "2026-13-01", "", 20260115])
def test_invalid_file_confirmed_at(bad):
    err = _parse_error(json.dumps(_doc(confirmed_at=bad), ensure_ascii=False))
    assert err.path_in_json == "$.confirmed_at"


@pytest.mark.parametrize("bad", [[], "x", None])
def test_columns_not_object(bad):
    err = _parse_error(json.dumps(_doc(columns=bad), ensure_ascii=False))
    assert err.path_in_json == "$.columns"


def test_root_not_object():
    err = _parse_error(json.dumps([MEANING_A]))
    assert err.path_in_json == "$"


def test_invalid_json_message_has_only_line_and_column():
    text = json.dumps(_doc(), ensure_ascii=False, indent=2)
    broken = text.replace(f'"{MEANING_B}"', f'"{MEANING_B}" oops', 1)
    err = _parse_error(broken)
    assert err.path_in_json == "$"
    assert re.fullmatch(r"\$: JSON không hợp lệ \(dòng \d+, cột \d+\)", str(err))
    assert "oops" not in str(err)
    assert err.__cause__ is None


# ---------------------------------------------------------------------------
# Lỗi cấp cột
# ---------------------------------------------------------------------------


def test_missing_is_pii():
    err = _parse_error(_with_entry("orders.status", {"meaning": MEANING_B}))
    assert err.path_in_json == '$.columns["orders.status"].is_pii'
    assert "thiếu" in err.reason


@pytest.mark.parametrize("bad", ["false", "true", 0, 1, None, []])
def test_non_boolean_is_pii(bad):
    err = _parse_error(_with_entry("orders.status", {"meaning": MEANING_B, "is_pii": bad}))
    assert err.path_in_json == '$.columns["orders.status"].is_pii'


def test_missing_meaning():
    err = _parse_error(_with_entry("orders.status", {"is_pii": False}))
    assert err.path_in_json == '$.columns["orders.status"].meaning'


def test_non_string_meaning():
    err = _parse_error(_with_entry("orders.status", {"meaning": [MEANING_B], "is_pii": False}))
    assert err.path_in_json == '$.columns["orders.status"].meaning'


@pytest.mark.parametrize("key", ["ordersnote", ".note", "orders.", " . "])
def test_key_without_table_dot_column(key):
    err = _parse_error(_with_entry(key, {"meaning": MEANING_B, "is_pii": False}))
    assert err.path_in_json == f"$.columns[{json.dumps(key)}]"
    assert "<table>.<column>" in err.reason


def test_duplicate_key_after_lower_case():
    err = _parse_error(_with_entry("Orders.NOTE", {"meaning": MEANING_B, "is_pii": False}))
    assert err.path_in_json == '$.columns["Orders.NOTE"]'
    assert "trùng" in err.reason


def test_duplicate_key_verbatim_in_same_object():
    text = (
        '{"format": "%s", "version": 1, "confirmed_by": "de_test", "confirmed_at": "2026-01-15",'
        ' "columns": {"orders.note": {"meaning": "%s", "is_pii": false},'
        ' "orders.note": {"meaning": "%s", "is_pii": true}}}'
    ) % (FORMAT_ID, MEANING_A, MEANING_B)
    err = _parse_error(text)
    assert err.path_in_json == '$.columns["orders.note"]'
    assert "lặp" in err.reason


@pytest.mark.parametrize("field,bad", [
    ("confirmed_by", ""), ("confirmed_by", 3), ("confirmed_at", "hôm qua"), ("confirmed_at", None),
])
def test_invalid_column_level_override(field, bad):
    err = _parse_error(_with_entry("orders.status", {"meaning": MEANING_B, "is_pii": False, field: bad}))
    assert err.path_in_json == f'$.columns["orders.status"].{field}'


def test_non_string_note():
    err = _parse_error(_with_entry("orders.status", {"meaning": MEANING_B, "is_pii": False, "note": 5}))
    assert err.path_in_json == '$.columns["orders.status"].note'


def test_entry_not_object():
    err = _parse_error(_with_entry("orders.status", MEANING_B))  # type: ignore[arg-type]
    assert err.path_in_json == '$.columns["orders.status"]'


# ---------------------------------------------------------------------------
# Trường lạ -> cảnh báo, không lỗi
# ---------------------------------------------------------------------------


def test_unknown_fields_become_warnings_without_values():
    doc = _doc(extra_top="SECRET_EXTRA_VALUE_top")
    doc["columns"]["orders.note"]["remark"] = "SECRET_EXTRA_VALUE_col"
    cm = parse(json.dumps(doc, ensure_ascii=False))

    assert cm.columns["orders.note"].meaning == MEANING_A
    assert len(cm.warnings) == 2
    assert any('$["extra_top"]' in w for w in cm.warnings)
    assert any('$.columns["orders.note"]["remark"]' in w for w in cm.warnings)
    joined = "\n".join(cm.warnings)
    for leaked in (*MEANINGS, "SECRET_EXTRA_VALUE_top", "SECRET_EXTRA_VALUE_col"):
        assert leaked not in joined


# ---------------------------------------------------------------------------
# apply: meaning rỗng, khóa lạ, Fact_Source_Tag
# ---------------------------------------------------------------------------


def _col(name: str, ordinal: int) -> m.ColumnInfo:
    return m.ColumnInfo(
        name=name, ordinal=ordinal, data_type="character varying", udt_name="varchar",
        char_max_len=50, num_precision=None, num_scale=None, is_nullable=True, default=None,
        is_identity=False, comment=None, is_pk=False, is_fk=False, is_pii=False, pii_reason=None,
        value_class=None, source_tag="LIVE",
        profile=m.ColumnProfile(
            total_rows=3, null_count=0, null_ratio=0.0, distinct_count=3, distinct_na=False,
            min_value="a", max_value="c", minmax_status="VALUE", method="FULL", pg_stats=None,
            observed_values=None, observed_truncated=False,
        ),
        meaning=None,
    )


def _snapshot() -> m.DbSnapshot:
    table = m.TableInfo(
        schema="zz_src", name="orders", comment=None, source_tag="LIVE", size_class="SMALL",
        row_count=3, row_count_method="EXACT", columns=[_col("note", 1), _col("status", 2)],
        attributes=[], constraints=[], indexes=[], sequences=[],
    )
    return m.DbSnapshot(
        env_label="DEV", host="localhost", port=5432, dbname="db", source_schema="zz_src",
        status="OK", server_version="16.0",
        discovered_at=datetime(2026, 1, 15, 8, 30, tzinfo=timezone(timedelta(hours=7))),
        is_superuser=False, session_settings={}, table_count=1, partition_child_count=0,
        baseline_diffs=[], relations=[], core_tables={"orders": table}, missing_core=[],
        pk_baseline=[], candidate_keys={}, relationships=[],
        allcode=m.AllcodeSnapshot(location=None, columns=[], names=[], values=[], note=None),
    )


def test_apply_empty_meaning_skipped_and_applied_tag_is_inferred():
    doc = _doc()
    doc["columns"]["ORDERS.Status"] = doc["columns"].pop("orders.status")
    doc["columns"]["ORDERS.Status"]["meaning"] = "   "
    doc["columns"]["orders.ghost"] = {"meaning": MEANING_B, "is_pii": False}
    cm = parse(json.dumps(doc, ensure_ascii=False))
    snap = _snapshot()

    res = apply(snap, cm)

    assert res.applied == ["orders.note"]
    assert res.skipped_empty == ["orders.status"]
    assert res.unknown_refs == ["orders.ghost"]
    note, status = snap.core_tables["orders"].columns
    assert note.meaning is not None
    assert note.meaning.source == "DATA_ENGINEER"
    assert note.meaning.text == MEANING_A
    # Thống nhất với meanings.resolve: xác nhận của người không phải dữ liệu lấy từ CCP_DB.
    assert note.meaning.source_tag == "INFERRED"
    assert (note.meaning.confirmed_by, note.meaning.confirmed_at) == ("de_test", "2026-01-15")
    assert status.meaning is None
