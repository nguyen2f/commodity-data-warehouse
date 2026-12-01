"""Unit test cho khung khóa ``recon_source_keys.sql`` và ``SourceSession.source_keys`` (PA5-20).

- Khung SQL: đúng header ``-- qid: recon_source_keys``, placeholder ``{schema} {table} {k} {g}``, bind
  param ``lsd/after/page``; không string literal, không tên nguồn thật (đọc Phase1_Snapshot lúc chạy).
- ``build_keys_statement`` trên đặc tả tổng hợp và Extract_Plan thật: câu render (trang đầu và trang
  sau) được ``sql_guard`` của Phase 1 chấp nhận, không có từ cấm.
- ``SourceSession.source_keys`` qua ``open_readonly`` thật với ``connect`` giả: đọc theo trang keyset,
  mọi câu gửi đi đã qua guard; vượt trần → ``None``.

Tên nguồn tổng hợp được ghép lúc chạy; assertion không nêu giá trị khóa hay tên nguồn.

**Validates: Requirements 9.6, 9.12, 9.14, 9.15, 9.16**
"""

from __future__ import annotations

import dataclasses
import json
import re
from typing import Any

import pytest

from dwh_ops.paths import ANALYSIS_PATH, MANIFEST_PATH, RECON_MANIFEST_PATH, SNAPSHOT_PATH, SOURCE_MAPPING_PATH
from dwh_ops.recon_manifest import load_recon_manifest
from dwh_ops.recon_source import (
    KEYS_BIND_PARAMS,
    KEYS_PLACEHOLDERS,
    KEYS_TEMPLATE_PATH,
    KEYS_TEMPLATE_QID,
    SourceSession,
    SourceTemplateError,
    build_keys_statement,
    keys_params,
    load_template_text,
    parse_template,
)
from dwh_ops.recon_spec import resolve_recon_specs
from tests.unit.test_recon_source import (
    LSD,
    DriverConnection,
    _config,
    _real_source_names,
    forbidden_words,
    guard_ok,
    syn_spec,
)


@pytest.fixture(scope="module")
def keys_template() -> str:
    return load_template_text(KEYS_TEMPLATE_PATH)


def _preview(reused: Any, stmt: Any, after: str | None) -> str:
    return reused.sql_catalog.render_preview(stmt.text, keys_params(stmt, after))


def test_keys_template_structure(reused, keys_template):
    stmt = parse_template(
        keys_template,
        catalog=reused.sql_catalog,
        qid=KEYS_TEMPLATE_QID,
        placeholders=KEYS_PLACEHOLDERS,
        binds=KEYS_BIND_PARAMS,
    )
    assert stmt.lstrip().lower().startswith("select")
    assert reused.sql_catalog.placeholders_of(stmt) == KEYS_PLACEHOLDERS
    assert reused.sql_catalog.bind_params_of(stmt) == KEYS_BIND_PARAMS
    with pytest.raises(SourceTemplateError):
        parse_template(keys_template, catalog=reused.sql_catalog)  # header khác qid tổng hợp


def test_keys_template_has_no_literal(keys_template):
    assert "'" not in keys_template
    assert '"' not in keys_template
    assert "$" not in keys_template


def test_keys_template_has_no_real_source_names(keys_template):
    names = _real_source_names()
    if not names:
        pytest.skip("thiếu Phase1_Snapshot (Local_Only)")
    lowered = keys_template.lower()
    hits = sum(1 for n in names if re.search(r"(?<![a-z0-9_])" + re.escape(n.lower()) + r"(?![a-z0-9_])", lowered))
    assert hits == 0, f"{hits} tên nguồn xuất hiện trong khung SQL"


@pytest.mark.parametrize("grain", [True, False])
def test_build_keys_statement_passes_guard(reused, keys_template, grain):
    spec = syn_spec(grain=grain)
    stmt = build_keys_statement(keys_template, spec, load_start_date=LSD, page_size=100, catalog=reused.sql_catalog)
    assert stmt.lsd == (LSD.isoformat() if grain else None)
    assert stmt.page_size == 100
    for after in (None, "k-after"):
        preview = _preview(reused, stmt, after)
        assert guard_ok(reused, preview)
        assert forbidden_words(reused, preview) == set()
        assert "%(" not in preview
        assert f'"{spec.schema}"."{spec.source_table}"' in preview
        assert f'CAST("{spec.key_column}" AS text)' in preview
        assert "LIMIT 100" in preview
        grain_ident = spec.grain_column if grain else spec.watermark_column
        assert f'"{grain_ident}" >= CAST(' in preview


def test_build_keys_statement_rejects_bad_input(reused, keys_template):
    for page in (0, 50_001, True):
        with pytest.raises(ValueError):
            build_keys_statement(keys_template, syn_spec(), load_start_date=LSD, page_size=page, catalog=reused.sql_catalog)
    with pytest.raises(ValueError):
        build_keys_statement(
            keys_template, dataclasses.replace(syn_spec(), key_column=""), load_start_date=LSD, catalog=reused.sql_catalog
        )
    stmt = build_keys_statement(keys_template, syn_spec(), load_start_date=LSD, catalog=reused.sql_catalog)
    with pytest.raises(ValueError):
        keys_params(stmt, "x\x00")


def test_build_keys_statement_on_real_plan(reused, keys_template):
    if not (SNAPSHOT_PATH.is_file() and SOURCE_MAPPING_PATH.is_file() and ANALYSIS_PATH.is_file()):
        pytest.skip("thiếu Phase1_Snapshot, Source_Mapping_File hoặc analysis.json (Local_Only)")
    snapshot, mapping, analysis = reused.load_plan_inputs(SNAPSHOT_PATH, SOURCE_MAPPING_PATH, ANALYSIS_PATH)
    plan = reused.build_extract_plan(snapshot, mapping, analysis)
    schema_manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8-sig"))
    mappings = reused.build_row_mappings(mapping, schema_manifest)
    pii = reused.pii_columns_from_snapshot(snapshot)
    specs, errors = resolve_recon_specs(
        load_recon_manifest(RECON_MANIFEST_PATH), plan, mappings, schema_manifest, pii, cast_type_sql=reused.cast_type_sql
    )
    assert errors == []
    session = SourceSession(config=object(), reused=reused, pii=pii, keys_template_text=keys_template)
    bad: list[str] = []
    for spec in specs:
        stmt = session.keys_statement(spec, load_start_date=plan.load_start_date)
        for after in (None, "0"):
            preview = _preview(reused, stmt, after)
            if not (guard_ok(reused, preview) and not forbidden_words(reused, preview) and "%(" not in preview):
                bad.append(spec.table.dwh_table)
    assert bad == []


class KeysDriver:
    """Thay ``psycopg2.connect``: trả lời Q00 của Phase 1 và câu khóa theo trang (theo thứ tự gọi)."""

    def __init__(self, catalog: Any, pages: list[list[str]]) -> None:
        self.catalog = catalog
        self.pages = list(pages)
        self.connections: list[DriverConnection] = []

    def __call__(self, **kwargs: Any) -> DriverConnection:
        show = {
            "transaction_read_only": "on",
            "default_transaction_read_only": "on",
            "standard_conforming_strings": "on",
            "application_name": kwargs.get("application_name") or "",
            "server_version": "16.2",
            "is_superuser": "off",
        }

        def results(text: str, params: Any) -> list[Any]:
            if text.startswith("SHOW "):
                return [(show.get(text.split()[1].rstrip(";"), "0"),)]
            if "version()" in text:
                return [{"version": "PostgreSQL 16.2", "db_name": "syn_db", "discovered_at": None}]
            if "ORDER BY s.k" in text:
                return [{"k": k} for k in (self.pages.pop(0) if self.pages else [])]
            return []

        conn = DriverConnection(self.catalog, results, description=[("v",)])
        self.connections.append(conn)
        return conn

    @property
    def executed(self) -> list[tuple[str, Any]]:
        return [pair for c in self.connections for pair in c.executed_with_params]


def test_source_keys_paginates_through_guard(reused):
    pages = [["a1", "a2"], ["a3", "a4"], ["a5"]]
    driver = KeysDriver(reused.sql_catalog, pages)
    with SourceSession(config=_config(reused), connect=driver, reused=reused) as session:
        keys = session.source_keys(syn_spec(), load_start_date=LSD, max_keys=100, page_size=2)
        assert session.key_queries == 3
    assert keys is not None and len(keys) == 5
    key_texts = [text for text, _ in driver.executed if "ORDER BY s.k" in text]
    assert len(key_texts) == 3
    assert all(guard_ok(reused, t) for t, _ in driver.executed)
    assert all(p is None for _, p in driver.executed)
    assert "CAST(NULL AS text) IS NULL" in key_texts[0]  # trang đầu: after = NULL
    assert "CAST('a2' AS text)" in key_texts[1]  # keyset: khóa cuối của trang trước
    assert "CAST('a4' AS text)" in key_texts[2]


def test_source_keys_over_cap_returns_none(reused):
    driver = KeysDriver(reused.sql_catalog, [["a1", "a2"], ["a3", "a4"], ["a5"]])
    with SourceSession(config=_config(reused), connect=driver, reused=reused) as session:
        assert session.source_keys(syn_spec(), load_start_date=LSD, max_keys=3, page_size=2) is None
        assert session.key_queries == 2


def test_source_keys_requires_open_session(reused):
    session = SourceSession(config=_config(reused), connect=KeysDriver(reused.sql_catalog, []), reused=reused)
    with pytest.raises(RuntimeError):
        session.source_keys(syn_spec(), load_start_date=LSD, max_keys=10)
