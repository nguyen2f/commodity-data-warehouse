"""Unit test cho ``dwh_discovery.baseline`` (Req 2.9, 2.10). Số liệu là giá trị bịa."""

from __future__ import annotations

from dwh_discovery.baseline import (
    compare,
    count_partition_children,
    count_tables,
    parse_pg_version,
)
from dwh_discovery.models import Baseline, RelationInfo


def _rel(name: str, kind: str, partition_of: str | None = None) -> RelationInfo:
    return RelationInfo(
        relid=abs(hash(name)) % 100000, schema="s", name=name, kind=kind,  # type: ignore[arg-type]
        partition_of=partition_of, partkey=None, reltuples=0, has_stats=True,
        row_count=None, row_count_method="ESTIMATE", size_class="SMALL", stats=None,
        has_pk=None, is_core=False, is_related=False,
    )


def _baseline(tables: int | None = None, version: str | None = None) -> Baseline:
    return Baseline(table_count=tables, pg_version=version, pk=None)


def test_count_tables_only_r_and_p_and_partition_children_separately():
    rels = [
        _rel("a", "table"),
        _rel("b", "partitioned_table"),
        _rel("b_p1", "table", partition_of="b"),
        _rel("b_p2", "table", partition_of="b"),
        _rel("v", "view"),
        _rel("m", "matview"),
        _rel("f", "foreign_table"),
    ]
    assert count_tables(rels) == 4
    assert count_partition_children(rels) == 2
    assert count_tables([]) == 0


def test_parse_pg_version():
    assert parse_pg_version("12.3 (Debian 12.3-1.pgdg100+1)") == "12.3"
    assert parse_pg_version("12.3") == "12.3"
    assert parse_pg_version("  9.4.7") == "9.4.7"
    assert parse_pg_version(parse_pg_version("13.21 (x)")) == "13.21"
    assert parse_pg_version("18devel") is None
    assert parse_pg_version("") is None
    assert parse_pg_version(None) is None


def test_compare_match():
    diffs = compare(123, "12.3 (Debian)", _baseline(123, "12.3"))
    assert [(d.metric, d.status) for d in diffs] == [("TABLE_COUNT", "MATCH"), ("PG_VERSION", "MATCH")]
    assert diffs[0].observed == "123" and diffs[0].baseline == "123"
    assert diffs[1].observed == "12.3" and diffs[1].baseline == "12.3"


def test_compare_diff_keeps_observed_and_baseline():
    diffs = compare(125, "12.4", _baseline(123, "12.3"), partition_child_count=2)
    assert [d.status for d in diffs] == ["DIFF", "DIFF"]
    assert (diffs[0].observed, diffs[0].baseline) == ("125", "123")
    assert "+2" in diffs[0].note and "partition" in diffs[0].note
    assert (diffs[1].observed, diffs[1].baseline) == ("12.4", "12.3")


def test_compare_baseline_not_set():
    diffs = compare(7, "12.3", _baseline(None, None))
    assert [d.status for d in diffs] == ["BASELINE_NOT_SET", "BASELINE_NOT_SET"]
    assert diffs[0].observed == "7" and diffs[0].baseline is None
    assert compare(7, "12.3", _baseline(7, "  "))[1].status == "BASELINE_NOT_SET"


def test_compare_unparseable_version_is_diff():
    d = compare(1, "18devel", _baseline(1, "18devel"))[1]
    assert d.status == "DIFF"
    assert d.observed == "18devel" and d.baseline == "18devel"
    assert compare(1, None, _baseline(1, "12.3"))[1].status == "DIFF"
