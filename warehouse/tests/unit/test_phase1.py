"""Unit test cho ``dwh_warehouse.phase1.load_phase1_modules`` (Req 1.3).

- Import được 5 module Phase 1 trên Python 3.12 và namespace trả về đủ 7 tên.
- Sau khi import không có ``__pycache__`` hay file ``.pyc`` mới/bị sửa trong ``discovery/``.

Kiểm tra bytecode chạy trong tiến trình con mới không có ``-B`` và không có
``PYTHONDONTWRITEBYTECODE``, nên chính ``load_phase1_modules`` phải tắt việc ghi bytecode.
``PYTHONPYCACHEPREFIX`` trỏ vào ``tmp_path``: module ``dwh_warehouse`` import trước lời gọi ghi
``.pyc`` vào đó (chứng tỏ việc ghi bytecode đang bật), không ghi vào ``warehouse/``; nếu module
Phase 1 bị biên dịch ra ``.pyc`` thì file đó cũng nằm dưới prefix và test phát hiện được.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from dwh_warehouse.paths import DISCOVERY_DIR, WAREHOUSE_DIR
from dwh_warehouse.phase1 import PHASE1_MODULES, PHASE1_PACKAGE, Phase1Modules, load_phase1_modules

EXPECTED_FIELDS = (
    "find_secrets",
    "find_private_ips",
    "GitRunner",
    "CHECK_IGNORE",
    "parse_nul_list",
    "parse_status_z",
    "parse_env_file",
)


def _bytecode_state(root: Path) -> tuple[frozenset[str], frozenset[tuple[str, int, int]]]:
    """Tập thư mục ``__pycache__`` và (file ``.pyc``, mtime_ns, size) dưới ``root``."""
    dirs = frozenset(str(p.relative_to(root)) for p in root.rglob("__pycache__") if p.is_dir())
    files = frozenset(
        (str(p.relative_to(root)), p.stat().st_mtime_ns, p.stat().st_size)
        for p in root.rglob("*.pyc")
        if p.is_file()
    )
    return dirs, files


def test_runs_on_python_312() -> None:
    assert sys.version_info[:2] >= (3, 12)


def test_phase1_namespace_has_seven_names() -> None:
    before = _bytecode_state(DISCOVERY_DIR)
    mods = load_phase1_modules()
    after = _bytecode_state(DISCOVERY_DIR)

    assert isinstance(mods, Phase1Modules)
    assert tuple(Phase1Modules.__dataclass_fields__) == EXPECTED_FIELDS
    assert PHASE1_MODULES == ("secret_scan", "private_ip", "git_guard", "publication", "config")
    for name in PHASE1_MODULES:
        module = sys.modules[f"{PHASE1_PACKAGE}.{name}"]
        assert Path(module.__file__).resolve().is_relative_to(DISCOVERY_DIR.resolve())

    for name in ("find_secrets", "find_private_ips", "parse_nul_list", "parse_status_z", "parse_env_file"):
        assert callable(getattr(mods, name)), name
    assert isinstance(mods.GitRunner, type)
    assert isinstance(mods.CHECK_IGNORE, tuple) and mods.CHECK_IGNORE
    assert all(isinstance(p, str) for p in mods.CHECK_IGNORE)

    assert sys.dont_write_bytecode is True
    assert str(DISCOVERY_DIR) in sys.path
    assert after == before


_CHILD_SCRIPT = """
import json, sys
sys.path.insert(0, sys.argv[1])
initial = sys.dont_write_bytecode
from dwh_warehouse.phase1 import load_phase1_modules
mods = load_phase1_modules()
print(json.dumps({
    "initial": initial,
    "final": sys.dont_write_bytecode,
    "version": list(sys.version_info[:2]),
    "fields": list(type(mods).__dataclass_fields__),
}))
"""


def test_fresh_import_writes_no_bytecode_in_discovery(tmp_path: Path) -> None:
    prefix = tmp_path / "pycache_prefix"
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX")}
    env["PYTHONPYCACHEPREFIX"] = str(prefix)

    before = _bytecode_state(DISCOVERY_DIR)
    proc = subprocess.run(
        [sys.executable, "-c", _CHILD_SCRIPT, str(WAREHOUSE_DIR)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    after = _bytecode_state(DISCOVERY_DIR)

    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout.strip().splitlines()[-1])
    assert result["initial"] is False  # tiến trình con bắt đầu với việc ghi bytecode đang bật
    assert result["final"] is True
    assert tuple(result["version"]) >= (3, 12)
    assert tuple(result["fields"]) == EXPECTED_FIELDS

    # Không có __pycache__ mới, không .pyc mới hay bị ghi lại trong discovery/.
    assert after == before

    # Bytecode chỉ có cho dwh_warehouse (import trước lời gọi), không có cho module Phase 1.
    written = [p for p in prefix.rglob("*.pyc")] if prefix.exists() else []
    assert any("dwh_warehouse" in p.parts for p in written), "prefix không nhận bytecode, test không có ý nghĩa"
    leaked = [p for p in written if "discovery" in p.parts or PHASE1_PACKAGE in p.parts]
    assert leaked == []


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-q"]))
