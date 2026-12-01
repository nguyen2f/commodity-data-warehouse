"""Unit test cho ``dwh_analytics.reconcile.reconcile`` với ``FakeConnection`` (Req 10.3, 10.6, 10.7).

- ``SHOW transaction_read_only = off`` → ``NOT_READ_ONLY`` (lớp con của ``local_dwh.Refused``), không
  đọc dữ liệu, không ghi file.
- Thiếu Mart_Schema hoặc thiếu một view của View_Manifest → ``MART_NOT_APPLIED``, không ghi file.
- Lần chạy đầy đủ chỉ gửi câu lệnh ``SELECT``/``SHOW``, không commit/rollback.
- KPI_Results_File và Reconciliation_File (ghi trong ``tmp_path``) có đủ trường cho mỗi view: số dòng
  view, số dòng tham chiếu, số khóa thiếu, số khóa thừa, số giá trị lệch, trạng thái.

Dòng view và dòng tham chiếu là dữ liệu tổng hợp dựng lúc chạy theo kiểu cột của View_Manifest.
"""

from __future__ import annotations

import json
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from dwh_analytics.local_dwh import Refused
from dwh_analytics.reconcile import ReconcileRefused, reconcile
from dwh_analytics.view_manifest import ViewManifest, ViewSpec, load_view_manifest

from ..conftest import FakeConnection

VIEW_FIELDS = {"view", "view_rows", "ref_rows", "missing", "extra", "mismatched", "status", "samples"}
ON, OFF = "o" + "n", "o" + "ff"


@pytest.fixture(scope="module")
def vm() -> ViewManifest:
    return load_view_manifest()


def _value(col_type: str, i: int) -> Any:
    if col_type in ("integer", "bigint", "smallint"):
        return 20270101 + i if col_type == "integer" else i + 1
    if col_type.startswith("numeric"):
        return Decimal(i + 1) / Decimal(4)
    if col_type == "date":
        return date(2027, 1, 1) + timedelta(days=i)
    if col_type == "boolean":
        return i % 2 == 0
    if col_type.startswith("timestamp"):
        return datetime(2027, 1, 1, 9, 0, 0) + timedelta(minutes=i)
    return "t" + uuid.uuid4().hex[:6]


def _rows(spec: ViewSpec, n: int) -> list[tuple[Any, ...]]:
    return [tuple(_value(c.type, i) for c in spec.columns) for i in range(n)]


class Scenario:
    """Kịch bản database giả: trạng thái read-only, Mart_Schema, view có mặt và dòng của từng view."""

    def __init__(
        self,
        vm: ViewManifest,
        *,
        read_only: str = ON,
        schema_present: bool = True,
        views: tuple[str, ...] | None = None,
        rows: dict[str, list[tuple[Any, ...]]] | None = None,
    ) -> None:
        self.vm = vm
        self.read_only = read_only
        self.schema_present = schema_present
        self.views = vm.names if views is None else views
        self.rows = rows or {}

    def __call__(self, sql: str, params: Any) -> list[Any]:
        if sql.strip().upper().startswith("SHOW"):
            return [(self.read_only,)]
        if "relkind" in sql:
            return [(name,) for name in sorted(self.views)]
        if "pg_namespace" in sql:
            return [(self.vm.schema,)] if self.schema_present else []
        for name in self.vm.names:
            if f'FROM "{self.vm.schema}"."{name}"' in sql:
                return list(self.rows.get(name, []))
        return []  # bảng dwh: DwhData rỗng (tham chiếu là fake)


class Writes:
    def __init__(self) -> None:
        self.paths: list[Path] = []

    def __call__(self, path: Path, text: str) -> None:
        self.paths.append(Path(path))


def _references(vm: ViewManifest, ref_rows: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    return {name: (lambda _d, n=name: [dict(r) for r in ref_rows.get(n, [])]) for name in vm.names}


def _kwargs(vm: ViewManifest, tmp_path: Path, ref_rows: dict[str, list[dict[str, Any]]] | None = None, **extra: Any):
    base = {
        "references": _references(vm, ref_rows or {}),
        "kpi_path": tmp_path / "kpi_results.json",
        "reconciliation_path": tmp_path / "reconciliation.json",
        "now": lambda: datetime(2027, 1, 2, 3, 4, 5),
    }
    base.update(extra)
    return base


# ---------------------------------------------------------------------------
# Từ chối
# ---------------------------------------------------------------------------


def test_not_read_only_is_refused_before_reading(vm: ViewManifest, tmp_path: Path) -> None:
    conn = FakeConnection(results=Scenario(vm, read_only=OFF))
    writes = Writes()
    with pytest.raises(ReconcileRefused) as info:
        reconcile(conn, vm, **_kwargs(vm, tmp_path, writer=writes))
    assert isinstance(info.value, Refused)
    assert info.value.reason == "NOT_READ_ONLY"
    assert conn.statement_kinds == ["show"]
    assert writes.paths == []


def test_missing_mart_schema_is_mart_not_applied(vm: ViewManifest, tmp_path: Path) -> None:
    conn = FakeConnection(results=Scenario(vm, schema_present=False, views=()))
    writes = Writes()
    with pytest.raises(ReconcileRefused) as info:
        reconcile(conn, vm, **_kwargs(vm, tmp_path, writer=writes))
    assert info.value.reason == "MART_NOT_APPLIED"
    assert writes.paths == []
    assert not any(f'"{vm.schema}".' in sql for sql in conn.executed)


def test_missing_view_is_mart_not_applied(vm: ViewManifest, tmp_path: Path) -> None:
    missing = vm.names[-1]
    conn = FakeConnection(results=Scenario(vm, views=vm.names[:-1]))
    writes = Writes()
    with pytest.raises(ReconcileRefused) as info:
        reconcile(conn, vm, **_kwargs(vm, tmp_path, writer=writes))
    assert info.value.reason == "MART_NOT_APPLIED"
    assert missing in (info.value.detail or "")
    assert writes.paths == []


# ---------------------------------------------------------------------------
# Chạy đầy đủ
# ---------------------------------------------------------------------------


def _full_scenario(vm: ViewManifest) -> tuple[Scenario, dict[str, list[dict[str, Any]]], str]:
    """Mọi view khớp tham chiếu, trừ một giá trị lệch ở ``v_powerbi_trading_overview``."""
    rows: dict[str, list[tuple[Any, ...]]] = {}
    refs: dict[str, list[dict[str, Any]]] = {}
    for i, spec in enumerate(vm.views):
        view_rows = _rows(spec, 2 + i % 2)
        rows[spec.name] = view_rows
        refs[spec.name] = [dict(zip(spec.column_names, r)) for r in view_rows]
    bad_view = "v_powerbi_trading_overview"
    refs[bad_view][0]["order_count"] = refs[bad_view][0]["order_count"] + 1
    return Scenario(vm, rows=rows), refs, bad_view


def test_full_run_sends_only_select_and_show(vm: ViewManifest, tmp_path: Path) -> None:
    scenario, refs, _bad = _full_scenario(vm)
    conn = FakeConnection(results=scenario)
    reconcile(conn, vm, **_kwargs(vm, tmp_path, refs, writer=Writes()))
    kinds = conn.statement_kinds
    assert kinds and set(kinds) <= {"select", "show"}
    assert kinds[0] == "show"
    assert conn.commit_count == 0 and conn.rollback_count == 0
    # Mỗi view của manifest được đọc đúng một lần.
    for name in vm.names:
        assert sum(f'FROM "{vm.schema}"."{name}"' in sql for sql in conn.executed) == 1


def test_reconciliation_and_kpi_files_have_all_fields(vm: ViewManifest, tmp_path: Path) -> None:
    scenario, refs, bad_view = _full_scenario(vm)
    conn = FakeConnection(results=scenario)
    result = reconcile(conn, vm, **_kwargs(vm, tmp_path, refs))

    assert not result.all_matched
    statuses = {d.view: d.status for d in result.diffs}
    assert statuses[bad_view] == "MISMATCHED"
    assert all(s == "MATCHED" for v, s in statuses.items() if v != bad_view)

    recon = json.loads((tmp_path / "reconciliation.json").read_text(encoding="utf-8"))
    assert {"generated_at", "anchor_date_key", "status", "views"} <= set(recon)
    assert recon["status"] == "MISMATCHED"
    assert recon["generated_at"] == "2027-01-02T03:04:05"
    assert [v["view"] for v in recon["views"]] == list(vm.names)
    for entry in recon["views"]:
        assert set(entry) == VIEW_FIELDS
        for field in ("view_rows", "ref_rows", "missing", "extra", "mismatched"):
            assert isinstance(entry[field], int) and not isinstance(entry[field], bool)
        assert entry["view_rows"] == len(scenario.rows[entry["view"]])
        assert entry["ref_rows"] == len(refs[entry["view"]])
        assert entry["status"] in ("MATCHED", "MISMATCHED")
    bad = next(v for v in recon["views"] if v["view"] == bad_view)
    assert (bad["missing"], bad["extra"], bad["mismatched"]) == (0, 0, 1)
    assert bad["status"] == "MISMATCHED"
    assert any("order_count" in s for s in bad["samples"])

    kpi = json.loads((tmp_path / "kpi_results.json").read_text(encoding="utf-8"))
    assert {"generated_at", "anchor_date_key", "views"} <= set(kpi)
    assert list(kpi["views"]) == list(vm.names)
    assert kpi["anchor_date_key"] == result.anchor_date_key
    overview = kpi["views"][bad_view]
    assert len(overview) == len(scenario.rows[bad_view])
    first = overview[0]
    assert set(first) == set(vm.view(bad_view).column_names)
    assert isinstance(first["order_qty"], str)  # Decimal → chuỗi
    assert first["full_date"] == date(2027, 1, 1).isoformat()


def test_all_matched_status_and_skip_read_only_check(vm: ViewManifest, tmp_path: Path) -> None:
    scenario, refs, bad_view = _full_scenario(vm)
    refs[bad_view] = [dict(zip(vm.view(bad_view).column_names, r)) for r in scenario.rows[bad_view]]
    conn = FakeConnection(results=scenario)
    result = reconcile(conn, vm, **_kwargs(vm, tmp_path, refs, require_read_only=False, write=False))
    assert result.all_matched
    assert "show" not in conn.statement_kinds
    assert not (tmp_path / "reconciliation.json").exists()
