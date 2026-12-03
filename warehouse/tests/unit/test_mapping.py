"""Unit test cho ``dwh_warehouse.mapping`` trên dữ liệu tổng hợp (không đọc file nguồn thật)."""

from __future__ import annotations

import dataclasses
import json

import pytest

from dwh_warehouse.mapping import (
    EXPECTED_DROPPED,
    DroppedAttribute,
    DwhInput,
    GeneratedInput,
    Lookup,
    MappingEntry,
    MappingFormatError,
    OpenQuestion,
    PaStatus,
    SourceInput,
    SourceMapping,
    SourceRef,
    check_against_catalog,
    parse_mapping,
    render_mapping,
    run_mapping_checker,
    snapshot_from_raw,
    split_questions,
    validate_offline,
)
from dwh_warehouse.models import CatalogSnapshot, ColumnSpec, TableSpec

# Snapshot tổng hợp: tên bảng/cột không trùng Core_Tables thật.
RAW_SNAPSHOT = {
    "source_schema": "src_schema_x",
    "host": "không được đọc",
    "core_tables": {
        "src_item": {
            "name": "src_item",
            "columns": [
                {"name": "code", "is_pii": False},
                {"name": "label", "is_pii": False},
                {"name": "mail", "is_pii": True},
                {"name": "phone_no", "is_pii": False},
                {"name": "no_type", "is_pii": False},
            ],
            "attributes": [
                {"name": "code", "type_sql": "character varying(20)"},
                {"name": "label", "type_sql": "character varying(500)"},
                {"name": "mail", "type_sql": "text"},
                {"name": "phone_no", "type_sql": "text"},
            ],
        },
        "src_event": {
            "name": "src_event",
            "columns": [{"name": "event_day", "is_pii": False}, {"name": "item_code", "is_pii": False}],
            "attributes": [{"name": "event_day", "type_sql": "date"},
                           {"name": "item_code", "type_sql": "character varying(20)"}],
        },
    },
}
MEANINGS = {"columns": {"src_item.phone_no": {"meaning": "x", "is_pii": True}}}


def _dropped() -> tuple[DroppedAttribute, ...]:
    return tuple(DroppedAttribute(t, a, "LOẠI", "E-x") for t, a in sorted(EXPECTED_DROPPED))


def _entries() -> tuple[MappingEntry, ...]:
    return (
        MappingEntry("dim_item", "item_key", "TECHNICAL_COLUMN", technical_kind="SURROGATE_KEY"),
        MappingEntry("dim_item", "item_code", "SOURCE_COLUMN", source=SourceRef("src_item", "code"),
                     role="NATURAL_KEY"),
        MappingEntry("dim_item", "item_label", "SOURCE_COLUMN", source=SourceRef("src_item", "label")),
        MappingEntry("dim_day", "full_date", "DERIVED_COLUMN", derivation="CALENDAR_ATTRIBUTE",
                     inputs=(GeneratedInput("DATE_RANGE"),)),
        MappingEntry("fact_orders", "trade_date_key", "DERIVED_COLUMN", derivation="DATE_KEY",
                     inputs=(SourceInput("src_event", "event_day"),), fact_grain_date=True),
        MappingEntry("fact_orders", "item_key", "DERIVED_COLUMN", derivation="DIMENSION_LOOKUP",
                     inputs=(SourceInput("src_event", "item_code"),),
                     lookup=Lookup("dim_item", "item_code")),
        MappingEntry("fact_daily_trading_summary", "order_count", "DERIVED_COLUMN", derivation="AGGREGATE",
                     inputs=(DwhInput("fact_orders", "item_key"),)),
    )


def _mapping(columns=None, dropped=None) -> SourceMapping:
    return SourceMapping(
        "dwh-source-mapping", 1, "2026-01-01",
        _entries() if columns is None else tuple(columns),
        _dropped() if dropped is None else tuple(dropped),
        (PaStatus("PA-01", "Đã giải quyết", "Đồng ý"),),
        (OpenQuestion("Q-P2-01", "Câu một?", "Đã trả lời", "ok"), OpenQuestion("Q-P2-05", "Câu năm?", "Mở", None)),
    )


def _catalog(types: dict[tuple[str, str], str] | None = None) -> CatalogSnapshot:
    base = {
        ("dim_item", "item_key"): "bigint",
        ("dim_item", "item_code"): "character varying(20)",
        ("dim_item", "item_label"): "character varying(500)",
        ("dim_day", "full_date"): "date",
        ("fact_orders", "trade_date_key"): "integer",
        ("fact_orders", "item_key"): "bigint",
        ("fact_daily_trading_summary", "order_count"): "bigint",
    }
    if types is not None:
        base = types
    tables: dict[str, list[ColumnSpec]] = {}
    for (t, c), ty in base.items():
        tables.setdefault(t, []).append(ColumnSpec(c, ty, False, "", None, "comment"))
    specs = {f"dwh.{t}": TableSpec("dwh", t, "comment", tuple(cols), (), ()) for t, cols in tables.items()}
    specs["etl.etl_job_log"] = TableSpec("etl", "etl_job_log", "c",
                                         (ColumnSpec("job_id", "bigint", True, "d", None, "c"),), (), ())
    return CatalogSnapshot(frozenset({"dwh", "etl"}), specs)


def _codes(findings) -> set[tuple[str, str, str | None]]:
    return {(f.code, f.dwh_table, f.dwh_column) for f in findings}


def test_valid_mapping_has_no_findings():
    m = _mapping()
    assert validate_offline(m, RAW_SNAPSHOT, MEANINGS) == []
    assert check_against_catalog(m, _catalog(), RAW_SNAPSHOT) == []
    assert run_mapping_checker(m, _catalog(), RAW_SNAPSHOT, MEANINGS) == []


def test_snapshot_view_reads_schema_and_core_tables():
    snap = snapshot_from_raw(RAW_SNAPSHOT)
    assert snap.source_schema == "src_schema_x"
    assert snap.core_tables == ("src_event", "src_item")
    assert snap.column("src_item", "mail").is_pii is True
    assert snap.column("src_item", "no_type").type_sql is None


def test_round_trip_render_parse():
    m = _mapping()
    text = render_mapping(m)
    assert parse_mapping(text) == m
    assert render_mapping(parse_mapping(text)) == text


def test_duplicate_and_bad_classification():
    cols = list(_entries())
    cols.append(cols[2])
    cols.append(MappingEntry("dim_item", "x1", "OTHER"))
    cols.append(MappingEntry("dim_item", "x2", "SOURCE_COLUMN", source=SourceRef("src_item", None)))
    cols.append(MappingEntry("dim_item", "x3", "DERIVED_COLUMN", derivation="GUESS", inputs=()))
    cols.append(MappingEntry("dim_item", "x4", "TECHNICAL_COLUMN"))
    got = _codes(validate_offline(_mapping(cols), RAW_SNAPSHOT, MEANINGS))
    assert got == {
        ("DUPLICATE_ENTRY", "dim_item", "item_label"),
        ("BAD_CLASSIFICATION", "dim_item", "x1"),
        ("BAD_CLASSIFICATION", "dim_item", "x2"),
        ("BAD_CLASSIFICATION", "dim_item", "x3"),
        ("BAD_CLASSIFICATION", "dim_item", "x4"),
    }
    x3 = [f for f in validate_offline(_mapping(cols), RAW_SNAPSHOT) if f.dwh_column == "x3"]
    assert len(x3) == 2  # loại suy dẫn sai + thiếu input


def test_source_not_in_snapshot_and_pii():
    cols = list(_entries()) + [
        MappingEntry("dim_item", "a", "SOURCE_COLUMN", source=SourceRef("src_missing", "code")),
        MappingEntry("dim_item", "b", "SOURCE_COLUMN", source=SourceRef("src_item", "nope")),
        MappingEntry("dim_item", "c", "SOURCE_COLUMN", source=SourceRef("src_item", "mail")),
        MappingEntry("dim_item", "d", "DERIVED_COLUMN", derivation="DIMENSION_LOOKUP",
                     inputs=(SourceInput("src_item", "phone_no"),)),
    ]
    got = _codes(validate_offline(_mapping(cols), RAW_SNAPSHOT, MEANINGS))
    assert got == {
        ("SOURCE_NOT_IN_SNAPSHOT", "dim_item", "a"),
        ("SOURCE_NOT_IN_SNAPSHOT", "dim_item", "b"),
        ("PII_REFERENCED", "dim_item", "c"),   # PII theo Phase1_Snapshot
        ("PII_REFERENCED", "dim_item", "d"),   # PII theo Confirmed_Meanings_File
    }
    # Không truyền Confirmed_Meanings_File thì chỉ còn PII theo snapshot.
    assert ("PII_REFERENCED", "dim_item", "d") not in _codes(validate_offline(_mapping(cols), RAW_SNAPSHOT))


def test_dropped_mismatch():
    dropped = list(_dropped())
    removed = dropped.pop(0)
    dropped.append(DroppedAttribute("dim_x", "extra_attr", "LOẠI", "E-9"))
    dropped[0] = dataclasses.replace(dropped[0], evidence="  ")
    dropped.append(dropped[1])
    got = _codes(validate_offline(_mapping(dropped=dropped), RAW_SNAPSHOT))
    assert got == {
        ("DROPPED_MISMATCH", removed.plan_table, removed.attribute),
        ("DROPPED_MISMATCH", "dim_x", "extra_attr"),
        ("DROPPED_MISMATCH", dropped[0].plan_table, dropped[0].attribute),
        ("DROPPED_MISMATCH", dropped[1].plan_table, dropped[1].attribute),
    }
    assert len(EXPECTED_DROPPED) == 12


def test_fact_grain_date():
    cols = list(_entries())
    # fact_orders: bỏ cờ → 0 cột; summary: thêm cờ; fact_trades: cờ trên cột không phải DATE_KEY.
    cols[4] = dataclasses.replace(cols[4], fact_grain_date=False)
    cols[6] = dataclasses.replace(cols[6], fact_grain_date=True)
    cols.append(MappingEntry("fact_trades", "exec_time_key", "DERIVED_COLUMN", derivation="TIME_KEY",
                             inputs=(SourceInput("src_event", "event_day"),), fact_grain_date=True))
    got = _codes(validate_offline(_mapping(cols), RAW_SNAPSHOT))
    assert got == {
        ("FACT_GRAIN_DATE", "fact_orders", None),
        ("FACT_GRAIN_DATE", "fact_daily_trading_summary", None),
        ("FACT_GRAIN_DATE", "fact_trades", None),
    }


def test_catalog_checks():
    types = {
        ("dim_item", "item_key"): "bigint",
        ("dim_item", "item_code"): "character varying(10)",   # hẹp hơn nguồn
        ("dim_day", "full_date"): "date",
        ("fact_orders", "trade_date_key"): "integer",
        ("fact_orders", "item_key"): "bigint",
        ("fact_daily_trading_summary", "order_count"): "bigint",
        ("dim_item", "extra_col"): "text",
    }
    cols = list(_entries())
    cols[5] = dataclasses.replace(cols[5], lookup=Lookup("dim_item", "no_such"))
    cols[6] = dataclasses.replace(cols[6], inputs=(DwhInput("fact_orders", "ghost"),))
    got = _codes(check_against_catalog(_mapping(cols), _catalog(types), RAW_SNAPSHOT))
    assert got == {
        ("TYPE_MISMATCH", "dim_item", "item_code"),
        ("MAPPING_NOT_IN_CATALOG", "dim_item", "item_label"),
        ("COLUMN_NOT_IN_MAPPING", "dim_item", "extra_col"),
        ("DWH_INPUT_UNKNOWN", "fact_orders", "item_key"),
        ("DWH_INPUT_UNKNOWN", "fact_daily_trading_summary", "order_count"),
    }


def test_type_mismatch_precision_and_missing_type_sql():
    cols = list(_entries()) + [
        MappingEntry("dim_item", "kind", "SOURCE_COLUMN", source=SourceRef("src_item", "no_type")),
    ]
    types = {
        ("dim_item", "item_key"): "bigint",
        ("dim_item", "item_code"): "character varying(20)",
        ("dim_item", "item_label"): "character varying(500)",
        ("dim_item", "kind"): "text",
        ("dim_day", "full_date"): "date",
        ("fact_orders", "trade_date_key"): "integer",
        ("fact_orders", "item_key"): "bigint",
        ("fact_daily_trading_summary", "order_count"): "bigint",
    }
    got = _codes(check_against_catalog(_mapping(cols), _catalog(types), RAW_SNAPSHOT))
    assert got == {("TYPE_MISMATCH", "dim_item", "kind")}


@pytest.mark.parametrize(
    ("dwh_type", "mismatch"),
    [
        ("character varying(20)", False),   # bằng nguồn
        ("character varying(100)", False),  # nới rộng (PA-UC-14)
        ("character varying(19)", True),    # hẹp hơn nguồn
        ("text", True),                     # khác loại kiểu
        ("character(20)", True),            # không phải character varying
    ],
)
def test_type_mismatch_allows_only_varchar_widening(dwh_type: str, mismatch: bool):
    types = {
        ("dim_item", "item_key"): "bigint",
        ("dim_item", "item_code"): dwh_type,
        ("dim_item", "item_label"): "character varying(500)",
        ("dim_day", "full_date"): "date",
        ("fact_orders", "trade_date_key"): "integer",
        ("fact_orders", "item_key"): "bigint",
        ("fact_daily_trading_summary", "order_count"): "bigint",
    }
    got = _codes(check_against_catalog(_mapping(), _catalog(types), RAW_SNAPSHOT))
    assert got == ({("TYPE_MISMATCH", "dim_item", "item_code")} if mismatch else set())


def test_non_dwh_tables_ignored_by_catalog_check():
    cat = _catalog()
    assert all(f.dwh_table != "etl_job_log" for f in check_against_catalog(_mapping(), cat, RAW_SNAPSHOT))


@pytest.mark.parametrize(
    ("mutate", "path"),
    [
        (lambda d: d.update(format="x"), "$.format"),
        (lambda d: d.update(extra=1), "$"),
        (lambda d: d["columns"][0].update(bogus=1), "$.columns[0]"),
        (lambda d: d["columns"][3]["inputs"][0].update(dwh_table="t"), "$.columns[3].inputs[0]"),
        (lambda d: d["columns"][3]["inputs"][0].update(generated="OTHER"), "$.columns[3].inputs[0].generated"),
        (lambda d: d["columns"][4].update(fact_grain_date="yes"), "$.columns[4].fact_grain_date"),
        (lambda d: d["open_questions"][0].pop("text"), "$.open_questions[0]"),
        (lambda d: d.update(load_start_date="2026-1-1"), "$.load_start_date"),
    ],
)
def test_format_errors(mutate, path):
    doc = json.loads(render_mapping(_mapping()))
    mutate(doc)
    with pytest.raises(MappingFormatError) as exc:
        parse_mapping(json.dumps(doc, ensure_ascii=False))
    assert exc.value.json_path == path


def test_bom_and_bad_json():
    with pytest.raises(MappingFormatError):
        parse_mapping("\ufeff" + render_mapping(_mapping()))
    with pytest.raises(MappingFormatError) as exc:
        parse_mapping("{")
    assert exc.value.json_path == "$"


def test_split_questions():
    answered, pending = split_questions(_mapping())
    assert [q.code for q in answered] == ["Q-P2-01"]
    assert [q.code for q in pending] == ["Q-P2-05"]
