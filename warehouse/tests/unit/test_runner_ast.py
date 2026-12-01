"""Kiểm tra tĩnh bằng AST (Req 18.3): ``runner.py``, ``embedded_pg.py``, ``catalog.py``,
``checks.py`` không chứa chuỗi literal (kể cả docstring, f-string, bytes) nhắc tới file cấu hình
môi trường của repo hay tiền tố biến kết nối của database nguồn, và không gọi ``os.getenv`` /
``os.environ.get``.

Các mẫu cấm được ghép từ nhiều phần để chính file test này không chứa chúng nguyên văn. File
thiếu thì test fail (không skip).
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

PACKAGE_DIR = Path(__file__).resolve().parents[2] / "dwh_warehouse"
MODULES = ("runner.py", "embedded_pg.py", "catalog.py", "checks.py")

_DOT_ENV = "." + "env"
FORBIDDEN_LITERALS = {
    "DOT_ENV": re.compile(re.escape(_DOT_ENV) + r"(?![A-Za-z0-9_])"),
    "CCP_DB_PREFIX": re.compile(re.escape("CCP" + "_DB_")),
    "EXCHANGE_DB_PREFIX": re.compile(re.escape("EXCHANGE" + "_DB_")),
}


def _parse(name: str) -> ast.Module:
    path = PACKAGE_DIR / name
    assert path.is_file(), f"thiếu module {name}"
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _string_literals(tree: ast.AST) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant):
            if isinstance(node.value, str):
                out.append((node.lineno, node.value))
            elif isinstance(node.value, bytes):
                out.append((node.lineno, node.value.decode("utf-8", errors="replace")))
    return out


def _is_name(node: ast.AST, name: str) -> bool:
    return isinstance(node, ast.Name) and node.id == name


def _is_os_environ(node: ast.AST, environ_aliases: set[str]) -> bool:
    if isinstance(node, ast.Attribute) and node.attr == "environ" and _is_name(node.value, "os"):
        return True
    return isinstance(node, ast.Name) and node.id in environ_aliases


def _forbidden_calls(tree: ast.AST) -> list[tuple[int, str]]:
    """``os.getenv(...)``, ``getenv(...)`` (import từ ``os``), ``os.environ.get(...)``,
    ``environ.get(...)`` (import từ ``os``), và chính các lệnh ``from os import getenv``."""
    getenv_aliases: set[str] = set()
    environ_aliases: set[str] = set()
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "os":
            for alias in node.names:
                if alias.name in ("getenv", "getenvb"):
                    getenv_aliases.add(alias.asname or alias.name)
                    found.append((node.lineno, f"from os import {alias.name}"))
                elif alias.name == "environ":
                    environ_aliases.add(alias.asname or alias.name)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute):
            if func.attr in ("getenv", "getenvb") and _is_name(func.value, "os"):
                found.append((node.lineno, f"os.{func.attr}"))
            elif func.attr == "get" and _is_os_environ(func.value, environ_aliases):
                found.append((node.lineno, "os.environ.get"))
        elif isinstance(func, ast.Name) and func.id in getenv_aliases:
            found.append((node.lineno, func.id))
    return found


@pytest.mark.parametrize("module", MODULES)
def test_no_forbidden_string_literals(module: str) -> None:
    tree = _parse(module)
    hits = [
        f"{module}:{lineno}: {code}"
        for lineno, text in _string_literals(tree)
        for code, pattern in FORBIDDEN_LITERALS.items()
        if pattern.search(text)
    ]
    assert hits == []


@pytest.mark.parametrize("module", MODULES)
def test_no_getenv_calls(module: str) -> None:
    hits = [f"{module}:{lineno}: {what}" for lineno, what in _forbidden_calls(_parse(module))]
    assert hits == []


# ---------------------------------------------------------------------------
# Kiểm tra chính bộ dò trên mã mẫu (để test trên không pass vì bộ dò hỏng)
# ---------------------------------------------------------------------------


_SAMPLE_BAD = "\n".join(
    [
        '"""Đọc file ' + _DOT_ENV + ' ở gốc repo."""',
        "import os",
        "from os import getenv as ge, environ as env",
        "a = os.getenv('X')",
        "b = os.environ.get('Y')",
        "c = ge('Z')",
        "d = env.get('W')",
        "e = f'{a}" + "CCP" + "_DB_HOST'",
        "g = b'" + "EXCHANGE" + "_DB_PORT'",
    ]
)

_SAMPLE_OK = "\n".join(
    [
        '"""Đọc os.environ và file ' + _DOT_ENV + 'iron_like."""',
        "import os",
        "names = sorted(k for k in list(os.environ) if k.startswith('PG'))",
        "for n in names:",
        "    del os.environ[n]",
        "x = {}.get('k')",
    ]
)


def test_detector_flags_bad_sample() -> None:
    tree = ast.parse(_SAMPLE_BAD)
    literal_codes = {
        code for _, text in _string_literals(tree) for code, p in FORBIDDEN_LITERALS.items() if p.search(text)
    }
    assert literal_codes == set(FORBIDDEN_LITERALS)
    calls = sorted(what for _, what in _forbidden_calls(tree))
    assert calls == ["from os import getenv", "ge", "os.environ.get", "os.environ.get", "os.getenv"]


def test_detector_accepts_ok_sample() -> None:
    tree = ast.parse(_SAMPLE_OK)
    assert [t for _, t in _string_literals(tree) if any(p.search(t) for p in FORBIDDEN_LITERALS.values())] == []
    assert _forbidden_calls(tree) == []
