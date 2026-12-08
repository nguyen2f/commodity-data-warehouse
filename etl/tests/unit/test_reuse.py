"""Unit test cho ``etl_pipeline.reuse.load_reused_modules`` (Req 22.1, 22.2).

- Import được module Phase 1 (``dwh_discovery``) và Phase 2 (``dwh_warehouse``) trên Python 3.12.
- Namespace ``ReusedModules`` có đủ module và hàm/lớp ETL_Tool cần dùng.
- Sau import không có ``__pycache__``/``.pyc`` mới trong ``discovery/`` và ``warehouse/``, và không
  file ``.py`` nào của Phase 1/Phase 2 bị sửa.

Kiểm tra bytecode chạy trong tiến trình con riêng: tiến trình con import ``etl_pipeline.reuse``
với ``-B`` rồi đặt lại ``sys.dont_write_bytecode = False`` trước khi gọi ``load_reused_modules``,
nên chỉ chính hàm này mới ngăn được việc ghi bytecode của Phase 1/Phase 2.
"""

from __future__ import annotations

import dataclasses
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

from etl_pipeline import paths
from etl_pipeline.reuse import (
    PHASE1_MODULES,
    PHASE1_PACKAGE,
    PHASE2_MODULES,
    PHASE2_PACKAGE,
    ReusedModules,
    load_reused_modules,
)

ETL_DIR = Path(__file__).resolve().parents[2]
PHASE_DIRS = (paths.DISCOVERY_DIR, paths.WAREHOUSE_DIR)
# Thư mục Local_Only_Artifact (dữ liệu PG, output) không thuộc mã nguồn; bỏ qua khi quét.
_SKIP_DIR_NAMES = {"local", "output", ".hypothesis", ".pytest_cache", "node_modules", ".venv"}

# Tên hàm/lớp dùng trực tiếp -> (module, thuộc tính gốc) mà namespace phải trỏ tới.
DIRECT_ATTRS: dict[str, tuple[str, str]] = {
    "load_config": ("config", "load_config"),
    "parse_env_file": ("config", "parse_env_file"),
    "open_readonly": ("connection", "open_readonly"),
    "GuardedCursor": ("connection", "GuardedCursor"),
    "SourceUnavailable": ("connection", "SourceUnavailable"),
    "guard_check": ("sql_guard", "check"),
    "GuardViolation": ("sql_guard", "GuardViolation"),
    "mask": ("masking", "mask"),
    "find_secrets": ("secret_scan", "find_secrets"),
    "find_private_ips": ("private_ip", "find_private_ips"),
    "GitRunner": ("git_guard", "GitRunner"),
    "resolve_layout": ("environment", "resolve_layout"),
    "run_guard": ("environment", "run_guard"),
    "roots_for": ("environment", "roots_for"),
    "marker_decision": ("environment", "marker_decision"),
    "pgserver_factory": ("embedded_pg", "pgserver_factory"),
    "EmbeddedPgUnavailable": ("embedded_pg", "EmbeddedPgUnavailable"),
    "check_server_info": ("embedded_pg", "check_server_info"),
    "MigrationRunner": ("runner", "MigrationRunner"),
    "TargetRejected": ("runner", "TargetRejected"),
    "load_migration_set": ("migrations", "load_migration_set"),
    "read_catalog": ("catalog", "read_catalog"),
    "row_counts": ("catalog", "row_counts"),
    "load_manifest": ("manifest", "load_manifest"),
    "to_catalog_shape": ("manifest", "to_catalog_shape"),
    "manifest_diff": ("manifest", "diff"),
    "source_names_from_snapshot": ("hygiene", "source_names_from_snapshot"),
    "find_source_refs": ("hygiene", "find_source_refs"),
    "find_code_literals": ("hygiene", "find_code_literals"),
}


def _walk(root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIR_NAMES]
        yield Path(dirpath), dirnames, filenames


def _bytecode_state(roots=PHASE_DIRS) -> set[str]:
    """Tập ``__pycache__`` và file ``.pyc``/``.pyo`` hiện có dưới các thư mục Phase 1/Phase 2."""
    found: set[str] = set()
    for root in roots:
        for dirpath, dirnames, filenames in _walk(root):
            for d in dirnames:
                if d == "__pycache__":
                    found.add(str(dirpath / d))
            for f in filenames:
                if f.endswith((".pyc", ".pyo")):
                    found.add(str(dirpath / f))
    return found


def _source_state(roots=PHASE_DIRS) -> dict[str, tuple[int, int]]:
    """``(size, mtime_ns)`` của mọi file ``.py`` dưới các thư mục Phase 1/Phase 2."""
    state: dict[str, tuple[int, int]] = {}
    for root in roots:
        for dirpath, _dirnames, filenames in _walk(root):
            for f in filenames:
                if f.endswith(".py"):
                    st = (dirpath / f).stat()
                    state[str(dirpath / f)] = (st.st_size, st.st_mtime_ns)
    return state


_CHILD_SCRIPT = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
import etl_pipeline.reuse as reuse
# Bỏ cờ do -B đặt: chỉ load_reused_modules được phép bật lại trước khi import Phase 1/Phase 2.
sys.dont_write_bytecode = False
ns = reuse.load_reused_modules()
mods = {n: getattr(ns, n).__name__ for n in reuse.PHASE1_MODULES + reuse.PHASE2_MODULES}
print(json.dumps({
    "flag": sys.dont_write_bytecode,
    "version": list(sys.version_info[:2]),
    "modules": mods,
}))
"""


def _child_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX")}
    env["PYTHONIOENCODING"] = "utf-8"
    return env


# ---------------------------------------------------------------------------
# Import và namespace
# ---------------------------------------------------------------------------


def test_runs_on_python_312():
    assert sys.version_info[:2] == (3, 12)


def test_dataclass_fields_cover_all_modules_and_direct_attrs():
    names = {f.name for f in dataclasses.fields(ReusedModules)}
    assert set(PHASE1_MODULES) <= names
    assert set(PHASE2_MODULES) <= names
    assert set(DIRECT_ATTRS) <= names
    assert "CHECK_IGNORE" in names


def test_load_reused_modules_imports_phase1_and_phase2(reused):
    assert isinstance(reused, ReusedModules)
    assert sys.dont_write_bytecode is True
    for name in PHASE1_MODULES:
        mod = getattr(reused, name)
        assert isinstance(mod, ModuleType)
        assert mod.__name__ == f"{PHASE1_PACKAGE}.{name}"
        assert Path(mod.__file__).resolve().is_relative_to(paths.DISCOVERY_DIR.resolve())
    for name in PHASE2_MODULES:
        mod = getattr(reused, name)
        assert isinstance(mod, ModuleType)
        assert mod.__name__ == f"{PHASE2_PACKAGE}.{name}"
        assert Path(mod.__file__).resolve().is_relative_to(paths.WAREHOUSE_DIR.resolve())


@pytest.mark.parametrize("attr", sorted(DIRECT_ATTRS))
def test_direct_attrs_point_to_phase_objects(reused, attr):
    module_name, original = DIRECT_ATTRS[attr]
    value = getattr(reused, attr)
    assert value is getattr(getattr(reused, module_name), original)
    assert callable(value)


def test_check_ignore_is_tuple_copy_of_phase1(reused):
    assert isinstance(reused.CHECK_IGNORE, tuple)
    assert reused.CHECK_IGNORE == tuple(reused.git_guard.CHECK_IGNORE)
    assert all(isinstance(x, str) for x in reused.CHECK_IGNORE)


def test_exception_types_are_exceptions(reused):
    for attr in ("SourceUnavailable", "GuardViolation", "EmbeddedPgUnavailable", "TargetRejected"):
        assert issubclass(getattr(reused, attr), BaseException)


def test_namespace_is_frozen(reused):
    with pytest.raises(dataclasses.FrozenInstanceError):
        reused.mask = None  # type: ignore[misc]


def test_phase_dirs_appended_once_and_reload_is_idempotent(reused):
    again = load_reused_modules()
    assert again == reused
    for d in PHASE_DIRS:
        assert sys.path.count(str(d.resolve())) == 1


# ---------------------------------------------------------------------------
# Không sinh bytecode, không sửa file Phase 1/Phase 2
# ---------------------------------------------------------------------------


def test_fresh_import_writes_no_bytecode_and_modifies_no_phase_file():
    bytecode_before = _bytecode_state()
    source_before = _source_state()

    proc = subprocess.run(
        [sys.executable, "-B", "-c", _CHILD_SCRIPT, str(ETL_DIR)],
        cwd=str(ETL_DIR),
        env=_child_env(),
        capture_output=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    result = json.loads(proc.stdout.decode("utf-8").strip().splitlines()[-1])

    assert result["version"] == [3, 12]
    assert result["flag"] is True
    expected = {n: f"{PHASE1_PACKAGE}.{n}" for n in PHASE1_MODULES}
    expected.update({n: f"{PHASE2_PACKAGE}.{n}" for n in PHASE2_MODULES})
    assert result["modules"] == expected

    new_bytecode = _bytecode_state() - bytecode_before
    assert new_bytecode == set(), f"bytecode mới trong discovery/warehouse: {sorted(new_bytecode)}"
    assert _source_state() == source_before


def test_in_process_load_writes_no_bytecode(reused):
    before = _bytecode_state()
    load_reused_modules()
    assert _bytecode_state() - before == set()
