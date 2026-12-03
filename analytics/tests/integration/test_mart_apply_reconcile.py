"""``mart_apply`` và ``reconcile`` trên Throwaway_PG với dữ liệu tổng hợp cố định (task 6.6).

Chạy trên fixture ``throwaway_pg`` (Embedded_PG tạm trong ``tmp_path``, scope module, mỗi module một
server mới); không bao giờ kết nối Persistent_DWH hay CCP_DB. Các test trong module dùng chung một
server và chạy theo thứ tự khai báo:

1. ``prepared``: áp dụng bản sao tạm của mọi Migration_File trừ View_Migration (``001``–``006``, ``008``, ``009``),
   chèn dữ liệu tổng hợp cố định vào Dimension và Fact, commit. ``reconcile`` trong phiên
   ``open_read_only`` → ``MART_NOT_APPLIED`` và không ghi file nào (Req 10.7).
2. ``applied``: ``mart_apply`` với Migration_Set thật (``001``–``009``) → ``SUCCEEDED``, 9 file
   ``APPLIED``, không khác biệt Schema_Manifest/View_Manifest, số dòng mọi bảng Schema_Manifest
   trước bằng sau (Req 10.1, 10.2). ``mart_apply.json`` ghi vào thư mục tạm, không vào
   ``analytics/local/``.
3. ``reconcile`` trong phiên read-only → 6 view ``MATCHED``; KPI_Results_File và Reconciliation_File
   ghi vào thư mục tạm (Req 10.3, 10.4). Một số giá trị được tính tay từ dữ liệu cố định để không chỉ
   dựa vào KPI_Reference.
4. Câu ``INSERT`` trong phiên ``open_read_only`` bị PostgreSQL từ chối (SQLSTATE ``25006``) và không
   đổi dữ liệu (Req 10.3).
5. Băm ``discovery/``, ``etl/``, ``warehouse/dwh_warehouse/``, Schema_Manifest và ``001``–``006``, ``008``, ``009``
   trước/sau không đổi (Req 1.5; bỏ qua ``__pycache__`` và thư mục cache của pytest/Hypothesis).

Mọi chuỗi dữ liệu tổng hợp (mã hàng hóa, hợp đồng, thành viên, tên, mã lệnh, mã khớp) được ghép lúc
chạy từ tiền tố trung tính; không có tên nguồn, giá trị mã, host hay IP trong file.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg2
import pytest

from dwh_analytics.local_dwh import LocalDwhDeps, mart_apply, open_read_only, schema_manifest_tables
from dwh_analytics.paths import (
    DISCOVERY_DIR,
    ETL_DIR,
    MANIFEST_PATH,
    MIGRATIONS_DIR,
    PERSISTENT_DWH_DIR,
    VIEW_MIGRATION_NAME,
    WAREHOUSE_DIR,
)
from dwh_analytics.reconcile import ReconcileRefused, reconcile
from dwh_analytics.view_manifest import ViewManifest, load_view_manifest

pytestmark = pytest.mark.embedded_pg

UNK = -1
SQLSTATE_READ_ONLY = "25006"
CACHE_DIRS = frozenset({"__pycache__", ".pytest_cache", ".hypothesis"})
PRE_MART_NUMBERS = (1, 2, 3, 4, 5, 6, 8, 9)  # mọi Migration_File trừ View_Migration 007

# Ngày nằm trong Date_Range của dim_date (005 seed 2026-01-01..2035-12-31).
D1, D2, D3, D4 = 20270104, 20270105, 20270310, 20271231


# ---------------------------------------------------------------------------
# Dữ liệu tổng hợp cố định (chuỗi ghép lúc chạy)
# ---------------------------------------------------------------------------


def _s(prefix: str, n: int) -> str:
    return f"{prefix}{n}"


COM = "syncom"
CTR = "synctr"
GRP = "syngrp"
MBR = "synmbr"
NAME = "synname"
ORD = "synord"
TRD = "syntrd"


def _commodities() -> list[tuple[Any, ...]]:
    # (commodity_key, commodity_code, commodity_group_code); nhóm NULL là một nhóm riêng (PA4-05).
    return [(1, _s(COM, 1), _s(GRP, 1)), (2, _s(COM, 2), _s(GRP, 2)), (3, _s(COM, 3), None)]


def _contracts() -> list[tuple[Any, ...]]:
    # (contract_key, contract_code, contract_name, commodity_code, commodity_key)
    return [
        (1, _s(CTR, 1), _s(NAME + "c", 1), _s(COM, 1), 1),
        (2, _s(CTR, 2), _s(NAME + "c", 2), _s(COM, 2), 2),
        (3, _s(CTR, 3), _s(NAME + "c", 3), _s(COM, 3), 3),
        (4, _s(CTR, 4), _s(NAME + "c", 4), None, UNK),  # hàng hóa không xác định
    ]


def _members() -> list[tuple[Any, ...]]:
    # (member_key, member_code, member_name, effective_from, effective_to, is_current)
    # Mã 1 có hai phiên bản SCD_Type_2: tên hiển thị lấy từ phiên bản hiện hành (Req 6.7).
    return [
        (1, _s(MBR, 1), _s(NAME + "old", 1), datetime(2026, 1, 1), datetime(2026, 6, 1), False),
        (2, _s(MBR, 1), _s(NAME + "m", 1), datetime(2026, 6, 1), None, True),
        (3, _s(MBR, 2), _s(NAME + "m", 2), datetime(2026, 1, 1), None, True),
        (4, _s(MBR, 3), _s(NAME + "m", 3), datetime(2026, 1, 1), None, True),
        (5, _s(MBR, 4), _s(NAME + "m", 4), datetime(2026, 1, 1), None, True),  # chỉ có trong summary
    ]


def _orders() -> list[tuple[Any, ...]]:
    # (order_id, trade_date_key, member_key, contract_key, order_qty, exec_qty, cancel_qty)
    rows = [
        (D1, 1, 1, 10, 5, 0),
        (D1, 2, 1, 8, 0, 8),
        (D1, 3, 2, 6, 6, None),
        (D2, 3, 3, 4, None, 4),
        (D2, 4, 4, 5, 5, 0),
        (D2, UNK, 2, 7, 3, 1),
        (D3, 4, UNK, None, 2, None),
        (UNK, 2, 1, 3, 1, 0),
        (D4, 1, 3, 9, 0, 0),
    ]
    return [(_s(ORD, i), *r) for i, r in enumerate(rows, start=1)]


def _trades() -> list[tuple[Any, ...]]:
    # (trade_id, trade_date_key, contract_key, commodity_key, match_price, match_qty, exec_time)
    rows = [
        (D1, 1, 1, Decimal("100.5"), 2, datetime(2027, 1, 4, 9, 0, 0)),
        (D1, 1, 1, Decimal("101.0"), 1, datetime(2027, 1, 4, 9, 0, 0)),  # cùng thời điểm, trade_id lớn hơn
        (D1, 1, 1, Decimal("99.0"), None, datetime(2027, 1, 4, 8, 59, 0)),  # sớm nhất
        (D1, 2, 2, None, 3, datetime(2027, 1, 4, 10, 0, 0)),
        (D1, 2, 2, None, None, None),  # nhóm (D1, 2) không có giá → OHLC NULL
        (D2, UNK, UNK, Decimal("50"), 4, datetime(2027, 1, 5, 11, 0, 0)),
        (D2, 3, 3, Decimal("70"), 1, None),  # exec_time NULL: chỉ tính vào high/low
        (D2, 3, 3, Decimal("65"), 2, datetime(2027, 1, 5, 12, 0, 0)),
        (UNK, 1, 1, Decimal("80"), 1, datetime(2027, 1, 1, 9, 30, 0)),
        (D3, 4, UNK, Decimal("30"), 5, datetime(2027, 3, 10, 13, 0, 0)),
    ]
    return [(f"{TRD}{i:03d}", *r) for i, r in enumerate(rows, start=1)]


def _summaries() -> list[tuple[Any, ...]]:
    # (summary_date_key, contract_key, member_key, order_count, trade_row_count, buy_match_qty, sell_match_qty)
    return [
        (D1, 1, 1, 1, 3, 2, 1),
        (D1, 1, 2, 1, 0, 0, 0),
        (D1, 2, 3, 1, 2, 0, 3),
        (D2, 3, 3, 1, 2, 1, 2),
        (D2, UNK, UNK, 0, 1, 4, 0),
        (D3, 2, 5, 0, 0, 1, 1),
        (D2, 1, 1, 0, 0, 0, 1),
    ]


def _insert_synthetic(conn: Any) -> None:
    cur = conn.cursor()
    try:
        cur.executemany(
            "INSERT INTO dwh.dim_commodity (commodity_key, commodity_code, commodity_group_code)"
            " VALUES (%s, %s, %s)",
            _commodities(),
        )
        cur.executemany(
            "INSERT INTO dwh.dim_contract (contract_key, contract_code, contract_name, commodity_code, commodity_key)"
            " VALUES (%s, %s, %s, %s, %s)",
            _contracts(),
        )
        cur.executemany(
            "INSERT INTO dwh.dim_member (member_key, member_code, member_name, effective_from, effective_to, is_current)"
            " VALUES (%s, %s, %s, %s, %s, %s)",
            _members(),
        )
        cur.executemany(
            "INSERT INTO dwh.fact_orders (order_id, trade_date_key, member_key, contract_key, order_qty, exec_qty,"
            " cancel_qty, created_date_key, created_time_key, account_key)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, -1, -1, -1)",
            _orders(),
        )
        cur.executemany(
            "INSERT INTO dwh.fact_trades (trade_id, trade_date_key, contract_key, commodity_key, match_price,"
            " match_qty, exec_time, exec_time_key, account_key, member_key)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, -1, -1, -1)",
            _trades(),
        )
        cur.executemany(
            "INSERT INTO dwh.fact_daily_trading_summary (summary_date_key, contract_key, member_key, order_count,"
            " trade_row_count, buy_match_qty, sell_match_qty) VALUES (%s, %s, %s, %s, %s, %s, %s)",
            _summaries(),
        )
    finally:
        cur.close()
    conn.commit()


# ---------------------------------------------------------------------------
# Băm file được bảo vệ (Req 1.5)
# ---------------------------------------------------------------------------


def _protected_paths() -> list[Path]:
    pre_mart = sorted(p for p in MIGRATIONS_DIR.glob("*.sql") if int(p.name[:3]) in PRE_MART_NUMBERS)
    assert [int(p.name[:3]) for p in pre_mart] == list(PRE_MART_NUMBERS)
    return [DISCOVERY_DIR, ETL_DIR, WAREHOUSE_DIR / "dwh_warehouse", MANIFEST_PATH, *pre_mart]


def _digest_tree(paths: list[Path]) -> dict[str, str]:
    """``đường dẫn tương đối -> sha256`` của mọi file thường, bỏ thư mục cache."""
    out: dict[str, str] = {}
    root = WAREHOUSE_DIR.parent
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
            out[f.relative_to(root).as_posix()] = hashlib.sha256(f.read_bytes()).hexdigest()
    return out


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def vm() -> ViewManifest:
    return load_view_manifest()


@pytest.fixture(scope="module")
def baseline_hashes() -> dict[str, str]:
    digest = _digest_tree(_protected_paths())
    assert digest, "không có file nào để băm"
    return digest


@pytest.fixture(scope="module")
def out_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("p4out")


@pytest.fixture(scope="module")
def prepared(
    throwaway_pg: Any, reused: Any, baseline_hashes: dict[str, str], tmp_path_factory: pytest.TempPathFactory
) -> dict[str, Any]:
    """Throwaway_PG chỉ có mọi Migration_File trừ ``007`` (bản sao tạm) và dữ liệu tổng hợp đã commit."""
    data_dir = Path(getattr(throwaway_pg, "data_dir", "") or "")
    assert os.path.normcase(os.path.abspath(data_dir)) != os.path.normcase(os.path.abspath(PERSISTENT_DWH_DIR))

    pre_dir = tmp_path_factory.mktemp("pre_mart_migrations")
    for p in sorted(MIGRATIONS_DIR.glob("*.sql")):
        if int(p.name[:3]) in PRE_MART_NUMBERS:
            shutil.copy2(p, pre_dir / p.name)

    conn = throwaway_pg.connect()
    try:
        result = reused.apply_migrations(conn, pre_dir)
        assert [f.name for f in result.files] == sorted(x.name for x in pre_dir.glob("*.sql"))
        assert [f.status for f in result.files] == ["APPLIED"] * len(PRE_MART_NUMBERS)
        assert VIEW_MIGRATION_NAME not in [f.name for f in result.files]
        _insert_synthetic(conn)
        cur = conn.cursor()
        try:
            cur.execute("SELECT count(*) FROM pg_catalog.pg_namespace WHERE nspname = %s", ("mart",))
            mart_schemas = cur.fetchone()[0]
        finally:
            cur.close()
        conn.rollback()
    finally:
        conn.close()
    assert mart_schemas == 0, "Mart_Schema không được tồn tại trước mart-apply"
    return {"pre_dir": pre_dir}


@pytest.fixture(scope="module")
def applied(throwaway_pg: Any, prepared: dict[str, Any], out_dir: Path) -> dict[str, Any]:
    """``mart_apply`` với Migration_Set thật; ``mart_apply.json`` ghi vào thư mục tạm."""
    path = out_dir / "mart_apply.json"
    deps = LocalDwhDeps(
        load_env=lambda: {},
        migrations_dir=MIGRATIONS_DIR,
        manifest_path=MANIFEST_PATH,
        mart_apply_path=path,
    )
    result = mart_apply(throwaway_pg, deps)
    return {"result": result, "path": path}


def _close(conn: Any) -> None:
    try:
        conn.rollback()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Tests (chạy theo thứ tự khai báo)
# ---------------------------------------------------------------------------


def test_reconcile_refuses_before_mart_apply(
    throwaway_pg: Any, prepared: dict[str, Any], vm: ViewManifest, out_dir: Path
) -> None:
    kpi_path = out_dir / "before" / "kpi_results.json"
    rec_path = out_dir / "before" / "reconciliation.json"
    conn = open_read_only(throwaway_pg)
    try:
        with pytest.raises(ReconcileRefused) as excinfo:
            reconcile(conn, vm, kpi_path=kpi_path, reconciliation_path=rec_path)
    finally:
        _close(conn)
    assert excinfo.value.reason == "MART_NOT_APPLIED"
    assert not kpi_path.exists()
    assert not rec_path.exists()


def test_mart_apply_succeeds_without_row_count_change(applied: dict[str, Any], vm: ViewManifest) -> None:
    result = applied["result"]
    expected_files = sorted(p.name for p in MIGRATIONS_DIR.glob("*.sql"))
    assert [name for name, _ in result.files] == expected_files
    assert VIEW_MIGRATION_NAME == vm.migration
    assert expected_files.count(vm.migration) == 1
    assert [int(n[:3]) for n in expected_files] == [1, 2, 3, 4, 5, 6, 7, 8, 9]
    assert [status for _, status in result.files] == ["APPLIED"] * 9
    assert result.schema_diff == ()
    assert result.view_diff == ()
    assert result.status == "SUCCEEDED", result

    tables = schema_manifest_tables(MANIFEST_PATH)
    assert sorted(result.counts_before) == sorted(tables)
    assert dict(result.counts_after) == dict(result.counts_before)
    assert result.counts_changed == ()
    before = result.counts_before
    assert before["dwh.fact_orders"] == len(_orders())
    assert before["dwh.fact_trades"] == len(_trades())
    assert before["dwh.fact_daily_trading_summary"] == len(_summaries())
    assert before["dwh.dim_member"] == len(_members()) + 1
    assert before["dwh.dim_contract"] == len(_contracts()) + 1

    doc = json.loads(applied["path"].read_text(encoding="utf-8"))
    assert doc["status"] == "SUCCEEDED"
    assert doc["error"] is None
    assert doc["counts_changed"] == []
    assert doc["counts_before"] == doc["counts_after"]
    assert [f["name"] for f in doc["files"]] == expected_files


def _rows_by(rows: list[dict[str, Any]], *keys: str) -> dict[Any, dict[str, Any]]:
    out: dict[Any, dict[str, Any]] = {}
    for r in rows:
        k = r[keys[0]] if len(keys) == 1 else tuple(r[x] for x in keys)
        assert k not in out
        out[k] = r
    return out


def test_reconcile_matches_all_views(
    throwaway_pg: Any, applied: dict[str, Any], vm: ViewManifest, out_dir: Path
) -> None:
    assert applied["result"].ok
    kpi_path = out_dir / "after" / "kpi_results.json"
    rec_path = out_dir / "after" / "reconciliation.json"
    conn = open_read_only(throwaway_pg)
    try:
        result = reconcile(conn, vm, kpi_path=kpi_path, reconciliation_path=rec_path)
    finally:
        _close(conn)

    assert [d.view for d in result.diffs] == list(vm.names)
    assert len(result.diffs) == 6
    assert {d.view: d.status for d in result.diffs} == {n: "MATCHED" for n in vm.names}, [
        d.to_dict() for d in result.diffs if d.status != "MATCHED"
    ]
    assert result.all_matched
    assert all(d.view_rows == d.ref_rows > 0 for d in result.diffs)
    assert result.anchor_date_key == D4

    # Giá trị tính tay từ dữ liệu cố định (độc lập với KPI_Reference).
    rows = result.view_rows
    overview = _rows_by(rows["v_powerbi_trading_overview"], "date_key")
    assert sorted(overview) == sorted({UNK, D1, D2, D3, D4})
    assert sum(r["order_count"] for r in overview.values()) == len(_orders())
    assert sum(r["exec_qty"] for r in overview.values()) == 22
    assert sum(r["match_qty"] for r in overview.values()) == 19
    assert sum(r["trade_row_count"] for r in overview.values()) == len(_trades())
    assert overview[D1]["order_count"] == 3 and overview[D1]["executed_order_count"] == 2
    assert overview[D1]["order_to_trade_ratio"] == Decimal("1.5")
    assert overview[D4]["order_to_trade_ratio"] is None  # không có lệnh khớp
    assert overview[UNK]["full_date"] is None

    share = _rows_by(rows["v_member_market_share"], "member_code")
    m1, m2, m3 = _s(MBR, 1), _s(MBR, 2), _s(MBR, 3)
    assert share[m3]["rank_no"] == 1 and share[m1]["rank_no"] == 2 and share[m2]["rank_no"] == 3
    assert share[m3]["share_ratio"] == Decimal("0.318182")  # 7 / 22
    assert share[m1]["member_name"] == _s(NAME + "m", 1)  # tên phiên bản hiện hành
    unknown = [r for r in share.values() if r["is_unknown_member"]]
    assert len(unknown) == 1 and unknown[0]["rank_no"] is None and unknown[0]["is_top10"] is False
    assert _s(MBR, 4) not in share  # không có lệnh

    activity = _rows_by(rows["v_member_activity"], "date_key", "member_code")
    assert activity[(D1, m1)]["order_count"] == 2  # hai phiên bản của cùng mã
    assert activity[(D3, _s(MBR, 4))]["order_count"] == 0  # chỉ có trong summary

    groups = rows["v_commodity_group_activity"]
    assert sum(r["exec_qty"] for r in groups) == 22
    assert any(r["commodity_group_code"] is None for r in groups)

    ohlc = _rows_by(rows["v_contract_daily_ohlc"], "date_key", "contract_key")
    c1 = ohlc[(D1, 1)]
    assert (c1["open_price"], c1["close_price"], c1["high_price"], c1["low_price"]) == (
        Decimal("99"),
        Decimal("101"),
        Decimal("101"),
        Decimal("99"),
    )
    assert c1["match_qty"] == 3 and c1["trade_row_count"] == 3
    c2 = ohlc[(D1, 2)]
    assert (c2["open_price"], c2["close_price"], c2["high_price"], c2["low_price"]) == (None, None, None, None)
    c3 = ohlc[(D2, 3)]
    assert (c3["open_price"], c3["close_price"], c3["high_price"], c3["low_price"]) == (
        Decimal("65"),
        Decimal("65"),
        Decimal("70"),
        Decimal("65"),
    )

    rec_doc = json.loads(rec_path.read_text(encoding="utf-8"))
    assert rec_doc["status"] == "MATCHED"
    assert rec_doc["anchor_date_key"] == D4
    assert [v["view"] for v in rec_doc["views"]] == list(vm.names)
    for v in rec_doc["views"]:
        assert {"view_rows", "ref_rows", "missing", "extra", "mismatched", "status"} <= set(v)
        assert (v["missing"], v["extra"], v["mismatched"], v["status"]) == (0, 0, 0, "MATCHED")
    kpi_doc = json.loads(kpi_path.read_text(encoding="utf-8"))
    assert sorted(kpi_doc["views"]) == sorted(vm.names)
    assert kpi_doc["anchor_date_key"] == D4


def test_insert_rejected_in_read_only_session(throwaway_pg: Any, applied: dict[str, Any]) -> None:
    conn = open_read_only(throwaway_pg)
    try:
        cur = conn.cursor()
        try:
            with pytest.raises(psycopg2.Error) as excinfo:
                cur.execute(
                    "INSERT INTO dwh.dim_commodity (commodity_key, commodity_code) VALUES (%s, %s)",
                    (99, _s(COM, 99)),
                )
        finally:
            cur.close()
    finally:
        _close(conn)
    assert excinfo.value.pgcode == SQLSTATE_READ_ONLY

    check = throwaway_pg.connect()
    try:
        cur = check.cursor()
        try:
            cur.execute("SELECT count(*) FROM dwh.dim_commodity WHERE commodity_key = %s", (99,))
            assert cur.fetchone()[0] == 0
        finally:
            cur.close()
    finally:
        _close(check)


def test_protected_files_unchanged(baseline_hashes: dict[str, str], applied: dict[str, Any]) -> None:
    after = _digest_tree(_protected_paths())
    changed = sorted(k for k in set(baseline_hashes) | set(after) if baseline_hashes.get(k) != after.get(k))
    assert changed == []
