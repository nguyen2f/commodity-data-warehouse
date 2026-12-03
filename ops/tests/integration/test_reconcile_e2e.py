"""Integration test đối soát end-to-end ``run_reconcile`` trên Throwaway_PG (task 5.10).

Một Throwaway_PG riêng của module (fixture ``throwaway_pg``, loopback, data dir trong thư mục tạm) đóng
cả hai vai:

- DWH: Migration_Set ``001``–``009`` áp dụng bằng ``apply_migrations`` của Phase 3; dữ liệu cố định được
  chèn vào ``dwh.*`` và ``etl.*`` bằng một kết nối ghi riêng của test.
- Nguồn tổng hợp: một schema có tên ghép lúc chạy, mỗi bảng Recon_Manifest một bảng nguồn tổng hợp
  (tên bảng/cột trung tính), cùng Extract_Plan (``TablePlan`` thật của Phase 3) và RowMappings tổng hợp
  khớp. Phiên nguồn mở bằng ``SourceSession`` thật (``open_readonly`` của Phase 1, ``sql_guard`` thật,
  ``application_name`` của Phase 5); DWH đọc qua ``dwh_read_only`` (``LocalDwhDeps`` trỏ Throwaway_PG).

Kịch bản: dữ liệu khớp → 7 bảng ``PASS``, internal check đạt, exit 0; xóa một dòng nguồn (khóa text
hoặc numeric) → ``SOURCE_DELETED`` sau kiểm mức khóa PA5-20, exit 0; xóa một dòng nguồn và đổi số đo
một dòng còn lại → ``FAIL`` ``MEASURE_MISMATCH``, exit 5; xóa dòng kèm khóa nguồn chưa nạp → ``FAIL``
``SOURCE_KEYS_MISSING_IN_DWH``; chèn Late_Row → ``DRIFT``; xóa dòng watermark → ``NOT_LOADED``; sửa
``order_count`` của một dòng summary → ``IC_SUMMARY_ORDERS`` không đạt; câu ``INSERT`` qua
``ReadOnlySession`` bị guard từ chối; băm file Phase 1–4 được bảo vệ trước/sau không đổi.

Mỗi kịch bản sửa dữ liệu bằng kết nối ghi và hoàn tác trong ``finally``. Source_Reconciliation_File chỉ
ghi trong ``tmp_path``. Không kết nối CCP_DB hay Persistent_DWH.

**Validates: Requirements 1.1, 1.2, 1.6, 9.4, 9.7, 9.8, 9.10, 9.13, 10.1, 10.2, 10.3, 10.4, 16.2**
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import secrets as _secrets
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from psycopg2 import sql

from dwh_ops.exit_codes import EXIT_OK, EXIT_RECON
from dwh_ops.paths import (
    ANALYTICS_DIR,
    DISCOVERY_DIR,
    ETL_DIR,
    MANIFEST_PATH,
    MIGRATIONS_DIR,
    RECON_MANIFEST_PATH,
    REPO_ROOT,
    VIEW_MANIFEST_PATH,
    WAREHOUSE_DIR,
)
from dwh_ops.recon_dwh import IC_MEMBER_CURRENT, IC_SUMMARY_ORDERS, IC_SUMMARY_TRADES
from dwh_ops.recon_manifest import REQUIRED_RECON_TABLES, load_recon_manifest
from dwh_ops.recon_source import SourceSession
from dwh_ops.reconcile import ReconcileDeps, run_reconcile

pytestmark = pytest.mark.embedded_pg

CACHE_DIRS = frozenset({"__pycache__", ".pytest_cache", ".hypothesis"})
LOAD_START = date(2026, 1, 1)
BASE_TS = datetime(2026, 3, 1, 12, 0, 0)
IN_SCOPE = date(2026, 3, 1)
BEFORE_LSD = date(2025, 12, 31)
NOW = datetime(2027, 3, 1, 6, 0, 0, tzinfo=timezone.utc)
JOB_ID = 1

KEY_VARCHAR = "character varying(20)"
KEY_NUMERIC = "numeric"
WM_TYPE = "timestamp without time zone"
GRAIN_TYPE = "date"
MEASURE_TYPE = "numeric"


# ---------------------------------------------------------------------------
# Dữ liệu tổng hợp cố định (chuỗi ghép lúc chạy)
# ---------------------------------------------------------------------------


def _s(prefix: str, n: int) -> str:
    return f"{prefix}{n}"


@dataclass
class SrcRow:
    key: Any
    hour: int  # watermark = BASE_TS + hour giờ
    grain: date | None = None
    measures: tuple[Decimal | None, ...] = ()


@dataclass
class SynTable:
    dwh_table: str
    kind: str
    key_type: str
    has_grain: bool
    measures: tuple[str, ...]
    rows: list[SrcRow]
    logical: str = ""
    physical: str = ""
    key_col: str = "kc"
    wm_col: str = "wc"
    grain_col: str = "gc"
    measure_cols: tuple[str, ...] = field(default_factory=tuple)

    @property
    def max_wm(self) -> datetime:
        return BASE_TS + timedelta(hours=max(r.hour for r in self.rows))


def _d(text: str) -> Decimal:
    return Decimal(text)


def _syn_tables() -> dict[str, SynTable]:
    """Bảng nguồn tổng hợp của 7 bảng Recon_Manifest.

    Documented_Exclusion có mặt: khóa trùng (``dim_contract``), khóa rỗng/null (``dim_contract``,
    ``dim_member``, ``fact_orders``, ``fact_order_events``), dòng trước Load_Start_Date
    (``fact_orders``); Fact_Grain_Date null vẫn thuộc L1 (``fact_order_events``).
    """
    com, ctr, mbr, acc, ordr, trd = "syncom", "synctr", "synmbr", "synacc", "synord", "syntrd"
    tables = [
        SynTable("dim_commodity", "DIM", KEY_VARCHAR, False, (), [SrcRow(_s(com, i), i) for i in (1, 2, 3)]),
        SynTable(
            "dim_contract",
            "DIM",
            KEY_VARCHAR,
            False,
            (),
            [SrcRow(_s(ctr, 1), 1), SrcRow(_s(ctr, 2), 2), SrcRow(_s(ctr, 3), 3), SrcRow(_s(ctr, 2), 4), SrcRow("", 5)],
        ),
        SynTable(
            "dim_member",
            "DIM_SCD2",
            KEY_VARCHAR,
            False,
            (),
            [SrcRow(_s(mbr, 1), 1), SrcRow(_s(mbr, 2), 2), SrcRow(_s(mbr, 3), 3), SrcRow(None, 4)],
        ),
        SynTable("dim_account", "DIM", KEY_VARCHAR, False, (), [SrcRow(_s(acc, i), i) for i in (1, 2, 3, 4)]),
        SynTable(
            "fact_orders",
            "FACT",
            KEY_VARCHAR,
            True,
            ("order_qty", "exec_qty", "cancel_qty"),
            [
                SrcRow(_s(ordr, 1), 1, IN_SCOPE, (_d("10.4"), _d("5"), _d("0"))),  # 10.4 làm tròn về scale 0
                SrcRow(_s(ordr, 2), 2, IN_SCOPE, (_d("8"), None, _d("8"))),
                SrcRow(_s(ordr, 3), 3, IN_SCOPE + timedelta(days=1), (_d("6"), _d("6"), None)),
                SrcRow(_s(ordr, 4), 4, IN_SCOPE, (_d("4.6"), _d("1"), _d("3"))),  # 4.6 → 5
                SrcRow(_s(ordr, 5), 5, BEFORE_LSD, (_d("99"), _d("99"), _d("99"))),  # trước Load_Start_Date
                SrcRow("", 6, IN_SCOPE, (_d("77"), _d("77"), _d("77"))),  # khóa rỗng
            ],
        ),
        SynTable(
            "fact_order_events",
            "FACT",
            KEY_NUMERIC,
            True,
            ("order_qty", "exec_qty"),
            [
                SrcRow(Decimal(101), 1, IN_SCOPE, (_d("1.2500"), _d("0.5000"))),
                SrcRow(Decimal(102), 2, None, (_d("2.0000"), None)),  # Fact_Grain_Date null vẫn thuộc L1
                SrcRow(Decimal(103), 3, IN_SCOPE, (_d("3.1234"), _d("3.1234"))),
                SrcRow(None, 4, IN_SCOPE, (_d("50"), _d("50"))),  # khóa null
            ],
        ),
        SynTable(
            "fact_trades",
            "FACT",
            KEY_VARCHAR,
            True,
            ("match_qty",),
            [
                SrcRow(_s(trd, 1), 1, IN_SCOPE, (_d("2"),)),
                SrcRow(_s(trd, 2), 2, IN_SCOPE, (None,)),
                SrcRow(_s(trd, 3), 3, IN_SCOPE, (_d("5"),)),
            ],
        ),
    ]
    out: dict[str, SynTable] = {}
    for t in tables:
        t.logical = "lg_" + _secrets.token_hex(4)
        t.physical = "tb_" + _secrets.token_hex(4)
        t.measure_cols = tuple(f"mc{i}" for i in range(1, len(t.measures) + 1))
        out[t.dwh_table] = t
    return out


def _in_dwh(t: SynTable) -> list[SrcRow]:
    """Dòng nguồn mà ETL đã nạp: thuộc L1, khóa khác null/rỗng, khóa trùng giữ dòng đầu."""
    seen: set[Any] = set()
    out: list[SrcRow] = []
    for r in t.rows:
        if t.has_grain and r.grain is not None and r.grain < LOAD_START:
            continue
        if r.key is None or r.key == "":
            continue
        if r.key in seen:
            continue
        seen.add(r.key)
        out.append(r)
    return out


def _round0(v: Decimal | None) -> Decimal | None:
    return None if v is None else v.quantize(Decimal(1))


# ---------------------------------------------------------------------------
# Extract_Plan / RowMappings tổng hợp và Reused đã thay hàm dựng plan
# ---------------------------------------------------------------------------


def _plan_and_mappings(reused: Any, schema: str, tables: dict[str, SynTable]) -> tuple[Any, Any]:
    ep = reused.extract_plan
    plans: list[Any] = []
    targets: dict[str, Any] = {}
    for t in tables.values():
        cols = [ep.SourceColumnPlan(name=t.key_col, type_sql=t.key_type), ep.SourceColumnPlan(name=t.wm_col, type_sql=WM_TYPE)]
        if t.has_grain:
            cols.append(ep.SourceColumnPlan(name=t.grain_col, type_sql=GRAIN_TYPE))
        cols.extend(ep.SourceColumnPlan(name=c, type_sql=MEASURE_TYPE) for c in t.measure_cols)
        plans.append(
            ep.TablePlan(
                logical=t.logical,
                schema=schema,
                table=t.physical,
                columns=tuple(cols),
                watermark_column=t.wm_col,
                watermark_type="TIMESTAMP",
                fact_grain_date=t.grain_col if t.has_grain else None,
                business_key=(t.key_col,),
                targets=(t.dwh_table,),
            )
        )
        src_of = dict(zip(t.measures, t.measure_cols))
        key_dwh = next(rt.key for rt in load_recon_manifest(RECON_MANIFEST_PATH) if rt.dwh_table == t.dwh_table)
        targets[t.dwh_table] = SimpleNamespace(
            source_table=t.logical, key_dwh_column=key_dwh, key_source_column=t.key_col, source_of=src_of.get
        )
    plan = ep.ExtractPlan(load_start_date=LOAD_START, tables=tuple(plans))
    return plan, SimpleNamespace(targets=targets)


# ---------------------------------------------------------------------------
# Băm file được bảo vệ (Req 1.6)
# ---------------------------------------------------------------------------


def _protected_paths() -> list[Path]:
    migrations = sorted(p for p in MIGRATIONS_DIR.glob("*.sql") if p.name[:3].isdigit() and 1 <= int(p.name[:3]) <= 9)
    assert [int(p.name[:3]) for p in migrations] == list(range(1, 10))
    return [
        DISCOVERY_DIR,
        WAREHOUSE_DIR / "dwh_warehouse",
        ETL_DIR / "etl_pipeline",
        ANALYTICS_DIR / "dwh_analytics",
        MANIFEST_PATH,
        VIEW_MANIFEST_PATH,
        *migrations,
    ]


def _digest_tree(paths: list[Path]) -> dict[str, str]:
    out: dict[str, str] = {}
    for base in paths:
        assert base.exists(), base.name
        files = [base] if base.is_file() else []
        if base.is_dir():
            for dirpath, dirnames, filenames in os.walk(base):
                dirnames[:] = sorted(d for d in dirnames if d not in CACHE_DIRS)
                files.extend(Path(dirpath) / f for f in sorted(filenames))
        for f in files:
            if f.is_symlink() or not f.is_file():
                continue
            out[f.relative_to(REPO_ROOT).as_posix()] = hashlib.sha256(f.read_bytes()).hexdigest()
    return out


@pytest.fixture(scope="module")
def baseline_hashes() -> dict[str, str]:
    digest = _digest_tree(_protected_paths())
    assert digest, "không có file nào để băm"
    return digest


# ---------------------------------------------------------------------------
# Môi trường: Throwaway_PG đã có DWH + nguồn tổng hợp
# ---------------------------------------------------------------------------


@dataclass
class Env:
    target: Any
    reused: Any
    writer: Any
    schema: str
    tables: dict[str, SynTable]
    plan_reused: Any
    cfg: Any

    def rel(self, t: SynTable) -> sql.Composed:
        return sql.Identifier(self.schema, t.physical)

    def insert_source_row(self, t: SynTable, r: SrcRow) -> None:
        names = [t.key_col, t.wm_col, *([t.grain_col] if t.has_grain else []), *t.measure_cols]
        values = [r.key, BASE_TS + timedelta(hours=r.hour), *([r.grain] if t.has_grain else []), *r.measures]
        with self.writer.cursor() as cur:
            cur.execute(
                sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
                    self.rel(t),
                    sql.SQL(", ").join(sql.Identifier(n) for n in names),
                    sql.SQL(", ").join(sql.Placeholder() for _ in names),
                ),
                values,
            )

    def delete_source_key(self, t: SynTable, key: Any) -> int:
        with self.writer.cursor() as cur:
            cur.execute(
                sql.SQL("DELETE FROM {} WHERE {} = %s").format(self.rel(t), sql.Identifier(t.key_col)), (key,)
            )
            return cur.rowcount

    def exec(self, query: str, params: Any = None) -> int:
        with self.writer.cursor() as cur:
            cur.execute(query, params)
            return cur.rowcount


def _create_source(env_writer: Any, schema: str, tables: dict[str, SynTable]) -> None:
    with env_writer.cursor() as cur:
        cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        for t in tables.values():
            defs = [
                sql.SQL("{} {}").format(sql.Identifier(t.key_col), sql.SQL(t.key_type)),
                sql.SQL("{} {}").format(sql.Identifier(t.wm_col), sql.SQL(WM_TYPE)),
            ]
            if t.has_grain:
                defs.append(sql.SQL("{} {}").format(sql.Identifier(t.grain_col), sql.SQL(GRAIN_TYPE)))
            defs += [sql.SQL("{} {}").format(sql.Identifier(c), sql.SQL(MEASURE_TYPE)) for c in t.measure_cols]
            cur.execute(
                sql.SQL("CREATE TABLE {} ({})").format(
                    sql.Identifier(schema, t.physical), sql.SQL(", ").join(defs)
                )
            )


def _seed_dwh(writer: Any, tables: dict[str, SynTable]) -> None:
    cur = writer.cursor()
    try:
        cur.execute(
            "INSERT INTO etl.etl_job_log (job_id, job_name, start_time, end_time, status) VALUES (%s, %s, %s, %s, %s)",
            (JOB_ID, "etl_daily", NOW - timedelta(hours=2), NOW - timedelta(hours=1), "SUCCEEDED"),
        )
        for t in tables.values():
            cur.execute(
                "INSERT INTO etl.etl_watermark (table_name, watermark_column, last_watermark_value,"
                " last_watermark_type, updated_at) VALUES (%s, %s, %s, %s, %s)",
                (t.logical, t.wm_col, t.max_wm.isoformat(sep=" "), "TIMESTAMP", NOW - timedelta(hours=1)),
            )
        for rule, n in (("EMPTY_BUSINESS_KEY", 1), ("ORPHAN_LOOKUP", 2)):
            for i in range(n):
                cur.execute(
                    "INSERT INTO etl.data_quality_log (job_id, table_name, record_key, rule_code, message)"
                    " VALUES (%s, %s, %s, %s, %s)",
                    (JOB_ID, "fact_orders", f"r{i}", rule, "synthetic"),
                )

        for i, r in enumerate(_in_dwh(tables["dim_commodity"]), start=1):
            cur.execute("INSERT INTO dwh.dim_commodity (commodity_key, commodity_code) VALUES (%s, %s)", (i, r.key))
        for i, r in enumerate(_in_dwh(tables["dim_contract"]), start=1):
            cur.execute(
                "INSERT INTO dwh.dim_contract (contract_key, contract_code, commodity_key) VALUES (%s, %s, -1)",
                (i, r.key),
            )
        members = _in_dwh(tables["dim_member"])
        member_rows: list[tuple[Any, ...]] = [
            # Mã đầu tiên có hai phiên bản SCD_Type_2 (chỉ một phiên bản hiện hành).
            (1, members[0].key, datetime(2026, 1, 1), datetime(2026, 6, 1), False),
            (2, members[0].key, datetime(2026, 6, 1), None, True),
        ]
        member_rows += [(i + 2, r.key, datetime(2026, 1, 1), None, True) for i, r in enumerate(members[1:], start=1)]
        cur.executemany(
            "INSERT INTO dwh.dim_member (member_key, member_code, effective_from, effective_to, is_current)"
            " VALUES (%s, %s, %s, %s, %s)",
            member_rows,
        )
        for i, r in enumerate(_in_dwh(tables["dim_account"]), start=1):
            cur.execute("INSERT INTO dwh.dim_account (account_key, account_no) VALUES (%s, %s)", (i, r.key))
        for r in _in_dwh(tables["fact_orders"]):
            cur.execute(
                "INSERT INTO dwh.fact_orders (order_id, order_qty, exec_qty, cancel_qty, trade_date_key,"
                " created_date_key, created_time_key, contract_key, account_key, member_key)"
                " VALUES (%s, %s, %s, %s, -1, -1, -1, -1, -1, -1)",
                (r.key, *(_round0(v) for v in r.measures)),
            )
        for r in _in_dwh(tables["fact_order_events"]):
            cur.execute(
                "INSERT INTO dwh.fact_order_events (source_event_id, order_qty, exec_qty, event_date_key,"
                " event_time_key, contract_key, account_key, member_key) VALUES (%s, %s, %s, -1, -1, -1, -1, -1)",
                (r.key, *r.measures),
            )
        for r in _in_dwh(tables["fact_trades"]):
            cur.execute(
                "INSERT INTO dwh.fact_trades (trade_id, match_qty, trade_date_key, exec_time_key, contract_key,"
                " commodity_key, account_key, member_key) VALUES (%s, %s, -1, -1, -1, -1, -1, -1)",
                (r.key, *r.measures),
            )
        # order_count: 2 + 2 = 4 dòng fact_orders; trade_row_count: 1 + 2 = 3 dòng fact_trades.
        cur.executemany(
            "INSERT INTO dwh.fact_daily_trading_summary (summary_date_key, contract_key, member_key, order_count,"
            " trade_row_count, buy_match_qty, sell_match_qty) VALUES (-1, %s, -1, %s, %s, 0, 0)",
            [(1, 2, 1), (2, 2, 2)],
        )
    finally:
        cur.close()


@pytest.fixture(scope="module")
def env(throwaway_pg: Any, reused: Any, baseline_hashes: dict[str, str]) -> Iterator[Env]:
    tables = _syn_tables()
    schema = "p5recon_" + _secrets.token_hex(4)
    writer = throwaway_pg.connect(application_name="dwh_phase5_t510_writer")
    try:
        writer.autocommit = False
        writer.rollback()
        reused.apply_migrations(writer, MIGRATIONS_DIR)
        writer.autocommit = True
        _create_source(writer, schema, tables)
        _seed_dwh(writer, tables)
        probe = Env(throwaway_pg, reused, writer, schema, tables, None, None)
        for t in tables.values():
            for r in t.rows:
                probe.insert_source_row(t, r)

        plan, mappings = _plan_and_mappings(reused, schema, tables)
        plan_reused = dataclasses.replace(
            reused,
            build_extract_plan=lambda *_a, **_k: plan,
            validate_plan_against_snapshot=lambda *_a, **_k: [],
            build_row_mappings=lambda *_a, **_k: mappings,
            pii_columns_from_snapshot=lambda *_a, **_k: {},
        )
        t = throwaway_pg._target  # host/cổng loopback của Throwaway_PG
        cfg = SimpleNamespace(
            ccp=reused.connection.DbTarget(host=t.host, port=t.port, dbname=t.dbname, user=t.user, password=""),
            secrets=(),
        )
        yield Env(throwaway_pg, reused, writer, schema, tables, plan_reused, cfg)
    finally:
        try:
            with writer.cursor() as cur:
                cur.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
        finally:
            writer.close()


@dataclass
class Outcome:
    code: int
    lines: list[str]
    payload: dict[str, Any] | None
    sessions: list[SourceSession]

    def table(self, name: str) -> dict[str, Any]:
        assert self.payload is not None
        return next(t for t in self.payload["tables"] if t["dwh_table"] == name)

    @property
    def statuses(self) -> dict[str, str]:
        assert self.payload is not None
        return {t["dwh_table"]: t["status"] for t in self.payload["tables"]}

    @property
    def checks(self) -> dict[str, dict[str, Any]]:
        assert self.payload is not None
        return {c["code"]: c for c in self.payload["internal_checks"]}


def _run(env: Env, tmp_path: Path) -> Outcome:
    lines: list[str] = []
    sessions: list[SourceSession] = []
    out_path = tmp_path / "source_reconciliation.json"

    def source_factory(config: Any, pii: Any) -> SourceSession:
        s = SourceSession(config=config, reused=env.reused, pii=pii)
        sessions.append(s)
        return s

    local = env.reused.LocalDwhDeps(
        load_env=lambda: {},
        target_factory=lambda: env.target,
        server_class=lambda: None,
    )
    deps = ReconcileDeps(
        local_deps=local,
        reused_ns=env.plan_reused,
        load_config=lambda: env.cfg,
        load_plan_inputs=lambda: ({}, {}, {}),
        source_factory=source_factory,
        output_path=out_path,
        now=lambda: NOW,
        out=lines.append,
    )
    code = run_reconcile(deps)
    payload = json.loads(out_path.read_text(encoding="utf-8")) if out_path.exists() else None
    return Outcome(code, lines, payload, sessions)


def _assert_no_source_names(env: Env, outcome: Outcome) -> None:
    names = {env.schema}
    for t in env.tables.values():
        names.update({t.physical})
    text = "\n".join(outcome.lines)
    assert not any(n in text for n in names), "output chứa tên nguồn tổng hợp"


# ---------------------------------------------------------------------------
# Kịch bản
# ---------------------------------------------------------------------------


def test_all_tables_pass_and_internal_checks_ok(env: Env, tmp_path: Path) -> None:
    res = _run(env, tmp_path)
    assert res.code == EXIT_OK, res.lines
    assert res.payload is not None
    assert res.payload["overall"] == "PASS"
    assert res.payload["dq_job_id"] == JOB_ID
    assert res.payload["load_start_date"] == LOAD_START.isoformat()
    assert [t["dwh_table"] for t in res.payload["tables"]] == list(REQUIRED_RECON_TABLES)
    assert set(res.statuses.values()) == {"PASS"}

    ctr = res.table("dim_contract")
    assert ctr["exclusions"] == {"BEFORE_LOAD_START": 0, "EMPTY_KEY": 1, "DUPLICATE_KEY": 1}
    assert (ctr["expected_rows"], ctr["dwh_rows"], ctr["difference"]) == (3, 3, 0)
    assert ctr["measure_check"] == "NOT_APPLICABLE"

    mbr = res.table("dim_member")  # DIM_SCD2: 4 phiên bản, 3 member_code phân biệt
    assert (mbr["expected_rows"], mbr["dwh_rows"]) == (3, 3)
    assert mbr["exclusions"]["EMPTY_KEY"] == 1

    orders = res.table("fact_orders")
    assert orders["source"] == {
        "scope_rows": 5,
        "before_lsd_rows": 1,
        "empty_key_rows": 1,
        "distinct_keys": 4,
        "late_rows": 0,
    }
    assert orders["exclusions"] == {"BEFORE_LOAD_START": 1, "EMPTY_KEY": 1, "DUPLICATE_KEY": 0}
    assert orders["measure_check"] == "COMPARED"
    assert orders["measures"] == {
        "order_qty": {"source": "29", "dwh": "29"},
        "exec_qty": {"source": "12", "dwh": "12"},
        "cancel_qty": {"source": "11", "dwh": "11"},
    }
    assert orders["dq"] == {"EMPTY_BUSINESS_KEY": 1, "ORPHAN_LOOKUP": 2}

    events = res.table("fact_order_events")
    assert (events["source"]["scope_rows"], events["expected_rows"], events["dwh_rows"]) == (4, 3, 3)
    assert Decimal(events["measures"]["order_qty"]["source"]) == Decimal("6.3734")
    assert Decimal(events["measures"]["exec_qty"]["dwh"]) == Decimal("3.6234")

    checks = res.checks
    assert set(checks) == {IC_SUMMARY_ORDERS, IC_SUMMARY_TRADES, IC_MEMBER_CURRENT}
    assert checks[IC_SUMMARY_ORDERS] == {"code": IC_SUMMARY_ORDERS, "left": 4, "right": 4, "ok": True}
    assert checks[IC_SUMMARY_TRADES] == {"code": IC_SUMMARY_TRADES, "left": 3, "right": 3, "ok": True}
    assert checks[IC_MEMBER_CURRENT] == {"code": IC_MEMBER_CURRENT, "left": 0, "right": 0, "ok": True}

    # Phiên nguồn đã được mở, chạy đủ 7 câu tổng hợp và đóng.
    assert len(res.sessions) == 1
    assert res.sessions[0].queries == 7
    assert not res.sessions[0].is_open
    _assert_no_source_names(env, res)
    # Persistent_DWH không liên quan: Throwaway_PG vẫn chạy sau lệnh (không bị dừng).
    assert env.target.status().running


def _key_values_absent(env: Env, outcome: Outcome) -> None:
    """Giá trị khóa nguồn không xuất hiện trong output hay Source_Reconciliation_File (PA5-20)."""
    text = "\n".join(outcome.lines) + json.dumps(outcome.payload, ensure_ascii=False)
    for name in ("fact_trades", "dim_commodity"):
        for r in env.tables[name].rows:
            assert str(r.key) not in text, "output chứa giá trị khóa"


@pytest.mark.parametrize("table_name", ["fact_trades", "fact_order_events"])
def test_deleted_source_row_gives_source_deleted(env: Env, tmp_path: Path, table_name: str) -> None:
    # PA5-20: dòng bị xóa cứng ở nguồn vẫn còn trong DWH → SOURCE_DELETED (cảnh báo), exit 0.
    t = env.tables[table_name]
    victim = t.rows[-1] if table_name == "fact_trades" else t.rows[0]  # fact_order_events: khóa numeric
    assert env.delete_source_key(t, victim.key) == 1
    try:
        res = _run(env, tmp_path)
    finally:
        env.insert_source_row(t, victim)
    assert res.code == EXIT_OK, res.lines
    row = res.table(table_name)
    assert row["status"] == "SOURCE_DELETED"
    assert row["reason"] == "SOURCE_ROWS_DELETED"
    assert row["difference"] == 1 and row["source_deleted_keys"] == 1
    kc = row["key_check"]
    assert kc["status"] == "RAN" and kc["missing_in_dwh"] == 0 and kc["source_deleted_keys"] == 1
    assert kc["source_keys"] == row["expected_rows"] and kc["dwh_keys"] == row["dwh_rows"]
    assert all(isinstance(v, str) for v in kc["common_measures"].values())
    others = {k: v for k, v in res.statuses.items() if k != table_name}
    assert set(others.values()) == {"PASS"}
    assert res.payload is not None and res.payload["overall"] == "PASS"
    assert res.payload["warnings"] == [table_name]
    assert res.sessions[0].key_queries >= 1
    _assert_no_source_names(env, res)
    _key_values_absent(env, res)


def test_deleted_row_and_changed_measure_fails(env: Env, tmp_path: Path) -> None:
    t = env.tables["fact_trades"]
    victim = t.rows[-1]
    changed = t.rows[0]
    update = sql.SQL("UPDATE {} SET {} = {} + 1 WHERE {} = %s").format(
        env.rel(t), sql.Identifier(t.measure_cols[0]), sql.Identifier(t.measure_cols[0]), sql.Identifier(t.key_col)
    )
    restore = sql.SQL("UPDATE {} SET {} = {} - 1 WHERE {} = %s").format(
        env.rel(t), sql.Identifier(t.measure_cols[0]), sql.Identifier(t.measure_cols[0]), sql.Identifier(t.key_col)
    )
    assert env.delete_source_key(t, victim.key) == 1
    try:
        assert env.exec(update, (changed.key,)) == 1
        try:
            res = _run(env, tmp_path)
        finally:
            env.exec(restore, (changed.key,))
    finally:
        env.insert_source_row(t, victim)
    assert res.code == EXIT_RECON == 5
    row = res.table("fact_trades")
    assert row["status"] == "FAIL"
    assert row["reason"] == "MEASURE_MISMATCH"
    assert row["difference"] == 1 and row["source_deleted_keys"] == 1
    assert res.payload is not None and res.payload["overall"] == "FAIL"
    _key_values_absent(env, res)


def test_deleted_rows_with_unloaded_source_key_fails(env: Env, tmp_path: Path) -> None:
    # Hai dòng bị xóa và một khóa nguồn mới chưa có trong DWH (không phải Late_Row) → vẫn DWH_GREATER
    # theo số dòng nhưng có khóa nguồn thiếu trong DWH → FAIL.
    t = env.tables["dim_commodity"]
    victims = t.rows[:2]
    extra = SrcRow("synnew1", 0)
    for v in victims:
        assert env.delete_source_key(t, v.key) == 1
    env.insert_source_row(t, extra)
    try:
        res = _run(env, tmp_path)
    finally:
        env.delete_source_key(t, extra.key)
        for v in victims:
            env.insert_source_row(t, v)
    assert res.code == EXIT_RECON
    row = res.table("dim_commodity")
    assert row["status"] == "FAIL"
    assert row["reason"] == "SOURCE_KEYS_MISSING_IN_DWH"
    assert row["key_check"]["missing_in_dwh"] == 1
    assert row["source_deleted_keys"] == 2


def test_late_row_gives_drift(env: Env, tmp_path: Path) -> None:
    t = env.tables["dim_commodity"]
    late = SrcRow("synlate1", 500)
    env.insert_source_row(t, late)
    try:
        res = _run(env, tmp_path)
    finally:
        env.delete_source_key(t, late.key)
    assert res.code == EXIT_RECON
    row = res.table("dim_commodity")
    assert row["status"] == "DRIFT"
    assert row["source"]["late_rows"] == 1
    assert {k for k, v in res.statuses.items() if v != "PASS"} == {"dim_commodity"}


def test_missing_watermark_gives_not_loaded(env: Env, tmp_path: Path) -> None:
    t = env.tables["dim_account"]
    row_wm = (t.logical, t.wm_col, t.max_wm.isoformat(sep=" "), "TIMESTAMP", NOW - timedelta(hours=1))
    assert env.exec("DELETE FROM etl.etl_watermark WHERE table_name = %s", (t.logical,)) == 1
    try:
        res = _run(env, tmp_path)
    finally:
        env.exec(
            "INSERT INTO etl.etl_watermark (table_name, watermark_column, last_watermark_value,"
            " last_watermark_type, updated_at) VALUES (%s, %s, %s, %s, %s)",
            row_wm,
        )
    assert res.code == EXIT_RECON
    row = res.table("dim_account")
    assert row["status"] == "NOT_LOADED"
    assert row["source"] is None and row["expected_rows"] is None
    assert row["dwh_rows"] == 4
    assert {k for k, v in res.statuses.items() if v != "PASS"} == {"dim_account"}
    # Bảng chưa có watermark không được truy vấn ở nguồn.
    assert res.sessions[0].queries == 6


def test_summary_order_count_mismatch_fails_internal_check(env: Env, tmp_path: Path) -> None:
    update = "UPDATE dwh.fact_daily_trading_summary SET order_count = order_count + %s WHERE contract_key = 1"
    assert env.exec(update, (1,)) == 1
    try:
        res = _run(env, tmp_path)
    finally:
        env.exec(update, (-1,))
    assert res.code == EXIT_RECON
    assert set(res.statuses.values()) == {"PASS"}
    checks = res.checks
    assert checks[IC_SUMMARY_ORDERS] == {"code": IC_SUMMARY_ORDERS, "left": 5, "right": 4, "ok": False}
    assert checks[IC_SUMMARY_TRADES]["ok"] is True
    assert checks[IC_MEMBER_CURRENT]["ok"] is True
    assert res.payload is not None and res.payload["overall"] == "FAIL"


def test_insert_through_read_only_session_is_rejected_by_guard(env: Env) -> None:
    t = env.tables["dim_commodity"]
    session = SourceSession(config=env.cfg, reused=env.reused)
    session.open()
    try:
        text = sql.SQL("INSERT INTO {} ({}) VALUES (%(v)s)").format(env.rel(t), sql.Identifier(t.key_col))
        rendered = env.reused.render_composable(env.reused.escape_percent_in_identifiers(text))
        rendered = rendered.replace("{", "{{").replace("}", "}}")
        qid = session.sql_source.register(rendered)
        with pytest.raises(env.reused.GuardViolation):
            session._session.query(qid, {"v": "synguard1"})
    finally:
        session.close()
    with env.writer.cursor() as cur:
        cur.execute(
            sql.SQL("SELECT count(*) FROM {} WHERE {} = %s").format(env.rel(t), sql.Identifier(t.key_col)),
            ("synguard1",),
        )
        assert cur.fetchone()[0] == 0


def test_baseline_restored_and_protected_files_unchanged(
    env: Env, tmp_path: Path, baseline_hashes: dict[str, str]
) -> None:
    # Sau mọi kịch bản (đã hoàn tác), đối soát lại đạt.
    res = _run(env, tmp_path)
    assert res.code == EXIT_OK, res.lines
    assert _digest_tree(_protected_paths()) == baseline_hashes
