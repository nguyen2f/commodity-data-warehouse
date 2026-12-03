"""Integration test end-to-end của chế độ ``CAPTURE`` (dwh-etl-update-capture, task 5.6).

Hai Embedded_PG thật (Throwaway_PG) trong thư mục do ``tmp_path_factory`` cấp, không bao giờ là
``warehouse/local/dwh_pg/`` và không kết nối CCP_DB: một server chứa nguồn tổng hợp, một server làm DWH
đích. Nguồn tổng hợp, dòng giả và các helper đọc DWH dùng lại từ ``test_pipeline_end_to_end`` (cùng
Phase1_Snapshot/Source_Mapping_File/``analysis.json`` giả). Trong nguồn tổng hợp, bảng nguồn của
``fact_orders`` có Watermark_Column là thời điểm tạo và một cột thời điểm sửa cuối khác Watermark_Column
nên Extract_Plan chọn cột đó làm Change_Column; các bảng nguồn khác không có Change_Column. Đồng hồ
Pipeline là đồng hồ giả (``Deps.clock``); Lookback_Window mặc định 7 ngày.

Kịch bản (các test chạy theo thứ tự, chia sẻ trạng thái của fixture mức module):

1. Nạp lần đầu (``FULL``): Extract_Plan có Change_Column đúng một bảng; ``etl.etl_change_watermark``
   có đúng một dòng = Change_Column lớn nhất đã trích xuất.
2. Sửa ở nguồn, Watermark_Column giữ nguyên: lệnh A ngoài Lookback_Window có số đo và hợp đồng mới,
   Change_Column tăng; lệnh B có Fact_Grain_Date đúng bằng Lookback_Bound, số đo mới, Change_Column
   không đổi; lệnh C ngoài Lookback_Window, số đo mới, Change_Column không đổi; khớp lệnh D (bảng không
   có Change_Column) trong Lookback_Window, số đo mới. ``run`` (``CAPTURE``): A, B, D cập nhật; C giữ giá
   trị cũ; số dòng Fact không đổi; dòng đọc lại không đổi giữ cột kiểm toán; tổng hợp ngày khớp mô hình
   (gồm tổ hợp cũ và mới của A); ``rows_extracted`` gồm dòng đọc lại; watermark chính không đổi,
   Change_Watermark tiến.
3. ``run`` lần nữa: nội dung mọi bảng, cột kiểm toán của dòng Fact và hai bảng watermark không đổi.
4. Backfill: C được sửa; ``etl.etl_watermark`` và ``etl.etl_change_watermark`` không đổi (kể cả
   ``updated_at``).
5. ``full_reload`` đọc lại mọi dòng ``dim_member`` không đổi: số phiên bản không đổi; Change_Watermark
   không đổi.
5b. PA-UC-15: lệnh có ``contract_key = -1`` được gán hợp đồng thật ở một Job_Run commit ``fact_orders``
   rồi lỗi trước bước tổng hợp → tổ hợp cũ mồ côi; lần chạy sau xóa nó (``summary_orphans_deleted``
   = 1), tổng hợp khớp Fact, tổng ``order_count``/``trade_row_count`` bằng số dòng Fact; chạy lại không
   đổi.
6. Migration_Set ``001``–``009`` áp dụng hai lần: catalog khớp Schema_Manifest, lần hai không đổi
   schema hay dữ liệu.

File không chứa tên nguồn thật, host, IP hay mật khẩu; tên cột tổng hợp được ghép lúc chạy.

**Validates: Requirements 5.3, 5.4, 7.1, 7.2, 7.3, 7.4, 8.2, 10.2, 10.3, 10.5**
"""

from __future__ import annotations

import importlib
import json
import os
import secrets
import time
from collections.abc import Iterator, Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from etl_pipeline.dwh_target import PersistentEmbeddedTarget, apply_migrations, make_target, verify_schema
from etl_pipeline.paths import ETL_LOCAL_DIR, MANIFEST_PATH, MIGRATIONS_DIR, PERSISTENT_DWH_DIR
from etl_pipeline.pipeline import PipelineRun
from tests.integration.test_pipeline_end_to_end import (
    LEFTOVER_WAIT_S,
    LOAD_TABLES,
    POLL_S,
    SPECS,
    Lab,
    MutableClock,
    _as_day,
    _assert_failed_run,
    _assert_summary_matches_facts,
    _fail_on,
    _endpoint,
    _leftover,
    _norm,
    _order,
    _passes_l1,
    _start_or_fail,
    assert_connections_closed,
    assert_succeeded,
    build_inputs,
    checked,
    digest,
    expected_watermarks,
    initial_rows,
    member_versions,
    query,
    watermark_rows,
)

pytestmark = pytest.mark.embedded_pg

T = datetime.fromisoformat
ORD, EVT, TRD = "syn_ord", "syn_evt", "syn_trd"
CHG = "s_" + "source_" + "last_change"  # Change_Column tổng hợp của bảng nguồn lệnh (ghép lúc chạy)
FACT_SOURCES = (ORD, EVT, TRD)

RUN1_CLOCK = datetime(2026, 3, 9, 1, 0)
LOOKBACK_BOUND = date(2026, 3, 2)  # ngày UTC của RUN1_CLOCK trừ 7 ngày (Lookback_Window mặc định)

# Lệnh thêm vào nguồn tổng hợp: Fact_Grain_Date ngoài Lookback_Window của lần chạy thứ hai.
ORDER_A, ORDER_C = "O20", "O21"
ORDER_B = "O02"  # Fact_Grain_Date = LOOKBACK_BOUND (biên, được đọc lại)
TRADE_D = "T03"  # bảng nguồn khớp lệnh không có Change_Column; Fact_Grain_Date trong Lookback_Window
EXTRA_ORDERS = (
    _order(ORDER_A, "2026-02-10", "2026-02-10 10:00:00", "A01", "K01"),
    _order(ORDER_C, "2026-02-11", "2026-02-11 10:00:00", "A01", "K01"),
)
A_CHANGED_AT = T("2026-03-09 08:00:00")

FACT_KEYS = {"fact_orders": "order_id", "fact_order_events": "source_event_id", "fact_trades": "trade_id"}


@pytest.fixture(scope="module")
def lab(tmp_path_factory: pytest.TempPathFactory, reused: Any) -> Iterator[Lab]:
    tmp = tmp_path_factory.mktemp("uc_e2e")
    src_dir, dwh_dir = tmp / "src_pg", tmp / "dwh_pg"
    assert _norm(dwh_dir) != _norm(PERSISTENT_DWH_DIR) and _norm(src_dir) != _norm(PERSISTENT_DWH_DIR)
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8-sig"))
    lab = Lab(tmp=tmp, inputs=build_inputs(manifest), reused=reused, src=PersistentEmbeddedTarget(src_dir),
              clock=MutableClock(RUN1_CLOCK))
    targets: list[PersistentEmbeddedTarget] = [lab.src]
    real_plan = ETL_LOCAL_DIR / "extract_plan.json"
    real_plan_state = real_plan.stat().st_mtime_ns if real_plan.exists() else None
    with pytest.MonkeyPatch.context() as mp:
        for name in list(os.environ):
            if name.upper().startswith("PG"):
                mp.delenv(name, raising=False)
        try:
            _start_or_fail(lab, lab.src)  # không khởi chạy được → pytest.fail kèm nguyên nhân (Req 10.5)
            conn = lab.src_conn()
            try:
                host, port, user, dbname = _endpoint(conn)
            finally:
                conn.close()
            db_target_cls = importlib.import_module("dwh_discovery.models").DbTarget
            lab.password = "pw-" + secrets.token_hex(8)  # server tổng hợp dùng trust; chỉ để kiểm che
            lab.ccp_cfg = SimpleNamespace(
                ccp=db_target_cls(host=host, port=port, dbname=dbname, user=user, password=lab.password),
                secrets=[lab.password],
            )
            lab.dwh = make_target(lab.ccp_cfg, None, data_dir=dwh_dir)
            assert isinstance(lab.dwh, PersistentEmbeddedTarget)
            targets.append(lab.dwh)
            _start_or_fail(lab, lab.dwh)
            lab.create_source()
            rows = initial_rows()
            rows[ORD] = [*rows[ORD], *EXTRA_ORDERS]
            for table, table_rows in rows.items():
                lab.insert(table, table_rows)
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
# Đọc DWH (chỉ SELECT) và mô hình kỳ vọng
# ---------------------------------------------------------------------------


def change_watermark_rows(lab: Lab) -> list[tuple[Any, ...]]:
    return query(lab, "SELECT table_name, change_column, last_change_value, last_change_type, updated_at "
                      "FROM etl.etl_change_watermark ORDER BY table_name")


def fact_audit(lab: Lab) -> dict[tuple[str, str], tuple[Any, Any]]:
    """``(bảng, khóa nghiệp vụ) → (dwh_updated_at, dwh_job_id)`` của mọi dòng Fact."""
    out: dict[tuple[str, str], tuple[Any, Any]] = {}
    for table, key in FACT_KEYS.items():
        for k, upd, job in query(lab, f"SELECT {key}::text, dwh_updated_at, dwh_job_id FROM dwh.{table}"):
            out[(table, k)] = (upd, job)
    return out


def max_change_value(source: Mapping[str, Sequence[Mapping[str, Any]]]) -> datetime:
    spec = next(s for s in SPECS if s.table == ORD)
    return max(r[CHG] for r in source[ORD] if _passes_l1(spec, r) and r.get(CHG) is not None)


def capture_rows(source: Mapping[str, Sequence[Mapping[str, Any]]], watermarks: Mapping[str, datetime],
                 change_wm: datetime | None, lookback: date) -> int:
    """Số dòng một ``run`` đọc: bảng có Fact_Grain_Date theo ``CAPTURE`` (L1 và ít nhất một trong ba
    điều kiện), bảng khác theo ``INCREMENTAL`` (``watermark > giá trị đã lưu``)."""
    n = 0
    for spec in SPECS:
        wm_value = watermarks.get(spec.table)
        for r in source[spec.table]:
            newer = r.get(spec.wm) is not None and wm_value is not None and r[spec.wm] > wm_value
            if spec.grain is None:
                n += newer
                continue
            if not _passes_l1(spec, r):
                continue
            in_window = r.get(spec.grain) is not None and _as_day(r[spec.grain]) >= lookback
            changed = (spec.table == ORD and change_wm is not None and r.get(CHG) is not None
                       and r[CHG] > change_wm)
            n += newer or in_window or changed
    return n


def order_row(lab: Lab, order_id: str) -> tuple[Any, ...]:
    rows = query(lab, "SELECT o.exec_qty, c.contract_code FROM dwh.fact_orders o "
                      "JOIN dwh.dim_contract c USING (contract_key) WHERE o.order_id = %s", (order_id,))
    assert len(rows) == 1, order_id
    return rows[0]


def trade_qty(lab: Lab, trade_id: str) -> Decimal:
    rows = query(lab, "SELECT match_qty FROM dwh.fact_trades WHERE trade_id = %s", (trade_id,))
    assert len(rows) == 1, trade_id
    return rows[0][0]


def catalog(lab: Lab) -> list[tuple[Any, ...]]:
    return query(lab, "SELECT table_schema, table_name, column_name, data_type, is_nullable, column_default "
                      "FROM information_schema.columns WHERE table_schema IN ('dwh', 'etl') ORDER BY 1, 2, 3")


def run_ok(lab: Lab, **kwargs: Any) -> PipelineRun:
    run = checked(lab, lab.run(**kwargs))
    assert_succeeded(lab, run)
    return run


# ---------------------------------------------------------------------------
# 1. Nạp lần đầu
# ---------------------------------------------------------------------------


def test_first_run_initialises_change_watermark(lab: Lab) -> None:
    run = run_ok(lab)
    assert {t: run.result.capture_modes[t] for t in FACT_SOURCES} == {t: "FULL" for t in FACT_SOURCES}

    plan = json.loads((lab.tmp / "local" / "extract_plan.json").read_text(encoding="utf-8"))
    change_of = {tp["logical"]: tp["change_column"] for tp in plan["tables"]}
    assert change_of == {s.table: (CHG if s.table == ORD else None) for s in SPECS}
    ord_plan = next(tp for tp in plan["tables"] if tp["logical"] == ORD)
    assert CHG in {c["name"] for c in ord_plan["columns"]}

    rows = change_watermark_rows(lab)
    assert [(r[0], r[1], r[3]) for r in rows] == [(ORD, CHG, "TIMESTAMP")]
    assert T(rows[0][2]) == max_change_value(lab.source)
    assert run.result.change_watermarks == {ORD: rows[0][2]}
    assert watermark_rows(lab) and {r[0]: T(r[2]) for r in watermark_rows(lab)} == expected_watermarks(lab.source)
    assert order_row(lab, ORDER_A) == (None, "K01") and order_row(lab, ORDER_C) == (None, "K01")
    _assert_summary_matches_facts(lab)
    lab.stages.add("first")


# ---------------------------------------------------------------------------
# 2. Bắt cập nhật muộn bằng CAPTURE
# ---------------------------------------------------------------------------


def test_capture_updates_late_changes(lab: Lab) -> None:
    lab.require("first")
    before = digest(lab)
    audit_before = fact_audit(lab)
    wm_before = watermark_rows(lab)
    stored_wm = {r[0]: T(r[2]) for r in wm_before}
    stored_cw = T(change_watermark_rows(lab)[0][2])
    old_d_qty = trade_qty(lab, TRADE_D)

    # Sửa ở nguồn; Watermark_Column của mọi dòng giữ nguyên.
    lab.update(ORD, ORDER_A, {"s_exec_qty": Decimal(4), "x_symbol": "K02", CHG: A_CHANGED_AT})
    lab.update(ORD, ORDER_B, {"s_exec_qty": Decimal(2)})
    lab.update(ORD, ORDER_C, {"s_exec_qty": Decimal(3)})
    lab.update(TRD, TRADE_D, {"s_match_qty": old_d_qty + 1})
    assert expected_watermarks(lab.source) == stored_wm
    expected_extracted = capture_rows(lab.source, stored_wm, stored_cw, LOOKBACK_BOUND)

    run = run_ok(lab)
    assert run.result.capture_modes == {
        s.table: ("CAPTURE" if s.table in FACT_SOURCES else "INCREMENTAL") for s in SPECS
    }
    assert run.result.rows_extracted == expected_extracted  # gồm dòng đọc lại (PA-UC-11)
    assert run.result.rows_extracted > 1

    # A (Change_Column tăng), B (biên Lookback_Window), D (Lookback, bảng không Change_Column) cập nhật.
    assert order_row(lab, ORDER_A) == (Decimal(4), "K02")
    assert order_row(lab, ORDER_B)[0] == Decimal(2)
    assert trade_qty(lab, TRADE_D) == old_d_qty + 1
    # C: ngoài Lookback_Window, Change_Column không tăng → giữ giá trị cũ.
    assert order_row(lab, ORDER_C) == (None, "K01")

    after = digest(lab)
    for table in LOAD_TABLES:
        if table != "fact_daily_trading_summary":
            assert after[table][0] == before[table][0], table  # không sinh trùng
    # Dòng đọc lại không đổi giữ cột kiểm toán; dòng đổi mang job_id của lần chạy này.
    audit_after = fact_audit(lab)
    assert set(audit_after) == set(audit_before)
    changed = {("fact_orders", ORDER_A), ("fact_orders", ORDER_B), ("fact_trades", TRADE_D)}
    for key, value in audit_after.items():
        if key in changed:
            assert value[1] == run.result.job_id, key
        else:
            assert value == audit_before[key], key
    # Tổng hợp ngày tính lại cho tổ hợp cũ và mới của A, và tổ hợp của D.
    _assert_summary_matches_facts(lab)
    assert query(lab, "SELECT count(*) FROM dwh.fact_daily_trading_summary s "
                      "JOIN dwh.dim_contract c USING (contract_key) "
                      "WHERE s.summary_date_key = 20260210 AND c.contract_code = 'K01'") == [(0,)]

    # Watermark chính không đổi (kể cả updated_at); Change_Watermark tiến tới giá trị mới của A.
    assert watermark_rows(lab) == wm_before
    cw = change_watermark_rows(lab)
    assert [(r[0], r[1]) for r in cw] == [(ORD, CHG)] and T(cw[0][2]) == A_CHANGED_AT
    assert_connections_closed(lab)
    lab.stages.add("capture")


# ---------------------------------------------------------------------------
# 3. Idempotent: chạy lại trên cùng nguồn
# ---------------------------------------------------------------------------


def test_capture_rerun_is_idempotent(lab: Lab) -> None:
    lab.require("capture")
    before = digest(lab)
    audit_before = fact_audit(lab)
    wm_before, cw_before = watermark_rows(lab), change_watermark_rows(lab)
    expected_extracted = capture_rows(lab.source, {r[0]: T(r[2]) for r in wm_before}, T(cw_before[0][2]),
                                      LOOKBACK_BOUND)

    run = run_ok(lab)
    assert run.result.rows_extracted == expected_extracted
    assert digest(lab) == before
    assert fact_audit(lab) == audit_before  # IS DISTINCT FROM: không ghi dòng không đổi
    assert watermark_rows(lab) == wm_before
    assert change_watermark_rows(lab) == cw_before
    assert order_row(lab, ORDER_C) == (None, "K01")
    lab.stages.add("idempotent")


# ---------------------------------------------------------------------------
# 4. Backfill sửa dòng ngoài Lookback_Window, không ghi watermark nào
# ---------------------------------------------------------------------------


def test_backfill_repairs_without_touching_watermarks(lab: Lab) -> None:
    lab.require("idempotent")
    wm_before, cw_before = watermark_rows(lab), change_watermark_rows(lab)

    run = run_ok(lab, start=date(2026, 1, 1), end=date(2026, 12, 31))
    assert run.mode == "BACKFILL"
    assert set(run.result.capture_modes.values()) == {"RANGE"}
    assert order_row(lab, ORDER_C) == (Decimal(3), "K01")
    assert watermark_rows(lab) == wm_before
    assert change_watermark_rows(lab) == cw_before
    _assert_summary_matches_facts(lab)
    lab.stages.add("backfill")


# ---------------------------------------------------------------------------
# 5. SCD2: đọc lại dòng members không đổi không tạo phiên bản
# ---------------------------------------------------------------------------


def test_reread_unchanged_members_keeps_versions(lab: Lab) -> None:
    lab.require("backfill")
    before = digest(lab)
    versions = member_versions(lab)
    cw_before = change_watermark_rows(lab)

    run = run_ok(lab, full_reload=True)
    assert run.result.rows_extracted >= len(lab.source["syn_mem"])
    assert member_versions(lab) == versions
    assert digest(lab) == before
    assert change_watermark_rows(lab) == cw_before  # FULL: max(cũ, max đã đọc) = cũ → không ghi
    lab.stages.add("scd2")


# ---------------------------------------------------------------------------
# 5b. PA-UC-15: tổ hợp tổng hợp mồ côi sau khi dòng Fact đổi tổ hợp ở Job_Run lỗi
# ---------------------------------------------------------------------------

ORDER_E = "O22"
E_DATE_KEY = 20260305  # trong Lookback_Window của RUN1_CLOCK


def _summary_at(lab: Lab, date_key: int) -> list[tuple[Any, ...]]:
    return query(lab, "SELECT contract_key, member_key, order_count, trade_row_count "
                      "FROM dwh.fact_daily_trading_summary WHERE summary_date_key = %s ORDER BY 1, 2", (date_key,))


def _orphan_count(lab: Lab) -> int:
    return query(lab, "SELECT count(*) FROM dwh.fact_daily_trading_summary s WHERE NOT EXISTS ("
                      "SELECT 1 FROM dwh.fact_orders o WHERE o.trade_date_key = s.summary_date_key "
                      "AND o.contract_key = s.contract_key AND o.member_key = s.member_key) AND NOT EXISTS ("
                      "SELECT 1 FROM dwh.fact_trades t WHERE t.trade_date_key = s.summary_date_key "
                      "AND t.contract_key = s.contract_key AND t.member_key = s.member_key)")[0][0]


def test_rekeyed_fact_leaves_no_orphan_summary(lab: Lab) -> None:
    lab.require("scd2")
    # Lệnh E với mã hợp đồng chưa có trong Dimension → contract_key = -1.
    lab.insert(ORD, [_order(ORDER_E, "2026-03-05", "2026-03-08 12:00:00", "A01", "KZZ")])
    run_ok(lab)
    rows = query(lab, "SELECT contract_key FROM dwh.fact_orders WHERE order_id = %s", (ORDER_E,))
    assert rows == [(-1,)]
    assert any(r[0] == -1 and r[2] == 1 for r in _summary_at(lab, E_DATE_KEY))
    _assert_summary_matches_facts(lab)

    # E được gán hợp đồng thật; Job_Run commit fact_orders rồi lỗi trước bước tổng hợp.
    lab.update(ORD, ORDER_E, {"x_symbol": "K01", CHG: T("2026-03-09 09:00:00")})
    failed = checked(lab, lab.run(before_commit=_fail_on("fact_trades")))
    _assert_failed_run(lab, failed, "fact_trades")
    rows = query(lab, "SELECT contract_key FROM dwh.fact_orders WHERE order_id = %s", (ORDER_E,))
    assert rows and rows[0][0] != -1
    assert _orphan_count(lab) == 1  # tổ hợp cũ (-1) không còn dòng Fact nào

    # Lần sau: dòng E đã mang khóa mới nên tổ hợp cũ không vào affected_keys; dọn mồ côi vẫn xóa nó.
    run = run_ok(lab)
    assert run.result.summary_orphans_deleted == 1
    assert _orphan_count(lab) == 0
    assert all(r[0] != -1 for r in _summary_at(lab, E_DATE_KEY))
    _assert_summary_matches_facts(lab)
    totals = query(lab, "SELECT (SELECT sum(order_count) FROM dwh.fact_daily_trading_summary), "
                        "(SELECT count(*) FROM dwh.fact_orders), "
                        "(SELECT sum(trade_row_count) FROM dwh.fact_daily_trading_summary), "
                        "(SELECT count(*) FROM dwh.fact_trades)")[0]
    assert totals[0] == totals[1] and totals[2] == totals[3]

    # Chạy lại: không còn gì để dọn, nội dung không đổi.
    before = digest(lab)
    again = run_ok(lab)
    assert again.result.summary_orphans_deleted == 0
    assert digest(lab) == before
    lab.stages.add("orphan")


# ---------------------------------------------------------------------------
# 6. Migration_Set 001–009 áp dụng hai lần
# ---------------------------------------------------------------------------


def test_migration_set_reapply_is_idempotent(lab: Lab) -> None:
    lab.require("scd2")
    names = sorted(p.name for p in MIGRATIONS_DIR.glob("*.sql"))
    assert [n[:3] for n in names] == [f"{i:03d}" for i in range(1, 10)]
    assert "008_create_change_watermark.sql" in names
    assert names[-1] == "009_widen_source_key_columns.sql"
    before_catalog, before_digest = catalog(lab), digest(lab)
    wm_before, cw_before = watermark_rows(lab), change_watermark_rows(lab)

    for _ in range(2):
        assert lab.dwh is not None
        conn = lab.dwh.connect(application_name="uc_e2e_migrate")
        try:
            result = apply_migrations(conn, MIGRATIONS_DIR)
            assert result.ok
            assert [f.name for f in result.files] == names
            assert verify_schema(conn, MANIFEST_PATH) == []
        finally:
            conn.close()
        assert catalog(lab) == before_catalog
        assert digest(lab) == before_digest
        assert watermark_rows(lab) == wm_before
        assert change_watermark_rows(lab) == cw_before
    assert any(r[:2] == ("etl", "etl_change_watermark") for r in before_catalog)
