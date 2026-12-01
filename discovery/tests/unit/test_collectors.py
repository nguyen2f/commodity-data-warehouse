"""Unit test cho ``collectors`` với ``FakeSession`` (Req 4.1, 4.2, 4.5, 5.4, 5.7, 6.3).

Dữ liệu mẫu là giả lập, không phải số liệu khảo sát thật: schema ``sch_test``, relid, số dòng
và kích thước đều là số tùy ý. Tên Core_Tables (``orders``, ``accounts``...) đã có sẵn trong
mã nguồn ``collectors.CORE_TABLES``.
"""

from __future__ import annotations

import pytest

from dwh_discovery import collectors
from dwh_discovery.collectors import (
    QID_ATTRIBUTES,
    QID_COLUMNS,
    QID_COMMENTS,
    QID_CONSTRAINTS,
    QID_EXACT_COUNT,
    QID_INDEXES,
    QID_OTHER_SCHEMAS,
    QID_PARTITION_ROLLUP,
    QID_RELATIONS,
    QID_SEQUENCES,
    QID_TABLE_STATS,
    UNKNOWN_ESTIMATE_LABEL,
    RowCountPlan,
    apply_exact_counts,
    collect_core_tables,
    collect_inventory,
    estimated_rows_display,
    is_large_table,
    locate_missing,
    related_tables_found,
    split_core_tables,
    storage_per_row,
    sync_table_counts,
)
from dwh_discovery.errors import QueryTimeout
from tests.conftest import FakeSession

SCHEMA = "sch_test"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _rel(relid: int, name: str, relkind: str = "r", reltuples: int = 10, partkey=None) -> dict:
    return {
        "relid": relid, "schema_name": SCHEMA, "rel_name": name, "relkind": relkind,
        "relispartition": False, "reltuples": reltuples, "partkey": partkey,
    }


def _stat(relid: int, name: str, reltuples: int = 10, *, has_stats: bool = True,
          total: int = 8192, heap: int = 4096, index: int = 4096) -> dict:
    return {
        "relid": relid, "rel_name": name, "reltuples": reltuples, "has_stats": has_stats,
        "n_live_tup": 7 if has_stats else None, "n_dead_tup": 1 if has_stats else None,
        "n_tup_ins": 11 if has_stats else None, "n_tup_upd": 2 if has_stats else None,
        "n_tup_del": 3 if has_stats else None,
        "last_vacuum": None, "last_autovacuum": "2020-01-02T03:04:05" if has_stats else None,
        "last_analyze": None, "last_autoanalyze": None,
        "total_bytes": total, "heap_bytes": heap, "index_bytes": index,
    }


def _base_responses() -> dict:
    """Inventory mẫu: Core_Tables (orders, accounts), bảng thường, view, Related_Table."""
    relations = [
        _rel(1, "orders", reltuples=50),
        _rel(2, "accounts", reltuples=-1),            # chưa ANALYZE
        _rel(3, "tbl_small", reltuples=20),
        _rel(4, "tbl_regular", reltuples=500_000),
        _rel(5, "tbl_unknown", reltuples=-1),
        _rel(6, "vw_sample", relkind="v", reltuples=-1),
        _rel(7, "pnl_position", reltuples=5),
    ]
    stats = [
        _stat(1, "orders", 50, total=40_960, heap=8_192, index=32_768),
        _stat(2, "accounts", -1, has_stats=False),
        _stat(3, "tbl_small", 20),
        _stat(4, "tbl_regular", 500_000),
        _stat(5, "tbl_unknown", -1, has_stats=False),
        _stat(7, "pnl_position", 5),
    ]
    constraints = [
        {"table_name": "orders", "conname": "orders_pk", "contype": "p",
         "definition": "PRIMARY KEY (orderid)", "columns": ["orderid"],
         "ref_schema": None, "ref_table": None, "ref_columns": []},
        {"table_name": "tbl_small", "conname": "tbl_small_uk", "contype": "u",
         "definition": "UNIQUE (code)", "columns": ["code"],
         "ref_schema": None, "ref_table": None, "ref_columns": []},
    ]
    return {QID_RELATIONS: relations, QID_TABLE_STATS: stats, QID_CONSTRAINTS: constraints}


def _by_name(inventory) -> dict:
    return {r.name: r for r in inventory}


# ---------------------------------------------------------------------------
# collect_inventory: Q01 + Q04 (+ Q05), Req 4.1, 5.7
# ---------------------------------------------------------------------------


def test_collect_inventory_maps_q01_q04_rows():
    s = FakeSession(_base_responses())
    inv = collect_inventory(s, SCHEMA)

    assert s.qids == [QID_RELATIONS, QID_TABLE_STATS, QID_CONSTRAINTS]  # không Q04P, không Q10
    assert s.calls_for(QID_RELATIONS)[0].params == {"schema": SCHEMA}
    assert [r.name for r in inv] == sorted(r.name for r in inv)
    by = _by_name(inv)

    orders = by["orders"]
    assert orders.kind == "table" and orders.schema == SCHEMA and orders.relid == 1
    assert orders.is_core and not orders.is_related
    assert orders.has_stats and orders.reltuples == 50 and orders.size_class == "SMALL"
    assert orders.has_pk is True
    # Core_Tables chờ Q10: EXACT nhưng chưa có số dòng.
    assert orders.row_count_method == "EXACT" and orders.row_count is None
    st = orders.stats
    assert (st.total_bytes, st.heap_bytes, st.index_bytes) == (40_960, 8_192, 32_768)
    assert (st.n_live_tup, st.n_dead_tup, st.n_tup_ins, st.n_tup_upd, st.n_tup_del) == (7, 1, 11, 2, 3)
    assert st.last_autovacuum is not None and st.last_autovacuum.year == 2020
    assert st.last_analyze is None and st.storage_per_row is None

    accounts = by["accounts"]
    assert accounts.is_core and not accounts.has_stats and accounts.size_class == "UNKNOWN"
    assert accounts.row_count_method == "EXACT"  # Core_Tables UNKNOWN vẫn count(*)
    assert accounts.has_pk is False

    assert by["tbl_small"].row_count_method == "EXACT" and by["tbl_small"].has_pk is False
    assert by["tbl_regular"].size_class == "REGULAR"
    assert by["tbl_regular"].row_count_method == "ESTIMATE"
    assert by["tbl_regular"].row_count == 500_000
    assert by["tbl_unknown"].row_count_method == "UNKNOWN" and by["tbl_unknown"].row_count is None

    view = by["vw_sample"]
    assert view.kind == "view" and view.row_count_method == "NOT_APPLICABLE"
    assert view.size_class is None and view.stats is None and view.has_pk is None

    # Q05 chỉ hỏi bảng r/p, không hỏi view.
    q05 = s.calls_for(QID_CONSTRAINTS)[0].params
    assert q05["schema"] == SCHEMA and "vw_sample" not in q05["tables"]
    assert set(q05["tables"]) == {"orders", "accounts", "tbl_small", "tbl_regular",
                                  "tbl_unknown", "pnl_position"}


def test_collect_inventory_without_pk_skips_q05():
    s = FakeSession(_base_responses())
    inv = collect_inventory(s, SCHEMA, with_pk=False)
    assert QID_CONSTRAINTS not in s.qids
    assert all(r.has_pk is None for r in inv)


def test_collect_inventory_partition_rollup():
    responses = {
        QID_RELATIONS: [_rel(10, "tbl_part", relkind="p", reltuples=-1, partkey="RANGE (txdate)"),
                        _rel(11, "tbl_part_p1", reltuples=30)],
        QID_TABLE_STATS: [_stat(10, "tbl_part", -1, has_stats=False, total=0, heap=0, index=0),
                          _stat(11, "tbl_part_p1", 30)],
        QID_PARTITION_ROLLUP: [{"parent_relid": 10, "n_partitions": 2, "est_rows": 150,
                                "total_bytes": 1000, "heap_bytes": 600, "index_bytes": 400}],
    }
    s = FakeSession(responses)
    inv = collect_inventory(s, SCHEMA, with_pk=False)

    assert s.calls_for(QID_PARTITION_ROLLUP)[0].params == {"relids": [10]}
    part = _by_name(inv)["tbl_part"]
    assert part.kind == "partitioned_table" and part.partkey == "RANGE (txdate)"
    assert part.reltuples == 150 and part.has_stats and part.size_class == "SMALL"
    assert (part.stats.total_bytes, part.stats.heap_bytes, part.stats.index_bytes) == (1000, 600, 400)
    assert part.row_count_method == "EXACT"  # bảng nhỏ ngoài Core_Tables


# ---------------------------------------------------------------------------
# Related_Tables (Req 4.5) và Core_Tables vắng mặt (Req 4.4, Q08)
# ---------------------------------------------------------------------------


def test_related_tables_present_and_absent():
    inv = collect_inventory(FakeSession(_base_responses()), SCHEMA)
    found = related_tables_found(inv)
    assert [(r.name, r.kind) for r in found] == [("pnl_position", "table")]
    assert all(r.is_related for r in found)

    responses = _base_responses()
    responses[QID_RELATIONS] = [r for r in responses[QID_RELATIONS] if r["rel_name"] != "pnl_position"]
    inv2 = collect_inventory(FakeSession(responses), SCHEMA)
    assert related_tables_found(inv2) == []


def test_split_core_tables_and_locate_missing():
    inv = collect_inventory(FakeSession(_base_responses()), SCHEMA)
    present, missing = split_core_tables(inv)
    assert present == ["orders", "accounts"]
    assert missing == [t for t in collectors.CORE_TABLES if t not in ("orders", "accounts")]

    def q08(qid, params, idents, fragments):
        if params["name"] == "members":
            return [{"schema_name": "sch_other", "rel_name": "members", "relkind": "r"}]
        return []

    s = FakeSession({QID_OTHER_SCHEMAS: q08})
    findings = locate_missing(s, SCHEMA, ["members", "commodity", "members"])
    assert [f.table for f in findings] == ["members", "commodity"]  # bỏ trùng
    assert findings[0].found_in == [("sch_other", "r")]
    assert findings[1].found_in == []
    assert all(c.params["schema"] == SCHEMA for c in s.calls)


# ---------------------------------------------------------------------------
# apply_exact_counts: Q10 (Req 5.4, 5.5, 5.7)
# ---------------------------------------------------------------------------


def _q10(counts: dict, timeouts: set = frozenset()):
    def responder(qid, params, idents, fragments):
        name = idents["table"]
        if name in timeouts:
            raise QueryTimeout(qid)
        return [{"n": counts[name]}]
    return responder


def test_q10_runs_only_for_planned_tables_never_for_view():
    responses = _base_responses()
    inv = collect_inventory(FakeSession(responses), SCHEMA)
    s = FakeSession({QID_EXACT_COUNT: _q10({"orders": 42, "accounts": 0, "tbl_small": 19,
                                            "pnl_position": 4})})
    apply_exact_counts(s, inv)

    counted = [c.idents["table"] for c in s.calls]
    assert sorted(counted) == ["accounts", "orders", "pnl_position", "tbl_small"]
    assert all(c.qid == QID_EXACT_COUNT and c.idents["schema"] == SCHEMA for c in s.calls)
    assert "vw_sample" not in counted and "tbl_regular" not in counted

    by = _by_name(inv)
    assert (by["orders"].row_count, by["orders"].row_count_method) == (42, "EXACT")
    assert by["tbl_small"].row_count == 19
    assert by["vw_sample"].row_count_method == "NOT_APPLICABLE" and by["vw_sample"].row_count is None
    assert by["tbl_regular"].row_count_method == "ESTIMATE"
    assert by["tbl_unknown"].row_count_method == "UNKNOWN"
    # Storage_Per_Row chỉ cho Core_Tables.
    assert by["orders"].stats.storage_per_row == pytest.approx(40_960 / 42)
    assert by["tbl_small"].stats.storage_per_row is None


def test_q10_rejects_plan_forcing_count_on_view():
    inv = collect_inventory(FakeSession(_base_responses()), SCHEMA)
    view = _by_name(inv)["vw_sample"]
    s = FakeSession({QID_EXACT_COUNT: _q10({})})
    with pytest.raises(ValueError):
        apply_exact_counts(s, [view], {view.relid: RowCountPlan("EXACT", True)})
    assert s.calls == []


def test_q10_timeout_marks_timeout_and_core_table_treated_as_large():
    responses = _base_responses()
    inv = collect_inventory(FakeSession(responses), SCHEMA)
    s = FakeSession({QID_EXACT_COUNT: _q10({"accounts": 3, "tbl_small": 19, "pnl_position": 4},
                                           timeouts={"orders", "tbl_small"})})
    apply_exact_counts(s, inv)
    by = _by_name(inv)

    assert by["orders"].row_count_method == "TIMEOUT" and by["orders"].row_count is None
    assert by["tbl_small"].row_count_method == "TIMEOUT"
    assert is_large_table(by["orders"])
    assert not is_large_table(by["tbl_small"])  # ngoài Core_Tables không bị coi là LARGE
    # Không có số đếm chính xác: Storage_Per_Row dùng ước lượng.
    assert by["orders"].stats.storage_per_row == pytest.approx(40_960 / 50)

    tables = collect_core_tables(FakeSession({}, strict=False), SCHEMA, ["orders", "accounts"],
                                 inventory=inv)
    assert tables["orders"].size_class == "LARGE"
    assert tables["orders"].row_count_method == "TIMEOUT"
    assert is_large_table(tables["orders"])
    assert tables["accounts"].size_class == "SMALL" and tables["accounts"].row_count == 3
    assert not is_large_table(tables["accounts"])


def test_sync_table_counts_after_exact_counts():
    inv = collect_inventory(FakeSession(_base_responses()), SCHEMA)
    tables = collect_core_tables(FakeSession({}, strict=False), SCHEMA, ["orders"], inventory=inv)
    assert tables["orders"].row_count is None and tables["orders"].row_count_method == "EXACT"
    apply_exact_counts(FakeSession({QID_EXACT_COUNT: _q10({"orders": 42, "accounts": 1,
                                                          "tbl_small": 2, "pnl_position": 3})}),
                       inv)
    sync_table_counts(tables, inv)
    assert (tables["orders"].row_count, tables["orders"].row_count_method) == (42, "EXACT")
    assert tables["orders"].size_class == "SMALL"


# ---------------------------------------------------------------------------
# storage_per_row với 0 dòng, UNKNOWN (chưa ANALYZE)
# ---------------------------------------------------------------------------


def test_storage_per_row_zero_rows():
    assert storage_per_row(4096, 0) == 4096.0
    assert storage_per_row(0, 0) == 0.0
    assert storage_per_row(4096, 4) == 1024.0

    inv = collect_inventory(FakeSession(_base_responses()), SCHEMA)
    apply_exact_counts(FakeSession({QID_EXACT_COUNT: _q10({"orders": 0, "accounts": 0,
                                                          "tbl_small": 0, "pnl_position": 0})}),
                       inv)
    orders = _by_name(inv)["orders"]
    assert orders.row_count == 0 and orders.row_count_method == "EXACT"
    assert orders.stats.storage_per_row == 40_960.0


def test_unknown_estimate_display():
    inv = collect_inventory(FakeSession(_base_responses()), SCHEMA)
    by = _by_name(inv)
    assert UNKNOWN_ESTIMATE_LABEL == "UNKNOWN (chưa ANALYZE)"
    assert estimated_rows_display(by["tbl_unknown"]) == UNKNOWN_ESTIMATE_LABEL
    assert estimated_rows_display(by["accounts"]) == UNKNOWN_ESTIMATE_LABEL  # không có thống kê
    assert estimated_rows_display(by["orders"]) == "50"
    assert estimated_rows_display(by["vw_sample"]) == "N/A"


def test_unknown_core_table_without_stats_row_uses_reltuples_minus_one():
    """reltuples = -1 nhưng có thống kê vẫn là UNKNOWN; tool không chạy ANALYZE."""
    responses = {
        QID_RELATIONS: [_rel(20, "tbl_fresh", reltuples=-1)],
        QID_TABLE_STATS: [_stat(20, "tbl_fresh", -1, has_stats=True)],
    }
    s = FakeSession(responses)
    inv = collect_inventory(s, SCHEMA, with_pk=False)
    rel = inv[0]
    assert rel.size_class == "UNKNOWN" and rel.row_count_method == "UNKNOWN"
    assert estimated_rows_display(rel) == UNKNOWN_ESTIMATE_LABEL
    apply_exact_counts(s, inv)
    assert QID_EXACT_COUNT not in s.qids
    assert not any("ANALYZE" in q.upper() for q in s.qids)


# ---------------------------------------------------------------------------
# collect_core_tables: Q02, Q02D, Q03, Q05, Q06, Q07 (Req 4.2, 4.3, 6.1–6.3)
# ---------------------------------------------------------------------------


def _core_responses() -> dict:
    columns = [
        # Cố ý đảo thứ tự để kiểm tra sắp theo ordinal_position.
        {"table_name": "orders", "column_name": "note", "ordinal_position": 4,
         "data_type": "text", "udt_name": "text", "character_maximum_length": None,
         "numeric_precision": None, "numeric_scale": None, "datetime_precision": None,
         "is_nullable": "YES", "column_default": None, "is_identity": "NO",
         "identity_generation": None},
        {"table_name": "orders", "column_name": "orderid", "ordinal_position": 1,
         "data_type": "character varying", "udt_name": "varchar", "character_maximum_length": 20,
         "numeric_precision": None, "numeric_scale": None, "datetime_precision": None,
         "is_nullable": "NO", "column_default": None, "is_identity": "NO",
         "identity_generation": None},
        {"table_name": "orders", "column_name": "autoid", "ordinal_position": 2,
         "data_type": "bigint", "udt_name": "int8", "character_maximum_length": None,
         "numeric_precision": 64, "numeric_scale": 0, "datetime_precision": None,
         "is_nullable": "NO", "column_default": "nextval('orders_autoid_seq'::regclass)",
         "is_identity": "NO", "identity_generation": None},
        {"table_name": "orders", "column_name": "seqno", "ordinal_position": 3,
         "data_type": "numeric", "udt_name": "numeric", "character_maximum_length": None,
         "numeric_precision": 20, "numeric_scale": 0, "datetime_precision": None,
         "is_nullable": "YES", "column_default": "nextval('sch_test.other_seq'::regclass)",
         "is_identity": "NO", "identity_generation": None},
        {"table_name": "accounts", "column_name": "acctno", "ordinal_position": 1,
         "data_type": "integer", "udt_name": "int4", "character_maximum_length": None,
         "numeric_precision": 32, "numeric_scale": 0, "datetime_precision": None,
         "is_nullable": "NO", "column_default": None, "is_identity": "YES",
         "identity_generation": "ALWAYS"},
        {"table_name": "accounts", "column_name": "memberid", "ordinal_position": 2,
         "data_type": "character varying", "udt_name": "varchar", "character_maximum_length": 10,
         "numeric_precision": None, "numeric_scale": None, "datetime_precision": None,
         "is_nullable": "YES", "column_default": None, "is_identity": "NO",
         "identity_generation": None},
    ]
    attributes = [
        {"table_name": "orders", "attnum": 2, "attname": "autoid", "type_sql": "bigint",
         "attnotnull": True, "attidentity": "", "attgenerated": "",
         "default_expr": "nextval('orders_autoid_seq'::regclass)"},
        {"table_name": "orders", "attnum": 1, "attname": "orderid",
         "type_sql": "character varying(20)", "attnotnull": True, "attidentity": "",
         "attgenerated": "", "default_expr": None},
        {"table_name": "accounts", "attnum": 1, "attname": "acctno", "type_sql": "integer",
         "attnotnull": True, "attidentity": "a", "attgenerated": "", "default_expr": None},
    ]
    comments = [
        {"table_name": "orders", "attnum": 0, "column_name": None, "description": "bảng lệnh"},
        {"table_name": "orders", "attnum": 1, "column_name": "orderid", "description": "mã lệnh"},
        {"table_name": "orders", "attnum": 2, "column_name": None, "description": "khóa tự tăng"},
    ]
    constraints = [
        {"table_name": "accounts", "conname": "accounts_fk_mem", "contype": "f",
         "definition": "FOREIGN KEY (memberid) REFERENCES sch_test.members(memberid)",
         "columns": "{memberid}", "ref_schema": SCHEMA, "ref_table": "members",
         "ref_columns": "{memberid}"},
        {"table_name": "accounts", "conname": "accounts_chk", "contype": "c",
         "definition": "CHECK (acctno > 0)", "columns": ["acctno"],
         "ref_schema": None, "ref_table": None, "ref_columns": []},
        {"table_name": "orders", "conname": "orders_pk", "contype": "p",
         "definition": "PRIMARY KEY (orderid)", "columns": ["orderid"],
         "ref_schema": None, "ref_table": None, "ref_columns": []},
        {"table_name": "accounts", "conname": "accounts_pk", "contype": "p",
         "definition": "PRIMARY KEY (acctno)", "columns": ["acctno"],
         "ref_schema": None, "ref_table": None, "ref_columns": []},
    ]
    indexes = [
        {"table_name": "orders", "index_name": "orders_pk", "indisunique": True,
         "indisprimary": True, "method": "btree",
         "definition": "CREATE UNIQUE INDEX orders_pk ON sch_test.orders USING btree (orderid)",
         "indnkeyatts": 1, "constraint_name": "orders_pk", "columns": ["orderid"]},
        {"table_name": "orders", "index_name": "orders_expr_idx", "indisunique": False,
         "indisprimary": False, "method": "btree",
         "definition": "CREATE INDEX orders_expr_idx ON sch_test.orders USING btree (lower(note), autoid)",
         "indnkeyatts": 2, "constraint_name": None, "columns": [None, "autoid"]},
    ]
    sequences = [
        {"table_name": "orders", "column_name": "autoid", "sequence_name": "orders_autoid_seq",
         "deptype": "a"},
        {"table_name": "accounts", "column_name": "acctno", "sequence_name": "accounts_acctno_seq",
         "deptype": "i"},
    ]
    return {QID_COLUMNS: columns, QID_ATTRIBUTES: attributes, QID_COMMENTS: comments,
            QID_CONSTRAINTS: constraints, QID_INDEXES: indexes, QID_SEQUENCES: sequences}


def test_collect_core_tables_maps_q02_to_q07():
    s = FakeSession(_core_responses())
    tables = collect_core_tables(s, SCHEMA, ["orders", "accounts", "orders"])

    # Mỗi query chạy đúng một lần cho cả danh sách (đã bỏ trùng).
    assert s.qids == [QID_COLUMNS, QID_ATTRIBUTES, QID_COMMENTS, QID_CONSTRAINTS, QID_INDEXES,
                      QID_SEQUENCES]
    assert all(c.params == {"schema": SCHEMA, "tables": ["orders", "accounts"]} for c in s.calls)
    assert list(tables) == ["orders", "accounts"]

    orders = tables["orders"]
    assert orders.schema == SCHEMA and orders.source_tag == "LIVE"
    assert orders.comment == "bảng lệnh"
    assert orders.size_class == "UNKNOWN" and orders.row_count_method == "UNKNOWN"  # không có inventory
    assert [c.name for c in orders.columns] == ["orderid", "autoid", "seqno", "note"]
    oid = orders.columns[0]
    assert (oid.data_type, oid.udt_name, oid.char_max_len) == ("character varying", "varchar", 20)
    assert oid.is_nullable is False and oid.is_pk and not oid.is_fk
    assert oid.comment == "mã lệnh"
    assert oid.is_pii is False and oid.source_tag == "LIVE" and oid.profile.method == "TIMEOUT"
    autoid = orders.columns[1]
    assert autoid.comment == "khóa tự tăng"  # comment ghép qua attnum khi column_name NULL
    assert (autoid.num_precision, autoid.num_scale) == (64, 0)
    assert orders.columns[3].is_nullable is True and orders.columns[3].comment is None

    assert [a.attnum for a in orders.attributes] == [1, 2]
    assert orders.attributes[0].type_sql == "character varying(20)"
    assert orders.attributes[1].default_expr == "nextval('orders_autoid_seq'::regclass)"

    assert [c.name for c in orders.constraints] == ["orders_pk"]
    assert [i.name for i in orders.indexes] == ["orders_expr_idx", "orders_pk"]
    expr_idx = orders.indexes[0]
    assert expr_idx.columns == [None, "autoid"] and expr_idx.n_key_columns == 2
    assert expr_idx.constraint_name is None and not expr_idx.is_unique
    assert orders.indexes[1].constraint_name == "orders_pk" and orders.indexes[1].is_primary

    accounts = tables["accounts"]
    assert accounts.comment is None
    # Thứ tự constraint: p, u, c, f.
    assert [c.type for c in accounts.constraints] == ["p", "c", "f"]
    fk = accounts.constraints[2]
    assert fk.columns == ["memberid"] and fk.ref_columns == ["memberid"]  # literal {..} được parse
    assert (fk.ref_schema, fk.ref_table) == (SCHEMA, "members")
    assert accounts.columns[1].is_fk and not accounts.columns[1].is_pk
    assert accounts.columns[0].is_identity and accounts.attributes[0].identity == "a"


def test_collect_core_tables_sequences_req_6_3():
    tables = collect_core_tables(FakeSession(_core_responses()), SCHEMA, ["orders", "accounts"])

    seqs = [(l.column, l.sequence_name, l.kind) for l in tables["orders"].sequences]
    # autoid: Q07 OWNED, default nextval trùng sequence nên không thêm DEFAULT_NEXTVAL.
    # seqno: chỉ có default nextval (sequence ngoài Q07).
    assert seqs == [("autoid", "orders_autoid_seq", "OWNED"),
                    ("seqno", "sch_test.other_seq", "DEFAULT_NEXTVAL")]

    acc = [(l.column, l.sequence_name, l.kind) for l in tables["accounts"].sequences]
    assert acc == [("acctno", "accounts_acctno_seq", "IDENTITY")]


def test_collect_core_tables_empty_present_runs_no_query():
    s = FakeSession({})
    assert collect_core_tables(s, SCHEMA, []) == {}
    assert s.calls == []
