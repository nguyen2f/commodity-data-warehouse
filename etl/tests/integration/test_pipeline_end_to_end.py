"""Integration test end-to-end của Pipeline trên nguồn tổng hợp (task 12.3).

Hai Embedded_PG thật, data dir do ``tmp_path_factory`` cấp (không bao giờ là
``warehouse/local/dwh_pg/``), khởi chạy một lần cho cả module và dừng trong ``finally``:

- **Nguồn tổng hợp**: một server chứa schema/bảng/cột giả (tên ``syn_*``) dựng từ một
  Phase1_Snapshot, Source_Mapping_File, ``analysis.json`` và Confirmed_Meanings_File tổng hợp. Kiểu
  cột nguồn lấy theo kiểu cột ``dwh`` của Schema_Manifest Phase 2 (file đã commit). Dòng nguồn là giá
  trị giả. Pipeline đọc nguồn này qua ``SourceReader`` thật (phiên read-only Phase 1, ``sql_guard``,
  khung SQL ``extract_*.sql``, keyset pagination với batch nhỏ). Không kết nối CCP_DB; không đọc
  ``.env`` (``Deps.config`` dựng sẵn, ``env_path`` trỏ file không tồn tại).
- **DWH đích**: server thứ hai tạo bằng ``make_target`` (chặn trùng host:port với nguồn), áp dụng
  Migration_Set Phase 2 ở mỗi Job_Run qua ``prepare_target`` mặc định.

Mã Mua/Bán là mã giả, đọc qua ``side_codes_from_meanings`` từ Confirmed_Meanings_File tổng hợp (cùng
đường mà Pipeline dùng). File này không chứa tên nguồn thật, giá trị mã thật, host, IP hay mật khẩu.

Kịch bản (các test chạy theo thứ tự, chia sẻ trạng thái của fixture mức module):

1. Lần nạp đầu: số dòng, khử trùng khóa Dimension, loại theo Load_Start_Date (biên ``LSD`` và
   ``LSD - 1``, Fact_Grain_Date null), ``data_quality_log`` theo ``rule_code``, watermark = giá trị
   lớn nhất đã trích xuất, tổng hợp ngày đúng, PII không được lưu.
2. Chạy lại cùng nguồn >= 3 lần ở chế độ watermark và >= 3 lần ``full_reload``: nội dung DWH (số dòng
   + checksum mọi Dimension/Fact/tổng hợp, trừ cột kiểm toán) không đổi, watermark không đổi.
3. Backfill (3 lần trên cùng cửa sổ có dòng cũ hơn watermark, và một cửa sổ trước Load_Start_Date):
   nội dung không đổi, watermark không bị ghi (kể cả ``updated_at``), dòng trước LSD vẫn không vào.
4. SCD_Type_2: thay đổi thuộc tính theo dõi → đúng một phiên bản mới; thay đổi thuộc tính không theo
   dõi → không có phiên bản mới; chạy lại → không thêm phiên bản; Fact chọn phiên bản theo thời điểm.
5. Tiêm lỗi ngay trước commit của ``fact_orders`` và của ``dim_member``: bảng đó và mọi watermark
   không đổi, Job_Run ``FAILED``; bảng trước đó đã commit; lần chạy sau thành công và watermark tiến.

**Validates: Requirements 10.6, 11.6, 12.5, 13.3, 15.1, 15.2, 20.2, 20.3, 20.5, 21.2**
"""

from __future__ import annotations

import contextlib
import importlib
import json
import os
import secrets
import time
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from psycopg2 import sql

from etl_pipeline.dwh_target import (
    APPLICATION_NAME,
    DwhTargetError,
    PersistentEmbeddedTarget,
    apply_migrations,
    make_target,
)
from etl_pipeline.load.common import AUDIT_COLUMNS, SURROGATE_KEYS
from etl_pipeline.load.summary import aggregate_summary
from etl_pipeline.paths import ETL_LOCAL_DIR, MANIFEST_PATH, MIGRATIONS_DIR, PERSISTENT_DWH_DIR
from etl_pipeline.pipeline import (
    DIM_ORDER,
    FAILURE_LOAD,
    Deps,
    PipelineRun,
    ResolvedConfig,
    run_pipeline_detailed,
    side_codes_from_meanings,
)
from etl_pipeline.transform.rows import build_row_mappings

pytestmark = pytest.mark.embedded_pg

# ---------------------------------------------------------------------------
# Hằng số tổng hợp
# ---------------------------------------------------------------------------

SRC_SCHEMA = "syn_src"
LSD = date(2026, 1, 1)  # Load_Start_Date của Source_Mapping_File tổng hợp (= đầu Date_Range)
BUY_CODE, SELL_CODE = "X", "Y"  # mã Mua/Bán giả; Pipeline đọc lại qua Confirmed_Meanings_File giả
BATCH_SIZE = 3  # nhỏ để keyset pagination chạy qua nhiều trang
RERUNS = 3
PII_MARK = "pii" + secrets.token_hex(6)  # giá trị PII giả, không được xuất hiện trong DWH
INJECTED = "injected-failure-" + secrets.token_hex(4)

POSTGRES_NAMES = frozenset({"postgres", "postgres.exe"})
LEFTOVER_WAIT_S = 15.0
POLL_S = 0.2

TS = "timestamp without time zone"
TS6 = "timestamp(6) without time zone"

LOAD_TABLES = (
    "dim_commodity", "dim_contract", "dim_member", "dim_account",
    "fact_orders", "fact_order_events", "fact_trades", "fact_daily_trading_summary",
)
CALENDAR_TABLES = ("dim_date", "dim_time")
_TECHNICAL = frozenset({*AUDIT_COLUMNS, "effective_from", "effective_to", "is_current"})


def T(text: str) -> datetime:
    return datetime.fromisoformat(text)


D = date.fromisoformat


# ---------------------------------------------------------------------------
# Đặc tả nguồn tổng hợp → Phase1_Snapshot / Source_Mapping_File / analysis / meanings giả
# ---------------------------------------------------------------------------


def _in(table: str, column: str) -> dict[str, str]:
    return {"source_table": table, "source_column": column}


def _date_key(col: str, table: str, src: str, *, grain: bool = False) -> dict[str, Any]:
    return {"dwh_column": col, "classification": "DERIVED_COLUMN", "derivation": "DATE_KEY",
            "inputs": [_in(table, src)], "fact_grain_date": grain}


def _time_key(col: str, table: str, src: str) -> dict[str, Any]:
    return {"dwh_column": col, "classification": "DERIVED_COLUMN", "derivation": "TIME_KEY",
            "inputs": [_in(table, src)]}


def _lookup(col: str, dim: str, inputs: list[dict[str, str]]) -> dict[str, Any]:
    return {"dwh_column": col, "classification": "DERIVED_COLUMN", "derivation": "DIMENSION_LOOKUP",
            "inputs": inputs, "lookup": {"dimension": dim}}


@dataclass(frozen=True)
class Src:
    """Một bảng nguồn giả nạp vào một bảng ``dwh``.

    Mọi cột ``dwh`` không phải cột kỹ thuật và không dẫn xuất được ánh xạ từ Source_Column
    ``s_<cột dwh>`` cùng kiểu. ``extra``: cột nguồn khác (đầu vào dẫn xuất, watermark dự phòng).
    """

    table: str
    target: str
    key: str
    role: str
    wm: str
    fallback: str | None = None
    extra: tuple[tuple[str, str], ...] = ()
    derived: tuple[dict[str, Any], ...] = ()
    pii: tuple[tuple[str, str], ...] = ()

    @property
    def grain(self) -> str | None:
        for d in self.derived:
            if d.get("fact_grain_date"):
                return d["inputs"][0]["source_column"]
        return None

    @property
    def key_column(self) -> str:
        return "s_" + self.key


ACC = "syn_acc"
SPECS: tuple[Src, ...] = (
    Src("syn_cmd", "dim_commodity", "commodity_code", "NATURAL_KEY", "s_source_last_change",
        fallback="x_logtime", extra=(("x_logtime", TS),)),
    Src("syn_ins", "dim_contract", "contract_code", "NATURAL_KEY", "s_source_last_change",
        derived=(_lookup("commodity_key", "dim_commodity", [_in("syn_ins", "s_commodity_code")]),)),
    Src("syn_mem", "dim_member", "member_code", "NATURAL_KEY", "s_source_last_change",
        fallback="s_source_created_at",
        pii=(("x_mail", "character varying(255)"), ("x_phone", "character varying(50)"))),
    Src(ACC, "dim_account", "account_no", "NATURAL_KEY", "s_source_last_change"),
    Src("syn_ord", "fact_orders", "order_id", "SOURCE_KEY", "x_created",
        extra=(("x_txdate", "date"), ("x_created", TS6), ("x_symbol", "character varying(15)"),
               ("x_acct", "character varying(20)")),
        derived=(
            _date_key("trade_date_key", "syn_ord", "x_txdate", grain=True),
            _date_key("created_date_key", "syn_ord", "x_created"),
            _time_key("created_time_key", "syn_ord", "x_created"),
            _lookup("contract_key", "dim_contract", [_in("syn_ord", "x_symbol")]),
            _lookup("account_key", "dim_account", [_in("syn_ord", "x_acct")]),
            _lookup("member_key", "dim_member",
                    [_in("syn_ord", "x_acct"), _in(ACC, "s_account_no"), _in(ACC, "s_member_code")]),
        )),
    Src("syn_evt", "fact_order_events", "source_event_id", "SOURCE_KEY", "x_updated",
        extra=(("x_updated", TS6), ("x_symbol", "character varying(50)"), ("x_acct", "character varying(20)")),
        derived=(
            _date_key("event_date_key", "syn_evt", "x_updated", grain=True),
            _time_key("event_time_key", "syn_evt", "x_updated"),
            _lookup("contract_key", "dim_contract", [_in("syn_evt", "x_symbol")]),
            _lookup("account_key", "dim_account", [_in("syn_evt", "x_acct")]),
            _lookup("member_key", "dim_member",
                    [_in("syn_evt", "x_acct"), _in(ACC, "s_account_no"), _in(ACC, "s_member_code")]),
        )),
    Src("syn_trd", "fact_trades", "trade_id", "SOURCE_KEY", "s_source_last_change",
        extra=(("x_tdate", "date"), ("x_symbol", "character varying(20)"), ("x_acct", "character varying(20)"),
               ("x_mcode", "character varying(100)")),
        derived=(
            _date_key("trade_date_key", "syn_trd", "x_tdate", grain=True),
            _time_key("exec_time_key", "syn_trd", "s_exec_time"),
            _lookup("contract_key", "dim_contract", [_in("syn_trd", "x_symbol")]),
            {"dwh_column": "commodity_key", "classification": "DERIVED_COLUMN", "derivation": "DIMENSION_LOOKUP",
             "inputs": [{"dwh_table": "fact_trades", "dwh_column": "contract_key"},
                        {"dwh_table": "dim_contract", "dwh_column": "commodity_key"}]},
            _lookup("account_key", "dim_account", [_in("syn_trd", "x_acct")]),
            _lookup("member_key", "dim_member", [_in("syn_trd", "x_mcode")]),
        )),
)
SPEC_BY_TABLE = {s.table: s for s in SPECS}
SPEC_BY_TARGET = {s.target: s for s in SPECS}


@dataclass(frozen=True)
class SyntheticInputs:
    snapshot: dict[str, Any]
    source_mapping: dict[str, Any]
    analysis: dict[str, Any]
    meanings: dict[str, Any]
    columns: dict[str, list[tuple[str, str]]]  # bảng nguồn → [(cột, type_sql)] theo thứ tự


def build_inputs(manifest: Mapping[str, Any]) -> SyntheticInputs:
    dwh_cols = {
        t["name"]: [(c["name"], c["type"]) for c in t["columns"]]
        for t in manifest["tables"] if t.get("schema") == "dwh"
    }
    entries: list[dict[str, Any]] = []
    core: dict[str, Any] = {}
    columns: dict[str, list[tuple[str, str]]] = {}
    for spec in SPECS:
        derived = {d["dwh_column"] for d in spec.derived}
        skip = _TECHNICAL | {SURROGATE_KEYS[spec.target]} | derived
        cols: list[tuple[str, str]] = []
        for name, type_sql in dwh_cols[spec.target]:
            if name in skip:
                continue
            entry = {"dwh_table": spec.target, "dwh_column": name, "classification": "SOURCE_COLUMN",
                     "source": {"table": spec.table, "column": "s_" + name}}
            if name == spec.key:
                entry["role"] = spec.role
            entries.append(entry)
            cols.append(("s_" + name, type_sql))
        entries.extend({**d, "dwh_table": spec.target} for d in spec.derived)
        cols.extend(spec.extra)
        cols.extend(spec.pii)
        pii = {name for name, _ in spec.pii}
        columns[spec.table] = cols
        core[spec.table] = {
            "schema": SRC_SCHEMA,
            "name": spec.table,
            "attributes": [{"name": n, "attnum": i, "type_sql": t} for i, (n, t) in enumerate(cols, start=1)],
            "columns": [{"name": n, "ordinal": i, "is_pii": n in pii} for i, (n, _t) in enumerate(cols, start=1)],
        }
    trades = SPEC_BY_TARGET["fact_trades"]
    return SyntheticInputs(
        snapshot={"source_schema": SRC_SCHEMA, "core_tables": core, "allcode": {"values": []}},
        source_mapping={"load_start_date": LSD.isoformat(), "columns": entries},
        analysis={"watermarks": [{"table": s.table, "primary": s.wm, "fallback": s.fallback} for s in SPECS]},
        meanings={"columns": {f"{trades.table}.s_side_code": {"meaning": f"{BUY_CODE} - Mua, {SELL_CODE} - Bán"}}},
        columns=columns,
    )


# ---------------------------------------------------------------------------
# Dòng nguồn giả
# ---------------------------------------------------------------------------


def _commodity(code: str | None, name: str, chg: str, logt: str | None = None) -> dict[str, Any]:
    return {"s_commodity_code": code, "s_commodity_name_vn": name, "s_commodity_name_en": name + " en",
            "s_tick_size": Decimal("0.5"), "s_trade_lot": Decimal("10"), "s_status_code": "z",
            "s_source_last_change": T(chg), "x_logtime": T(logt) if logt else None}


def _contract(code: str, commodity_code: str | None, chg: str) -> dict[str, Any]:
    return {"s_contract_code": code, "s_contract_name": "Hợp đồng " + code, "s_commodity_code": commodity_code,
            "s_multiplier": Decimal("100"), "s_listed_date": D("2026-01-15"), "s_status_code": "z",
            "s_source_last_change": T(chg)}


def _member(code: str, name: str, chg: str) -> dict[str, Any]:
    return {"s_member_code": code, "s_member_name": name, "s_company_name": "Công ty " + code,
            "s_status_code": "z", "s_source_created_at": T("2026-01-01 00:00:00"), "s_source_last_change": T(chg),
            "x_mail": f"{PII_MARK}-mail-{code}", "x_phone": f"{PII_MARK}-phone-{code}"}


def _account(acct: str, member_code: str | None, chg: str) -> dict[str, Any]:
    return {"s_account_no": acct, "s_custody_code": "CU" + acct, "s_member_code": member_code,
            "s_status_code": "z", "s_is_active": True, "s_open_date": D("2026-01-02"),
            "s_source_last_change": T(chg)}


def _order(oid: str | None, txdate: str | None, created: str, acct: str | None, sym: str | None,
           side: str = BUY_CODE) -> dict[str, Any]:
    return {"s_order_id": oid, "s_side_code": side, "s_status_code": "z", "s_order_price": Decimal("12.5"),
            "s_order_qty": Decimal("4"), "s_source_last_change": T(created),
            "x_txdate": D(txdate) if txdate else None, "x_created": T(created), "x_symbol": sym, "x_acct": acct}


def _event(eid: int | None, updated: str, acct: str | None, sym: str | None) -> dict[str, Any]:
    return {"s_source_event_id": None if eid is None else Decimal(eid), "s_order_id": f"OE{eid}",
            "s_side_code": BUY_CODE, "s_order_qty": Decimal("1.5"), "s_order_price_text": "12.50",
            "x_updated": T(updated), "x_symbol": sym, "x_acct": acct}


def _trade(tid: str, tdate: str, chg: str, *, sym: str | None, acct: str | None, mcode: str | None,
           side: str | None, qty: int) -> dict[str, Any]:
    return {"s_trade_id": tid, "s_order_id": None if sym is None else "O" + tid, "s_side_code": side,
            "s_match_price": Decimal("12.5"), "s_match_qty": Decimal(qty), "s_exec_time": T(chg),
            "s_source_last_change": T(chg), "x_tdate": D(tdate), "x_symbol": sym, "x_acct": acct, "x_mcode": mcode}


def initial_rows() -> dict[str, list[dict[str, Any]]]:
    return {
        "syn_cmd": [
            _commodity("C01", "Hàng một", "2026-02-01 10:00:00", "2026-02-01 09:00:00"),
            _commodity("C02", "Bản cũ", "2026-02-02 10:00:00", "2026-02-02 09:00:00"),  # bị khử trùng
            _commodity("C02", "Bản mới", "2026-02-03 10:00:00", "2026-02-01 09:00:00"),  # giữ (watermark lớn hơn)
            _commodity("", "Không mã", "2026-02-04 10:00:00"),  # EMPTY_NATURAL_KEY
        ],
        "syn_ins": [
            _contract("K01", "C01", "2026-02-05 10:00:00"),
            _contract("K02", "C02", "2026-02-05 11:00:00"),
            _contract("K03", "C99", "2026-02-05 12:00:00"),  # ORPHAN_LOOKUP (dim_contract)
            _contract("K04", None, "2026-02-05 13:00:00"),  # thiếu khóa: -1, không log
        ],
        "syn_mem": [
            _member("M01", "Thành viên một", "2026-02-01 08:00:00"),
            _member("M02", "Thành viên hai", "2026-02-01 08:30:00"),
        ],
        ACC: [
            _account("A01", "M01", "2026-02-10 10:00:00"),
            _account("A02", "M02", "2026-02-10 11:00:00"),
            _account("A03", "M99", "2026-02-10 12:00:00"),  # thành viên không có trong dim_member
        ],
        "syn_ord": [
            _order("O01", "2026-03-02", "2026-03-02 09:15:30", "A01", "K01"),
            _order("O02", "2026-03-02", "2026-03-02 10:00:00", "A02", "K02", SELL_CODE),
            _order("O03", "2026-01-01", "2026-01-01 08:00:00", "A01", "K01"),  # biên: = LSD, được nạp
            _order("O04", "2025-12-31", "2026-03-03 08:00:00", "A01", "K01"),  # LSD - 1: bị loại (L2)
            _order("O05", None, "2026-03-04 08:00:00", "A01", "K01"),  # Fact_Grain_Date null: nạp, -1 (L2a)
            _order("O06", "2026-03-05", "2025-12-31 23:00:00", "A01", "K01"),  # DATE_OUT_OF_RANGE + L8a
            _order("O07", "2026-03-06", "2026-03-06 11:00:00", "A77", "K77"),  # 2 x ORPHAN_LOOKUP
            _order("O08", "2026-03-06", "2026-03-06 12:00:00", "A03", "K02"),  # ORPHAN_LOOKUP thành viên
            _order(None, "2026-03-07", "2026-03-07 08:00:00", "A01", "K01"),  # EMPTY_BUSINESS_KEY
        ],
        "syn_evt": [
            _event(1001, "2026-03-02 09:20:00", "A01", "K01"),
            _event(1002, "2026-03-02 10:05:00", "A02", "K02"),
            _event(1003, "2025-12-31 12:00:00", "A01", "K01"),  # trước LSD: bị loại
            _event(None, "2026-03-08 08:00:00", "A01", "K01"),  # EMPTY_BUSINESS_KEY
        ],
        "syn_trd": [
            _trade("T01", "2026-03-02", "2026-03-02 09:16:00", sym="K01", acct="A01", mcode="M01", side=BUY_CODE, qty=5),
            _trade("T02", "2026-03-02", "2026-03-02 09:17:00", sym="K01", acct="A01", mcode="M01", side=SELL_CODE, qty=3),
            _trade("T03", "2026-03-02", "2026-03-02 09:18:00", sym="K02", acct="A02", mcode="M02", side=BUY_CODE, qty=7),
            # khóa tra cứu null (như nguồn DEV): -1, không log
            _trade("T04", "2026-03-03", "2026-03-03 09:00:00", sym=None, acct=None, mcode=None, side=None, qty=2),
            # trước LSD: bị loại; watermark của nó lớn nhất nhưng không được tính (chỉ dòng thỏa L1)
            _trade("T05", "2025-12-30", "2026-03-10 09:00:00", sym="K01", acct="A01", mcode="M01", side=BUY_CODE, qty=9),
        ],
    }


EXCLUDED_KEYS = {"fact_orders": {"O04"}, "fact_order_events": {"1003"}, "fact_trades": {"T05"}}

FIRST_RUN_DQ = Counter({
    ("dim_commodity", "DUPLICATE_SOURCE_KEY"): 1,
    ("dim_commodity", "EMPTY_NATURAL_KEY"): 1,
    ("dim_contract", "ORPHAN_LOOKUP"): 1,
    ("fact_orders", "ORPHAN_LOOKUP"): 3,
    ("fact_orders", "DATE_OUT_OF_RANGE"): 1,
    ("fact_orders", "MEMBER_BEFORE_FIRST_VERSION"): 1,
    ("fact_orders", "EMPTY_BUSINESS_KEY"): 1,
    ("fact_order_events", "EMPTY_BUSINESS_KEY"): 1,
})
FIRST_RUN_COUNTS = {  # gồm dòng Unknown_Member -1 của Dimension
    "dim_commodity": 3, "dim_contract": 5, "dim_member": 3, "dim_account": 4,
    "fact_orders": 7, "fact_order_events": 2, "fact_trades": 4, "fact_daily_trading_summary": 8,
}


def _as_day(value: Any) -> date:
    return value.date() if isinstance(value, datetime) else value


def _passes_l1(spec: Src, row: Mapping[str, Any]) -> bool:
    grain = spec.grain
    return grain is None or row.get(grain) is None or _as_day(row[grain]) >= LSD


def expected_watermarks(source: Mapping[str, Sequence[Mapping[str, Any]]]) -> dict[str, datetime]:
    """Watermark kỳ vọng: giá trị lớn nhất của cột watermark trên các dòng thỏa L1 (Req 14.4)."""
    out: dict[str, datetime] = {}
    for spec in SPECS:
        values = [r[spec.wm] for r in source[spec.table] if _passes_l1(spec, r) and r.get(spec.wm) is not None]
        if values:
            out[spec.table] = max(values)
    return out


def rows_in_window(source: Mapping[str, Sequence[Mapping[str, Any]]], start: date, end: date) -> int:
    """Số dòng backfill ``[start, end]`` đọc: Fact theo Fact_Grain_Date (start nâng lên LSD), Dimension
    theo cột watermark."""
    n = 0
    for spec in SPECS:
        col = spec.grain or spec.wm
        lo = max(start, LSD) if spec.grain else start
        for r in source[spec.table]:
            v = r.get(col)
            if v is not None and lo <= _as_day(v) <= end:
                n += 1
    return n


# ---------------------------------------------------------------------------
# Theo dõi tiến trình postgres (teardown không để sót server)
# ---------------------------------------------------------------------------


def _norm(value: object) -> str:
    return os.path.normcase(os.path.normpath(str(value)))


def _postmaster_pid(data_dir: Path) -> int | None:
    try:
        return int((data_dir / "postmaster.pid").read_text(encoding="utf-8", errors="replace").splitlines()[0])
    except (OSError, IndexError, ValueError):
        return None


def _track(data_dir: Path) -> set[tuple[int, float]]:
    import psutil

    pid = _postmaster_pid(data_dir)
    out: set[tuple[int, float]] = set()
    if pid is None:
        return out
    with contextlib.suppress(psutil.Error):
        proc = psutil.Process(pid)
        out.add((proc.pid, proc.create_time()))
        for child in proc.children(recursive=True):
            with contextlib.suppress(psutil.Error):
                out.add((child.pid, child.create_time()))
    return out


def _leftover(tracked: set[tuple[int, float]], dirs: Sequence[Path]) -> list[str]:
    import psutil

    forms = {_norm(d) for d in dirs}
    left: list[str] = []
    for pid, created in sorted(tracked):
        with contextlib.suppress(psutil.NoSuchProcess):
            proc = psutil.Process(pid)
            if proc.create_time() == created and proc.name().lower() in POSTGRES_NAMES:
                if proc.status() != psutil.STATUS_ZOMBIE:
                    left.append(f"pid={pid}")
    for proc in psutil.process_iter(["name", "cmdline"]):
        try:
            if (proc.info.get("name") or "").lower() not in POSTGRES_NAMES:
                continue
            args = proc.info.get("cmdline") or []
        except psutil.Error:
            continue
        if any(form in _norm(arg) for arg in args for form in forms) and f"pid={proc.pid}" not in left:
            left.append(f"pid={proc.pid} (cmdline)")
    return left


# ---------------------------------------------------------------------------
# Fixture mức module: nguồn tổng hợp + DWH đích
# ---------------------------------------------------------------------------


class MutableClock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


@dataclass
class Lab:
    tmp: Path
    inputs: SyntheticInputs
    reused: Any
    src: PersistentEmbeddedTarget
    dwh: PersistentEmbeddedTarget | None = None
    ccp_cfg: Any = None
    password: str = ""
    clock: MutableClock = field(default_factory=lambda: MutableClock(datetime(2026, 6, 1)))
    source: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    tracked: set[tuple[int, float]] = field(default_factory=set)
    runs: list[PipelineRun] = field(default_factory=list)
    stages: set[str] = field(default_factory=set)
    baseline: dict[str, tuple[int, str]] | None = None

    # -- nguồn -------------------------------------------------------------

    def src_conn(self) -> Any:
        conn = self.src.connect(application_name="p3_e2e_setup")
        conn.autocommit = True
        return conn

    def create_source(self) -> None:
        conn = self.src_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(SRC_SCHEMA)))
                for table, cols in self.inputs.columns.items():
                    cur.execute(sql.SQL("CREATE TABLE {t} ({cols})").format(
                        t=sql.Identifier(SRC_SCHEMA, table),
                        cols=sql.SQL(", ").join(
                            sql.SQL("{} {}").format(sql.Identifier(n), sql.SQL(t)) for n, t in cols),
                    ))
                    self.source[table] = []
        finally:
            conn.close()

    def insert(self, table: str, rows: Sequence[Mapping[str, Any]]) -> None:
        conn = self.src_conn()
        try:
            with conn.cursor() as cur:
                for row in rows:
                    names = list(row)
                    cur.execute(
                        sql.SQL("INSERT INTO {t} ({c}) VALUES ({v})").format(
                            t=sql.Identifier(SRC_SCHEMA, table),
                            c=sql.SQL(", ").join(sql.Identifier(n) for n in names),
                            v=sql.SQL(", ").join(sql.Placeholder() for _ in names),
                        ),
                        [row[n] for n in names],
                    )
                    self.source[table].append(dict(row))
        finally:
            conn.close()

    def update(self, table: str, key_value: str, changes: Mapping[str, Any]) -> None:
        key = SPEC_BY_TABLE[table].key_column
        names = list(changes)
        conn = self.src_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    sql.SQL("UPDATE {t} SET {s} WHERE {k} = %s").format(
                        t=sql.Identifier(SRC_SCHEMA, table),
                        s=sql.SQL(", ").join(sql.SQL("{} = %s").format(sql.Identifier(n)) for n in names),
                        k=sql.Identifier(key),
                    ),
                    [changes[n] for n in names] + [key_value],
                )
                assert cur.rowcount == 1
        finally:
            conn.close()
        for row in self.source[table]:
            if row.get(key) == key_value:
                row.update(changes)

    # -- Pipeline ------------------------------------------------------------

    def deps(self, before_commit: Callable[[str, Any], None] | None = None) -> Deps:
        lab = self

        def target_factory(ccp: Any, dwh: Any) -> Any:
            assert ccp is lab.ccp_cfg and dwh is None
            return lab.dwh

        local = self.tmp / "local"
        return Deps(
            env_path=self.tmp / "absent.env",  # không bao giờ đọc .env thật
            environ={},
            config=ResolvedConfig(ccp=self.ccp_cfg, dwh=None, mask_values=(self.password,)),
            target_factory=target_factory,
            load_plan_inputs=lambda: (self.inputs.snapshot, self.inputs.source_mapping, self.inputs.analysis),
            load_meanings=lambda: self.inputs.meanings,
            clock=self.clock,
            extract_plan_path=local / "extract_plan.json",
            local_dir=local,
            run_log_path=None,
            batch_size=BATCH_SIZE,
            before_commit=before_commit,
            reused=self.reused,
        )

    def run(self, start: date | None = None, end: date | None = None, *, full_reload: bool = False,
            before_commit: Callable[[str, Any], None] | None = None) -> PipelineRun:
        result = run_pipeline_detailed(start, end, self.deps(before_commit), full_reload=full_reload)
        self.runs.append(result)
        return result

    def dwh_conn(self) -> Any:
        assert self.dwh is not None
        conn = self.dwh.connect(application_name="p3_e2e_check")
        conn.autocommit = True
        return conn

    def require(self, *stages: str) -> None:
        missing = [s for s in stages if s not in self.stages]
        if missing:
            pytest.fail(f"bước trước chưa hoàn tất: {missing}", pytrace=False)


def _start_or_fail(lab: Lab, target: PersistentEmbeddedTarget) -> None:
    try:
        target.start()
    except DwhTargetError as exc:
        tail = "\n".join(exc.log_tail[-20:])
        pytest.fail(f"Embedded_PG không khởi chạy được: cause={exc.cause} detail={exc.detail}\n{tail}",
                    pytrace=False)
    lab.tracked |= _track(target.data_dir)


def _endpoint(conn: Any) -> tuple[str, int, str, str]:
    with conn.cursor() as cur:
        cur.execute("SELECT pg_catalog.host(pg_catalog.inet_server_addr()), pg_catalog.inet_server_port(), "
                    "current_user, pg_catalog.current_database()")
        host, port, user, dbname = cur.fetchone()
    return str(host), int(port), str(user), str(dbname)


@pytest.fixture(scope="module")
def lab(tmp_path_factory: pytest.TempPathFactory, reused: Any) -> Iterator[Lab]:
    tmp = tmp_path_factory.mktemp("p3_e2e")
    src_dir, dwh_dir = tmp / "src_pg", tmp / "dwh_pg"
    assert _norm(dwh_dir) != _norm(PERSISTENT_DWH_DIR)
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8-sig"))
    lab = Lab(tmp=tmp, inputs=build_inputs(manifest), reused=reused, src=PersistentEmbeddedTarget(src_dir))
    targets: list[PersistentEmbeddedTarget] = [lab.src]
    real_plan = ETL_LOCAL_DIR / "extract_plan.json"
    real_plan_state = real_plan.stat().st_mtime_ns if real_plan.exists() else None
    with pytest.MonkeyPatch.context() as mp:
        for name in list(os.environ):
            if name.upper().startswith("PG"):
                mp.delenv(name, raising=False)
        try:
            _start_or_fail(lab, lab.src)
            conn = lab.src_conn()
            try:
                host, port, user, dbname = _endpoint(conn)
            finally:
                conn.close()
            db_target_cls = importlib.import_module("dwh_discovery.models").DbTarget
            lab.password = "pw-" + secrets.token_hex(8)  # server tổng hợp dùng trust; giá trị chỉ để kiểm che
            lab.ccp_cfg = SimpleNamespace(
                ccp=db_target_cls(host=host, port=port, dbname=dbname, user=user, password=lab.password),
                secrets=[lab.password],
            )
            lab.dwh = make_target(lab.ccp_cfg, None, data_dir=dwh_dir)  # chặn trùng host:port nguồn
            assert isinstance(lab.dwh, PersistentEmbeddedTarget)
            targets.append(lab.dwh)
            _start_or_fail(lab, lab.dwh)
            conn = lab.dwh.connect(application_name="p3_e2e_setup")
            try:  # để đọc trạng thái trước lần nạp đầu; Pipeline áp dụng lại (idempotent) mỗi Job_Run
                assert apply_migrations(conn, MIGRATIONS_DIR).ok
            finally:
                conn.close()
            lab.create_source()
            for table, rows in initial_rows().items():
                lab.insert(table, rows)
            yield lab
        finally:
            problems: list[str] = []
            for t in [*targets, PersistentEmbeddedTarget(src_dir), PersistentEmbeddedTarget(dwh_dir)]:
                try:
                    res = t.stop()
                except Exception as exc:  # noqa: BLE001
                    problems.append(f"stop raise {type(exc).__name__}")
                    continue
                if not res.stopped:
                    problems.append(f"stop không xác nhận: method={res.method} error={res.error}")
            deadline = time.monotonic() + LEFTOVER_WAIT_S
            left = _leftover(lab.tracked, (src_dir, dwh_dir))
            while left and time.monotonic() < deadline:
                time.sleep(POLL_S)
                left = _leftover(lab.tracked, (src_dir, dwh_dir))
            if left:
                problems.append(f"còn tiến trình postgres: {left}")
            for d in (src_dir, dwh_dir):
                if (d / "postmaster.pid").exists():
                    problems.append(f"postmaster.pid còn tồn tại ({d.name})")
            if (real_plan.stat().st_mtime_ns if real_plan.exists() else None) != real_plan_state:
                problems.append("Extract_Plan thật trong etl/local bị ghi")
            if problems:
                pytest.fail("Teardown: " + "; ".join(problems), pytrace=False)


# ---------------------------------------------------------------------------
# Đọc DWH (chỉ SELECT) và kiểm tra
# ---------------------------------------------------------------------------


def _columns(cur: Any, table: str) -> list[str]:
    cur.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_schema = 'dwh' AND table_name = %s "
        "ORDER BY ordinal_position",
        (table,),
    )
    return [r[0] for r in cur.fetchall()]


def digest(lab: Lab) -> dict[str, tuple[int, str]]:
    """``bảng → (số dòng, md5)`` của mọi Dimension/Fact/tổng hợp.

    Bỏ cột kiểm toán (``dwh_*``) vì upsert lặp lại ghi ``dwh_updated_at``/``dwh_job_id``; bỏ
    ``summary_key`` vì tổ hợp bị ảnh hưởng được xóa rồi chèn lại (khóa tự nhiên vẫn được so). Lịch
    ``dim_date``/``dim_time`` được so cả cột kiểm toán (Pipeline không được nạp lại).
    """
    out: dict[str, tuple[int, str]] = {}
    conn = lab.dwh_conn()
    try:
        with conn.cursor() as cur:
            for table in CALENDAR_TABLES + LOAD_TABLES:
                skip = set() if table in CALENDAR_TABLES else set(AUDIT_COLUMNS)
                if table == "fact_daily_trading_summary":
                    skip.add("summary_key")
                cols = [c for c in _columns(cur, table) if c not in skip]
                cur.execute(sql.SQL(
                    "SELECT count(*), md5(COALESCE(string_agg(r, E'\\n' ORDER BY r), '')) "
                    "FROM (SELECT ROW({cols})::text AS r FROM {t}) AS s"
                ).format(cols=sql.SQL(", ").join(sql.Identifier(c) for c in cols), t=sql.Identifier("dwh", table)))
                n, h = cur.fetchone()
                out[table] = (int(n), str(h))
    finally:
        conn.close()
    return out


def query(lab: Lab, text: str, params: Any = None) -> list[tuple[Any, ...]]:
    conn = lab.dwh_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(text, params)
            return [tuple(r) for r in cur.fetchall()]
    finally:
        conn.close()


def watermark_rows(lab: Lab) -> list[tuple[Any, ...]]:
    return query(lab, "SELECT table_name, watermark_column, last_watermark_value, last_watermark_type, updated_at "
                      "FROM etl.etl_watermark ORDER BY table_name")


def watermark_values(lab: Lab) -> dict[str, datetime]:
    return {r[0]: datetime.fromisoformat(r[2]) for r in watermark_rows(lab)}


def dq_of_job(lab: Lab, job_id: int) -> list[tuple[str, str, str | None]]:
    return query(lab, "SELECT table_name, rule_code, record_key FROM etl.data_quality_log WHERE job_id = %s "
                      "ORDER BY 1, 2, 3", (job_id,))


def job_row(lab: Lab, job_id: int) -> tuple[Any, ...]:
    rows = query(lab, "SELECT status, rows_extracted, rows_loaded, error_message, end_time IS NOT NULL "
                      "FROM etl.etl_job_log WHERE job_id = %s", (job_id,))
    assert len(rows) == 1
    return rows[0]


def member_versions(lab: Lab) -> dict[str, list[tuple[Any, ...]]]:
    out: dict[str, list[tuple[Any, ...]]] = {}
    for r in query(lab, "SELECT member_code, member_key, member_name, company_name, effective_from, effective_to, "
                        "is_current, source_last_change FROM dwh.dim_member WHERE member_key <> -1 "
                        "ORDER BY member_code, effective_from"):
        out.setdefault(r[0], []).append(r[1:])
    return out


def checked(lab: Lab, run: PipelineRun) -> PipelineRun:
    """Dòng ``etl_job_log`` và ``data_quality_log`` của Job_Run khớp ``JobResult``.

    Với Job_Run ``FAILED``, ``dq_counts`` chỉ gồm bảng đã commit, đúng bằng số dòng DQ còn lại sau
    rollback của bảng lỗi.
    """
    assert run.result.job_id is not None, (run.failure_kind, run.result.error_message)
    status, extracted, loaded, _error, _ended = job_row(lab, run.result.job_id)
    assert status == run.result.status
    assert (extracted, loaded) == (run.result.rows_extracted, run.result.rows_loaded)
    assert Counter(run.result.dq_counts) == Counter(r[1] for r in dq_of_job(lab, run.result.job_id))
    return run


def assert_succeeded(lab: Lab, run: PipelineRun) -> None:
    assert run.succeeded, (run.failure_kind, run.failed_table, run.result.error_message)
    status, _extracted, _loaded, error, ended = job_row(lab, run.result.job_id)  # type: ignore[arg-type]
    assert status == "SUCCEEDED" and error is None and ended


def assert_connections_closed(lab: Lab) -> None:
    """Pipeline đóng mọi kết nối ở ``finally`` (Req 15.5): không còn phiên ``dwh_phase3_etl``."""
    deadline = time.monotonic() + 10.0
    for target in (lab.src, lab.dwh):
        while True:
            conn = target.connect(application_name="p3_e2e_check")  # type: ignore[union-attr]
            conn.autocommit = True
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT count(*) FROM pg_catalog.pg_stat_activity WHERE application_name = %s "
                                "AND pid <> pg_catalog.pg_backend_pid()", (APPLICATION_NAME,))
                    n = cur.fetchone()[0]
            finally:
                conn.close()
            if n == 0:
                break
            assert time.monotonic() < deadline, f"còn {n} phiên {APPLICATION_NAME}"
            time.sleep(POLL_S)


# ---------------------------------------------------------------------------
# 1. Lần nạp đầu
# ---------------------------------------------------------------------------


def test_synthetic_inputs_compile_like_pipeline(lab: Lab) -> None:
    mappings = build_row_mappings(lab.inputs.source_mapping, json.loads(MANIFEST_PATH.read_text(encoding="utf-8-sig")))
    assert set(mappings.targets) == {s.target for s in SPECS}
    assert side_codes_from_meanings(lab.inputs.meanings, mappings) == (BUY_CODE, SELL_CODE)
    assert mappings.target("fact_orders").rule("member_key").kind == "MEMBER_VIA_ACCOUNT"
    assert mappings.target("fact_trades").rule("commodity_key").kind == "VIA_DIM_ATTRIBUTE"


def test_first_run_loads_expected_contents(lab: Lab) -> None:
    before = digest(lab)
    assert all(before[t][0] == (1 if t.startswith("dim_") else 0) for t in LOAD_TABLES), before

    run = checked(lab, lab.run())
    assert_succeeded(lab, run)
    assert run.tables_loaded == list(LOAD_TABLES)
    assert run.result.row_counts == {**{t: before[t][0] for t in CALENDAR_TABLES}, **FIRST_RUN_COUNTS}
    after = digest(lab)
    assert {t: after[t][0] for t in LOAD_TABLES} == FIRST_RUN_COUNTS
    assert {t: after[t] for t in CALENDAR_TABLES} == {t: before[t] for t in CALENDAR_TABLES}  # không nạp lại lịch
    assert_connections_closed(lab)

    # data_quality_log theo rule_code khớp dữ liệu giả; record_key chỉ là khóa nghiệp vụ.
    dq = dq_of_job(lab, run.result.job_id)
    assert Counter((t, r) for t, r, _k in dq) == FIRST_RUN_DQ
    assert run.result.dq_counts == dict(sorted(Counter(r for _t, r in FIRST_RUN_DQ.elements()).items()))
    keys = {(t, r): sorted(k for t2, r2, k in dq if (t2, r2) == (t, r)) for t, r in FIRST_RUN_DQ}
    assert keys[("dim_commodity", "DUPLICATE_SOURCE_KEY")] == ["C02"]
    assert keys[("dim_contract", "ORPHAN_LOOKUP")] == ["K03"]
    assert keys[("fact_orders", "ORPHAN_LOOKUP")] == ["O07", "O07", "O08"]
    assert keys[("fact_orders", "DATE_OUT_OF_RANGE")] == ["O06"]
    assert keys[("fact_orders", "MEMBER_BEFORE_FIRST_VERSION")] == ["O06"]
    assert all(k is None for t, r, k in dq if r in ("EMPTY_NATURAL_KEY", "EMPTY_BUSINESS_KEY"))

    # Khử trùng: giữ dòng có watermark lớn nhất.
    assert query(lab, "SELECT commodity_name_vn FROM dwh.dim_commodity WHERE commodity_code = 'C02'") == [("Bản mới",)]
    # Load_Start_Date: LSD được nạp, LSD - 1 bị loại (không log); Fact_Grain_Date null → -1.
    orders = dict(query(lab, "SELECT order_id, trade_date_key FROM dwh.fact_orders"))
    assert orders["O03"] == 20260101 and orders["O05"] == -1 and "O04" not in orders
    for table, column in (("fact_orders", "order_id"), ("fact_order_events", "source_event_id"),
                          ("fact_trades", "trade_id")):
        loaded = {str(r[0]) for r in query(lab, f"SELECT {column} FROM dwh.{table}")}
        assert not loaded & EXCLUDED_KEYS[table], table
        assert not {k for t, _r, k in dq if t == table} & EXCLUDED_KEYS[table]
    # Khóa tra cứu null (như nguồn DEV) → -1 tường minh.
    assert query(lab, "SELECT contract_key, commodity_key, account_key, member_key FROM dwh.fact_trades "
                      "WHERE trade_id = 'T04'") == [(-1, -1, -1, -1)]
    assert run.result.rows_excluded == 0  # L1 lọc phía server

    # Watermark = giá trị lớn nhất đã trích xuất (chỉ dòng thỏa L1), ghi sau khi thành công.
    assert watermark_values(lab) == expected_watermarks(lab.source)
    assert run.watermarks_before == {}

    # Tổng hợp ngày khớp mô hình thuần trên Fact đã nạp.
    _assert_summary_matches_facts(lab)
    k01 = query(lab, "SELECT s.order_count, s.trade_row_count, s.buy_match_qty, s.sell_match_qty "
                     "FROM dwh.fact_daily_trading_summary s JOIN dwh.dim_contract c USING (contract_key) "
                     "JOIN dwh.dim_member m USING (member_key) "
                     "WHERE s.summary_date_key = 20260302 AND c.contract_code = 'K01' AND m.member_code = 'M01'")
    assert k01 == [(1, 2, Decimal(5), Decimal(3))]

    versions = member_versions(lab)
    assert {code: len(v) for code, v in versions.items()} == {"M01": 1, "M02": 1}
    # Phiên bản đầu: effective_from = ngày tạo nguồn (không muộn hơn thời điểm nạp), còn mở, hiện hành.
    assert all(v[0][3] == T("2026-01-01 00:00:00") and v[0][4] is None and v[0][5] for v in versions.values())

    lab.baseline = after
    lab.stages.add("first")


def _assert_summary_matches_facts(lab: Lab) -> None:
    facts: list[tuple[str, dict[str, Any]]] = []
    for r in query(lab, "SELECT trade_date_key, contract_key, member_key FROM dwh.fact_orders"):
        facts.append(("fact_orders", dict(zip(("trade_date_key", "contract_key", "member_key"), r))))
    for r in query(lab, "SELECT trade_date_key, contract_key, member_key, side_code, match_qty FROM dwh.fact_trades"):
        facts.append(("fact_trades", dict(zip(("trade_date_key", "contract_key", "member_key", "side_code",
                                               "match_qty"), r))))
    expected = aggregate_summary(facts, buy_code=BUY_CODE, sell_code=SELL_CODE)
    observed = {
        (r[0], r[1], r[2]): (r[3], r[4], r[5], r[6])
        for r in query(lab, "SELECT summary_date_key, contract_key, member_key, order_count, trade_row_count, "
                            "buy_match_qty, sell_match_qty FROM dwh.fact_daily_trading_summary")
    }
    assert observed == {
        k: (v.order_count, v.trade_row_count, v.buy_match_qty, v.sell_match_qty) for k, v in expected.items()
    }


def test_pii_never_stored(lab: Lab) -> None:
    lab.require("first")
    pii_cols = {n for s in SPECS for n, _t in s.pii}
    plan = json.loads((lab.tmp / "local" / "extract_plan.json").read_text(encoding="utf-8"))
    for tp in plan["tables"]:
        assert not {c["name"] for c in tp["columns"]} & pii_cols, tp["logical"]
    rows = query(lab, "SELECT table_schema, table_name FROM information_schema.tables "
                      "WHERE table_schema IN ('dwh', 'etl') AND table_type = 'BASE TABLE' ORDER BY 1, 2")
    assert len(rows) >= 13
    conn = lab.dwh_conn()
    try:
        with conn.cursor() as cur:
            for schema, table in rows:
                cur.execute(sql.SQL("SELECT count(*) FROM {t} AS x WHERE x::text LIKE %s").format(
                    t=sql.Identifier(schema, table)), (f"%{PII_MARK}%",))
                assert cur.fetchone()[0] == 0, f"{schema}.{table}"
                cur.execute(sql.SQL("SELECT count(*) FROM {t} AS x WHERE x::text LIKE %s").format(
                    t=sql.Identifier(schema, table)), (f"%{lab.password}%",))
                assert cur.fetchone()[0] == 0, f"{schema}.{table}"
    finally:
        conn.close()



# ---------------------------------------------------------------------------
# 2. Idempotent qua nhiều lần chạy
# ---------------------------------------------------------------------------


def test_reruns_are_idempotent(lab: Lab) -> None:
    lab.require("first")
    base = lab.baseline
    wm_before = watermark_rows(lab)

    for _ in range(RERUNS):  # watermark: không có dòng mới
        run = checked(lab, lab.run())
        assert_succeeded(lab, run)
        assert (run.result.rows_extracted, run.result.rows_loaded) == (0, 0)
        assert dq_of_job(lab, run.result.job_id) == []
        assert digest(lab) == base
        assert watermark_rows(lab) == wm_before

    for _ in range(RERUNS):  # full_reload: đọc lại toàn bộ nguồn, upsert lại
        run = checked(lab, lab.run(full_reload=True))
        assert_succeeded(lab, run)
        assert run.result.rows_extracted > 0
        assert Counter((t, r) for t, r, _k in dq_of_job(lab, run.result.job_id)) == FIRST_RUN_DQ
        assert digest(lab) == base
        assert watermark_rows(lab) == wm_before  # giá trị không tăng → không ghi lại
    assert_connections_closed(lab)
    lab.stages.add("idempotent")


def test_backfill_does_not_rewind_watermarks(lab: Lab) -> None:
    lab.require("idempotent")
    base = lab.baseline
    wm_before = watermark_rows(lab)
    window = (date(2026, 3, 1), date(2026, 3, 3))
    stored = watermark_values(lab)
    assert any(datetime(2026, 3, 3) < v for v in stored.values())  # cửa sổ cũ hơn watermark đã lưu

    for _ in range(RERUNS):
        run = checked(lab, lab.run(*window))
        assert_succeeded(lab, run)
        assert run.mode == "BACKFILL"
        assert run.result.rows_extracted == rows_in_window(lab.source, *window) > 0
        assert digest(lab) == base
        assert watermark_rows(lab) == wm_before  # không ghi watermark (kể cả updated_at)

    # Cửa sổ nằm trước Load_Start_Date: không đọc dòng Fact nào; dòng trước LSD vẫn không vào DWH.
    run = checked(lab, lab.run(date(2025, 12, 1), date(2025, 12, 31)))
    assert_succeeded(lab, run)
    assert run.result.rows_extracted == 0
    assert digest(lab) == base
    assert watermark_rows(lab) == wm_before
    lab.stages.add("backfill")


# ---------------------------------------------------------------------------
# 3. SCD_Type_2 qua nhiều lần chạy
# ---------------------------------------------------------------------------


def test_scd2_tracked_change_creates_exactly_one_version(lab: Lab) -> None:
    lab.require("backfill")
    old = member_versions(lab)
    lab.update("syn_mem", "M01", {"s_member_name": "Tên mới", "s_source_last_change": T("2026-06-15 08:00:00")})
    # Thuộc tính không theo dõi: ghi đè tại chỗ, không tạo phiên bản.
    lab.update("syn_mem", "M02", {"s_source_last_change": T("2026-06-15 09:00:00")})
    lab.insert("syn_ord", [_order("O10", "2026-07-05", "2026-07-05 10:00:00", "A01", "K01")])
    lab.clock.now = datetime(2026, 7, 1)

    run = checked(lab, lab.run())
    assert_succeeded(lab, run)
    versions = member_versions(lab)
    m01 = versions["M01"]
    assert len(m01) == 2
    (k1, name1, _c1, from1, to1, cur1, _l1), (k2, name2, _c2, from2, to2, cur2, _l2) = m01
    assert k1 == old["M01"][0][0] and name1 == "Thành viên một" and not cur1 and to1 == datetime(2026, 7, 1)
    assert name2 == "Tên mới" and cur2 and from2 == datetime(2026, 7, 1) and to2 is None and from1 < from2
    assert len(versions["M02"]) == 1 and versions["M02"][0][0] == old["M02"][0][0]
    assert versions["M02"][0][6] == T("2026-06-15 09:00:00")
    assert query(lab, "SELECT member_code, count(*) FROM dwh.dim_member WHERE is_current AND member_key <> -1 "
                      "GROUP BY 1 HAVING count(*) <> 1") == []
    # Fact chọn phiên bản theo thời điểm sự kiện (L8).
    member_of = dict(query(lab, "SELECT order_id, member_key FROM dwh.fact_orders"))
    assert member_of["O10"] == k2 and member_of["O01"] == k1
    assert watermark_values(lab) == expected_watermarks(lab.source)
    _assert_summary_matches_facts(lab)

    after = digest(lab)
    for kwargs in ({}, {}, {"full_reload": True}):  # chạy lại: không thêm phiên bản
        again = checked(lab, lab.run(**kwargs))
        assert_succeeded(lab, again)
        assert digest(lab) == after
    assert {c: len(v) for c, v in member_versions(lab).items()} == {"M01": 2, "M02": 1}
    lab.baseline = after
    lab.stages.add("scd2")


# ---------------------------------------------------------------------------
# 4. Nguyên tử theo bảng: lỗi trước commit
# ---------------------------------------------------------------------------


def _fail_on(table: str) -> Callable[[str, Any], None]:
    def hook(current: str, conn: Any) -> None:
        if current == table:
            raise RuntimeError(f"{INJECTED} at {table}")

    return hook


def _assert_failed_run(lab: Lab, run: PipelineRun, table: str) -> None:
    assert not run.succeeded and run.result.status == "FAILED"
    assert run.failure_kind == FAILURE_LOAD and run.failed_table == table
    status, _e, _l, error, ended = job_row(lab, run.result.job_id)  # type: ignore[arg-type]
    assert status == "FAILED" and ended
    assert INJECTED in (error or "") and lab.password not in (error or "")
    assert run.result.error_message == error
    assert_connections_closed(lab)


def test_failure_before_fact_commit_keeps_table_and_watermarks(lab: Lab) -> None:
    lab.require("scd2")
    base = lab.baseline
    wm_before = watermark_rows(lab)
    lab.insert(ACC, [_account("A04", "M01", "2026-08-01 10:00:00")])
    lab.insert("syn_ord", [_order("O11", "2026-08-02", "2026-08-02 10:00:00", "A04", "K02")])
    lab.clock.now = datetime(2026, 8, 3)

    run = checked(lab, lab.run(before_commit=_fail_on("fact_orders")))
    _assert_failed_run(lab, run, "fact_orders")
    assert run.tables_loaded == list(DIM_ORDER)  # mỗi bảng một transaction: Dimension đã commit
    now = digest(lab)
    for table in ("fact_orders", "fact_order_events", "fact_trades", "fact_daily_trading_summary"):
        assert now[table] == base[table], table
    assert "O11" not in dict(query(lab, "SELECT order_id, 1 FROM dwh.fact_orders"))
    assert now["dim_account"][0] == base["dim_account"][0] + 1  # A04 đã commit trước khi lỗi
    assert watermark_rows(lab) == wm_before  # watermark chỉ ghi khi Job_Run thành công
    assert {t for t, _r, _k in dq_of_job(lab, run.result.job_id)} <= set(DIM_ORDER)  # DQ của bảng lỗi rollback

    ok = checked(lab, lab.run())
    assert_succeeded(lab, ok)
    assert "O11" in dict(query(lab, "SELECT order_id, 1 FROM dwh.fact_orders"))
    wm = watermark_values(lab)
    assert wm == expected_watermarks(lab.source)
    assert wm[ACC] == T("2026-08-01 10:00:00") and wm["syn_ord"] == T("2026-08-02 10:00:00")
    _assert_summary_matches_facts(lab)
    lab.baseline = digest(lab)
    lab.stages.add("fail_fact")


def test_failure_before_scd2_commit_keeps_versions_and_watermarks(lab: Lab) -> None:
    lab.require("fail_fact")
    base = lab.baseline
    wm_before = watermark_rows(lab)
    lab.update("syn_mem", "M02", {"s_company_name": "Công ty mới", "s_source_last_change": T("2026-09-01 08:00:00")})
    lab.clock.now = datetime(2026, 9, 2)

    run = checked(lab, lab.run(before_commit=_fail_on("dim_member")))
    _assert_failed_run(lab, run, "dim_member")
    assert run.tables_loaded == ["dim_commodity", "dim_contract"]
    assert digest(lab) == base  # dim_member không có phiên bản mới; không bảng nào khác đổi
    assert watermark_rows(lab) == wm_before

    for i in range(RERUNS):
        ok = checked(lab, lab.run())
        assert_succeeded(lab, ok)
        versions = member_versions(lab)
        assert {c: len(v) for c, v in versions.items()} == {"M01": 2, "M02": 2}, i
        assert [v[5] for v in versions["M02"]] == [False, True]
        assert versions["M02"][1][2] == "Công ty mới" and versions["M02"][1][3] == datetime(2026, 9, 2)
    assert watermark_values(lab)["syn_mem"] == T("2026-09-01 08:00:00")
    statuses = Counter(r.result.status for r in lab.runs)
    assert statuses["FAILED"] == 2 and statuses["SUCCEEDED"] == len(lab.runs) - 2
    lab.stages.add("fail_scd2")
