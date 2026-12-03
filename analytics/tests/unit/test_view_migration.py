"""Unit test trên View_Migration thật ``warehouse/migrations/007_create_analytics_views.sql``.

Requirements 3.1, 3.2, 3.4, 3.7, 13.2. Chỉ phân tích tĩnh, không kết nối database:

- ``migrations.lint`` của Phase 2 và ``lint_views`` của Phase 4 không có finding.
- Mọi câu lệnh thuộc đúng 4 loại cho phép, theo thứ tự: ``CREATE SCHEMA IF NOT EXISTS mart``,
  ``COMMENT ON SCHEMA mart``, rồi mỗi view của View_Manifest ``CREATE OR REPLACE VIEW mart.<v>``
  ngay sau đó ``COMMENT ON VIEW mart.<v>``.
- ``load_migration_set`` thấy 9 file ``001``–``009`` theo thứ tự; View_Migration là file có tên
  ``VIEW_MIGRATION_NAME``.
- Tên schema nguồn, ``<bảng nguồn>.<cột>`` và giá trị mã (đọc lúc chạy từ Phase1_Snapshot) không
  xuất hiện; thiếu Phase1_Snapshot thì bỏ qua. Thông báo lỗi chỉ ghi số dòng và loại.
"""

from __future__ import annotations

import json
from functools import lru_cache
from typing import Any

import pytest

from dwh_analytics.hygiene_p4 import load_snapshot
from dwh_analytics.paths import MANIFEST_PATH, MIGRATIONS_DIR, VIEW_MIGRATION_NAME, VIEW_MIGRATION_PATH
from dwh_analytics.reuse import reused
from dwh_analytics.view_lint import dwh_tables_from_manifest, lint_views
from dwh_analytics.view_manifest import load_view_manifest

EXPECTED_NUMBERS = [1, 2, 3, 4, 5, 6, 7, 8, 9]
MART = "mart"


@lru_cache(maxsize=1)
def _sql() -> str:
    raw = VIEW_MIGRATION_PATH.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), "View_Migration không được có BOM"
    return raw.decode("utf-8")


@lru_cache(maxsize=1)
def _schema_manifest() -> dict[str, Any]:
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


def _statements() -> list[list[Any]]:
    r = reused()
    return r.split_statements(r.tokenize(_sql()))


def _punct(tok: Any, ch: str) -> bool:
    return tok.kind == "OTHER" and tok.value == ch


def _qualified(stmt: list[Any], i: int) -> tuple[str, str, int]:
    """``schema.name`` (WORD chưa quote) tại ``i``; trả (schema, name, vị trí sau tên)."""
    assert i + 2 < len(stmt), stmt[0].line
    a, dot, b = stmt[i], stmt[i + 1], stmt[i + 2]
    assert a.kind == "WORD" and _punct(dot, ".") and b.kind == "WORD", a.line
    return a.folded, b.folded, i + 3


def _is_comment_tail(stmt: list[Any], j: int) -> bool:
    return len(stmt) == j + 2 and stmt[j].is_word("is") and stmt[j + 1].kind == "STRING"


def _kind(stmt: list[Any]) -> tuple[str, str | None]:
    """(loại, tên view hoặc None). Loại ngoài 4 loại cho phép trả ``("other", None)``."""
    words = [t.folded if t.kind == "WORD" else None for t in stmt[:5]]
    if words[:5] == ["create", "schema", "if", "not", "exists"] and len(stmt) == 6:
        if stmt[5].is_word(MART):
            return "create_schema", None
    elif words[:4] == ["create", "or", "replace", "view"]:
        schema, name, j = _qualified(stmt, 4)
        if schema == MART and j < len(stmt) - 1 and stmt[j].is_word("as"):
            return "create_view", name
    elif words[:3] == ["comment", "on", "schema"]:
        if len(stmt) > 3 and stmt[3].is_word(MART) and _is_comment_tail(stmt, 4):
            return "comment_schema", None
    elif words[:3] == ["comment", "on", "view"]:
        schema, name, j = _qualified(stmt, 3)
        if schema == MART and _is_comment_tail(stmt, j):
            return "comment_view", name
    return "other", None


# ---------------------------------------------------------------------------
# Lint (Req 3.7)
# ---------------------------------------------------------------------------


def test_phase2_lint_has_no_findings() -> None:
    findings = reused().lint(VIEW_MIGRATION_NAME, _sql())
    assert [(f.line, f.code, f.detail) for f in findings] == []


def test_view_lint_has_no_findings() -> None:
    vm = load_view_manifest()
    assert vm.migration == VIEW_MIGRATION_NAME
    assert vm.schema == MART
    tables = dwh_tables_from_manifest(_schema_manifest())
    assert tables
    findings = lint_views(VIEW_MIGRATION_NAME, _sql(), vm, tables)
    assert [str(f) for f in findings] == []


# ---------------------------------------------------------------------------
# Loại và thứ tự câu lệnh (Req 3.1, 3.2)
# ---------------------------------------------------------------------------


def test_statements_are_only_the_four_allowed_kinds_in_order() -> None:
    stmts = _statements()
    kinds = [_kind(s) for s in stmts]
    bad = [s[0].line for s, (k, _) in zip(stmts, kinds) if k == "other"]
    assert bad == [], "câu lệnh ngoài 4 loại cho phép tại các dòng trên"

    expected: list[tuple[str, str | None]] = [("create_schema", None), ("comment_schema", None)]
    for name in load_view_manifest().names:
        expected += [("create_view", name), ("comment_view", name)]
    assert kinds == expected


def test_no_comment_on_column_and_no_string_outside_comment() -> None:
    for stmt in _statements():
        if stmt[0].is_word("comment"):
            assert not stmt[2].is_word("column"), stmt[0].line
            continue
        strings = [t.line for t in stmt if t.kind == "STRING" or (t.kind == "DOLLAR" and t.text != "$")]
        assert strings == []


def test_view_bodies_reference_only_qualified_relations() -> None:
    """Sau ``FROM``/``JOIN`` trong thân view chỉ có ``(``, ``dwh.<bảng>`` hoặc tên CTE không schema."""
    tables = dwh_tables_from_manifest(_schema_manifest())
    for stmt in _statements():
        if _kind(stmt)[0] != "create_view":
            continue
        for i, tok in enumerate(stmt):
            if not tok.is_word("from", "join") or stmt[i - 1].is_word("distinct"):
                continue
            nxt = stmt[i + 1]
            if _punct(nxt, "(") or not _punct(stmt[i + 2], "."):
                continue  # subquery hoặc CTE (lint_views kiểm tên CTE)
            schema, name, _ = _qualified(stmt, i + 1)
            assert schema == "dwh" and name in tables, tok.line


# ---------------------------------------------------------------------------
# Migration_Set (Req 3.1)
# ---------------------------------------------------------------------------


def test_load_migration_set_sees_eight_files_in_order() -> None:
    mset = reused().load_migration_set(MIGRATIONS_DIR)
    assert mset.ok, [(v.code, v.name, v.detail) for v in mset.violations]
    assert [f.number for f in mset.files] == EXPECTED_NUMBERS
    assert [f.name for f in mset.files] == sorted(f.name for f in mset.files)
    view_files = [f for f in mset.files if f.name == VIEW_MIGRATION_NAME]
    assert len(view_files) == 1
    assert view_files[0].sql == _sql()


# ---------------------------------------------------------------------------
# Không có tên nguồn hay giá trị mã (Req 3.4, 13.2)
# ---------------------------------------------------------------------------


def _source_names() -> Any:
    snapshot = load_snapshot()
    if snapshot is None:
        pytest.skip("không có Phase1_Snapshot; bỏ qua kiểm tra tên nguồn và giá trị mã")
    names = reused().source_names_from_snapshot(snapshot)
    assert names.core_tables and names.code_values
    return names


def test_no_source_schema_or_source_column_reference() -> None:
    names = _source_names()
    hits = reused().find_source_refs(_sql(), names.source_schema, names.core_tables)
    assert hits == []  # chỉ (dòng, loại); không chứa giá trị


def test_no_code_value_literal() -> None:
    names = _source_names()
    assert reused().find_code_literals(_sql(), names.code_values) == []
