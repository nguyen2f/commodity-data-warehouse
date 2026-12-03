"""Unit test cho builder/executor của Loader với connection giả (task 9.3).

Requirements: 10.1, 10.2, 11.3, 13.3, 14.2, 14.3, 15.4.

- ``upsert_scd1``/``upsert_fact`` sinh ``ON CONFLICT (<khóa>) DO UPDATE`` với khóa đúng unique
  constraint ``uq_*`` của Migration_Set Phase 2 (đọc trực tiếp từ ``warehouse/migrations``), đặt
  ``dwh_updated_at``/``dwh_job_id`` và chỉ cập nhật khi giá trị khác (``IS DISTINCT FROM``).
- ``apply_scd2`` đóng phiên bản hiện hành trước khi mở phiên bản mới.
- ``rebuild_summary`` chỉ ``DELETE`` các tổ hợp bị ảnh hưởng rồi chèn lại.
- Không câu lệnh nào là ``TRUNCATE``/``DROP`` bảng đích (Staging_Table chỉ ``ON COMMIT DROP``).
- ``finish_job`` che Secret trong ``error_message``; ``update_watermark`` từ chối khi Job_Run không
  còn ``RUNNING``; ``log_dq`` gắn ``job_id``.
- Mọi bảng ghi kèm schema (``dwh``/``etl``/``pg_temp``); giá trị chỉ đi qua bind param; executor
  không commit/rollback.

Chạy hoàn toàn offline: ``FakeConnection`` thay connection psycopg2, không DB, không Docker. Secret
và chuỗi kết nối giả được ghép lúc chạy, không chứa host/IP/user thật.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator, Mapping
from datetime import datetime
from typing import Any
from urllib.parse import quote

import pytest
from psycopg2 import sql

from etl_pipeline.load.bookkeeping import (
    MASK,
    STATUS_FAILED,
    STATUS_RUNNING,
    STATUS_SUCCEEDED,
    build_finish_job,
    build_job_status,
    build_log_dq,
    build_start_job,
    build_update_change_watermark,
    build_update_watermark,
    finish_job,
    log_dq,
    mask_error,
    save_change_watermark,
    start_job,
    update_change_watermark,
    update_watermark,
)
from etl_pipeline.load.common import (
    AUDIT_COLUMNS,
    DWH_SCHEMA,
    ETL_SCHEMA,
    FACT_KEYS,
    SCD1_KEYS,
    STAGING_SCHEMA,
    SUMMARY_KEY,
    SUMMARY_TABLE,
    SURROGATE_KEYS,
    Statement,
    sql_text,
)
from etl_pipeline.load.scd2_load import (
    MemberChange,
    Scd2Counts,
    apply_scd2,
    build_close_version,
    build_open_version,
    build_read_versions,
    build_refresh_current,
    plan_scd2,
)
from etl_pipeline.load.staging import (
    build_create_staging,
    build_insert_staging,
    copy_into_staging,
    create_staging,
)
from etl_pipeline.load.summary import (
    build_affected_keys,
    build_delete_orphan_summary,
    build_delete_summary,
    build_insert_summary,
    collect_affected_keys,
    delete_orphan_summary,
    rebuild_summary,
)
from etl_pipeline.load.upsert import (
    build_upsert_fact,
    build_upsert_scd1,
    upsert_fact,
    upsert_scd1,
)
from etl_pipeline.models import ChangeWatermark, DqEvent, UpsertCounts
from etl_pipeline.paths import MIGRATIONS_DIR
from etl_pipeline.transform.scd2 import NEW_MEMBER, NEW_VERSION, NO_CHANGE, MemberVersion
from tests.conftest import FakeConnection, render_sql

JOB_ID = 424242
BUY_CODE = "zq_buy_code"
SELL_CODE = "zq_sell_code"
ALLOWED_SCHEMAS = {DWH_SCHEMA, ETL_SCHEMA, STAGING_SCHEMA}


# ---------------------------------------------------------------------------
# Schema Phase 2 đọc từ Migration_Set (nguồn sự thật cho khóa ON CONFLICT)
# ---------------------------------------------------------------------------

_BLOCK = re.compile(r"CREATE TABLE IF NOT EXISTS (\w+)\.(\w+) \((.*?)\n\);", re.S)
_CONSTRAINT = re.compile(r"CONSTRAINT \w+ (UNIQUE|PRIMARY KEY) \(([^)]+)\)")
_COLUMN = re.compile(r"^\s+(\w+)\s+\S")


def _load_migration_schema() -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        text = path.read_text(encoding="utf-8")
        for schema, table, body in _BLOCK.findall(text):
            cols = [
                m.group(1)
                for line in body.splitlines()
                if (m := _COLUMN.match(line)) and m.group(1) != "CONSTRAINT"
            ]
            uniques = {
                tuple(c.strip() for c in cols_txt.split(","))
                for kind, cols_txt in _CONSTRAINT.findall(body)
                if kind == "UNIQUE"
            }
            pks = {
                tuple(c.strip() for c in cols_txt.split(","))
                for kind, cols_txt in _CONSTRAINT.findall(body)
                if kind == "PRIMARY KEY"
            }
            out[table] = {"schema": schema, "columns": cols, "unique": uniques, "pk": pks}
    return out


SCHEMA = _load_migration_schema()


def _load_columns(table: str) -> list[str]:
    """Cột nạp được của bảng đích: mọi cột trừ Surrogate_Key và cột kiểm toán."""
    return [c for c in SCHEMA[table]["columns"] if c not in AUDIT_COLUMNS and c != SURROGATE_KEYS[table]]


# ---------------------------------------------------------------------------
# Kiểm tra chung trên câu lệnh
# ---------------------------------------------------------------------------

_QUALIFIED = re.compile(r'"([^"]+)"\."([^"]+)"')
_UNQUALIFIED_TABLE = re.compile(r'\b(?:FROM|INTO|UPDATE|JOIN|USING|TABLE)\s+"[^"]+"(?!\.)')
_NAMED_PH = re.compile(r"%\((\w+)\)s")


def _leaves(obj: sql.Composable) -> Iterator[sql.Composable]:
    if isinstance(obj, sql.Composed):
        for part in obj.seq:
            yield from _leaves(part)
    else:
        yield obj


def assert_safe_sql(text: str) -> None:
    """Không ``TRUNCATE``/``DROP`` (ngoài ``ON COMMIT DROP`` của bảng tạm); bảng luôn kèm schema."""
    assert not re.search(r"\bTRUNCATE\b", text, re.I), text
    assert not re.search(r"(?<!ON COMMIT )\bDROP\b", text, re.I), text
    assert not re.search(r"\bALTER\s+TABLE\b", text, re.I), text
    assert not _UNQUALIFIED_TABLE.search(text), text
    for schema, _name in _QUALIFIED.findall(text):
        assert schema in ALLOWED_SCHEMAS, text
    for m in re.finditer(r"\bDELETE\s+FROM\s+(\S+)", text, re.I):
        # Chỉ được xóa tổ hợp tổng hợp bị ảnh hưởng (Req 13.3, 15.4).
        assert m.group(1) == f'"{DWH_SCHEMA}"."{SUMMARY_TABLE}"', text
        assert re.search(r"\bWHERE\b", text[m.end():]), text


def assert_bound(stmt: Statement) -> str:
    """Giá trị chỉ qua bind param: không ``sql.Literal``, placeholder khớp params, không giá trị nào
    bị nối vào văn bản SQL. Trả văn bản SQL."""
    text = stmt.text
    assert text == render_sql(stmt.query)  # sql_text hiển thị không cần connection
    assert not any(isinstance(leaf, sql.Literal) for leaf in _leaves(stmt.query)), text
    assert_safe_sql(text)
    params = stmt.params
    if isinstance(params, Mapping):
        assert set(_NAMED_PH.findall(text)) == set(params), text
        values: list[Any] = list(params.values())
    elif params is None:
        assert "%(" not in text and "%s" not in text, text
        values = []
    else:  # danh sách phẳng cho placeholder vị trí
        assert text.count("%s") == len(params), text
        assert not _NAMED_PH.search(text), text
        values = list(params)
    flat: list[Any] = []
    for v in values:
        flat.extend(v if isinstance(v, list) else [v])
    for v in flat:
        if isinstance(v, str) and len(v) >= 3:
            assert v not in text, (v, text)
        elif isinstance(v, int) and not isinstance(v, bool) and abs(v) >= 100:
            assert str(v) not in text, (v, text)
        elif isinstance(v, datetime):
            assert str(v) not in text and v.isoformat() not in text, (v, text)
    return text


def assert_no_tx_control(conn: FakeConnection) -> None:
    """Executor không commit/rollback/đổi autocommit (ranh giới transaction thuộc Pipeline)."""
    kinds = {e[0] for e in conn.events}
    assert kinds <= {"execute"}, conn.events
    for text in conn.executed:
        assert_safe_sql(text)


def _ident(*parts: str) -> str:
    return ".".join(f'"{p}"' for p in parts)


# ---------------------------------------------------------------------------
# Khóa upsert khớp Migration_Set Phase 2
# ---------------------------------------------------------------------------


def test_migration_schema_parsed() -> None:
    for table in (*SCD1_KEYS, *FACT_KEYS, "dim_member", SUMMARY_TABLE, "etl_watermark", "etl_job_log"):
        assert table in SCHEMA, table
        assert SCHEMA[table]["columns"], table


@pytest.mark.parametrize("table", sorted({**SCD1_KEYS, **FACT_KEYS}))
def test_upsert_keys_match_phase2_unique_constraints(table: str) -> None:
    key = {**SCD1_KEYS, **FACT_KEYS}[table]
    assert SCHEMA[table]["schema"] == DWH_SCHEMA
    assert (key,) in SCHEMA[table]["unique"]
    assert (SURROGATE_KEYS[table],) in SCHEMA[table]["pk"]


def test_summary_and_watermark_keys_match_phase2_constraints() -> None:
    assert tuple(SUMMARY_KEY) in SCHEMA[SUMMARY_TABLE]["unique"]
    assert ("table_name",) in SCHEMA["etl_watermark"]["pk"]
    assert ("member_code", "effective_from") in SCHEMA["dim_member"]["unique"]


# ---------------------------------------------------------------------------
# Upsert SCD_Type_1 / Fact (Req 10.1, 10.2, 12.1, 12.3)
# ---------------------------------------------------------------------------


def _check_upsert_text(text: str, table: str, key: str, cols: list[str], *, dimension: bool) -> None:
    target = _ident(DWH_SCHEMA, table)
    stg = _ident(STAGING_SCHEMA, "stg_" + table)
    col_list = ", ".join(f'"{c}"' for c in cols)
    assert f"INSERT INTO {target} AS tgt ({col_list}, dwh_job_id) " in text
    assert f"SELECT {col_list}, %(job_id)s FROM {stg}" in text
    assert f'ON CONFLICT ("{key}") DO UPDATE SET ' in text
    assert text.count("ON CONFLICT") == 1
    set_part = text.split(" DO UPDATE SET ", 1)[1].split(" WHERE ROW(", 1)[0]
    others = [c for c in cols if c != key]
    expected_sets = [f'"{c}" = EXCLUDED."{c}"' for c in others]
    expected_sets += ["dwh_updated_at = now()", "dwh_job_id = EXCLUDED.dwh_job_id"]
    assert set_part.split(", ") == expected_sets
    old = ", ".join(f'tgt."{c}"' for c in others)
    new = ", ".join(f'EXCLUDED."{c}"' for c in others)
    assert f"WHERE ROW({old}) IS DISTINCT FROM ROW({new})" in text
    assert "RETURNING (tgt.xmax = 0) AS inserted" in text
    # Khóa không bao giờ bị ghi đè; Surrogate_Key và dwh_inserted_at không bị đụng.
    assert f'"{key}" = EXCLUDED' not in text
    assert SURROGATE_KEYS[table] not in text
    assert "dwh_inserted_at" not in text
    empty_key_filter = f'WHERE "{key}" IS NOT NULL AND "{key}" <> \'\''
    assert (empty_key_filter in text) is dimension


@pytest.mark.parametrize("table", sorted(SCD1_KEYS))
def test_build_upsert_scd1(table: str) -> None:
    key = SCD1_KEYS[table]
    cols = _load_columns(table)
    stmt = build_upsert_scd1(table, key, cols, JOB_ID)
    text = assert_bound(stmt)
    assert stmt.params == {"job_id": JOB_ID}
    _check_upsert_text(text, table, key, cols, dimension=True)


@pytest.mark.parametrize("table", sorted(FACT_KEYS))
def test_build_upsert_fact(table: str) -> None:
    key = FACT_KEYS[table]
    cols = _load_columns(table)
    stmt = build_upsert_fact(table, key, cols, JOB_ID)
    text = assert_bound(stmt)
    assert stmt.params == {"job_id": JOB_ID}
    _check_upsert_text(text, table, key, cols, dimension=False)


def test_upsert_key_only_columns_do_nothing() -> None:
    text = assert_bound(build_upsert_scd1("dim_account", "account_no", ["account_no"], JOB_ID))
    assert 'ON CONFLICT ("account_no") DO NOTHING' in text
    assert "DO UPDATE" not in text


@pytest.mark.parametrize(
    ("builder", "table", "key"),
    [
        (build_upsert_scd1, "dim_commodity", "commodity_name"),  # không phải khóa uq_*
        (build_upsert_scd1, "dim_member", "member_code"),  # SCD2, không upsert SCD1
        (build_upsert_scd1, "fact_orders", "order_id"),  # Fact qua builder Dimension
        (build_upsert_fact, "fact_trades", "order_id"),
        (build_upsert_fact, "dim_account", "account_no"),
        (build_upsert_fact, SUMMARY_TABLE, "summary_date_key"),
    ],
)
def test_upsert_rejects_wrong_table_or_key(builder: Any, table: str, key: str) -> None:
    with pytest.raises(ValueError):
        builder(table, key, [key, "x_col"], JOB_ID)


@pytest.mark.parametrize("bad", [*AUDIT_COLUMNS, "order_key"])
def test_upsert_rejects_managed_columns(bad: str) -> None:
    with pytest.raises(ValueError):
        build_upsert_fact("fact_orders", "order_id", ["order_id", bad], JOB_ID)


@pytest.mark.parametrize("bad_job", [0, -1, True, "1", None])
def test_upsert_rejects_bad_job_id(bad_job: Any) -> None:
    with pytest.raises(ValueError):
        build_upsert_scd1("dim_account", "account_no", ["account_no", "account_name"], bad_job)


def test_upsert_rejects_bad_identifier_and_missing_key() -> None:
    with pytest.raises(ValueError):
        build_upsert_fact("fact_orders", "order_id", ["order_id", 'x"; DELETE FROM t; --'], JOB_ID)
    with pytest.raises(ValueError):
        build_upsert_fact("fact_orders", "order_id", ["order_status"], JOB_ID)


def test_upsert_executors_return_counts_without_commit() -> None:
    conn = FakeConnection({"WITH up AS": [(3, 2)]})
    counts = upsert_scd1(conn, "dim_contract", "contract_code", _load_columns("dim_contract"), JOB_ID)
    assert counts == UpsertCounts(inserted=3, updated=2)
    counts = upsert_fact(conn, "fact_trades", "trade_id", _load_columns("fact_trades"), JOB_ID)
    assert counts == UpsertCounts(inserted=3, updated=2)
    assert len(conn.executed) == 2
    assert [p for _s, p in conn.executed_with_params] == [{"job_id": JOB_ID}, {"job_id": JOB_ID}]
    assert 'ON CONFLICT ("contract_code") DO UPDATE' in conn.executed[0]
    assert 'ON CONFLICT ("trade_id") DO UPDATE' in conn.executed[1]
    assert_no_tx_control(conn)


def test_upsert_executor_empty_result_is_zero() -> None:
    conn = FakeConnection()
    assert upsert_fact(conn, "fact_orders", "order_id", _load_columns("fact_orders"), JOB_ID) == UpsertCounts(0, 0)
    assert_no_tx_control(conn)


# ---------------------------------------------------------------------------
# Staging_Table
# ---------------------------------------------------------------------------


def test_staging_builders_and_executors() -> None:
    cols = ["account_no", "account_name"]
    create = build_create_staging("dim_account", cols)
    text = assert_bound(create)
    assert text == (
        'CREATE TEMP TABLE "pg_temp"."stg_dim_account" ON COMMIT DROP AS SELECT "account_no", '
        '"account_name" FROM "dwh"."dim_account" WITH NO DATA'
    )
    ins = build_insert_staging("stg_dim_account", cols, 2)
    assert ins.text == 'INSERT INTO "pg_temp"."stg_dim_account" ("account_no", "account_name") VALUES (%s, %s), (%s, %s)'
    assert_safe_sql(ins.text)

    conn = FakeConnection()
    assert create_staging(conn, "dim_account", cols) == "stg_dim_account"
    rows = [{"account_no": f"zz_acct_{i}", "account_name": f"zz_name_{i}"} for i in range(3)]
    assert copy_into_staging(conn, "stg_dim_account", rows, cols, page_size=2) == 3
    executed = conn.executed_with_params
    assert len(executed) == 3
    assert executed[1][1] == ["zz_acct_0", "zz_name_0", "zz_acct_1", "zz_name_1"]
    assert executed[2][1] == ["zz_acct_2", "zz_name_2"]
    for text, params in executed[1:]:
        assert text.count("%s") == len(params)
        assert not any(v in text for v in params)
    assert_no_tx_control(conn)


def test_staging_rejects_audit_columns() -> None:
    with pytest.raises(ValueError):
        build_create_staging("dim_account", ["account_no", "dwh_job_id"])


# ---------------------------------------------------------------------------
# SCD_Type_2 dim_member (Req 11.2, 11.3, 11.4)
# ---------------------------------------------------------------------------

T0 = datetime(2026, 1, 1, 8, 0, 0)
CREATED = datetime(2026, 1, 15, 9, 30, 0)
NOW = datetime(2026, 3, 1, 12, 0, 0)
CHANGED_AT = datetime(2026, 2, 20, 10, 0, 0)


def _member_row(code: str, name: str, company: str, status: str) -> dict[str, Any]:
    return {
        "member_code": code,
        "member_name": name,
        "company_name": company,
        "status_code": status,
        "source_created_at": CREATED,
        "source_last_change": CHANGED_AT,
    }


def _plan() -> list[MemberChange]:
    versions = {
        "zz_m_a": [MemberVersion(11, T0, None, ("zz_name_a", "zz_co_a", "1"))],
        "zz_m_c": [MemberVersion(12, T0, None, ("zz_name_c", "zz_co_c", "1"))],
    }
    rows = [
        _member_row("zz_m_a", "zz_name_a_new", "zz_co_a", "1"),  # đổi thuộc tính theo dõi
        _member_row("zz_m_b", "zz_name_b", "zz_co_b", "1"),  # mã mới
        _member_row("zz_m_c", "zz_name_c", "zz_co_c", "1"),  # không đổi
    ]
    return plan_scd2(rows, versions, NOW)


def _scd2_results(update_rows: list[Any]) -> Any:
    def results(text: str, params: Any) -> list[Any]:
        if text.startswith("UPDATE"):
            return update_rows
        if text.startswith("INSERT"):
            return [(900,)]
        return []

    return results


def test_plan_scd2_decisions() -> None:
    changes = _plan()
    assert [c.decision.action for c in changes] == [NEW_VERSION, NEW_MEMBER, NO_CHANGE]
    assert changes[0].decision.close_member_key == 11
    assert changes[0].decision.close_effective_to == NOW == changes[0].decision.new_effective_from
    assert changes[1].decision.new_effective_from == CREATED
    assert changes[2].current_member_key == 12


def test_apply_scd2_closes_before_opening() -> None:
    conn = FakeConnection(_scd2_results([(1,)]))
    counts = apply_scd2(conn, _plan(), JOB_ID)
    assert counts == Scd2Counts(new_members=1, new_versions=1, closed=1, unchanged=1, refreshed=1)

    executed = conn.executed_with_params
    assert len(executed) == 4
    member = _ident(DWH_SCHEMA, "dim_member")

    # 1) Đóng phiên bản hiện hành của zz_m_a
    close_text, close_params = executed[0]
    assert close_text.startswith(f"UPDATE {member} SET effective_to = %(effective_to)s, is_current = false")
    assert "dwh_updated_at = now(), dwh_job_id = %(job_id)s" in close_text
    assert "AND is_current" in close_text
    assert close_params == {
        "effective_to": NOW,
        "job_id": JOB_ID,
        "member_key": 11,
        "member_code": "zz_m_a",
    }
    # 2) Mở phiên bản mới của zz_m_a, liên tục từ thời điểm đóng
    open_text, open_params = executed[1]
    assert open_text.startswith(f"INSERT INTO {member} (")
    assert "%(effective_from)s, NULL, true, %(job_id)s) RETURNING member_key" in open_text
    assert open_params["effective_from"] == close_params["effective_to"]
    assert "zz_m_a" in open_params.values() and "zz_name_a_new" in open_params.values()
    # 3) Phiên bản đầu của mã mới, effective_from = ngày tạo nguồn
    first_text, first_params = executed[2]
    assert first_text.startswith(f"INSERT INTO {member} (")
    assert first_params["effective_from"] == CREATED
    assert "zz_m_b" in first_params.values()
    # 4) NO_CHANGE: chỉ ghi đè cột không theo dõi khi khác, không tạo phiên bản
    refresh_text, refresh_params = executed[3]
    assert refresh_text.startswith(f"UPDATE {member} SET ")
    assert "IS DISTINCT FROM" in refresh_text
    assert "effective_to" not in refresh_text and "is_current = false" not in refresh_text
    assert refresh_params["member_key"] == 12
    for tracked in ("member_name", "company_name", "status_code"):
        assert f'"{tracked}" =' not in refresh_text

    # Mọi câu đóng nằm trước câu mở cùng mã
    inserts = [i for i, (t, _p) in enumerate(executed) if t.startswith("INSERT")]
    closes = [i for i, (t, _p) in enumerate(executed) if "is_current = false" in t]
    assert closes == [0] and inserts == [1, 2]
    assert_no_tx_control(conn)


def test_apply_scd2_close_miss_raises_before_open() -> None:
    conn = FakeConnection(_scd2_results([]))  # câu đóng chạm 0 dòng
    with pytest.raises(RuntimeError):
        apply_scd2(conn, _plan()[:1], JOB_ID)
    assert len(conn.executed) == 1
    assert conn.executed[0].startswith("UPDATE")
    assert not any(t.startswith("INSERT") for t in conn.executed)
    assert_no_tx_control(conn)


def test_scd2_builders_bound_and_qualified() -> None:
    changes = _plan()
    stmts = [
        build_read_versions(),
        build_close_version(11, "zz_m_a", NOW, JOB_ID),
        build_open_version(changes[0], JOB_ID),
        build_open_version(changes[1], JOB_ID),
    ]
    refresh = build_refresh_current(changes[2], 12, JOB_ID)
    assert refresh is not None
    stmts.append(refresh)
    for stmt in stmts:
        assert_bound(stmt)
    assert '"dwh"."dim_member"' in stmts[0].text
    with pytest.raises(ValueError):
        build_open_version(changes[2], JOB_ID)  # NO_CHANGE không mở phiên bản
    with pytest.raises(ValueError):
        plan_scd2([{**_member_row("zz_m_x", "n", "c", "1"), "is_current": True}], {}, NOW)


# ---------------------------------------------------------------------------
# fact_daily_trading_summary (Req 13.3, 15.4)
# ---------------------------------------------------------------------------

AFFECTED = [(20260105, 3, 4), (20260106, 5, -1), (20260105, 3, 4)]


def test_build_delete_summary_only_affected() -> None:
    stmt = build_delete_summary(AFFECTED)
    text = assert_bound(stmt)
    summary = _ident(DWH_SCHEMA, SUMMARY_TABLE)
    assert f"DELETE FROM {summary} AS s USING affected WHERE " in text
    assert (
        's."summary_date_key" = affected.d AND s."contract_key" = affected.c AND s."member_key" = affected.m'
    ) in text
    assert stmt.params == {
        "date_keys": [20260105, 20260106],
        "contract_keys": [3, 5],
        "member_keys": [4, -1],
    }


def test_build_insert_summary_bound() -> None:
    stmt = build_insert_summary(AFFECTED, JOB_ID, buy_code=BUY_CODE, sell_code=SELL_CODE)
    text = assert_bound(stmt)
    assert f"INSERT INTO {_ident(DWH_SCHEMA, SUMMARY_TABLE)} " in text
    assert f"FROM {_ident(DWH_SCHEMA, 'fact_orders')} AS f" in text
    assert f"FROM {_ident(DWH_SCHEMA, 'fact_trades')} AS f" in text
    assert "side_code = %(buy_code)s" in text and "side_code = %(sell_code)s" in text
    assert stmt.params["buy_code"] == BUY_CODE and stmt.params["sell_code"] == SELL_CODE
    assert stmt.params["job_id"] == JOB_ID
    with pytest.raises(ValueError):
        build_insert_summary(AFFECTED, JOB_ID, buy_code=BUY_CODE, sell_code=BUY_CODE)


def test_rebuild_summary_deletes_then_inserts_without_commit() -> None:
    conn = FakeConnection({"INSERT INTO": [(1,), (1,)]})
    n = rebuild_summary(conn, AFFECTED, JOB_ID, buy_code=BUY_CODE, sell_code=SELL_CODE)
    assert n == 2
    executed = conn.executed
    assert len(executed) == 2
    assert " DELETE FROM " in executed[0] and "INSERT INTO" not in executed[0]
    assert " INSERT INTO " in executed[1] and "DELETE" not in executed[1]
    assert all("affected AS (SELECT DISTINCT" in t for t in executed)
    assert_no_tx_control(conn)


def test_rebuild_summary_no_keys_executes_nothing() -> None:
    conn = FakeConnection()
    assert rebuild_summary(conn, [], JOB_ID, buy_code=BUY_CODE, sell_code=SELL_CODE) == 0
    assert conn.events == []
    with pytest.raises(ValueError):
        rebuild_summary(conn, [(20260105, None, 4)], JOB_ID, buy_code=BUY_CODE, sell_code=SELL_CODE)
    assert conn.events == []


def test_build_delete_orphan_summary_only_rows_without_facts() -> None:
    """PA-UC-15: chỉ xóa dòng tổng hợp không còn dòng fact_orders và fact_trades nào."""
    stmt = build_delete_orphan_summary()
    text = assert_bound(stmt)
    summary = _ident(DWH_SCHEMA, SUMMARY_TABLE)
    assert text.startswith(f"DELETE FROM {summary} AS s WHERE NOT EXISTS (SELECT 1 FROM ")
    assert f"FROM {_ident(DWH_SCHEMA, 'fact_orders')} AS o WHERE " in text
    assert f"FROM {_ident(DWH_SCHEMA, 'fact_trades')} AS t WHERE " in text
    for alias in ("o", "t"):
        assert (
            f'{alias}."trade_date_key" = s."summary_date_key" AND {alias}."contract_key" = s."contract_key" '
            f'AND {alias}."member_key" = s."member_key"'
        ) in text
    assert ") AND NOT EXISTS (" in text
    assert stmt.params is None


def test_delete_orphan_summary_one_statement_without_commit() -> None:
    conn = FakeConnection()
    assert delete_orphan_summary(conn) >= 0
    assert len(conn.executed) == 1
    assert conn.executed[0].lstrip().startswith("DELETE FROM ") and "NOT EXISTS" in conn.executed[0]
    assert_no_tx_control(conn)


def test_collect_affected_keys_reads_staging_and_target() -> None:
    conn = FakeConnection({"SELECT": [(20260105, 3, 4), (20260105, None, 4), {"d": 20260106, "c": 5, "m": -1}]})
    keys = collect_affected_keys(conn, "fact_trades")
    assert keys == {(20260105, 3, 4), (20260106, 5, -1)}
    text = conn.executed[0]
    assert f"FROM {_ident(STAGING_SCHEMA, 'stg_fact_trades')} AS s " in text
    assert f"FROM {_ident(DWH_SCHEMA, 'fact_trades')} AS f JOIN" in text
    assert_bound(build_affected_keys("fact_orders"))
    assert_no_tx_control(conn)
    with pytest.raises(ValueError):
        build_affected_keys("fact_order_events")


# ---------------------------------------------------------------------------
# Sổ sách: etl_job_log, etl_watermark, data_quality_log (Req 14.1–14.6)
# ---------------------------------------------------------------------------


def _fake_secret() -> str:
    # Ghép lúc chạy; có ký tự cần URL-encode để kiểm tra cả dạng encoded.
    return "zz" + uuid.uuid4().hex[:10] + "@/#"


def test_start_job_inserts_running_and_returns_id() -> None:
    conn = FakeConnection({"INSERT INTO": [(77,)]})
    assert start_job(conn, "  etl_daily  ") == 77
    text, params = conn.executed_with_params[0]
    assert text.startswith(f"INSERT INTO {_ident(ETL_SCHEMA, 'etl_job_log')} (job_name, status, start_time)")
    assert "now()" in text and "RETURNING job_id" in text
    assert params == {"job_name": "etl_daily", "status": STATUS_RUNNING}
    assert_bound(build_start_job("etl_daily"))
    assert_no_tx_control(conn)


def test_finish_job_succeeded_sets_counts() -> None:
    conn = FakeConnection({"UPDATE": [(1,)]})
    finish_job(conn, JOB_ID, STATUS_SUCCEEDED, 120, 118)
    text, params = conn.executed_with_params[0]
    assert text.startswith(f"UPDATE {_ident(ETL_SCHEMA, 'etl_job_log')} SET status = %(status)s, end_time = ")
    assert "WHERE job_id = %(job_id)s AND status = %(running)s" in text
    assert params == {
        "status": STATUS_SUCCEEDED,
        "rows_extracted": 120,
        "rows_loaded": 118,
        "error_message": None,
        "job_id": JOB_ID,
        "running": STATUS_RUNNING,
    }
    assert_no_tx_control(conn)


def test_finish_job_failed_masks_secret_in_error_message() -> None:
    secret = _fake_secret()
    pw_key = "pass" + "word"
    uri = "postgresql" + "://zz_user:" + quote(secret, safe="") + "@db.example.invalid/zz"
    message = f"connect failed: {pw_key}={secret} sslmode=disable; {uri}; raw {secret}"
    conn = FakeConnection({"UPDATE": [(1,)]})
    finish_job(conn, JOB_ID, STATUS_FAILED, 5, 0, message, secrets=[secret])
    text, params = conn.executed_with_params[0]
    masked = params["error_message"]
    assert params["status"] == STATUS_FAILED
    assert secret not in masked and quote(secret, safe="") not in masked
    assert MASK in masked and "connect failed" in masked
    # Secret không bao giờ xuất hiện trong văn bản SQL hay sự kiện của connection.
    assert secret not in text and masked not in text
    assert not any(secret in repr(e) for e in conn.events)
    assert_bound(build_finish_job(JOB_ID, STATUS_FAILED, 5, 0, message, secrets=[secret]))
    assert_no_tx_control(conn)


def test_mask_error_without_secret_set_masks_dsn_and_uri_passwords() -> None:
    secret = _fake_secret().replace("@", "").replace("/", "").replace("#", "")
    pw_key = "pass" + "word"
    uri = "postgresql" + "://zz_user:" + secret + "@db.example.invalid:5432/zz"
    masked = mask_error(f"{pw_key}={secret} host=db.example.invalid; {uri}")
    assert masked is not None and secret not in masked
    assert f"{pw_key}={MASK}" in masked and f"zz_user:{MASK}@" in masked
    assert mask_error(None) is None


def test_finish_job_requires_exactly_one_running_row() -> None:
    conn = FakeConnection()  # rowcount 0: job không còn RUNNING
    with pytest.raises(RuntimeError):
        finish_job(conn, JOB_ID, STATUS_SUCCEEDED, 1, 1)
    assert_no_tx_control(conn)
    with pytest.raises(ValueError):
        build_finish_job(JOB_ID, STATUS_RUNNING, 1, 1)
    with pytest.raises(ValueError):
        build_finish_job(JOB_ID, STATUS_SUCCEEDED, -1, 1)


def test_update_watermark_upserts_when_running() -> None:
    conn = FakeConnection({"SELECT status": [(STATUS_RUNNING,)]})
    update_watermark(conn, "zz_tbl", "zz_wm_col", "2026-02-03 04:05:06", "TIMESTAMP", job_id=JOB_ID)
    executed = conn.executed_with_params
    assert len(executed) == 2
    assert executed[0] == (build_job_status(JOB_ID).text, {"job_id": JOB_ID})
    text, params = executed[1]
    assert text.startswith(f"INSERT INTO {_ident(ETL_SCHEMA, 'etl_watermark')} AS w ")
    assert "ON CONFLICT (table_name) DO UPDATE SET" in text
    assert params == {
        "table_name": "zz_tbl",
        "watermark_column": "zz_wm_col",
        "value": "2026-02-03 04:05:06",
        "wm_type": "TIMESTAMP",
    }
    assert_bound(build_update_watermark("zz_tbl", "zz_wm_col", "2026-02-03 04:05:06", "TIMESTAMP"))
    assert_no_tx_control(conn)


@pytest.mark.parametrize("status_rows", [[(STATUS_FAILED,)], [(STATUS_SUCCEEDED,)], []])
def test_update_watermark_guard_rejects_non_running_job(status_rows: list[Any]) -> None:
    conn = FakeConnection({"SELECT status": status_rows})
    with pytest.raises(RuntimeError):
        update_watermark(conn, "zz_tbl", "zz_wm_col", "2026-02-03", "DATE", job_id=JOB_ID)
    assert len(conn.executed) == 1
    assert not any("etl_watermark" in t for t in conn.executed)
    assert_no_tx_control(conn)


# ---------------------------------------------------------------------------
# etl_change_watermark (dwh-etl-update-capture, Req 5.1, 6.1, 6.4, 6.5)
# ---------------------------------------------------------------------------

CHANGE_TABLE = _ident(ETL_SCHEMA, "etl_change_watermark")


def test_change_watermark_table_parsed_from_migration_set() -> None:
    assert "etl_change_watermark" in SCHEMA
    entry = SCHEMA["etl_change_watermark"]
    assert entry["schema"] == ETL_SCHEMA
    assert entry["columns"] == [
        "table_name", "change_column", "last_change_value", "last_change_type", "updated_at"
    ]
    assert entry["pk"] == {("table_name",)}


def test_build_update_change_watermark_single_bound_upsert() -> None:
    stmt = build_update_change_watermark("zz_tbl", "zz_chg_col", "2026-02-03 04:05:06", "TIMESTAMP")
    text = assert_bound(stmt)
    assert text.count(";") == 0  # một câu
    assert text.startswith(f"INSERT INTO {CHANGE_TABLE} AS w ")
    assert "(table_name, change_column, last_change_value, last_change_type, updated_at)" in text
    assert "ON CONFLICT (table_name) DO UPDATE SET" in text
    for col in ("change_column", "last_change_value", "last_change_type"):
        assert f"{col} = EXCLUDED.{col}" in text
    assert stmt.params == {
        "table_name": "zz_tbl",
        "change_column": "zz_chg_col",
        "value": "2026-02-03 04:05:06",
        "change_type": "TIMESTAMP",
    }


@pytest.mark.parametrize(
    ("table", "column", "value", "kind"),
    [
        ("", "zz_chg_col", "1", "NUMERIC"),
        ("zz_tbl", "", "1", "NUMERIC"),
        ("zz_tbl", "zz_chg_col", "1", "TEXT"),
        ("zz_tbl", "zz_chg_col", None, "DATE"),
        ("z" * 129, "zz_chg_col", "1", "NUMERIC"),
    ],
)
def test_build_update_change_watermark_rejects_bad_input(table: str, column: str, value: Any, kind: str) -> None:
    with pytest.raises(ValueError):
        build_update_change_watermark(table, column, value, kind)


def test_update_change_watermark_upserts_when_running_without_commit() -> None:
    conn = FakeConnection({"SELECT status": [(STATUS_RUNNING,)]})
    update_change_watermark(conn, "zz_tbl", "zz_chg_col", "2026-02-03", "DATE", job_id=JOB_ID)
    executed = conn.executed_with_params
    assert len(executed) == 2
    assert executed[0] == (build_job_status(JOB_ID).text, {"job_id": JOB_ID})
    text, params = executed[1]
    assert text == build_update_change_watermark("zz_tbl", "zz_chg_col", "2026-02-03", "DATE").text
    assert params["value"] == "2026-02-03" and params["change_type"] == "DATE"
    assert_no_tx_control(conn)


@pytest.mark.parametrize("status_rows", [[(STATUS_FAILED,)], [(STATUS_SUCCEEDED,)], []])
def test_update_change_watermark_guard_rejects_non_running_job(status_rows: list[Any]) -> None:
    conn = FakeConnection({"SELECT status": status_rows})
    with pytest.raises(RuntimeError):
        update_change_watermark(conn, "zz_tbl", "zz_chg_col", "2026-02-03", "DATE", job_id=JOB_ID)
    assert len(conn.executed) == 1
    assert not any("etl_change_watermark" in t for t in conn.executed)
    assert_no_tx_control(conn)


def test_save_change_watermark_skips_none_and_null() -> None:
    conn = FakeConnection()
    assert save_change_watermark(conn, None) is False
    assert save_change_watermark(conn, ChangeWatermark("zz_tbl", "zz_chg_col", None, "TIMESTAMP")) is False
    assert conn.executed == []
    cw = ChangeWatermark("zz_tbl", "zz_chg_col", "2026-02-03 04:05:06", "TIMESTAMP")
    assert save_change_watermark(conn, cw) is True
    assert len(conn.executed) == 1 and conn.executed[0].startswith(f"INSERT INTO {CHANGE_TABLE}")
    assert_no_tx_control(conn)


def test_log_dq_pages_and_links_job_id() -> None:
    events = [
        DqEvent("ORPHAN_LOOKUP", "fact_orders", "zz_order_1", "không tìm thấy cha"),
        DqEvent("EMPTY_NATURAL_KEY", "dim_account", None, ""),
        DqEvent("DUPLICATE_SOURCE_KEY", "dim_commodity", "zz_ua_9", "dòng trùng bị bỏ"),
    ]
    conn = FakeConnection()
    assert log_dq(conn, JOB_ID, events, page_size=2) == 3
    executed = conn.executed_with_params
    assert len(executed) == 2
    table = _ident(ETL_SCHEMA, "data_quality_log")
    for text, params in executed:
        assert text.startswith(f"INSERT INTO {table} (job_id, table_name, record_key, rule_code, message) VALUES ")
        assert text.count("%s") == len(params)
        assert params[0::5] == [JOB_ID] * (len(params) // 5)
    assert executed[0][1][5:10] == [JOB_ID, "dim_account", None, "EMPTY_NATURAL_KEY", "EMPTY_NATURAL_KEY"]
    assert executed[1][1] == [JOB_ID, "dim_commodity", "zz_ua_9", "DUPLICATE_SOURCE_KEY", "dòng trùng bị bỏ"]
    assert_bound(build_log_dq(JOB_ID, events))
    assert_no_tx_control(conn)
    with pytest.raises(ValueError):
        build_log_dq(JOB_ID, [DqEvent("NOT_A_RULE", "fact_orders", "k", "m")])


# ---------------------------------------------------------------------------
# Toàn cục: không TRUNCATE/DROP bảng đích, mọi định danh có schema, chỉ bind param (Req 15.4)
# ---------------------------------------------------------------------------


def _all_builder_statements() -> list[Statement]:
    changes = _plan()
    stmts: list[Statement] = []
    for table, key in SCD1_KEYS.items():
        stmts.append(build_upsert_scd1(table, key, _load_columns(table), JOB_ID))
        stmts.append(build_create_staging(table, _load_columns(table)))
    for table, key in FACT_KEYS.items():
        stmts.append(build_upsert_fact(table, key, _load_columns(table), JOB_ID))
        stmts.append(build_create_staging(table, _load_columns(table)))
    stmts.append(build_create_staging("dim_member", _load_columns("dim_member")))
    stmts += [
        build_read_versions(),
        build_close_version(11, "zz_m_a", NOW, JOB_ID),
        build_open_version(changes[0], JOB_ID),
        build_open_version(changes[1], JOB_ID),
        build_delete_summary(AFFECTED),
        build_insert_summary(AFFECTED, JOB_ID, buy_code=BUY_CODE, sell_code=SELL_CODE),
        build_delete_orphan_summary(),
        build_affected_keys("fact_orders"),
        build_affected_keys("fact_trades"),
        build_start_job("etl_daily"),
        build_finish_job(JOB_ID, STATUS_FAILED, 1, 0, "boom"),
        build_job_status(JOB_ID),
        build_update_watermark("zz_tbl", "zz_wm_col", "987654", "NUMERIC"),
        build_update_change_watermark("zz_tbl", "zz_chg_col", "987655", "NUMERIC"),
        build_log_dq(JOB_ID, [DqEvent("ORPHAN_LOOKUP", "fact_trades", "zz_trade_1", "m")]),
    ]
    refresh = build_refresh_current(changes[2], 12, JOB_ID)
    assert refresh is not None
    stmts.append(refresh)
    return stmts


def test_all_builders_safe_qualified_and_bound() -> None:
    stmts = _all_builder_statements()
    assert len(stmts) >= 25
    for stmt in stmts:
        text = assert_bound(stmt)
        assert sql_text(stmt.query) == text
        # Mọi bảng đích ghi kèm schema hợp lệ
        assert _QUALIFIED.search(text), text
