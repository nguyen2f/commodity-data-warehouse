"""Unit test cho ``dwh_analytics.reuse`` và ranh giới import của Analytics_Tool (Req 1.2, 1.6).

- ``load_reused()`` import đủ mọi tên của namespace ``Reused`` trên Python 3.12, lấy đúng từ
  ``discovery/``, ``warehouse/``, ``etl/``.
- ``load_reused()`` không sinh bytecode cho module Phase 1/2/3: kiểm trong tiến trình hiện tại
  (không có ``__pycache__``/``.pyc`` mới) và trong một tiến trình con **không** có ``-B``, dùng
  ``sys.pycache_prefix`` trỏ vào ``tmp_path`` để mọi bytecode (nếu có) rơi vào thư mục tạm chứ không
  vào repo.
- AST của mọi file ``analytics/dwh_analytics/*.py``: không import trực tiếp ``source_reader``,
  ``extractor``, ``run_pipeline``, ``dwh_discovery.connection``; không có chuỗi bắt đầu bằng tiền tố
  biến môi trường của CCP_DB (tiền tố được ghép lúc chạy). ``etl_pipeline.pipeline`` tự import module
  Phase 3 khi nạp; test chỉ kiểm import trực tiếp trong ``dwh_analytics``.
"""

from __future__ import annotations

import ast
import dataclasses
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from types import ModuleType

import pytest

from dwh_analytics import paths
from dwh_analytics.reuse import (
    PHASE1_MODULES,
    PHASE2_MODULES,
    PHASE3_MODULES,
    Reused,
    load_reused,
)

PHASE_DIRS: tuple[Path, ...] = (paths.DISCOVERY_DIR, paths.WAREHOUSE_DIR, paths.ETL_DIR)
PHASE_DIR_NAMES = frozenset(d.name for d in PHASE_DIRS)

# Tiền tố biến môi trường của CCP_DB, ghép lúc chạy để file test không chứa nguyên văn.
CCP_ENV_PREFIX = "CC" + "P_" + "DB" + "_"

FORBIDDEN_MODULE_SEGMENTS = frozenset({"source_reader", "extractor", "run_pipeline"})
FORBIDDEN_NAMES = frozenset({"source_reader", "extractor", "run_pipeline"})
DISCOVERY_CONNECTION = ("dwh_discovery", "connection")

EXPECTED_FUNCTIONS = (
    "find_secrets",
    "find_private_ips",
    "parse_env_file",
    "mask",
    "lint",
    "load_migration_set",
    "tokenize",
    "split_statements",
    "row_counts",
    "source_names_from_snapshot",
    "find_source_refs",
    "find_code_literals",
    "read_scan_secrets",
    "apply_migrations",
    "verify_schema",
    "read_dwh_config",
    "side_codes_from_meanings",
    "build_row_mappings",
)
EXPECTED_CLASSES = ("GitRunner", "SqlLexError", "PersistentEmbeddedTarget", "DwhTargetError")


# ---------------------------------------------------------------------------
# Kiểm tra AST (thuần)
# ---------------------------------------------------------------------------


def _segments(module: str | None) -> tuple[str, ...]:
    return tuple(module.split(".")) if module else ()


def forbidden_imports(source: str, filename: str = "<src>") -> list[tuple[int, str]]:
    """``(dòng, mô tả)`` cho mỗi import trực tiếp bị cấm trong ``source``."""
    found: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(source, filename=filename)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                segs = _segments(alias.name)
                if FORBIDDEN_MODULE_SEGMENTS & set(segs) or segs[:2] == DISCOVERY_CONNECTION:
                    found.append((node.lineno, f"import {alias.name}"))
        elif isinstance(node, ast.ImportFrom):
            segs = _segments(node.module)
            if FORBIDDEN_MODULE_SEGMENTS & set(segs) or segs[:2] == DISCOVERY_CONNECTION:
                found.append((node.lineno, f"from {node.module} import ..."))
                continue
            for alias in node.names:
                if alias.name in FORBIDDEN_NAMES:
                    found.append((node.lineno, f"from {node.module} import {alias.name}"))
                elif segs == DISCOVERY_CONNECTION[:1] and alias.name == DISCOVERY_CONNECTION[1]:
                    found.append((node.lineno, f"from {node.module} import {alias.name}"))
    return sorted(found)


def ccp_env_strings(source: str, filename: str = "<src>") -> list[int]:
    """Số dòng của mọi hằng chuỗi bắt đầu bằng tiền tố biến môi trường CCP_DB."""
    return sorted(
        node.lineno
        for node in ast.walk(ast.parse(source, filename=filename))
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.startswith(CCP_ENV_PREFIX)
    )


def _package_files() -> list[Path]:
    return sorted(paths.ANALYTICS_PACKAGE_DIR.glob("*.py"))


# ---------------------------------------------------------------------------
# load_reused: đủ tên
# ---------------------------------------------------------------------------


def _is_under(path: str | None, directory: Path) -> bool:
    if not path:
        return False
    try:
        Path(path).resolve().relative_to(directory.resolve())
    except ValueError:
        return False
    return True


def test_python_version_is_312() -> None:
    assert sys.version_info[:2] == (3, 12)


def test_load_reused_imports_every_name() -> None:
    ns = load_reused()
    assert isinstance(ns, Reused)
    for f in dataclasses.fields(Reused):
        assert getattr(ns, f.name) is not None, f.name

    for name in EXPECTED_FUNCTIONS:
        assert callable(getattr(ns, name)), name
    for name in EXPECTED_CLASSES:
        assert isinstance(getattr(ns, name), type), name
    assert issubclass(ns.SqlLexError, Exception)
    assert issubclass(ns.DwhTargetError, Exception)

    module_dirs = (
        [(name, paths.DISCOVERY_DIR) for name in PHASE1_MODULES]
        + [(name, paths.WAREHOUSE_DIR) for name in PHASE2_MODULES]
        + [(name, paths.ETL_DIR) for name in PHASE3_MODULES]
    )
    for attr, directory in module_dirs:
        module = getattr(ns, attr)
        assert isinstance(module, ModuleType), attr
        assert _is_under(getattr(module, "__file__", None), directory), (attr, directory.name)

    assert ns.pipeline.__name__ == "etl_pipeline.pipeline"
    assert ns.transform_rows.__name__ == "etl_pipeline.transform.rows"
    assert ns.side_codes_from_meanings is ns.pipeline.side_codes_from_meanings
    assert ns.build_row_mappings is ns.transform_rows.build_row_mappings
    assert ns.read_dwh_config is ns.config_etl.read_dwh_config
    assert ns.row_counts is ns.catalog.row_counts
    assert sys.dont_write_bytecode is True


def test_reuse_module_lists_exclude_forbidden_modules() -> None:
    names = set(PHASE1_MODULES) | set(PHASE2_MODULES) | set(PHASE3_MODULES) | set(PHASE3_MODULES.values())
    for name in names:
        assert not FORBIDDEN_MODULE_SEGMENTS & set(name.split(".")), name
    assert DISCOVERY_CONNECTION[1] not in PHASE1_MODULES


# ---------------------------------------------------------------------------
# load_reused: không sinh bytecode trong discovery/, warehouse/, etl/
# ---------------------------------------------------------------------------


def _bytecode_snapshot() -> frozenset[str]:
    out: set[str] = set()
    for directory in PHASE_DIRS:
        for p in directory.rglob("__pycache__"):
            out.add(str(p))
        for p in directory.rglob("*.pyc"):
            out.add(str(p))
    return frozenset(out)


def test_load_reused_in_process_creates_no_bytecode() -> None:
    before = _bytecode_snapshot()
    load_reused()
    assert _bytecode_snapshot() - before == frozenset()


_CHILD_SCRIPT = textwrap.dedent(
    """
    import sys
    sys.pycache_prefix = sys.argv[1]
    sys.path.insert(0, sys.argv[2])
    assert sys.dont_write_bytecode is False, "tiến trình con phải bật ghi bytecode lúc đầu"
    import dwh_analytics.reuse as reuse
    ns = reuse.load_reused()
    assert sys.dont_write_bytecode is True
    print("OK", type(ns).__name__)
    """
)


def _phase_pyc(prefix: Path) -> list[str]:
    """``.pyc`` trong ``prefix`` thuộc ``discovery/``, ``warehouse/`` hoặc ``etl/`` của Git_Repo."""
    hits: list[str] = []
    for pyc in prefix.rglob("*.pyc"):
        parts = pyc.relative_to(prefix).parts
        for i, part in enumerate(parts[:-1]):
            if part == paths.REPO_ROOT.name and parts[i + 1] in PHASE_DIR_NAMES:
                hits.append("/".join(parts[i:]))
                break
    return hits


def test_load_reused_sets_dont_write_bytecode_before_phase_imports(tmp_path: Path) -> None:
    prefix = tmp_path / "pycache_prefix"
    prefix.mkdir()
    env = {k: v for k, v in os.environ.items() if k.upper() not in {"PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX"}}
    env["PYTHONIOENCODING"] = "utf-8"
    before = _bytecode_snapshot()

    proc = subprocess.run(
        [sys.executable, "-c", _CHILD_SCRIPT, str(prefix), str(paths.ANALYTICS_DIR)],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert proc.stdout.strip() == "OK Reused"

    # Bytecode được bật trước khi import dwh_analytics, nên module của analytics có .pyc trong prefix.
    assert any(prefix.rglob("reuse*.pyc")), "tiến trình con không ghi bytecode nào: kiểm tra mất ý nghĩa"
    assert _phase_pyc(prefix) == []
    assert _bytecode_snapshot() - before == frozenset()


# ---------------------------------------------------------------------------
# Ranh giới import (AST)
# ---------------------------------------------------------------------------


def test_forbidden_imports_detects_examples() -> None:
    bad = textwrap.dedent(
        """
        import etl_pipeline.source_reader
        from etl_pipeline import extractor
        from etl_pipeline.extractor import Extractor
        from etl_pipeline.pipeline import run_pipeline, side_codes_from_meanings
        import dwh_discovery.connection as c
        from dwh_discovery import connection
        from dwh_discovery.connection import ReadOnlyConnection
        """
    )
    assert [line for line, _ in forbidden_imports(bad)] == [2, 3, 4, 5, 6, 7, 8]

    good = textwrap.dedent(
        """
        import importlib
        from etl_pipeline.pipeline import side_codes_from_meanings
        from dwh_discovery import masking, config
        from .paths import ETL_DIR
        """
    )
    assert forbidden_imports(good) == []


def test_ccp_env_strings_detects_examples() -> None:
    src = (
        f"a = {CCP_ENV_PREFIX + 'HOST'!r}\n"
        "b = 'DWH_DB_HOST'\n"
        f"c = 'X_{CCP_ENV_PREFIX}'\n"
        f"d = f'{CCP_ENV_PREFIX}{{b}}'\n"
    )
    assert ccp_env_strings(src) == [1, 4]


def test_package_has_python_files() -> None:
    names = {p.name for p in _package_files()}
    assert {"__init__.py", "paths.py", "reuse.py", "models.py"} <= names


@pytest.mark.parametrize("path", _package_files(), ids=lambda p: p.name)
def test_package_file_has_no_forbidden_import(path: Path) -> None:
    source = path.read_text(encoding="utf-8")
    assert forbidden_imports(source, str(path)) == []


@pytest.mark.parametrize("path", _package_files(), ids=lambda p: p.name)
def test_package_file_has_no_ccp_env_string(path: Path) -> None:
    source = path.read_text(encoding="utf-8")
    assert ccp_env_strings(source, str(path)) == []
