"""Unit test cho ``dwh_ops.reuse`` và ranh giới import của Ops_Tool (Req 1.4, 1.7, 1.8, 5.5).

- ``load_reused()`` import đủ mọi tên của namespace ``Reused`` trên Python 3.12, lấy module đúng từ
  ``discovery/``, ``warehouse/``, ``etl/``, ``analytics/``.
- ``load_reused()`` không sinh bytecode **mới** trong bốn thư mục đó. ``discovery/`` đã có sẵn
  ``__pycache__`` từ Phase 1 nên test so ảnh chụp (đường dẫn + mtime) trước/sau, không đòi vắng mặt.
  Kiểm cả trong tiến trình hiện tại và trong một tiến trình con **không** có ``-B``, dùng
  ``sys.pycache_prefix`` trỏ vào ``tmp_path`` để bytecode (nếu có) rơi vào thư mục tạm.
- AST của mọi file ``ops/dwh_ops/*.py`` (glob lúc chạy, áp dụng cho cả file thêm ở task sau):
  không import hay tham chiếu ``SourceReader``, ``extractor``, ``extract_table``, ``run_pipeline``,
  ``run_pipeline_detailed``; chỉ ``process_runner.py`` và ``test_all.py`` import ``subprocess``;
  không gọi ``os.kill``, ``os.system``, không ``shell=True``; file được import ``subprocess`` không
  nhắc tới lệnh đăng ký Task Scheduler; không hằng chuỗi bắt đầu bằng tiền tố biến môi trường CCP_DB
  (tiền tố ghép lúc chạy).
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

from dwh_ops import paths
from dwh_ops.reuse import (
    PHASE1_MODULES,
    PHASE2_MODULES,
    PHASE3_MODULES,
    PHASE4_MODULES,
    Reused,
    load_reused,
)

PHASE_DIRS: tuple[Path, ...] = (paths.DISCOVERY_DIR, paths.WAREHOUSE_DIR, paths.ETL_DIR, paths.ANALYTICS_DIR)
PHASE_DIR_NAMES = frozenset(d.name for d in PHASE_DIRS)

# Tiền tố biến môi trường của CCP_DB, ghép lúc chạy để file test không chứa nguyên văn.
CCP_ENV_PREFIX = "CC" + "P_" + "DB" + "_"

FORBIDDEN_NAMES = frozenset({"SourceReader", "extractor", "extract_table", "run_pipeline", "run_pipeline_detailed"})
SUBPROCESS_ALLOWED_FILES = frozenset({"process_runner.py", "test_all.py"})
FORBIDDEN_OS_CALLS = frozenset({"kill", "system"})
# Lệnh đăng ký Task Scheduler; ghép lúc chạy.
SCHEDULER_COMMANDS = ("sch" + "tasks", "Register-" + "ScheduledTask")

EXPECTED_FUNCTIONS = (
    "load_config",
    "parse_env_file",
    "open_readonly",
    "guard_check",
    "render_composable",
    "escape_percent_in_identifiers",
    "render_preview",
    "mask",
    "find_secrets",
    "find_private_ips",
    "lint",
    "load_migration_set",
    "run_hygiene_p2",
    "source_names_from_snapshot",
    "find_source_refs",
    "find_code_literals",
    "read_scan_secrets",
    "load_phase1_modules",
    "build_extract_plan",
    "validate_plan_against_snapshot",
    "load_plan_inputs",
    "cast_type_sql",
    "bind_text",
    "pii_columns_from_snapshot",
    "build_row_mappings",
    "read_dwh_config",
    "apply_migrations",
    "verify_schema",
    "run_hygiene_p3",
    "open_target",
    "open_read_only",
    "refuse_external",
    "read_env",
    "safe_message",
    "default_local_deps",
    "evict_stale_server",
    "find_host_literals",
    "find_quoted_code_values",
    "run_hygiene_p4",
    "load_snapshot",
    "lint_views",
    "dwh_tables_from_manifest",
    "load_view_manifest",
    "resolve_layout",
    "run_guard",
    "emit_guard",
    "roots_for",
    "marker_decision",
)
EXPECTED_CLASSES = (
    "ReadOnlySession",
    "GitRunner",
    "PsutilProcesses",
    "EtlSqlSource",
    "PersistentEmbeddedTarget",
    "LocalDwhDeps",
)
EXPECTED_EXCEPTIONS = (
    "SourceUnavailable",
    "QueryError",
    "QueryTimeout",
    "GuardViolation",
    "GitGuardViolation",
    "ExtractPlanError",
    "DwhTargetError",
    "Refused",
    "DwhStartFailed",
)


# ---------------------------------------------------------------------------
# Kiểm tra AST (thuần)
# ---------------------------------------------------------------------------


def _segments(dotted: str | None) -> tuple[str, ...]:
    return tuple(dotted.split(".")) if dotted else ()


def _is_dotted_name(text: str) -> bool:
    """Chuỗi dạng tên/đường dẫn module (``a.b_c``), không phải văn bản tự do như docstring."""
    return bool(text) and all(seg.isidentifier() for seg in text.split("."))


def forbidden_references(source: str, filename: str = "<src>") -> list[tuple[int, str]]:
    """``(dòng, tên)`` cho mỗi import, tên, thuộc tính hoặc chuỗi tên module chạm tới tên bị cấm."""
    found: set[tuple[int, str]] = set()
    for node in ast.walk(ast.parse(source, filename=filename)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                for seg in set(_segments(alias.name)) & FORBIDDEN_NAMES:
                    found.add((node.lineno, seg))
        elif isinstance(node, ast.ImportFrom):
            for seg in set(_segments(node.module)) & FORBIDDEN_NAMES:
                found.add((node.lineno, seg))
            for alias in node.names:
                for name in (alias.name, alias.asname):
                    if name in FORBIDDEN_NAMES:
                        found.add((node.lineno, name))
        elif isinstance(node, ast.Name) and node.id in FORBIDDEN_NAMES:
            found.add((node.lineno, node.id))
        elif isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_NAMES:
            found.add((node.lineno, node.attr))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and _is_dotted_name(node.value):
            # Bắt cả đường vòng importlib.import_module("etl_pipeline.extractor") / getattr(m, "run_pipeline").
            for seg in set(_segments(node.value)) & FORBIDDEN_NAMES:
                found.add((node.lineno, seg))
    return sorted(found)


def imports_subprocess(source: str, filename: str = "<src>") -> list[int]:
    """Số dòng import ``subprocess`` (trực tiếp hoặc qua chuỗi tên module cho importlib)."""
    lines: set[int] = set()
    for node in ast.walk(ast.parse(source, filename=filename)):
        if isinstance(node, ast.Import):
            if any(_segments(a.name)[:1] == ("subprocess",) for a in node.names):
                lines.add(node.lineno)
        elif isinstance(node, ast.ImportFrom):
            if _segments(node.module)[:1] == ("subprocess",):
                lines.add(node.lineno)
        elif isinstance(node, ast.Constant) and node.value == "subprocess":
            lines.add(node.lineno)
    return sorted(lines)


def dangerous_calls(source: str, filename: str = "<src>") -> list[tuple[int, str]]:
    """``os.kill``, ``os.system`` (gọi hay import từ ``os``) và mọi lời gọi có ``shell=True``."""
    found: set[tuple[int, str]] = set()
    for node in ast.walk(ast.parse(source, filename=filename)):
        if isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_OS_CALLS:
            if isinstance(node.value, ast.Name) and node.value.id == "os":
                found.add((node.lineno, f"os.{node.attr}"))
        elif isinstance(node, ast.ImportFrom) and node.module == "os":
            for alias in node.names:
                if alias.name in FORBIDDEN_OS_CALLS:
                    found.add((node.lineno, f"os.{alias.name}"))
        elif isinstance(node, ast.Call):
            for kw in node.keywords:
                if kw.arg == "shell" and not (isinstance(kw.value, ast.Constant) and kw.value.value is False):
                    found.add((node.lineno, "shell=True"))
    return sorted(found)


def ccp_env_strings(source: str, filename: str = "<src>") -> list[int]:
    """Số dòng của mọi hằng chuỗi bắt đầu bằng tiền tố biến môi trường CCP_DB."""
    return sorted(
        node.lineno
        for node in ast.walk(ast.parse(source, filename=filename))
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.startswith(CCP_ENV_PREFIX)
    )


def scheduler_command_strings(source: str, filename: str = "<src>") -> list[int]:
    """Số dòng của hằng chuỗi nhắc tới lệnh đăng ký Task Scheduler."""
    lines: set[int] = set()
    for node in ast.walk(ast.parse(source, filename=filename)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            lowered = node.value.lower()
            if any(cmd.lower() in lowered for cmd in SCHEDULER_COMMANDS):
                lines.add(node.lineno)
    return sorted(lines)


def _package_files() -> list[Path]:
    return sorted(paths.OPS_PACKAGE_DIR.glob("*.py"))


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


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
    for name in EXPECTED_EXCEPTIONS:
        cls = getattr(ns, name)
        assert isinstance(cls, type) and issubclass(cls, BaseException), name

    module_dirs = (
        [(name, paths.DISCOVERY_DIR) for name in PHASE1_MODULES]
        + [(name, paths.WAREHOUSE_DIR) for name in PHASE2_MODULES]
        + [(name, paths.ETL_DIR) for name in PHASE3_MODULES]
        + [(name, paths.ANALYTICS_DIR) for name in PHASE4_MODULES]
    )
    for attr, directory in module_dirs:
        module = getattr(ns, attr)
        assert isinstance(module, ModuleType), attr
        assert _is_under(getattr(module, "__file__", None), directory), (attr, directory.name)

    for attr, mod in PHASE3_MODULES.items():
        assert getattr(ns, attr).__name__ == f"etl_pipeline.{mod}"
    assert ns.build_row_mappings is ns.transform_rows.build_row_mappings
    assert ns.EtlSqlSource is ns.source_reader.EtlSqlSource
    assert ns.open_readonly is ns.connection.open_readonly
    assert ns.open_target is ns.local_dwh.open_target
    assert ns.safe_message is ns.local_dwh.safe_message
    assert ns.guard_check is ns.sql_guard.check
    assert ns.resolve_layout is ns.environment.resolve_layout
    assert paths.environment is ns.environment
    assert sys.dont_write_bytecode is True


def test_reused_cache_returns_same_namespace() -> None:
    from dwh_ops.reuse import reused

    assert reused() is reused()


def test_reused_namespace_has_no_forbidden_fields() -> None:
    names = {f.name for f in dataclasses.fields(Reused)}
    assert not names & FORBIDDEN_NAMES
    module_names = set(PHASE1_MODULES) | set(PHASE2_MODULES) | set(PHASE3_MODULES) | set(PHASE4_MODULES)
    module_names |= set(PHASE3_MODULES.values())
    for name in module_names:
        assert not FORBIDDEN_NAMES & set(name.split(".")), name


# ---------------------------------------------------------------------------
# load_reused: không sinh bytecode mới trong discovery/, warehouse/, etl/, analytics/
# ---------------------------------------------------------------------------


def _bytecode_snapshot() -> frozenset[tuple[str, int]]:
    """``(đường dẫn, mtime_ns)`` của mọi ``__pycache__`` và ``.pyc`` trong bốn thư mục Phase 1–4."""
    out: set[tuple[str, int]] = set()
    for directory in PHASE_DIRS:
        for root, dirs, files in os.walk(directory):
            for d in dirs:
                if d == "__pycache__":
                    p = os.path.join(root, d)
                    out.add((p, os.stat(p).st_mtime_ns))
            for f in files:
                if f.endswith(".pyc"):
                    p = os.path.join(root, f)
                    out.add((p, os.stat(p).st_mtime_ns))
    return frozenset(out)


def test_load_reused_in_process_creates_no_new_bytecode() -> None:
    before = _bytecode_snapshot()
    load_reused()
    after = _bytecode_snapshot()
    assert after - before == frozenset()
    assert before - after == frozenset()


_CHILD_SCRIPT = textwrap.dedent(
    """
    import sys
    sys.pycache_prefix = sys.argv[1]
    sys.path.insert(0, sys.argv[2])
    assert sys.dont_write_bytecode is False, "tiến trình con phải bật ghi bytecode lúc đầu"
    import dwh_ops.reuse as reuse
    ns = reuse.load_reused()
    assert sys.dont_write_bytecode is True
    print("OK", type(ns).__name__)
    """
)


def _phase_pyc(prefix: Path) -> list[str]:
    """``.pyc`` trong ``prefix`` thuộc ``discovery/``, ``warehouse/``, ``etl/`` hoặc ``analytics/``."""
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
        [sys.executable, "-c", _CHILD_SCRIPT, str(prefix), str(paths.OPS_DIR)],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert proc.stdout.strip() == "OK Reused"

    # Bytecode bật trước khi import dwh_ops, nên module của dwh_ops có .pyc trong prefix.
    assert any(prefix.rglob("reuse*.pyc")), "tiến trình con không ghi bytecode nào: kiểm tra mất ý nghĩa"
    assert _phase_pyc(prefix) == []
    assert _bytecode_snapshot() - before == frozenset()


# ---------------------------------------------------------------------------
# Bộ dò AST nhận diện đúng ví dụ
# ---------------------------------------------------------------------------


def test_forbidden_references_detects_examples() -> None:
    bad = textwrap.dedent(
        """
        from etl_pipeline.source_reader import SourceReader
        from etl_pipeline import extractor
        from etl_pipeline.extractor import Extractor
        from etl_pipeline.pipeline import run_pipeline
        import etl_pipeline.extractor as ex
        x = pipeline.run_pipeline_detailed
        y = extract_table
        z = importlib.import_module("etl_pipeline.extractor")
        w = getattr(m, "SourceReader")
        """
    )
    assert sorted({line for line, _ in forbidden_references(bad)}) == [2, 3, 4, 5, 6, 7, 8, 9, 10]

    good = textwrap.dedent(
        '''
        """Docstring nhắc SourceReader và run_pipeline chỉ là văn bản."""
        from etl_pipeline.source_reader import EtlSqlSource, cast_type_sql
        from etl_pipeline import extract_plan
        PHASE3 = {"source_reader": "source_reader", "transform_rows": "transform.rows"}
        msg = "không gọi run_pipeline ở đây"
        '''
    )
    assert forbidden_references(good) == []


def test_imports_subprocess_detects_examples() -> None:
    src = textwrap.dedent(
        """
        import subprocess
        from subprocess import run
        import subprocess as sp
        m = importlib.import_module("subprocess")
        import shutil
        text = "chạy bằng subprocess"
        """
    )
    assert imports_subprocess(src) == [2, 3, 4, 5]


def test_dangerous_calls_detects_examples() -> None:
    src = textwrap.dedent(
        """
        os.kill(pid, 9)
        os.system("dir")
        from os import kill
        run(argv, shell=True)
        run(argv, shell=flag)
        run(argv, shell=False)
        proc.kill()
        psutil.Process(pid).terminate()
        """
    )
    assert [line for line, _ in dangerous_calls(src)] == [2, 3, 4, 5, 6]


def test_ccp_env_strings_detects_examples() -> None:
    src = (
        f"a = {CCP_ENV_PREFIX + 'HOST'!r}\n"
        "b = 'DWH_DB_HOST'\n"
        f"c = 'X_{CCP_ENV_PREFIX}'\n"
        f"d = f'{CCP_ENV_PREFIX}{{b}}'\n"
        "e = 'CC' + 'P_DB_'\n"
    )
    assert ccp_env_strings(src) == [1, 4]


def test_scheduler_command_strings_detects_examples() -> None:
    src = f"a = {SCHEDULER_COMMANDS[0] + ' /create'!r}\nb = 'run'\nc = {SCHEDULER_COMMANDS[1]!r}\n"
    assert scheduler_command_strings(src) == [1, 3]


# ---------------------------------------------------------------------------
# Ranh giới trên mọi file ops/dwh_ops/*.py (glob lúc chạy)
# ---------------------------------------------------------------------------


def test_package_has_python_files() -> None:
    names = {p.name for p in _package_files()}
    assert {"__init__.py", "paths.py", "reuse.py", "models.py", "masking_ops.py", "exit_codes.py"} <= names


@pytest.mark.parametrize("path", _package_files(), ids=lambda p: p.name)
def test_package_file_has_no_forbidden_reference(path: Path) -> None:
    assert forbidden_references(_read(path), str(path)) == []


@pytest.mark.parametrize("path", _package_files(), ids=lambda p: p.name)
def test_only_allowed_files_import_subprocess(path: Path) -> None:
    if path.name in SUBPROCESS_ALLOWED_FILES:
        return
    assert imports_subprocess(_read(path), str(path)) == []


@pytest.mark.parametrize("path", _package_files(), ids=lambda p: p.name)
def test_package_file_has_no_kill_system_or_shell(path: Path) -> None:
    assert dangerous_calls(_read(path), str(path)) == []


@pytest.mark.parametrize("path", _package_files(), ids=lambda p: p.name)
def test_package_file_has_no_ccp_env_string(path: Path) -> None:
    assert ccp_env_strings(_read(path), str(path)) == []


@pytest.mark.parametrize("path", _package_files(), ids=lambda p: p.name)
def test_subprocess_files_do_not_mention_scheduler_registration(path: Path) -> None:
    source = _read(path)
    if not imports_subprocess(source, str(path)):
        return
    assert scheduler_command_strings(source, str(path)) == []
