"""``run_pipeline`` không thay đổi ``discovery/`` và ``warehouse/`` (task 12.4, Requirement 22).

Chạy ``pipeline.run_pipeline_detailed`` thật vào một Embedded_PG bền thật (``pgserver``) có data dir
trong ``tmp_path`` (không phải ``warehouse/local/dwh_pg/``), trên một bản sao repo tạm:

- Migration_Set và Schema_Manifest được chép sang ``<tmp>/repo/warehouse/``; Extract_Plan và
  Local_Work_Dir nằm trong ``<tmp>/repo/etl/local/``. Repo tạm không có ``.env``; cấu hình là
  ``ResolvedConfig()`` rỗng nên không đọc ``.env`` thật, không có ``CCP_DB_*``/``DWH_DB_*``.
- Nguồn là ``FakeSourceReader`` dựng từ dòng tổng hợp trong bộ nhớ (không kết nối CCP_DB). Phase1_Snapshot,
  Source_Mapping_File và ``analysis`` là dict tổng hợp: mọi tên schema/bảng/cột nguồn có tiền tố
  ``sx_``, không phải tên nguồn thật.
- ``git`` là ``FakeGitRunner``; Pipeline không được gọi lệnh git nào.

Module Phase 1/Phase 2 vẫn được import từ ``discovery/`` và ``warehouse/`` thật qua
``reuse.load_reused_modules`` (chính là hai thư mục phải giữ nguyên). Trước khi chạy, test bỏ
``dwh_discovery``/``dwh_warehouse`` khỏi ``sys.modules`` và đặt ``sys.dont_write_bytecode = False`` để
import thật sự diễn ra và loader phải tự bật lại cờ; nếu không, Python sẽ ghi ``__pycache__`` vào
hai thư mục đó và test fail (Req 22.1).

Ảnh chụp trước/sau gồm mọi file (đường dẫn, kích thước, ``mtime_ns``, sha256) và mọi thư mục (đường
dẫn, ``mtime_ns``) dưới ``discovery/`` (không loại trừ gì) và ``warehouse/`` (chỉ trừ
``warehouse/local/``, Local_Only_Artifact theo task 12.4) (Req 22.2). Sau lần chạy, schema DWH vẫn
khớp Schema_Manifest: luồng ETL không chạy DDL ngoài Migration_Set (Req 22.3). Smoke import: mọi
module của ``dwh_warehouse``/``dwh_discovery`` import được từ thư mục thật và mọi file test Phase 2
biên dịch được (trong bộ nhớ, không ghi bytecode); bước này nằm trước ảnh chụp sau nên cũng được
kiểm là không ghi gì.

Chỉ khởi chạy server một lần. Teardown (``finally``) luôn dừng DWH_Target và xác nhận không còn tiến
trình ``postgres`` nào của data dir tạm. Không xóa đệ quy gì: thư mục tạm do pytest quản lý.

**Validates: Requirements 22.1, 22.2, 22.3**
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import importlib
import json
import os
import pkgutil
import shutil
import sys
import time
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

# Import trước mọi module ETL mà Pipeline nạp trễ, để khi test tắt cờ ``dont_write_bytecode`` chỉ còn
# module Phase 1/Phase 2 là được import mới (không sinh ``__pycache__`` trong ``etl/``).
import etl_pipeline.report_p3  # noqa: F401
import etl_pipeline.source_reader  # noqa: F401
from etl_pipeline import dwh_target as dwh_target_mod
from etl_pipeline import source_reader as source_reader_mod
from etl_pipeline.dwh_target import DwhTargetError, PersistentEmbeddedTarget, verify_schema
from etl_pipeline.paths import (
    DISCOVERY_DIR,
    ETL_LOCAL_DIR,
    MANIFEST_PATH,
    MIGRATIONS_DIR,
    PERSISTENT_DWH_DIR,
    REPO_ROOT,
    WAREHOUSE_DIR,
)
from etl_pipeline.pipeline import LOAD_ORDER, Deps, ResolvedConfig, run_pipeline_detailed
from etl_pipeline.reuse import PHASE1_PACKAGE, PHASE2_PACKAGE
from tests.conftest import FakeClock, FakeGitRunner, FakeSourceReader

pytestmark = pytest.mark.embedded_pg

WAREHOUSE_EXCLUDED_TOP = frozenset({"local"})  # warehouse/local/ (Local_Only_Artifact, task 12.4)
POSTGRES_NAMES = frozenset({"postgres", "postgres.exe"})
LEFTOVER_WAIT_S = 15.0
POLL_S = 0.2

# ---------------------------------------------------------------------------
# Ảnh chụp cây thư mục
# ---------------------------------------------------------------------------


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def snapshot_tree(root: Path, exclude_top: frozenset[str] = frozenset()) -> dict[str, tuple[Any, ...]]:
    """``rel_path -> entry`` cho ``root``, mọi thư mục con và mọi file (không theo symlink).

    ``exclude_top``: tên mục ngay dưới ``root`` bị bỏ qua cùng toàn bộ nội dung của nó.
    """
    out: dict[str, tuple[Any, ...]] = {".": ("dir", root.lstat().st_mtime_ns)}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(dirpath)
        if base == root:
            dirnames[:] = [d for d in dirnames if d not in exclude_top]
            filenames = [f for f in filenames if f not in exclude_top]
        for name in dirnames:
            p = base / name
            out[p.relative_to(root).as_posix()] = ("dir", p.lstat().st_mtime_ns)
        for name in filenames:
            p = base / name
            st = p.lstat()
            out[p.relative_to(root).as_posix()] = ("file", st.st_size, st.st_mtime_ns, _sha256(p))
    return out


def describe_changes(before: dict[str, tuple], after: dict[str, tuple]) -> list[str]:
    changes = [f"added {k}" for k in sorted(after.keys() - before.keys())]
    changes += [f"removed {k}" for k in sorted(before.keys() - after.keys())]
    changes += [f"changed {k}" for k in sorted(before.keys() & after.keys()) if before[k] != after[k]]
    return changes


def pycache_dirs(snap: dict[str, tuple]) -> set[str]:
    return {k for k, v in snap.items() if v[0] == "dir" and Path(k).name == "__pycache__"}


def snapshot_prior_phases() -> dict[str, dict[str, tuple[Any, ...]]]:
    return {
        "discovery": snapshot_tree(DISCOVERY_DIR),
        "warehouse": snapshot_tree(WAREHOUSE_DIR, WAREHOUSE_EXCLUDED_TOP),
    }


# ---------------------------------------------------------------------------
# Theo dõi tiến trình postgres của data dir tạm
# ---------------------------------------------------------------------------


def _norm(value: object) -> str:
    return os.path.normcase(os.path.normpath(str(value)))


def _dir_forms(data_dir: Path) -> frozenset[str]:
    forms = {_norm(data_dir), _norm(os.path.abspath(data_dir))}
    with contextlib.suppress(OSError):
        forms.add(_norm(data_dir.resolve()))
    return frozenset(forms)


def _postmaster_pid(data_dir: Path) -> int | None:
    try:
        first = (data_dir / "postmaster.pid").read_text(encoding="utf-8", errors="replace").splitlines()[0]
        return int(first.strip())
    except (OSError, IndexError, ValueError):
        return None


def _track(data_dir: Path) -> set[tuple[int, float]]:
    """``(pid, create_time)`` của postmaster trong ``postmaster.pid`` và mọi tiến trình con."""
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


def _leftover(tracked: set[tuple[int, float]], forms: frozenset[str]) -> list[str]:
    """Tiến trình ``postgres`` còn sống: PID đã theo dõi (cùng thời điểm tạo) hoặc có data dir trong
    dòng lệnh."""
    import psutil

    left: list[str] = []
    for pid, created in sorted(tracked):
        try:
            proc = psutil.Process(pid)
            if proc.create_time() != created or proc.status() == psutil.STATUS_ZOMBIE:
                continue
            if proc.name().lower() in POSTGRES_NAMES:
                left.append(f"pid={pid}")
        except psutil.NoSuchProcess:
            continue
        except psutil.Error as exc:
            left.append(f"pid={pid} ({type(exc).__name__})")
    for proc in psutil.process_iter(["name", "cmdline"]):
        try:
            if (proc.info.get("name") or "").lower() not in POSTGRES_NAMES:
                continue
            args = proc.info.get("cmdline") or []
        except psutil.Error:
            continue
        if any(form in _norm(arg) for arg in args for form in forms):
            tag = f"pid={proc.pid}"
            if not any(item.startswith(tag) for item in left):
                left.append(f"{tag} (cmdline)")
    return left


def _wait_no_leftover(tracked: set[tuple[int, float]], forms: frozenset[str]) -> list[str]:
    deadline = time.monotonic() + LEFTOVER_WAIT_S
    while True:
        left = _leftover(tracked, forms)
        if not left or time.monotonic() >= deadline:
            return left
        time.sleep(POLL_S)


class TrackingTarget(PersistentEmbeddedTarget):
    """``PersistentEmbeddedTarget`` thật; đếm số lần khởi chạy server và ghi lại tiến trình postgres."""

    def __init__(self, data_dir: Path, registry: dict[str, Any]) -> None:
        super().__init__(data_dir)
        self.registry = registry

    def start(self):  # type: ignore[override]
        status = super().start()
        if not status.reused:
            self.registry["starts"] += 1
        self.registry["tracked"] |= _track(self.data_dir)
        return status


def stop_and_check(data_dir: Path, targets: list[PersistentEmbeddedTarget], tracked: set[tuple[int, float]]) -> list[str]:
    """Dừng mọi đối tượng đã tạo rồi một đối tượng mới (đọc ``postmaster.pid``); trả các vấn đề."""
    problems: list[str] = []
    for t in [*targets, PersistentEmbeddedTarget(data_dir)]:
        try:
            res = t.stop()
        except Exception as exc:  # noqa: BLE001
            problems.append(f"stop raise {type(exc).__name__}: {exc}")
            continue
        if not res.stopped:
            problems.append(f"stop không xác nhận: method={res.method} error={res.error}")
    left = _wait_no_leftover(tracked, _dir_forms(data_dir))
    if left:
        problems.append(f"còn tiến trình postgres của data dir tạm: {left}")
    if (data_dir / "postmaster.pid").exists():
        problems.append("postmaster.pid còn tồn tại sau teardown")
    return problems


def _clear_libpq_env(mp: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.upper().startswith("PG"):
            mp.delenv(name, raising=False)


# ---------------------------------------------------------------------------
# Repo tạm và đầu vào tổng hợp (mọi tên nguồn có tiền tố ``sx_``, dựng lúc chạy)
# ---------------------------------------------------------------------------


def build_tmp_repo(root: Path) -> tuple[Path, Path]:
    """Chép Migration_Set và Schema_Manifest sang ``root``; trả ``(migrations_dir, manifest_path)``."""
    if not MIGRATIONS_DIR.is_dir() or not MANIFEST_PATH.is_file():
        pytest.fail("thiếu Migration_Set hoặc Schema_Manifest của Phase 2", pytrace=False)
    mig = root / MIGRATIONS_DIR.relative_to(REPO_ROOT)
    mig.mkdir(parents=True)
    for src in sorted(MIGRATIONS_DIR.iterdir()):
        if src.is_file():
            shutil.copyfile(src, mig / src.name)
    manifest = root / MANIFEST_PATH.relative_to(REPO_ROOT)
    shutil.copyfile(MANIFEST_PATH, manifest)
    assert not (root / ".env").exists()
    return mig, manifest


SCHEMA = "sx_src"
VARCHAR = "character varying(20)"
TS = "timestamp without time zone"
NUM = "numeric"
WM = "c_chg"  # cột watermark của mọi bảng nguồn tổng hợp

# bảng nguồn -> [(cột, type_sql)]
SOURCE_TABLES: dict[str, list[tuple[str, str]]] = {
    "sx_cmd": [("c_code", VARCHAR), ("c_name", VARCHAR), (WM, TS)],
    "sx_ctr": [("c_code", VARCHAR), ("c_name", VARCHAR), ("c_cmd", VARCHAR), (WM, TS)],
    "sx_mbr": [("c_code", "character varying(10)"), ("c_name", VARCHAR), ("c_company", VARCHAR),
               ("c_status", "character varying(1)"), (WM, TS)],
    "sx_acc": [("c_no", VARCHAR), ("c_member", VARCHAR), (WM, TS)],
    "sx_ord": [("c_id", VARCHAR), ("c_side", "character(1)"), ("c_qty", NUM), ("c_tdate", "date"),
               ("c_created", TS), ("c_ctr", VARCHAR), ("c_acc", VARCHAR), (WM, TS)],
    "sx_evt": [("c_id", NUM), ("c_order", VARCHAR), ("c_ts", TS), ("c_ctr", VARCHAR), ("c_acc", VARCHAR), (WM, TS)],
    "sx_trd": [("c_id", VARCHAR), ("c_order", VARCHAR), ("c_side", VARCHAR), ("c_qty", NUM), ("c_tdate", "date"),
               ("c_exec", TS), ("c_ctr", VARCHAR), ("c_acc", VARCHAR), (WM, TS)],
}


def _src(dwh_table: str, dwh_column: str, table: str, column: str, role: str | None = None) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "dwh_table": dwh_table,
        "dwh_column": dwh_column,
        "classification": "SOURCE_COLUMN",
        "source": {"table": table, "column": column},
    }
    if role is not None:
        entry["role"] = role
    return entry


def _derived(dwh_table: str, dwh_column: str, derivation: str, inputs: list[dict[str, str]],
             **extra: Any) -> dict[str, Any]:
    return {
        "dwh_table": dwh_table,
        "dwh_column": dwh_column,
        "classification": "DERIVED_COLUMN",
        "derivation": derivation,
        "inputs": inputs,
        **extra,
    }


def _inp(table: str, column: str) -> dict[str, str]:
    return {"source_table": table, "source_column": column}


def _lookup(dwh_table: str, dwh_column: str, dim: str, table: str, column: str,
            via: tuple[str, str] | None = None) -> dict[str, Any]:
    inputs = [_inp(table, column)] + ([_inp(*via)] if via else [])
    return _derived(dwh_table, dwh_column, "DIMENSION_LOOKUP", inputs, lookup={"dimension": dim})


def _fact_dims(fact: str, table: str) -> list[dict[str, Any]]:
    return [
        _lookup(fact, "contract_key", "dim_contract", table, "c_ctr"),
        _lookup(fact, "account_key", "dim_account", table, "c_acc"),
        _lookup(fact, "member_key", "dim_member", table, "c_acc", via=("sx_acc", "c_member")),
    ]


def synthetic_inputs() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """``(snapshot, source_mapping, analysis)`` tổng hợp cho bảy Dimension/Fact cần nạp."""
    core = {
        t: {
            "name": t,
            "schema": SCHEMA,
            "attributes": [{"name": c, "attnum": i, "type_sql": ty} for i, (c, ty) in enumerate(cols, start=1)],
            "columns": [{"name": c, "ordinal": i, "is_pii": False} for i, (c, _ty) in enumerate(cols, start=1)],
        }
        for t, cols in SOURCE_TABLES.items()
    }
    snapshot = {"source_schema": SCHEMA, "core_tables": core, "allcode": {"values": []}}
    columns: list[dict[str, Any]] = [
        _src("dim_commodity", "commodity_code", "sx_cmd", "c_code", "NATURAL_KEY"),
        _src("dim_commodity", "commodity_name_vn", "sx_cmd", "c_name"),
        _src("dim_commodity", "source_last_change", "sx_cmd", WM),
        _src("dim_contract", "contract_code", "sx_ctr", "c_code", "NATURAL_KEY"),
        _src("dim_contract", "contract_name", "sx_ctr", "c_name"),
        _src("dim_contract", "commodity_code", "sx_ctr", "c_cmd"),
        _lookup("dim_contract", "commodity_key", "dim_commodity", "sx_ctr", "c_cmd"),
        _src("dim_contract", "source_last_change", "sx_ctr", WM),
        _src("dim_member", "member_code", "sx_mbr", "c_code", "NATURAL_KEY"),
        _src("dim_member", "member_name", "sx_mbr", "c_name"),
        _src("dim_member", "company_name", "sx_mbr", "c_company"),
        _src("dim_member", "status_code", "sx_mbr", "c_status"),
        _src("dim_member", "source_last_change", "sx_mbr", WM),
        _src("dim_account", "account_no", "sx_acc", "c_no", "NATURAL_KEY"),
        _src("dim_account", "member_code", "sx_acc", "c_member"),
        _src("dim_account", "source_last_change", "sx_acc", WM),
        _src("fact_orders", "order_id", "sx_ord", "c_id", "SOURCE_KEY"),
        _src("fact_orders", "side_code", "sx_ord", "c_side"),
        _src("fact_orders", "order_qty", "sx_ord", "c_qty"),
        _src("fact_orders", "source_last_change", "sx_ord", WM),
        _derived("fact_orders", "trade_date_key", "DATE_KEY", [_inp("sx_ord", "c_tdate")], fact_grain_date=True),
        _derived("fact_orders", "created_date_key", "DATE_KEY", [_inp("sx_ord", "c_created")]),
        _derived("fact_orders", "created_time_key", "TIME_KEY", [_inp("sx_ord", "c_created")]),
        *_fact_dims("fact_orders", "sx_ord"),
        _src("fact_order_events", "source_event_id", "sx_evt", "c_id", "SOURCE_KEY"),
        _src("fact_order_events", "order_id", "sx_evt", "c_order"),
        _derived("fact_order_events", "event_date_key", "DATE_KEY", [_inp("sx_evt", "c_ts")], fact_grain_date=True),
        _derived("fact_order_events", "event_time_key", "TIME_KEY", [_inp("sx_evt", "c_ts")]),
        *_fact_dims("fact_order_events", "sx_evt"),
        _src("fact_trades", "trade_id", "sx_trd", "c_id", "SOURCE_KEY"),
        _src("fact_trades", "order_id", "sx_trd", "c_order"),
        _src("fact_trades", "side_code", "sx_trd", "c_side"),
        _src("fact_trades", "match_qty", "sx_trd", "c_qty"),
        _src("fact_trades", "exec_time", "sx_trd", "c_exec"),
        _src("fact_trades", "source_last_change", "sx_trd", WM),
        _derived("fact_trades", "trade_date_key", "DATE_KEY", [_inp("sx_trd", "c_tdate")], fact_grain_date=True),
        _derived("fact_trades", "exec_time_key", "TIME_KEY", [_inp("sx_trd", "c_exec")]),
        *_fact_dims("fact_trades", "sx_trd"),
        # commodity_key tra qua thuộc tính của Dimension hợp đồng đã tra (không có cột nguồn riêng).
        _derived(
            "fact_trades", "commodity_key", "DIMENSION_LOOKUP",
            [{"dwh_table": "fact_trades", "dwh_column": "contract_key"},
             {"dwh_table": "dim_contract", "dwh_column": "commodity_key"}],
        ),
    ]
    mapping = {"load_start_date": "2026-01-01", "columns": columns}
    analysis = {"watermarks": [{"table": t, "primary": WM, "fallback": None} for t in SOURCE_TABLES]}
    return snapshot, mapping, analysis


BUY, SELL = "B", "S"


def synthetic_rows() -> dict[str, list[dict[str, Any]]]:
    chg = datetime(2026, 3, 9, 8, 0, 0)
    day = date(2026, 3, 10)
    ref = {"c_ctr": "SXK1", "c_acc": "SXA1", WM: chg}
    return {
        "sx_cmd": [{"c_code": "SXC1", "c_name": "Hang SX 1", WM: chg}],
        "sx_ctr": [{"c_code": "SXK1", "c_name": "HD SX 1", "c_cmd": "SXC1", WM: chg}],
        "sx_mbr": [{"c_code": "SXM1", "c_name": "TV SX 1", "c_company": "Cty SX 1", "c_status": "A", WM: chg}],
        "sx_acc": [{"c_no": "SXA1", "c_member": "SXM1", WM: chg}],
        "sx_ord": [{"c_id": "SXO1", "c_side": BUY, "c_qty": Decimal("10"), "c_tdate": day,
                    "c_created": datetime(2026, 3, 10, 9, 15, 30), **ref}],
        "sx_evt": [{"c_id": Decimal("9001"), "c_order": "SXO1", "c_ts": datetime(2026, 3, 10, 9, 15, 30), **ref}],
        "sx_trd": [
            {"c_id": "SXT1", "c_order": "SXO1", "c_side": BUY, "c_qty": Decimal("4"), "c_tdate": day,
             "c_exec": datetime(2026, 3, 10, 9, 20, 0), **ref},
            {"c_id": "SXT2", "c_order": "SXO1", "c_side": SELL, "c_qty": Decimal("3"), "c_tdate": day,
             "c_exec": datetime(2026, 3, 10, 9, 21, 0), **ref},
        ],
    }


EXPECTED_INSERTED = {
    "dim_commodity": 1, "dim_contract": 1, "dim_member": 1, "dim_account": 1,
    "fact_orders": 1, "fact_order_events": 1, "fact_trades": 2, "fact_daily_trading_summary": 1,
}


# ---------------------------------------------------------------------------
# Smoke import Phase 1/Phase 2 từ thư mục thật
# ---------------------------------------------------------------------------


def smoke_import(package: str, real_dir: Path) -> list[str]:
    """Import mọi module của ``package`` (trừ ``__main__``); trả vấn đề (lỗi import, sai thư mục)."""
    problems: list[str] = []
    pkg = importlib.import_module(package)
    names = [package] + [
        m.name for m in pkgutil.walk_packages(pkg.__path__, prefix=package + ".")
        if m.name.rsplit(".", 1)[-1] != "__main__"
    ]
    for name in names:
        try:
            mod = importlib.import_module(name)
        except Exception as exc:  # noqa: BLE001
            problems.append(f"{name}: {type(exc).__name__}: {exc}")
            continue
        file = getattr(mod, "__file__", None)
        if file is None or not Path(file).resolve().is_relative_to(real_dir.resolve()):
            problems.append(f"{name}: không nạp từ {real_dir.name}/")
    return problems


def compile_phase2_tests() -> list[str]:
    """Biên dịch (trong bộ nhớ) mọi file ``.py`` của ``warehouse/tests``; trả lỗi cú pháp nếu có."""
    problems: list[str] = []
    files = sorted((WAREHOUSE_DIR / "tests").rglob("*.py"))
    assert files, "không có file test Phase 2"
    for path in files:
        try:
            compile(path.read_text(encoding="utf-8-sig"), str(path), "exec", dont_inherit=True)
        except SyntaxError as exc:
            problems.append(f"{path.relative_to(WAREHOUSE_DIR).as_posix()}: {exc.msg}")
    return problems


# ---------------------------------------------------------------------------
# Test
# ---------------------------------------------------------------------------


def _purge_prior_phase_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in [m for m in list(sys.modules) if m.split(".", 1)[0] in (PHASE1_PACKAGE, PHASE2_PACKAGE)]:
        monkeypatch.delitem(sys.modules, name)
    # Thay cache bằng cache rỗng mới qua monkeypatch (không cache_clear): khi test kết thúc, sys.modules
    # được khôi phục về module Phase 1/Phase 2 cũ thì cache cũ (khớp module cũ) cũng được khôi phục,
    # để test sau không nhận module mới nạp trong test này (lệch lớp, ví dụ EmbeddedTarget).
    monkeypatch.setattr(dwh_target_mod, "_reused", functools.lru_cache(maxsize=1)(dwh_target_mod._reused.__wrapped__))
    monkeypatch.setattr(source_reader_mod, "_phase1", functools.lru_cache(maxsize=1)(source_reader_mod._phase1.__wrapped__))


def test_run_pipeline_leaves_discovery_and_warehouse_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert DISCOVERY_DIR.is_dir() and WAREHOUSE_DIR.is_dir()
    _clear_libpq_env(monkeypatch)
    # Loader chèn discovery/ và warehouse/ vào sys.path và bật cờ dont_write_bytecode; khôi phục sau test.
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(sys, "dont_write_bytecode", sys.dont_write_bytecode)

    repo = tmp_path / "repo"
    repo.mkdir()
    migrations_dir, manifest_path = build_tmp_repo(repo)
    local_dir = repo / "etl" / "local"
    data_dir = tmp_path / "p3_untouched_pg" / "dwh_pg"
    assert _norm(data_dir) != _norm(PERSISTENT_DWH_DIR)

    snapshot, source_mapping, analysis = synthetic_inputs()
    readers: list[FakeSourceReader] = []
    targets: list[PersistentEmbeddedTarget] = []
    registry: dict[str, Any] = {"starts": 0, "tracked": set()}
    git = FakeGitRunner()

    def reader_factory(ccp_cfg: Any, **kwargs: Any) -> FakeSourceReader:
        assert ccp_cfg is None, "không được có cấu hình CCP_DB"
        reader = FakeSourceReader(synthetic_rows())
        readers.append(reader)
        return reader

    def target_factory(ccp_cfg: Any, dwh_cfg: Any) -> PersistentEmbeddedTarget:
        assert ccp_cfg is None and dwh_cfg is None
        target = TrackingTarget(data_dir, registry)
        targets.append(target)
        return target

    deps = Deps(
        repo_root=repo,
        env_path=repo / ".env",
        environ={},
        config=ResolvedConfig(),
        target_factory=target_factory,
        source_reader_factory=reader_factory,
        load_plan_inputs=lambda: (snapshot, source_mapping, analysis),
        load_manifest=lambda: json.loads(manifest_path.read_text(encoding="utf-8-sig")),
        load_meanings=lambda: pytest.fail("không được đọc Confirmed_Meanings_File thật", pytrace=False),
        side_codes=(BUY, SELL),
        clock=FakeClock(),
        extract_plan_path=local_dir / "extract_plan.json",
        local_dir=local_dir,
        run_log_path=local_dir / "run.log",
        migrations_dir=migrations_dir,
        manifest_path=manifest_path,
        git_runner=git,
        lookback_days=7,  # repo tạm không có .git/HEAD → không tra Environment_Map_File (dwh-env-config)
    )

    persistent_existed = PERSISTENT_DWH_DIR.exists()
    etl_local_existed = ETL_LOCAL_DIR.exists()
    before = snapshot_prior_phases()

    run = None
    schema_diffs: list[str] | None = None
    smoke_problems: list[str] = []
    teardown_problems: list[str] = []
    try:
        # Ép import thật từ discovery/ và warehouse/ khi Python đang được phép ghi bytecode:
        # load_reused_modules phải tự đặt sys.dont_write_bytecode = True trước khi import.
        _purge_prior_phase_modules(monkeypatch)
        sys.dont_write_bytecode = False
        try:
            run = run_pipeline_detailed(deps=deps)
        finally:
            sys.dont_write_bytecode = True  # dù loader có lỗi, không để phần còn lại ghi bytecode
        # Req 22.3: luồng ETL không đổi schema DWH (không DDL ngoài Migration_Set).
        if targets and targets[0].status().running:
            conn = targets[0].connect()
            try:
                schema_diffs = verify_schema(conn, manifest_path)
            finally:
                conn.close()
    except DwhTargetError as exc:
        pytest.fail(f"Embedded_PG bền không khởi chạy được: cause={exc.cause} detail={exc.detail}", pytrace=False)
    finally:
        teardown_problems = stop_and_check(data_dir, targets, registry["tracked"])
        # Smoke import Phase 1/Phase 2 (sau khi server đã dừng, trước ảnh chụp sau).
        smoke_problems += smoke_import(PHASE2_PACKAGE, WAREHOUSE_DIR / PHASE2_PACKAGE)
        smoke_problems += smoke_import(PHASE1_PACKAGE, DISCOVERY_DIR / PHASE1_PACKAGE)
        smoke_problems += compile_phase2_tests()

    after = snapshot_prior_phases()

    # Req 22.1, 22.2: discovery/ và warehouse/ (trừ warehouse/local/) giữ nguyên, không __pycache__ mới.
    for name in ("discovery", "warehouse"):
        assert describe_changes(before[name], after[name]) == [], name
        assert pycache_dirs(after[name]) == pycache_dirs(before[name]), name
    assert PERSISTENT_DWH_DIR.exists() == persistent_existed
    assert ETL_LOCAL_DIR.exists() == etl_local_existed
    assert teardown_problems == []
    assert smoke_problems == []
    assert sys.dont_write_bytecode is True

    # Lần chạy thật sự đi qua Embedded_PG tạm (một lần khởi chạy) và nạp đủ thứ tự bảng.
    assert run is not None
    assert run.succeeded, (run.failure_kind, run.failed_table, run.result.error_message)
    assert run.tables_loaded == list(LOAD_ORDER)
    assert {t: c.inserted for t, c in run.upsert_counts.items()} == EXPECTED_INSERTED
    assert run.result.dq_counts == {}
    assert set(run.result.watermarks) == set(SOURCE_TABLES)
    assert schema_diffs == []
    assert registry["starts"] == 1 and len(targets) == 1
    assert run.target_status is not None and run.target_status.reused is False
    assert Path(targets[0].data_dir).is_relative_to(tmp_path)
    assert (data_dir / "PG_VERSION").is_file()  # stop không xóa data dir

    # Nguồn chỉ là bản giả trong bộ nhớ; không có lệnh git nào; file do Pipeline ghi nằm trong repo tạm.
    assert len(readers) == 1 and readers[0].open_calls == 1 and readers[0].closed
    assert git.calls == []
    assert (local_dir / "extract_plan.json").is_file()
    assert not (repo / ".env").exists()

    # Module Phase 1/Phase 2 được dùng lại từ thư mục thật.
    reused = deps.reused
    assert reused is not None
    assert Path(reused.git_guard.__file__).resolve().is_relative_to(DISCOVERY_DIR.resolve())
    assert Path(reused.embedded_pg.__file__).resolve().is_relative_to(WAREHOUSE_DIR.resolve())
