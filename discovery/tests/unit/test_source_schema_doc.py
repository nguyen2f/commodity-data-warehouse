"""Unit test cho ``docgen.source_schema_doc`` (Req 13.2, 16.1–16.4). Dữ liệu tự đặt."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from dwh_discovery.ddl_builder import build_ddl
from dwh_discovery.docgen.markdown import MissingSourceTag
from dwh_discovery.docgen.source_schema_doc import render
from dwh_discovery.models import (
    AllcodeSnapshot,
    AttributeInfo,
    ColumnInfo,
    ColumnProfile,
    ConstraintInfo,
    DbSnapshot,
    DiscoveryModel,
    IndexInfo,
    MissingTableFinding,
    PgStatsInfo,
    TableInfo,
)

PII_SECRET_VALUE = "pii-value-should-never-render"


def _profile(min_value=None, max_value=None, mcv=None, observed=None) -> ColumnProfile:
    return ColumnProfile(
        total_rows=3, null_count=0, null_ratio=0.0, distinct_count=3, distinct_na=False,
        min_value=min_value, max_value=max_value, minmax_status="VALUE", method="FULL",
        pg_stats=PgStatsInfo(null_frac=0.0, n_distinct=3, n_distinct_abs=3, most_common_vals=mcv),
        observed_values=observed, observed_truncated=False,
    )


def _col(name, ordinal, data_type, *, is_pk=False, is_pii=False, nullable=True, default=None,
         comment=None, char_len=None, prec=None, scale=None, profile=None, tag="LIVE") -> ColumnInfo:
    return ColumnInfo(
        name=name, ordinal=ordinal, data_type=data_type, udt_name=None, char_max_len=char_len,
        num_precision=prec, num_scale=scale, is_nullable=nullable, default=default,
        is_identity=False, comment=comment, is_pk=is_pk, is_fk=False, is_pii=is_pii,
        pii_reason="token phone" if is_pii else None, value_class="PII" if is_pii else None,
        source_tag=tag, profile=profile or _profile(), meaning=None,
    )


def _table(name="orders", col_tag="LIVE") -> TableInfo:
    cols = [
        _col("price", 3, "numeric", prec=20, scale=4, comment="giá"),
        _col("orderid", 1, "character varying", is_pk=True, nullable=False, char_len=50),
        _col("phone", 2, "character varying", is_pii=True, char_len=20,
             profile=_profile(PII_SECRET_VALUE, PII_SECRET_VALUE, [PII_SECRET_VALUE], [PII_SECRET_VALUE]),
             tag=col_tag),
    ]
    attrs = [
        AttributeInfo(1, "orderid", "character varying(50)", True, "", "", None),
        AttributeInfo(2, "phone", "character varying(20)", False, "", "", None),
        AttributeInfo(3, "price", "numeric(20,4)", False, "", "", "0"),
    ]
    return TableInfo(
        schema="fcom", name=name, comment="bảng lệnh", source_tag="LIVE", size_class="SMALL",
        row_count=3, row_count_method="EXACT", columns=cols, attributes=attrs,
        constraints=[
            ConstraintInfo("chk_price", "c", ["price"], "CHECK (price >= 0::numeric)", None, None, []),
            ConstraintInfo(f"{name}_pkey", "p", ["orderid"], "PRIMARY KEY (orderid)", None, None, []),
        ],
        indexes=[
            IndexInfo(f"{name}_pkey", ["orderid"], 1, True, True, "btree",
                      f"CREATE UNIQUE INDEX {name}_pkey ON fcom.{name} USING btree (orderid)",
                      f"{name}_pkey"),
            IndexInfo("idx_price", ["price"], 1, False, False, "btree",
                      f"CREATE INDEX idx_price ON fcom.{name} USING btree (price)", None),
        ],
        sequences=[],
    )


def _model(tables: dict[str, TableInfo], *, with_ddl=True, missing=None) -> DiscoveryModel:
    snap = DbSnapshot(
        env_label="DEV", host="<host>", port=5432, dbname="ccp", source_schema="fcom", status="OK",
        server_version="16.6", discovered_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        is_superuser=True, session_settings={}, table_count=1, partition_child_count=0,
        baseline_diffs=[], relations=[], core_tables=tables, missing_core=missing or [],
        pk_baseline=[], candidate_keys={}, relationships=[],
        allcode=AllcodeSnapshot(None, [], [], [], None),
    )
    ddl = {k: build_ddl(t) for k, t in tables.items()} if with_ddl else {}
    return DiscoveryModel(
        snapshot=snap, ddl=ddl, watermarks=[], history_pairs=[], column_codes=[], business_map=[],
        needs_confirmation=[], risks=[], decision_impacts=[], regeneration=None,
    )


def test_section_has_table_info_columns_constraints_indexes_and_ddl():
    text = render(_model({"orders": _table()}))
    assert "## fcom.orders" in text
    assert "| Source_DB | CCP_DB |" in text
    assert "| Fact_Source_Tag | LIVE |" in text
    # Cột theo ordinal_position
    assert text.index("| 1 | orderid |") < text.index("| 2 | phone |") < text.index("| 3 | price |")
    assert "length=50" in text and "precision=20, scale=4" in text
    assert "| PK |" in text and "| PII |" in text
    # Constraint và index kèm định nghĩa
    assert "CHECK (price >= 0::numeric)" in text and "PRIMARY KEY (orderid)" in text
    assert "CREATE INDEX idx_price ON fcom.orders USING btree (price)" in text
    # DDL tái dựng
    assert "```sql\nCREATE TABLE fcom.orders (" in text
    assert "CREATE INDEX idx_price ON fcom.orders USING btree (price);" in text
    assert "COMMENT ON TABLE fcom.orders IS 'bảng lệnh';" in text


def test_pii_values_never_rendered():
    text = render(_model({"orders": _table()}))
    assert PII_SECRET_VALUE not in text


def test_core_table_order_and_determinism():
    tables = {"accounts": _table("accounts"), "orders": _table("orders")}
    a = render(_model(tables))
    assert a == render(_model(tables))
    assert a.index("## fcom.orders") < a.index("## fcom.accounts")


def test_missing_bundle_falls_back_to_build_ddl():
    with_bundle = render(_model({"orders": _table()}))
    without = render(_model({"orders": _table()}, with_ddl=False))
    assert with_bundle == without


def test_missing_core_listed():
    text = render(_model({"orders": _table()},
                         missing=[MissingTableFinding("commodity", [("other", "r")])]))
    assert "commodity" in text and "other (r)" in text


def test_missing_source_tag_raises():
    with pytest.raises(MissingSourceTag):
        render(_model({"orders": _table(col_tag=None)}))  # type: ignore[arg-type]
