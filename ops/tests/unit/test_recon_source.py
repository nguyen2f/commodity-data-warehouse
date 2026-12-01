"""Unit test cho ``recon_source`` và ``dwh_session`` (task 5.9).

- Khung SQL ``recon_source_aggregate.sql``: đúng header/placeholder/bind param; không chứa string
  literal, tên schema nguồn hay tên bảng nguồn (đọc từ Phase1_Snapshot lúc chạy).
- ``build_source_statement`` trên đặc tả tổng hợp và trên Extract_Plan thật (dựng từ Phase1_Snapshot
  và Source_Mapping_File, bỏ qua khi thiếu): ``sql_guard.check(render_preview(...))`` chấp nhận, không
  có từ cấm.
- ``SourceSession`` với ``connect`` giả qua ``open_readonly`` thật của Phase 1: ``application_name``
  là ``dwh_phase5_ops``; ``transaction_read_only = off`` → ``SourceUnavailable``.
- ``cmd_dwh_ensure`` với target giả: ``DWH_DB_*`` → 3 không gọi ``open_target``; ``DwhStartFailed``
  → 7, thông báo không chứa host hay cổng.

Tên nguồn tổng hợp, host và IP được ghép lúc chạy. Với đầu vào thật (Local_Only), assertion chỉ nêu
tên bảng DWH hoặc số đếm, không bao giờ nêu tên nguồn.

**Validates: Requirements 1.1, 1.3, 9.3, 9.6, 9.11, 9.12**
"""

from __future__ import annotations

import json
import re
import secrets
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from dwh_ops import dwh_session
from dwh_ops.exit_codes import EXIT_DWH_UNAVAILABLE, EXIT_GUARD, EXIT_OK
from dwh_ops.paths import ANALYSIS_PATH, MANIFEST_PATH, RECON_MANIFEST_PATH, SNAPSHOT_PATH, SOURCE_MAPPING_PATH
from dwh_ops.recon_manifest import ReconTable, load_recon_manifest
from dwh_ops.recon_source import (
    APPLICATION_NAME,
    BIND_PARAMS,
    PLACEHOLDERS,
    PiiColumnRequested,
    SourceSession,
    SourceTemplateError,
    build_source_statement,
    load_template_text,
    parse_template,
    render_source_preview,
)
from dwh_ops.recon_spec import ReconTableSpec, SourceMeasure, resolve_recon_specs
from tests.conftest import FakeConnection, FakeCursor, FakeTarget

LSD = date(2026, 1, 1)
WM_VALUE = "2026-03-01 00:00:00"


def _syn(prefix: str) -> str:
    return prefix + secrets.token_hex(4)


def syn_spec(*, grain: bool = True, measures: int = 2) -> ReconTableSpec:
    names = tuple(f"q{i}" for i in range(1, measures + 1))
    table = ReconTable(
        dwh_table="fact_syn" if grain else "dim_syn",
        kind="FACT" if grain else "DIM",
        key="syn_key",
        surrogate_key="syn_sk",
        measures=names,
    )
    return ReconTableSpec(
        table=table,
        logical=_syn("lg_"),
        schema=_syn("sch_"),
        source_table=_syn("tb_"),
        key_column=_syn("k_"),
        watermark_column=_syn("w_"),
        watermark_cast="timestamp",
        grain_column=_syn("g_") if grain else None,
        measures=tuple(
            SourceMeasure(alias=f"m{i}", source_column=_syn("c_"), dwh_column=n, scale=i + 1)
            for i, n in enumerate(names, start=1)
        ),
    )


def guard_ok(reused: Any, text: str) -> bool:
    return bool(reused.guard_check(text).allowed)


def forbidden_words(reused: Any, text: str) -> set[str]:
    words = {t.folded for t in reused.sql_guard.tokenize(text) if t.kind == "WORD"}
    return words & reused.sql_guard.FORBIDDEN_WORDS


@pytest.fixture(scope="module")
def template_text() -> str:
    return load_template_text()


# ---------------------------------------------------------------------------
# Khung SQL
# ---------------------------------------------------------------------------


def test_template_structure(reused, template_text):
    stmt = parse_template(template_text, catalog=reused.sql_catalog)
    assert reused.sql_catalog.placeholders_of(stmt) == PLACEHOLDERS
    assert reused.sql_catalog.bind_params_of(stmt) == BIND_PARAMS
    assert stmt.lstrip().lower().startswith("select")


def test_template_rejects_wrong_header_and_extra_statement(reused, template_text):
    with pytest.raises(SourceTemplateError):
        parse_template(template_text.replace("-- qid: recon_source_aggregate", "-- qid: other"), catalog=reused.sql_catalog)
    with pytest.raises(SourceTemplateError):
        parse_template(template_text + "\nSELECT 1;\n", catalog=reused.sql_catalog)


def test_template_has_no_literal_or_quoted_identifier(template_text):
    assert "'" not in template_text
    assert '"' not in template_text
    assert "$" not in template_text


def _real_source_names() -> set[str]:
    """Tên schema nguồn và bảng nguồn thật (chỉ trong bộ nhớ); rỗng khi thiếu Phase1_Snapshot."""
    if not SNAPSHOT_PATH.is_file():
        return set()
    from dwh_ops.reuse import reused as load

    r = load()
    snapshot = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8-sig"))
    names = r.source_names_from_snapshot(snapshot)
    out = {names.source_schema, *names.core_tables}
    if SOURCE_MAPPING_PATH.is_file() and ANALYSIS_PATH.is_file():
        snap, mapping, analysis = r.load_plan_inputs(SNAPSHOT_PATH, SOURCE_MAPPING_PATH, ANALYSIS_PATH)
        plan = r.build_extract_plan(snap, mapping, analysis)
        for tp in plan.tables:
            out.update({tp.schema, tp.table, tp.logical})
    return {n for n in out if isinstance(n, str) and n}


def test_template_has_no_real_source_names(template_text):
    names = _real_source_names()
    if not names:
        pytest.skip("thiếu Phase1_Snapshot (Local_Only)")
    lowered = template_text.lower()
    hits = sum(1 for n in names if re.search(r"(?<![a-z0-9_])" + re.escape(n.lower()) + r"(?![a-z0-9_])", lowered))
    assert hits == 0, f"{hits} tên nguồn xuất hiện trong khung SQL"


# ---------------------------------------------------------------------------
# build_source_statement trên đặc tả tổng hợp
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("grain", [True, False])
@pytest.mark.parametrize("wm", [WM_VALUE, None])
def test_build_source_statement_synthetic(reused, template_text, grain, wm):
    spec = syn_spec(grain=grain)
    stmt = build_source_statement(template_text, spec, load_start_date=LSD, watermark_value=wm, catalog=reused.sql_catalog)
    assert stmt.params == {"lsd": LSD.isoformat() if grain else None, "wm": wm}
    assert dict(stmt.aliases) == {"m1": "q1", "m2": "q2"}
    preview = render_source_preview(stmt, catalog=reused.sql_catalog)
    assert guard_ok(reused, preview)
    assert forbidden_words(reused, preview) == set()
    assert "%(" not in preview
    assert f'"{spec.schema}"."{spec.source_table}"' in preview
    assert f'"{spec.key_column}" AS k' in preview
    for m in spec.measures:
        assert f'"{m.source_column}" AS "{m.alias}"' in preview
        assert f'round(CAST(s."{m.alias}" AS numeric), {m.scale})' in preview
    grain_ident = spec.grain_column if grain else spec.watermark_column
    assert f'"{grain_ident}" >= CAST(' in preview


def test_build_source_statement_without_measures(reused, template_text):
    stmt = build_source_statement(
        template_text, syn_spec(grain=False, measures=0), load_start_date=LSD, watermark_value=None, catalog=reused.sql_catalog
    )
    assert stmt.aliases == {}
    assert guard_ok(reused, render_source_preview(stmt, catalog=reused.sql_catalog))


@pytest.mark.parametrize(
    "change",
    [
        {"watermark_cast": "timestamp; select"},
        {"schema": ""},
        {"key_column": "k\x00"},
    ],
)
def test_build_source_statement_rejects_bad_spec(reused, template_text, change):
    import dataclasses

    spec = dataclasses.replace(syn_spec(), **change)
    with pytest.raises(ValueError):
        build_source_statement(template_text, spec, load_start_date=LSD, watermark_value=None, catalog=reused.sql_catalog)


def test_build_source_statement_rejects_bad_scale_and_alias(reused, template_text):
    import dataclasses

    base = syn_spec()
    for measure in (
        dataclasses.replace(base.measures[0], scale=31),
        dataclasses.replace(base.measures[0], alias="x1"),
        dataclasses.replace(base.measures[0], alias="m2"),
    ):
        spec = dataclasses.replace(base, measures=(measure, base.measures[1]))
        with pytest.raises(ValueError):
            build_source_statement(template_text, spec, load_start_date=LSD, watermark_value=None, catalog=reused.sql_catalog)


# ---------------------------------------------------------------------------
# build_source_statement trên Extract_Plan thật (Local_Only; bỏ qua khi thiếu)
# ---------------------------------------------------------------------------


def test_build_source_statement_on_real_plan(reused, template_text):
    if not (SNAPSHOT_PATH.is_file() and SOURCE_MAPPING_PATH.is_file() and ANALYSIS_PATH.is_file()):
        pytest.skip("thiếu Phase1_Snapshot, Source_Mapping_File hoặc analysis.json (Local_Only)")
    snapshot, mapping, analysis = reused.load_plan_inputs(SNAPSHOT_PATH, SOURCE_MAPPING_PATH, ANALYSIS_PATH)
    plan = reused.build_extract_plan(snapshot, mapping, analysis)
    plan_problems = len(reused.validate_plan_against_snapshot(plan, snapshot))
    assert plan_problems == 0, f"{plan_problems} vấn đề Extract_Plan so với Phase1_Snapshot"
    schema_manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8-sig"))
    mappings = reused.build_row_mappings(mapping, schema_manifest)
    pii = reused.pii_columns_from_snapshot(snapshot)
    tables = load_recon_manifest(RECON_MANIFEST_PATH)

    specs, errors = resolve_recon_specs(tables, plan, mappings, schema_manifest, pii, cast_type_sql=reused.cast_type_sql)
    assert errors == []  # thông báo lỗi chỉ nêu tên DWH
    assert [s.table.dwh_table for s in specs] == [t.dwh_table for t in tables]

    session = SourceSession(config=SimpleNamespace(), reused=reused, pii=pii, template_text=template_text)
    bad: list[str] = []
    for spec in specs:
        for wm in (None, "0"):
            stmt = session.statement(spec, load_start_date=plan.load_start_date, watermark_value=wm)
            preview = render_source_preview(stmt, catalog=reused.sql_catalog)
            ok = guard_ok(reused, preview) and not forbidden_words(reused, preview) and "%(" not in preview
            if not ok:
                bad.append(spec.table.dwh_table)
    assert bad == []


# ---------------------------------------------------------------------------
# SourceSession với connect giả (open_readonly thật của Phase 1)
# ---------------------------------------------------------------------------


class DriverCursor(FakeCursor):
    """``FakeCursor`` có ``mogrify`` như psycopg2 (ghép literal đã quote, không cần kết nối)."""

    def mogrify(self, query: Any, vars: Any = None) -> str:
        catalog = self.connection.catalog
        text = query if isinstance(query, str) else catalog.render_composable(query)
        if vars is None:
            return text
        return text % {k: catalog.quote_literal(v) for k, v in vars.items()}


class DriverConnection(FakeConnection):
    def __init__(self, catalog: Any, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.catalog = catalog

    def cursor(self, name: str | None = None, **kwargs: Any) -> DriverCursor:
        if self.closed:
            raise RuntimeError("DriverConnection: connection đã đóng")
        cur = DriverCursor(self, name=name, **kwargs)
        self.cursors.append(cur)
        return cur


AGG_ROW = {
    "scope_rows": 10,
    "before_lsd_rows": 2,
    "empty_key_rows": 1,
    "distinct_keys": 8,
    "late_rows": 0,
    "m1": Decimal("12.50"),
    "m2": None,
}


class FakeDriver:
    """Thay ``psycopg2.connect``: trả lời Q00 của Phase 1 và câu tổng hợp đối soát."""

    def __init__(self, catalog: Any, *, read_only: str = "on", app_name: str | None = None) -> None:
        self.catalog = catalog
        self.read_only = read_only
        self.app_name = app_name
        self.kwargs: list[dict[str, Any]] = []
        self.connections: list[DriverConnection] = []

    def __call__(self, **kwargs: Any) -> DriverConnection:
        self.kwargs.append(dict(kwargs))
        show = {
            "transaction_read_only": self.read_only,
            "default_transaction_read_only": self.read_only,
            "standard_conforming_strings": "on",
            "application_name": self.app_name if self.app_name is not None else kwargs.get("application_name") or "",
            "server_version": "16.2",
            "is_superuser": "off",
        }

        def results(text: str, params: Any) -> list[Any]:
            if text.startswith("SHOW "):
                return [(show.get(text.split()[1].rstrip(";"), "0"),)]
            if "version()" in text:
                return [{"version": "PostgreSQL 16.2", "db_name": "syn_db", "discovered_at": None}]
            if "scope_rows" in text:
                return [dict(AGG_ROW)]
            return []

        conn = DriverConnection(self.catalog, results, description=[("v",)])
        self.connections.append(conn)
        return conn

    @property
    def executed(self) -> list[tuple[str, Any]]:
        return [pair for c in self.connections for pair in c.executed_with_params]


def _config(reused: Any) -> Any:
    target = reused.connection.DbTarget(_syn("h") + ".invalid", 1, "syn_db", "syn_user", "")
    return SimpleNamespace(ccp=target, secrets=())


def test_source_session_uses_phase5_application_name_and_guard(reused):
    driver = FakeDriver(reused.sql_catalog)
    spec = syn_spec()
    with SourceSession(config=_config(reused), connect=driver, reused=reused) as session:
        assert session.is_open
        agg = session.aggregate(spec, load_start_date=LSD, watermark_value=WM_VALUE)
        assert session.queries == 1
    assert not session.is_open

    assert [k.get("application_name") for k in driver.kwargs] == [APPLICATION_NAME]
    assert APPLICATION_NAME == "dwh_phase5_ops"
    assert "default_transaction_read_only=on" in driver.kwargs[0].get("options", "")
    conn = driver.connections[0]
    assert conn.closed
    assert ("set_session", {"readonly": True, "autocommit": True}) in conn.events

    executed = driver.executed
    assert executed[0][0].startswith("SHOW transaction_read_only")
    assert all(params is None for _, params in executed)  # chuỗi gửi đi là chuỗi guard đã kiểm
    assert all(guard_ok(reused, text) for text, _ in executed)
    agg_texts = [text for text, _ in executed if "scope_rows" in text]
    assert len(agg_texts) == 1
    assert f"CAST('{WM_VALUE}' AS timestamp)" in agg_texts[0]
    assert f"CAST('{LSD.isoformat()}' AS date)" in agg_texts[0]

    assert (agg.scope_rows, agg.before_lsd_rows, agg.empty_key_rows, agg.distinct_keys, agg.late_rows) == (10, 2, 1, 8, 0)
    assert agg.measures == {"q1": Decimal("12.50"), "q2": Decimal(0)}


def test_source_session_read_only_off_is_unavailable(reused):
    driver = FakeDriver(reused.sql_catalog, read_only="off")
    session = SourceSession(config=_config(reused), connect=driver, reused=reused)
    with pytest.raises(reused.SourceUnavailable) as exc:
        session.open()
    assert exc.value.status == "READONLY_NOT_CONFIRMED"
    assert not session.is_open
    assert all(c.closed for c in driver.connections)
    assert not any("scope_rows" in text for text, _ in driver.executed)


def test_source_session_wrong_application_name_is_unavailable(reused):
    driver = FakeDriver(reused.sql_catalog, app_name="other_app")
    session = SourceSession(config=_config(reused), connect=driver, reused=reused)
    with pytest.raises(reused.SourceUnavailable) as exc:
        session.open()
    assert exc.value.status == "CONNECT_FAILED"
    assert not session.is_open
    assert all(c.closed for c in driver.connections)


@pytest.mark.parametrize(
    ("settings", "status"),
    [
        ({"transaction_read_only": "off", "application_name": APPLICATION_NAME}, "READONLY_NOT_CONFIRMED"),
        ({"application_name": APPLICATION_NAME}, "READONLY_NOT_CONFIRMED"),
        ({"transaction_read_only": "on", "application_name": "dwh_phase3_etl"}, "CONNECT_FAILED"),
    ],
)
def test_confirm_session_rejects(reused, settings, status):
    session = SimpleNamespace(info=SimpleNamespace(session_settings=settings))
    with pytest.raises(reused.SourceUnavailable) as exc:
        SourceSession._confirm_session(session, reused)
    assert exc.value.status == status


def test_source_session_refuses_pii_before_query(reused):
    driver = FakeDriver(reused.sql_catalog)
    spec = syn_spec()
    for column in (spec.key_column, spec.measures[0].source_column, spec.grain_column):
        for owner in (spec.source_table, spec.logical):
            session = SourceSession(config=_config(reused), connect=driver, reused=reused, pii={owner: {column}})
            with pytest.raises(PiiColumnRequested) as exc:
                session.statement(spec, load_start_date=LSD, watermark_value=None)
            assert column not in str(exc.value)
            with session:
                with pytest.raises(PiiColumnRequested):
                    session.aggregate(spec, load_start_date=LSD, watermark_value=None)
                assert session.queries == 0
    assert not any("scope_rows" in text for text, _ in driver.executed)


def test_aggregate_requires_open_session(reused):
    session = SourceSession(config=_config(reused), connect=FakeDriver(reused.sql_catalog), reused=reused)
    with pytest.raises(RuntimeError):
        session.aggregate(syn_spec(), load_start_date=LSD, watermark_value=None)


# ---------------------------------------------------------------------------
# dwh_session.cmd_dwh_ensure với target giả
# ---------------------------------------------------------------------------


class CountingFactory:
    def __init__(self, target: Any) -> None:
        self.target = target
        self.calls = 0

    def __call__(self) -> Any:
        self.calls += 1
        return self.target


def _deps(reused: Any, env: dict[str, str], factory: CountingFactory) -> Any:
    return reused.LocalDwhDeps(
        load_env=lambda: dict(env),
        target_factory=factory,
        server_class=lambda: None,
        clock=lambda: 0.0,
        sleep=lambda _s: None,
    )


def test_cmd_dwh_ensure_refuses_external_without_open_target(reused):
    host = _syn("h") + ".invalid"
    env = {reused.config_etl.DWH_HOST_VAR: host}
    factory = CountingFactory(FakeTarget())
    calls: list[Any] = []
    real_open_target = reused.open_target
    ns = SimpleNamespace(**{f: getattr(reused, f) for f in reused.__dataclass_fields__})
    ns.open_target = lambda deps: (calls.append(deps), real_open_target(deps))[1]
    out: list[str] = []
    code = dwh_session.cmd_dwh_ensure(_deps(reused, env, factory), out=out.append, reused_ns=ns)
    assert code == EXIT_GUARD == 3
    assert calls == []
    assert factory.calls == 0
    assert factory.target.start_calls == 0
    assert len(out) == 1 and "EXTERNAL_TARGET_REFUSED" in out[0]
    assert host not in out[0]


def test_cmd_dwh_ensure_start_failed_is_7_and_masked(reused):
    ip = ".".join(str(secrets.randbelow(200) + 20) for _ in range(4))
    port = str(40000 + secrets.randbelow(9999))
    err = reused.DwhTargetError("START_FAILED", f"could not connect to server at {ip}:{port}, port {port}")
    target = FakeTarget(start_outcomes=[err])
    factory = CountingFactory(target)
    out: list[str] = []
    code = dwh_session.cmd_dwh_ensure(_deps(reused, {}, factory), out=out.append, reused_ns=reused)
    assert code == EXIT_DWH_UNAVAILABLE == 7
    assert factory.calls == 1 and target.start_calls == 1
    assert len(out) == 1 and "DWH_UNAVAILABLE" in out[0] and "START_FAILED" in out[0]
    assert ip not in out[0]
    assert port not in out[0]


def test_cmd_dwh_ensure_running_is_0(reused):
    target = FakeTarget()
    factory = CountingFactory(target)
    out: list[str] = []
    code = dwh_session.cmd_dwh_ensure(_deps(reused, {}, factory), out=out.append, reused_ns=reused)
    assert code == EXIT_OK == 0
    assert target.start_calls == 1 and target.stop_calls == 0
    assert out == ["dwh-ensure: persistent_dwh RUNNING"]


def test_dwh_read_only_confirms_session(reused):
    target = FakeTarget(lambda: FakeConnection({"transaction_read_only": [("on",)]}))
    conn_target, conn = dwh_session.dwh_read_only(_deps(reused, {}, CountingFactory(target)), reused_ns=reused)
    assert conn_target is target
    assert conn.readonly is True
    assert conn.statement_kinds == ["show"]
    dwh_session.close_quietly(conn)
    assert target.all_closed
