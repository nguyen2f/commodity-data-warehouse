"""Unit test cho Dashboard_Data (dwh-html-dashboard, Req 4.6, 4.8, 5.1, 5.2, 5.3, 5.5, 7.4).

- KPI_Results_File mẫu dựng trong bộ nhớ: mã thành viên, nhóm, hợp đồng sinh lúc chạy (không phải
  giá trị thật); không đọc ``analytics/local/*.json``.
- ``all.cards`` đúng giá trị định dạng kiểu Việt Nam, Anchor_Date, ``kpi_generated_local`` với múi giờ
  cố định.
- Reconciliation_File ``MISMATCHED``/thiếu, Source_Reconciliation_File thiếu/sai định dạng, nhãn Mua/Bán
  là tên cột, số ``1e15`` sinh đúng cảnh báo.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from dwh_analytics.dashboard_data import (
    DATA_FORMAT,
    DATA_VERSION,
    build_dashboard_data,
    local_time_text,
    summarize_source_recon,
    summarize_view_recon,
)
from dwh_analytics.mockup import COLUMN_SIDE_LABELS, SIDE_LABELS

TZ = timezone(timedelta(hours=7))
GENERATED_AT = datetime(2025, 3, 4, 9, 30, 15, tzinfo=TZ)


def _token(n: int = 6) -> str:
    """Chuỗi ngẫu nhiên sinh lúc chạy (không phải tên hay mã thật)."""
    return uuid.uuid4().hex[:n].upper()


# ---------------------------------------------------------------------------
# KPI_Results_File mẫu
# ---------------------------------------------------------------------------


def _overview(date_key: int, orders: Any, executed: Any, match_qty: Any, trade_rows: Any) -> dict[str, Any]:
    return {
        "date_key": date_key, "order_count": orders, "executed_order_count": executed,
        "order_qty": "0", "exec_qty": "0", "cancel_qty": "0",
        "trade_row_count": trade_rows, "match_qty": match_qty,
    }


def _kpi(overview: list[dict[str, Any]] | None = None, **extra: Any) -> dict[str, Any]:
    if overview is None:
        overview = [
            _overview(20250301, 4, 2, "1000.5", 3),
            _overview(20250303, 2, 1, "2500", 2),
            _overview(-1, 1, 0, "250", 1),
        ]
    doc: dict[str, Any] = {
        "generated_at": "2025-03-04T01:15:00+00:00",
        "anchor_date_key": 20250303,
        "views": {"v_powerbi_trading_overview": overview},
    }
    doc.update(extra)
    return doc


def _build(kpi: dict[str, Any], *, labels: tuple[str, str] = SIDE_LABELS,
           view_recon: Any = None, source_recon: Any = None) -> dict[str, Any]:
    if view_recon is None:
        view_recon = {"status": "MATCHED", "generated_at": "2025-03-04T01:16:00+00:00",
                      "views": [{"status": "MATCHED"}, {"status": "MATCHED"}]}
    return build_dashboard_data(kpi, labels, view_recon, source_recon, generated_at=GENERATED_AT)


# ---------------------------------------------------------------------------
# Thẻ KPI "Tất cả", Anchor_Date, thời điểm
# ---------------------------------------------------------------------------


def test_all_cards_formatted_from_decimal_totals() -> None:
    data = _build(_kpi())
    cards = data["all"]["cards"]
    assert cards["match_qty"] == "3.750,5"
    assert cards["trade_row_count"] == "6"
    assert cards["order_count"] == "7"
    assert cards["executed_order_count"] == "3"
    assert cards["order_to_trade_ratio"] == "2,333333"
    assert data["format"] == DATA_FORMAT and data["version"] == DATA_VERSION
    assert data["warnings"] == []


def test_ratio_card_is_dash_when_no_executed_orders() -> None:
    data = _build(_kpi([_overview(20250301, 5, 0, "0", 0)]))
    assert data["all"]["cards"]["order_to_trade_ratio"] == "—"


def test_anchor_and_generated_times() -> None:
    data = _build(_kpi())
    assert data["anchor_date_key"] == 20250303
    assert data["kpi_generated_at"] == "2025-03-04T01:15:00+00:00"
    assert data["kpi_generated_local"] == "2025-03-04 08:15"
    assert data["generated_at"] == "2025-03-04T09:30:15+07:00"
    assert data["generated_local"] == "2025-03-04 09:30"


def test_anchor_falls_back_to_latest_active_day() -> None:
    kpi = _kpi()
    kpi["anchor_date_key"] = None
    assert _build(kpi)["anchor_date_key"] == 20250303


def test_anchor_none_without_dated_rows() -> None:
    kpi = _kpi([_overview(-1, 1, 1, "5", 1)])
    kpi["anchor_date_key"] = None
    assert _build(kpi)["anchor_date_key"] is None


def test_local_time_text_fixed_timezone() -> None:
    assert local_time_text("2025-12-31T20:05:00Z", TZ) == "2026-01-01 03:05"
    assert local_time_text("2025-06-01T10:00:00", TZ) == "2025-06-01 17:00"  # không múi giờ: coi là UTC
    assert local_time_text("not-a-time", TZ) is None
    assert local_time_text(None, TZ) is None


# ---------------------------------------------------------------------------
# View thiếu hoặc rỗng (Req 4.8)
# ---------------------------------------------------------------------------


def test_missing_views_give_empty_datasets() -> None:
    data = build_dashboard_data({"generated_at": None, "views": {}}, SIDE_LABELS, None, None,
                                generated_at=GENERATED_AT)
    for key in ("members", "groups", "contracts", "days", "member_days", "group_days", "ohlc"):
        assert data[key] == []
    assert data["all"]["members"] == [] and data["all"]["groups"] == []
    assert data["all"]["cards"]["match_qty"] == "0"
    assert data["all"]["cards"]["order_to_trade_ratio"] == "—"
    assert data["anchor_date_key"] is None
    assert data["kpi_generated_local"] is None
    json.dumps(data, allow_nan=False)  # số JSON hữu hạn


def test_member_dictionary_and_rows_from_activity() -> None:
    code_a, code_b = "A" + _token(), "B" + _token()
    name_a = "Thành viên " + _token()
    grp = "G" + _token(3)
    kpi = _kpi()
    kpi["views"].update({
        "v_member_activity": [
            {"date_key": 20250303, "member_code": code_b, "member_name": None, "is_unknown_member": False,
             "order_count": 1, "executed_order_count": 1, "order_qty": "1", "exec_qty": "3",
             "buy_match_qty": "2", "sell_match_qty": "1"},
            {"date_key": 20250301, "member_code": code_a, "member_name": name_a, "is_unknown_member": False,
             "order_count": 2, "executed_order_count": 1, "order_qty": "4", "exec_qty": "5",
             "buy_match_qty": None, "sell_match_qty": "5"},
        ],
        "v_commodity_group_activity": [
            {"date_key": 20250301, "commodity_group_code": None, "order_count": 1, "executed_order_count": 0,
             "exec_qty": "0"},
            {"date_key": 20250301, "commodity_group_code": grp, "order_count": 3, "executed_order_count": 2,
             "exec_qty": "7"},
        ],
    })
    data = _build(kpi)
    assert data["members"] == [[code_a, name_a, False], [code_b, None, False]]
    assert data["member_days"] == [[20250301, 0, 2, 1, 4, 5, 0, 5], [20250303, 1, 1, 1, 1, 3, 2, 1]]
    assert data["groups"] == [grp, None]
    assert data["all"]["groups"] == [[0, 7, 3, 2], [1, 0, 1, 0]]


# ---------------------------------------------------------------------------
# Đối soát view (Req 5.3)
# ---------------------------------------------------------------------------


def test_view_recon_mismatched_warning() -> None:
    recon = {"status": "MISMATCHED", "generated_at": "2025-03-04T01:16:00+00:00",
             "views": [{"status": "MATCHED"}, {"status": "MISMATCHED"}, {"status": "MISMATCHED"}]}
    data = _build(_kpi(), view_recon=recon)
    assert data["status"]["view_recon"] == {
        "state": "MISMATCHED", "mismatched_views": 2, "generated_at": "2025-03-04T01:16:00+00:00"}
    assert "VIEW_RECON_MISMATCHED" in data["warnings"]


def test_view_recon_missing_is_unavailable() -> None:
    data = build_dashboard_data(_kpi(), SIDE_LABELS, None, None, generated_at=GENERATED_AT)
    assert data["status"]["view_recon"]["state"] == "UNAVAILABLE"
    assert "VIEW_RECON_UNAVAILABLE" in data["warnings"]
    assert summarize_view_recon({"views": []})["state"] == "UNAVAILABLE"


# ---------------------------------------------------------------------------
# Đối soát nguồn (Req 5.4, 5.5, 5.6)
# ---------------------------------------------------------------------------


def test_source_recon_missing_is_null() -> None:
    data = _build(_kpi(), source_recon=None)
    assert data["status"]["source_recon"] is None
    assert not any(w.startswith("SOURCE_RECON") for w in data["warnings"])


def test_source_recon_malformed_is_unreadable() -> None:
    data = _build(_kpi(), source_recon={"tables": "x"})
    assert data["status"]["source_recon"] == {"state": "UNREADABLE"}
    assert "SOURCE_RECON_UNREADABLE" in data["warnings"]
    assert summarize_source_recon(["not", "a", "mapping"]) == {"state": "UNREADABLE"}  # type: ignore[arg-type]


def test_source_recon_counts_only() -> None:
    table_names = ["t_" + _token().lower() for _ in range(3)]
    doc = {
        "generated_at": "2025-03-03T23:00:00+00:00", "overall": "WARN", "warnings": [table_names[0]],
        "tables": [
            {"table": table_names[0], "status": "SOURCE_DELETED", "source_deleted_keys": 4},
            {"table": table_names[1], "status": "PASS", "source_deleted_keys": 0},
            {"table": table_names[2], "status": "FAIL", "source_deleted_keys": 1},
        ],
    }
    data = _build(_kpi(), source_recon=doc)
    assert data["status"]["source_recon"] == {
        "state": "OK", "generated_at": "2025-03-03T23:00:00+00:00", "overall": "WARN",
        "source_deleted_tables": 1, "source_deleted_keys": 5, "non_pass_tables": 1,
    }
    assert "SOURCE_RECON_ATTENTION" in data["warnings"]
    text = json.dumps(data, ensure_ascii=False)
    assert not any(name in text for name in table_names)


# ---------------------------------------------------------------------------
# Nhãn Mua/Bán (Req 7.4) và PRECISION_LIMIT (Req 4.6)
# ---------------------------------------------------------------------------


def test_side_labels_confirmed() -> None:
    data = _build(_kpi())
    assert data["side_labels"] == list(SIDE_LABELS)
    assert "SIDE_LABELS_FALLBACK" not in data["warnings"]


def test_side_labels_column_names_fallback() -> None:
    data = _build(_kpi(), labels=COLUMN_SIDE_LABELS)
    assert data["side_labels"] == list(COLUMN_SIDE_LABELS)
    assert "SIDE_LABELS_FALLBACK" in data["warnings"]


def test_side_labels_unexpected_values_replaced() -> None:
    odd = (_token(), _token())
    data = _build(_kpi(), labels=odd)
    assert data["side_labels"] == list(COLUMN_SIDE_LABELS)
    assert "SIDE_LABELS_FALLBACK" in data["warnings"]
    assert not any(x in json.dumps(data) for x in odd)


def test_precision_limit_warning_at_1e15() -> None:
    data = _build(_kpi([_overview(20250301, 1, 1, "1e15", 1)]))
    assert "PRECISION_LIMIT" in data["warnings"]
    assert data["all"]["cards"]["match_qty"] == "1.000.000.000.000.000"
    json.dumps(data, allow_nan=False)


def test_precision_limit_warning_on_unreadable_number() -> None:
    data = _build(_kpi([_overview(20250301, 1, 1, "abc", 1)]))
    assert "PRECISION_LIMIT" in data["warnings"]
    assert data["days"][0][7] == 0


def test_no_precision_warning_just_below_limit() -> None:
    data = _build(_kpi([_overview(20250301, 1, 1, "999999999999999", 1)]))
    assert "PRECISION_LIMIT" not in data["warnings"]
