"""Unit test cho serialize/deserialize JSON của ``dwh_discovery.models``."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from dwh_discovery import models as m


def _profile() -> m.ColumnProfile:
    return m.ColumnProfile(
        total_rows=3, null_count=0, null_ratio=0.0, distinct_count=3, distinct_na=False,
        min_value="a", max_value="c", minmax_status="VALUE", method="FULL",
        pg_stats=m.PgStatsInfo(null_frac=0.0, n_distinct=-1.0, n_distinct_abs=3.0,
                               most_common_vals=["a", None, "x,\"y\""]),
        observed_values=None, observed_truncated=False,
    )


def _table() -> m.TableInfo:
    col = m.ColumnInfo(
        name="col_a", ordinal=1, data_type="character varying", udt_name="varchar",
        char_max_len=20, num_precision=None, num_scale=None, is_nullable=False,
        default=None, is_identity=False, comment=None, is_pk=True, is_fk=False,
        is_pii=False, pii_reason=None, value_class=None, source_tag="LIVE",
        profile=_profile(), meaning=None,
    )
    attr = m.AttributeInfo(attnum=1, name="col_a", type_sql="character varying(20)",
                           not_null=True, identity="", generated="", default_expr=None)
    return m.TableInfo(
        schema="s", name="t1", comment=None, source_tag="LIVE", size_class="SMALL",
        row_count=3, row_count_method="EXACT", columns=[col], attributes=[attr],
        constraints=[], indexes=[], sequences=[],
    )


def _snapshot() -> m.DbSnapshot:
    when = datetime(2026, 1, 15, 8, 30, tzinfo=timezone(timedelta(hours=7)))
    return m.DbSnapshot(
        env_label="DEV", host="localhost", port=5432, dbname="db", source_schema="s",
        status="OK", server_version="16.0", discovered_at=when, is_superuser=False,
        session_settings={"transaction_read_only": "on"}, table_count=1,
        partition_child_count=0, baseline_diffs=[], relations=[],
        core_tables={"t1": _table()},
        missing_core=[m.MissingTableFinding(table="t2", found_in=[("other", "r")])],
        pk_baseline=[],
        candidate_keys={"t1": m.CandidateKeySearch(
            table="t1", candidate_columns=["col_a"], excluded_columns=[],
            checks=[m.KeyCheckResult(columns=("col_a",), total=3, distinct=3, null_rows=0,
                                     duplicate_ratio=0.0, is_candidate_key=True, timed_out=False)],
            candidate_keys=[], best_non_key=None,
        )},
        relationships=[],
        allcode=m.AllcodeSnapshot(location=("s", "codes"), columns=[], names=[], values=[], note=None),
    )


def test_snapshot_round_trip_and_schema_version() -> None:
    snap = _snapshot()
    assert snap.schema_version == m.SNAPSHOT_SCHEMA_VERSION == 2
    text = m.to_json(snap)
    data = json.loads(text)
    assert data["schema_version"] == 2
    assert data["discovered_at"] == "2026-01-15T08:30:00+07:00"
    restored = m.from_json(m.DbSnapshot, text)
    assert restored == snap
    assert m.to_json(restored) == text


def test_decimal_serialized_as_string() -> None:
    assert m.to_jsonable({"v": Decimal("1.50"), "s": {"b", "a"}}) == {"v": "1.50", "s": ["a", "b"]}


def test_password_and_user_never_serialized_or_shown() -> None:
    secret = "".join(["Zq", "9!", "unit", "-", "val"])
    login = "".join(["lo", "gin", "_x"])
    target = m.DbTarget(host="localhost", port=5432, dbname="db", user=login, password=secret)
    text = m.to_json(target)
    assert secret not in text and login not in text
    assert set(json.loads(text)) == {"host", "port", "dbname"}
    assert secret not in repr(target) and secret not in str(target)
    restored = m.from_json(m.DbTarget, text)
    assert restored.password == "" and restored.user == ""


def test_source_tag_only_live_or_inferred() -> None:
    assert m.from_jsonable(m.SourceTag, "LIVE") == "LIVE"
    with pytest.raises(ValueError):
        m.from_jsonable(m.SourceTag, "REPO")


def test_unknown_or_missing_keys_rejected() -> None:
    good = m.to_jsonable(m.Risk(code="MISSING_PK", table="t", column=None, evidence="e", impact="i"))
    with pytest.raises(ValueError):
        m.from_jsonable(m.Risk, {**good, "extra": 1})
    missing = dict(good)
    del missing["evidence"]
    with pytest.raises(ValueError):
        m.from_jsonable(m.Risk, missing)
