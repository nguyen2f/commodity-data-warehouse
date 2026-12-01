"""Unit/smoke test cho ``pipeline`` và CLI ``__main__`` (task 16.4).

Mọi test chạy trên Git_Repo tạm trong ``tmp_path`` với ``Deps`` giả:

- Embedded_PG: ``EmbeddedPgManager`` thật + ``FakeServerFactory`` (không khởi chạy postgres).
- Migration_Runner thật + ``FakeConnect``/``FakeConnection`` (không mở kết nối database).
- ``DbOps`` giả trả catalog dựng từ Schema_Manifest.
- Git: ``GitRunner`` của Phase 1 với ``FakeGitRunner`` thay ``subprocess.run`` (không gọi git thật).
- Môi trường: ``TrackingEnviron``; giá trị ``.env`` của repo tạm sinh lúc chạy.

Các bước được ghi theo thứ tự vào ``events`` để kiểm tra đúng luồng D21: hygiene (và việc đọc
``.env``) chạy sau khi Embedded_PG đã dừng; lỗi ở apply lần 1 → V05–V13 ``SKIPPED`` mà vẫn
stop/xóa/báo cáo; Mapping_Checker được gọi; chỉ lệnh git trong allow-list được gọi.

Requirements: 1.6, 17.8, 19.9, 24.4.
"""

from __future__ import annotations

import dataclasses
import io
import json
import logging
import os
import secrets
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import psycopg2
import pytest

from dwh_warehouse import __main__ as cli
from dwh_warehouse import pipeline
from dwh_warehouse.embedded_pg import POSTGRES_LOG_NAME, EmbeddedPgManager
from dwh_warehouse.hygiene import CMD_COMMITTABLE, CMD_STATUS, CMD_TRACKED, REQUIRED_IGNORED
from dwh_warehouse.manifest import load_manifest, to_catalog_shape
from dwh_warehouse.mapping import (
    EXPECTED_DROPPED,
    DroppedAttribute,
    DwhInput,
    GeneratedInput,
    Lookup,
    MappingEntry,
    OpenQuestion,
    PaStatus,
    SourceInput,
    SourceMapping,
    SourceRef,
    render_mapping,
)
from dwh_warehouse.paths import MANIFEST_PATH
from dwh_warehouse.phase1 import load_phase1_modules
from dwh_warehouse.pipeline import PG_CHECK_IDS, DbOps, Deps, RepoPaths
from dwh_warehouse.runner import MigrationRunner
from tests.conftest import (
    LOOPBACK_V4,
    WAREHOUSE_DIR,
    FakeConnect,
    FakeConnection,
    FakeGitRunner,
    FakeServerFactory,
    TrackingEnviron,
    make_pg_error,
)

PHASE1 = load_phase1_modules()
ALLOWED_GIT = {tuple(a) for a in sys.modules[PHASE1.GitRunner.__module__].ALLOWED_GIT}
FIXED_PREFIX = tuple(sys.modules[PHASE1.GitRunner.__module__].FIXED_PREFIX)

AFTER_APPLY_IDS = PG_CHECK_IDS[4:]  # V05..V13
FAIL_MARKER = "dwh.dim_probe"

MIGRATIONS = {
    "001_create_technical_tables.sql": "CREATE SCHEMA IF NOT EXISTS dwh;\nCREATE SCHEMA IF NOT EXISTS etl;\n",
    "002_create_dimensions.sql": f"CREATE TABLE IF NOT EXISTS {FAIL_MARKER} (probe_key bigint);\n",
    "003_create_facts.sql": "CREATE TABLE IF NOT EXISTS dwh.fact_probe (probe_key bigint);\n",
}


# ---------------------------------------------------------------------------
# Git_Repo tạm và Deps giả
# ---------------------------------------------------------------------------


def _mapping() -> SourceMapping:
    entries = (
        MappingEntry("dim_item", "item_key", "TECHNICAL_COLUMN", technical_kind="SURROGATE_KEY"),
        MappingEntry("dim_item", "item_code", "SOURCE_COLUMN", source=SourceRef("src_item", "code"),
                     role="NATURAL_KEY"),
        MappingEntry("dim_day", "full_date", "DERIVED_COLUMN", derivation="CALENDAR_ATTRIBUTE",
                     inputs=(GeneratedInput("DATE_RANGE"),)),
        MappingEntry("fact_orders", "trade_date_key", "DERIVED_COLUMN", derivation="DATE_KEY",
                     inputs=(SourceInput("src_event", "event_day"),), fact_grain_date=True),
        MappingEntry("fact_orders", "item_key", "DERIVED_COLUMN", derivation="DIMENSION_LOOKUP",
                     inputs=(SourceInput("src_event", "item_code"),), lookup=Lookup("dim_item", "item_code")),
        MappingEntry("fact_daily_trading_summary", "order_count", "DERIVED_COLUMN", derivation="AGGREGATE",
                     inputs=(DwhInput("fact_orders", "item_key"),)),
    )
    dropped = tuple(DroppedAttribute(t, a, "LOẠI", "E-x") for t, a in sorted(EXPECTED_DROPPED))
    return SourceMapping(
        "dwh-source-mapping", 1, "2026-01-01", entries, dropped,
        (PaStatus("PA-01", "Đã giải quyết", "Đồng ý"),),
        (OpenQuestion("Q-P2-01", "Câu một?", "Đã trả lời", "ok"), OpenQuestion("Q-P2-05", "Câu năm?", "Mở", None)),
    )


def _snapshot() -> dict[str, Any]:
    return {
        "source_schema": "src" + secrets.token_hex(3),
        "core_tables": {
            "src_item": {
                "name": "src_item",
                "columns": [{"name": "code", "is_pii": False}],
                "attributes": [{"name": "code", "type_sql": "character varying(20)"}],
            },
            "src_event": {
                "name": "src_event",
                "columns": [{"name": "event_day", "is_pii": False}, {"name": "item_code", "is_pii": False}],
                "attributes": [{"name": "event_day", "type_sql": "date"},
                               {"name": "item_code", "type_sql": "character varying(20)"}],
            },
        },
        "allcode": {"values": [{"cdval": "ZQ" + secrets.token_hex(2).upper()}]},
    }


def _nul(paths: Any) -> bytes:
    return b"".join(p.encode("utf-8") + b"\x00" for p in paths)


def _rec(events: list[str], name: str, fn: Callable[..., Any]) -> Callable[..., Any]:
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        events.append(name)
        return fn(*args, **kwargs)

    return wrapper


class _RecManager:
    """Bọc ``EmbeddedPgManager`` thật, ghi lại start/server_info/stop/delete."""

    def __init__(self, inner: EmbeddedPgManager, events: list[str]) -> None:
        self._inner = inner
        self._events = events

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def start(self) -> Any:
        self._events.append("start")
        return self._inner.start()

    def server_info(self, conn: Any) -> Any:
        self._events.append("server_info")
        return self._inner.server_info(conn)

    def stop(self) -> Any:
        self._events.append("stop")
        return self._inner.stop()

    def delete(self) -> Any:
        self._events.append("delete")
        return self._inner.delete()


class _RecRunner:
    """Bọc ``MigrationRunner`` thật, ghi lại connect/apply/close do pipeline gọi."""

    def __init__(self, inner: MigrationRunner, events: list[str]) -> None:
        self._inner = inner
        self._events = events

    def connect(self) -> Any:
        self._events.append("connect")
        return self._inner.connect()

    def apply(self, mset: Any) -> Any:
        self._events.append("apply")
        return self._inner.apply(mset)

    def close(self) -> None:
        self._events.append("close")
        self._inner.close()


@dataclasses.dataclass
class Harness:
    root: Path
    deps: Deps
    events: list[str]
    git: FakeGitRunner
    connect: FakeConnect
    server_factory: Any
    managers: list[EmbeddedPgManager]
    catalog: Any
    secret_values: tuple[str, ...]
    calls: dict[str, list[tuple[Any, ...]]]

    @property
    def rp(self) -> RepoPaths:
        return RepoPaths.for_root(self.root)

    def run_dirs(self) -> list[Path]:
        pg_root = self.rp.pg_root
        return sorted(pg_root.glob("run-*")) if pg_root.exists() else []


def _server_results(sql: str, params: Any) -> list[tuple[Any, ...]] | None:
    if "inet_server_addr" in sql:
        return [(LOOPBACK_V4,)]
    if "current_setting('server_version_num')" in sql:
        return [("PostgreSQL 16.4", "16.4", "160004", LOOPBACK_V4)]
    if "pg_hba_file_rules" in sql:
        return [("host", LOOPBACK_V4, "255.255.255.255", None)]
    return None


def _build(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    conn_errors: tuple[tuple[Any, Any], ...] = (),
    server_factory: Any = None,
    hygiene_hook: Callable[[], None] | None = None,
) -> Harness:
    root = tmp_path / "repo"
    rp = RepoPaths.for_root(root)
    rp.migrations_dir.mkdir(parents=True)
    for name, sql in MIGRATIONS.items():
        (rp.migrations_dir / name).write_text(sql, encoding="utf-8", newline="\n")
    rp.manifest.write_bytes(MANIFEST_PATH.read_bytes())  # Phase2_Committable_File, không chứa Secret
    rp.snapshot.parent.mkdir(parents=True)
    rp.snapshot.write_text(json.dumps(_snapshot()), encoding="utf-8")
    rp.confirmed_meanings.write_text(json.dumps({"columns": {}}), encoding="utf-8")
    rp.source_mapping.parent.mkdir(parents=True)
    rp.source_mapping.write_text(render_mapping(_mapping()), encoding="utf-8", newline="\n")
    rp.compose.write_text("services: {}\n", encoding="utf-8")
    password = "pw" + secrets.token_hex(8)
    host = "h" + secrets.token_hex(6) + ".invalid"
    rp.env_file.write_text(f"CCP_DB_PASSWORD={password}\nCCP_DB_HOST={host}\n", encoding="utf-8")

    events: list[str] = []
    calls: dict[str, list[tuple[Any, ...]]] = {}

    def spy(name: str) -> None:
        original = getattr(pipeline, name)
        calls[name] = []

        def wrapper(*args: Any, **kwargs: Any) -> Any:
            events.append(name)
            calls[name].append(args)
            return original(*args, **kwargs)

        monkeypatch.setattr(pipeline, name, wrapper)

    for name in ("apply_appends", "lint_migration_set", "validate_offline", "check_against_catalog",
                 "update_doc", "check_compose"):
        spy(name)

    committable = [".gitignore", ".env.example", "README.md", "docker-compose.yml",
                   "warehouse/schema_manifest.json", *(f"warehouse/migrations/{n}" for n in MIGRATIONS)]
    git = FakeGitRunner({
        CMD_COMMITTABLE: _nul(committable),
        CMD_TRACKED: _nul(committable),
        tuple(PHASE1.CHECK_IGNORE): _nul(REQUIRED_IGNORED),
        CMD_STATUS: b"",
    })
    phase1 = dataclasses.replace(PHASE1, parse_env_file=_rec(events, "read_env", PHASE1.parse_env_file))

    manifest = load_manifest(rp.manifest)
    catalog = to_catalog_shape(manifest)
    environ = TrackingEnviron({"PGSERVICE": "svc" + secrets.token_hex(4)})
    connect = FakeConnect(lambda: FakeConnection(results=_server_results, errors=conn_errors))
    factory = server_factory if server_factory is not None else FakeServerFactory()
    managers: list[EmbeddedPgManager] = []

    def manager_factory(pg_root: Path, run_id: str) -> Any:
        m = EmbeddedPgManager(pg_root, run_id, factory)
        managers.append(m)
        return _RecManager(m, events)

    def runner_factory(target: Any, manager: Any) -> Any:
        inner = MigrationRunner(target, manager, connect, environ=environ, error_class=psycopg2.Error)
        return _RecRunner(inner, events)

    def db_ops() -> DbOps:
        return DbOps(
            read_catalog=_rec(events, "read_catalog", lambda conn: catalog),
            row_counts=_rec(events, "row_counts", lambda conn, tables: {t: 0 for t in tables}),
            check_unknown_members=_rec(events, "unknown_members", lambda conn, m: []),
            fetch_dim_date=_rec(events, "fetch_dim_date", lambda conn: []),
            fetch_dim_time=_rec(events, "fetch_dim_time", lambda conn: []),
            run_constraint_probes=_rec(events, "probes", lambda conn: []),
            pg_error=psycopg2.Error,
        )

    def hygiene_runner(*args: Any, **kwargs: Any) -> Any:
        events.append("hygiene")
        if hygiene_hook is not None:
            hygiene_hook()
        return pipeline.run_hygiene(*args, **kwargs)

    deps = Deps(
        repo_root=root,
        environ=environ,
        server_factory=factory,
        manager_factory=manager_factory,
        connect=connect,
        runner_factory=runner_factory,
        db_ops=db_ops,
        phase1_loader=lambda: phase1,
        git_runner_factory=lambda r: PHASE1.GitRunner(r, runner=git, base_env={}),
        hygiene_runner=hygiene_runner,
        report_writer=_rec(events, "report", pipeline.write_reports),
    )
    return Harness(root, deps, events, git, connect, factory, managers, catalog, (password, host), calls)


def _status(outcome: pipeline.VerifyOutcome, check_id: str) -> str | None:
    c = outcome.report.check(check_id)
    return c.status if c is not None else None


def _report_json(h: Harness) -> dict[str, Any]:
    return json.loads((h.rp.local_dir / "verification_report.json").read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Thứ tự bước
# ---------------------------------------------------------------------------


def test_verify_runs_steps_in_flow_order_and_hygiene_after_stop(tmp_path, monkeypatch):
    h = _build(tmp_path, monkeypatch)
    outcome = pipeline.verify(False, h.deps)

    assert h.events == [
        "apply_appends", "lint_migration_set", "validate_offline",
        "start", "connect", "server_info",
        "apply", "read_catalog", "row_counts", "unknown_members", "fetch_dim_date", "fetch_dim_time",
        "probes", "check_against_catalog", "apply", "read_catalog", "row_counts",
        "close", "stop", "delete",
        "update_doc", "check_compose",
        "read_env", "hygiene", "read_env",
        "report",
    ]
    # .env chỉ được đọc sau khi Embedded_PG đã dừng và data dir đã xóa.
    assert h.events.index("read_env") > h.events.index("delete") > h.events.index("stop")
    for cid in ("V01_EMBEDDED_PG_START", "V02_PG_MAJOR_16", "V03_LOOPBACK_ONLY", "V04_APPLY_FIRST",
                "V05_SCHEMA_MANIFEST", "V13_REAPPLY_IDEMPOTENT", "V14_STOP", "V15_DELETE"):
        assert _status(outcome, cid) == "PASSED", cid
    assert h.run_dirs() == []
    assert h.server_factory.servers[0].cleanup_calls == 1
    assert outcome.reports_written
    assert {p.name for p in outcome.report_paths} == {"verification_report.json", "checkpoint_report_p2.md"}
    assert all(p.is_file() for p in outcome.report_paths)
    assert _report_json(h)["exit_code"] == outcome.exit_code
    # Biến libpq đã bị xóa khỏi môi trường giả, không đụng os.environ.
    assert not any(k.upper().startswith("PG") for k in h.deps.environ.snapshot())


def test_apply_first_failure_skips_v05_to_v13_but_still_stops_deletes_and_reports(tmp_path, monkeypatch):
    err = make_pg_error("42P07", "relation already exists")
    h = _build(tmp_path, monkeypatch, conn_errors=((FAIL_MARKER, err),))
    outcome = pipeline.verify(False, h.deps)

    v04 = outcome.report.check("V04_APPLY_FIRST")
    assert v04 is not None and v04.status == "FAILED"
    assert v04.details[0]["file"] == "002_create_dimensions.sql"
    assert v04.details[0]["pgcode"] == "42P07"
    for cid in AFTER_APPLY_IDS:
        c = outcome.report.check(cid)
        assert c is not None and c.status == "SKIPPED", cid
        assert c.details[0]["reason"] == "V04_APPLY_FIRST_FAILED", cid

    # Không bước nào sau apply lần 1 đụng database; 003 không được chạy.
    assert h.events.count("apply") == 1
    for name in ("read_catalog", "row_counts", "unknown_members", "probes", "check_against_catalog"):
        assert name not in h.events
    executed = "\n".join(h.connect.connections[0].executed)
    assert "dwh.fact_probe" not in executed

    # Vẫn dừng, xóa, chạy hygiene sau stop và ghi báo cáo.
    assert _status(outcome, "V14_STOP") == "PASSED"
    assert _status(outcome, "V15_DELETE") == "PASSED"
    assert h.run_dirs() == []
    assert h.events.index("stop") < h.events.index("delete") < h.events.index("hygiene")
    assert h.events[-1] == "report"
    assert outcome.reports_written

    data = _report_json(h)
    assert data["status"] == "FAILED"
    assert data["exit_code"] == outcome.exit_code == 5
    assert "V04_APPLY_FIRST" in data["failed_checks"]
    by_id = {c["check_id"]: c for c in data["checks"]}
    assert all(by_id[cid]["status"] == "SKIPPED" for cid in AFTER_APPLY_IDS)
    md = (h.rp.local_dir / "checkpoint_report_p2.md").read_text(encoding="utf-8")
    assert "V04_APPLY_FIRST" in md


# ---------------------------------------------------------------------------
# Mapping_Checker và git allow-list
# ---------------------------------------------------------------------------


def test_mapping_checker_is_called_offline_and_on_catalog(tmp_path, monkeypatch):
    h = _build(tmp_path, monkeypatch)
    outcome = pipeline.verify(False, h.deps)

    assert len(h.calls["validate_offline"]) == 1
    assert len(h.calls["check_against_catalog"]) == 1
    assert h.calls["check_against_catalog"][0][1] is h.catalog
    assert _status(outcome, "S03_MAPPING_OFFLINE") in ("PASSED", "FAILED")
    assert _status(outcome, "V12_MAPPING_CATALOG") in ("PASSED", "FAILED")
    # Mapping giả không phủ catalog của Schema_Manifest → Mapping_Checker báo cột thiếu mục.
    v12 = outcome.report.check("V12_MAPPING_CATALOG")
    assert v12.status == "FAILED"
    assert any(d.get("code") == "COLUMN_NOT_IN_MAPPING" for d in v12.details)


def test_only_allow_listed_read_only_git_commands_are_called(tmp_path, monkeypatch):
    h = _build(tmp_path, monkeypatch)
    outcome = pipeline.verify(False, h.deps)

    assert h.git.calls, "hygiene phải gọi git qua GitRunner"
    repo = str(h.root.resolve())
    for call in h.git.calls:
        assert call.args in ALLOWED_GIT, call.argv
        assert call.argv[: 1 + len(FIXED_PREFIX)] == ["git", *FIXED_PREFIX]
        i = call.argv.index("-C")
        assert call.argv[i + 1] == repo
        assert call.kwargs.get("shell") is False
    assert set(h.git.called_args) == ALLOWED_GIT
    assert outcome.report.check("G01_GUARD") is None


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_cli_help_runs_as_module():
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "dwh_warehouse", "--help"],
        cwd=WAREHOUSE_DIR, capture_output=True, timeout=120, env=env, check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    out = proc.stdout.decode("utf-8", "replace")
    assert "verify" in out and "cleanup" in out
    assert "--env" not in out


def test_cli_verify_routes_postgres_log_to_run_log_only_and_masks_secrets(tmp_path, monkeypatch):
    pg_line = "FATAL pglog-" + secrets.token_hex(6)

    def failing_factory(pgdata: Path | str, cleanup_mode: str | None = "stop") -> Any:
        Path(pgdata).mkdir(parents=True)
        (Path(pgdata) / POSTGRES_LOG_NAME).write_text(pg_line + "\n", encoding="utf-8")
        raise RuntimeError("không khởi chạy được")

    holder: dict[str, Harness] = {}

    def leak_secret() -> None:
        # Bộ che đã nhận giá trị qua mask_sink trước bước hygiene.
        logging.getLogger("dwh_warehouse.pipeline").info("probe %s", holder["h"].secret_values[0])

    h = _build(tmp_path, monkeypatch, server_factory=failing_factory, hygiene_hook=leak_secret)
    holder["h"] = h
    out = io.StringIO()

    code = cli.main(["verify"], deps=h.deps, out=out)

    assert code == 6
    console = out.getvalue()
    run_log = (h.rp.local_dir / cli.RUN_LOG_NAME).read_text(encoding="utf-8")
    assert pg_line in run_log
    assert pg_line not in console
    assert "probe ***" in console and "probe ***" in run_log
    reports = [(h.rp.local_dir / n).read_text(encoding="utf-8")
               for n in ("verification_report.json", "checkpoint_report_p2.md")]
    for value in h.secret_values:
        assert value not in console
        assert value not in run_log
        assert all(value not in text for text in reports)
    assert pg_line not in reports[0] and pg_line not in reports[1]

    data = json.loads(reports[0])
    assert data["exit_code"] == 6
    v01 = next(c for c in data["checks"] if c["check_id"] == "V01_EMBEDDED_PG_START")
    assert v01["status"] == "FAILED"
    # Embedded_PG không khởi chạy được vẫn được dừng/xóa; hygiene chạy sau stop.
    assert h.run_dirs() == []
    assert h.events.index("stop") < h.events.index("hygiene")
    assert "Phase 2 dừng tại đây" in console
