"""Smoke test cho ``pipeline`` với FakeSession, git giả và repo tạm (không DB, không git thật).

Test CLI đầy đủ nằm ở task 27.6 (``test_cli.py``). Không chứa host, IP, user hay password thật:
password giả được ghép lúc chạy.
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from dwh_discovery import pipeline
from dwh_discovery.artifact_writer import DOC_NAMES, ArtifactWriter
from dwh_discovery.config import AppConfig
from dwh_discovery.connection import SessionInfo, SourceUnavailable
from dwh_discovery.git_guard import GitRunner
from dwh_discovery.models import Baseline, DbTarget

from tests.conftest import FailingConnectFactory, FakeSession

SCHEMA = "fcom"
PASSWORD = "pw-" + "fake-" + "x9q"  # ghép lúc chạy


# ---------------------------------------------------------------------------
# Dữ liệu giả
# ---------------------------------------------------------------------------


def _col(table: str, name: str, ordinal: int, dtype: str, nullable: str = "YES",
         max_len: int | None = None) -> dict[str, Any]:
    return {
        "table_name": table, "column_name": name, "ordinal_position": ordinal,
        "data_type": dtype, "udt_name": None, "character_maximum_length": max_len,
        "numeric_precision": None, "numeric_scale": None, "datetime_precision": None,
        "is_nullable": nullable, "column_default": None, "is_identity": "NO",
    }


def _attr(table: str, name: str, attnum: int, type_sql: str, not_null: bool = False) -> dict[str, Any]:
    return {
        "table_name": table, "attnum": attnum, "attname": name, "type_sql": type_sql,
        "attnotnull": not_null, "attidentity": "", "attgenerated": "", "default_expr": None,
    }


def _stats(relid: int, name: str, reltuples: int) -> dict[str, Any]:
    return {
        "relid": relid, "rel_name": name, "reltuples": reltuples, "has_stats": True,
        "n_live_tup": reltuples, "n_dead_tup": 0, "n_tup_ins": reltuples, "n_tup_upd": 0,
        "n_tup_del": 0, "last_vacuum": None, "last_autovacuum": None,
        "last_analyze": datetime(2026, 1, 1, tzinfo=timezone.utc), "last_autoanalyze": None,
        "total_bytes": 16384, "heap_bytes": 8192, "index_bytes": 8192,
    }


def _responses() -> dict[str, Any]:
    return {
        "Q01_relations": [
            {"relid": 1, "schema_name": SCHEMA, "rel_name": "orders", "relkind": "r",
             "relispartition": False, "reltuples": 3, "partkey": None},
            {"relid": 2, "schema_name": SCHEMA, "rel_name": "commodity", "relkind": "r",
             "relispartition": False, "reltuples": 2, "partkey": None},
            {"relid": 3, "schema_name": SCHEMA, "rel_name": "allcode", "relkind": "r",
             "relispartition": False, "reltuples": 5, "partkey": None},
        ],
        "Q04_table_stats": [_stats(1, "orders", 3), _stats(2, "commodity", 2), _stats(3, "allcode", 5)],
        "Q05_constraints": [
            {"table_name": "orders", "conname": "orders_pkey", "contype": "p",
             "definition": "PRIMARY KEY (orderid)", "columns": ["orderid"],
             "ref_schema": None, "ref_table": None, "ref_columns": []},
        ],
        "Q10_exact_count": [{"n": 3}],
        "Q02_columns": [
            _col("orders", "orderid", 1, "character varying", "NO", 20),
            _col("orders", "status", 2, "character varying", "YES", 2),
            _col("orders", "remark", 3, "text"),
            _col("commodity", "symbol", 1, "character varying", "YES", 20),
            _col("commodity", "txdate", 2, "date"),
        ],
        "Q02D_attributes": [
            _attr("orders", "orderid", 1, "character varying(20)", True),
            _attr("orders", "status", 2, "character varying(2)"),
            _attr("orders", "remark", 3, "text"),
            _attr("commodity", "symbol", 1, "character varying(20)"),
            _attr("commodity", "txdate", 2, "date"),
        ],
        "Q03_comments": [],
        "Q06_indexes": [],
        "Q07_sequences": [],
        "Q08_find_other_schemas": [],
        "Q09_pg_stats": [],
        "Q15_find_allcode": [{"schema_name": SCHEMA, "rel_name": "allcode", "relkind": "r"}],
        "Q16_allcode_columns": [
            {"table_name": "allcode", "column_name": n, "ordinal_position": i, "data_type": "character varying"}
            for i, n in enumerate(("cdtype", "cdname", "cdval", "cdcontent"), start=1)
        ],
        "Q17_allcode_names": [{"cdtype": "OD", "cdname": "STATUS"}],
        "Q18_allcode_values": [{"cdtype": "OD", "cdname": "STATUS", "cdval": "1", "cdcontent": "Mo"}],
        "Q14_distinct_values": [{"v": "1"}, {"v": "9"}],
    }


class _InfoSession(FakeSession):
    """FakeSession có ``info`` như ``ReadOnlySession``. Q11/Q12/Q13 trả rỗng (strict=False)."""

    def __init__(self) -> None:
        super().__init__(_responses(), strict=False)
        self.info = SessionInfo(
            dbname="ccp", server_version="16.6 (test)", version="PostgreSQL 16.6",
            discovered_at=datetime(2026, 1, 15, tzinfo=timezone.utc), is_superuser=True,
            session_settings={"transaction_read_only": "on", "is_superuser": "on",
                              "server_version": "16.6 (test)"},
        )


def _git_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
    """git giả: check-ignore xác nhận mọi đường dẫn bị ignore; lệnh khác trả rỗng."""
    out = (kwargs.get("input") or b"") if "check-ignore" in argv else b""
    return subprocess.CompletedProcess(argv, 0, out, b"")


def _cfg() -> AppConfig:
    return AppConfig(
        ccp=DbTarget(host="db.example.invalid", port=5432, dbname="ccp", user="u", password=PASSWORD),
        source_schema=SCHEMA, env_label="TEST",
        baseline=Baseline(table_count=None, pg_version=None, pk=None),
        secrets=[PASSWORD],
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / ".gitkeep").write_text("", encoding="utf-8")
    return tmp_path


def _discover(repo: Path, factory: Any, lines: list[str]) -> int:
    writer = ArtifactWriter(repo)
    git = GitRunner(repo, runner=_git_runner)
    return pipeline.run_discover(_cfg(), writer, factory, git, out=lines.append)


def _out(repo: Path, name: str) -> Path:
    return repo / "discovery" / "output" / name


# ---------------------------------------------------------------------------
# Test
# ---------------------------------------------------------------------------


def test_discover_writes_snapshot_docs_and_checkpoint(repo: Path) -> None:
    session = _InfoSession()
    lines: list[str] = []
    code = _discover(repo, lambda target, *, secrets: session, lines)

    assert code == pipeline.EXIT_OK, lines
    assert session.closed
    for name in DOC_NAMES:
        assert (repo / "docs" / name).is_file()
    for name in ("ccp_snapshot.json", "run_meta.json", "analysis.json", "connection_status.json",
                 "confirmed_meanings.template.json", "secret_scan.json", "publication_check.json",
                 "checkpoint_report.md"):
        assert _out(repo, name).is_file(), name
    assert not _out(repo, "confirmed_meanings.json").exists()

    snap = json.loads(_out(repo, "ccp_snapshot.json").read_text(encoding="utf-8"))
    assert snap["schema_version"] == 2 and snap["status"] == "OK"
    assert "user" not in snap and "password" not in snap
    assert set(snap["core_tables"]) == {"orders", "commodity"}
    assert "commodity" in snap["candidate_keys"]  # bảng không có PK
    # Thứ tự Q15 → Q16 → Q17 → Q18 (Req 10.1) và Q00 không đi qua FakeSession.
    qids = session.qids
    assert qids.index("Q15_find_allcode") < qids.index("Q16_allcode_columns") < qids.index("Q18_allcode_values")
    for path in (repo / "discovery" / "output").iterdir():
        assert PASSWORD not in path.read_text(encoding="utf-8")


def test_source_unavailable_exit6_without_docs(repo: Path) -> None:
    def factory(target: Any, *, secrets: Any) -> Any:
        raise SourceUnavailable("UNREACHABLE", "timeout expired")

    lines: list[str] = []
    code = _discover(repo, factory, lines)

    assert code == pipeline.EXIT_SOURCE_UNAVAILABLE
    assert sorted(p.name for p in (repo / "docs").iterdir()) == [".gitkeep"]
    status = json.loads(_out(repo, "connection_status.json").read_text(encoding="utf-8"))
    assert status["status"] == "UNREACHABLE"
    assert not _out(repo, "ccp_snapshot.json").exists()


def test_connection_lost_midway_exit6(repo: Path) -> None:
    session = _InfoSession()
    session.responses["Q02_columns"] = SourceUnavailable("UNREACHABLE", "server closed the connection")
    code = _discover(repo, lambda target, *, secrets: session, [])
    assert code == pipeline.EXIT_SOURCE_UNAVAILABLE
    assert session.closed
    assert not any((repo / "docs" / n).exists() for n in DOC_NAMES)


def test_docs_only_applies_confirmed_meanings(repo: Path) -> None:
    assert _discover(repo, lambda target, *, secrets: _InfoSession(), []) == pipeline.EXIT_OK

    # Đặt một giá trị dữ liệu cho cột sẽ được xác nhận là PII để kiểm tra redaction.
    snap_path = _out(repo, "ccp_snapshot.json")
    data = json.loads(snap_path.read_text(encoding="utf-8"))
    remark = next(c for c in data["core_tables"]["orders"]["columns"] if c["name"] == "remark")
    remark["profile"]["min_value"] = "zz-sensitive-zz"
    remark["profile"]["minmax_status"] = "VALUE"
    snap_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    meanings = repo / "discovery" / "output" / "confirmed_meanings.json"
    meanings.write_text(json.dumps({
        "format": "dwh-phase1-confirmed-meanings", "version": 1,
        "confirmed_by": "DE", "confirmed_at": "2026-01-16",
        "columns": {
            "orders.remark": {"meaning": "Ghi chú lệnh", "is_pii": True},
            "nosuch.col": {"meaning": "x", "is_pii": False},
        },
    }), encoding="utf-8")
    before = meanings.read_bytes()

    lines: list[str] = []
    code = pipeline.run_docs_only(
        _cfg(), ArtifactWriter(repo), GitRunner(repo, runner=_git_runner), meanings, out=lines.append,
    )

    assert code == pipeline.EXIT_OK, lines
    assert meanings.read_bytes() == before
    regen = json.loads(_out(repo, "regeneration_result.json").read_text(encoding="utf-8"))
    assert regen["applied"] == ["orders.remark"]
    assert regen["unknown_refs"] == ["nosuch.col"]
    assert regen["pii_added"] == ["orders.remark"]
    snap_text = snap_path.read_text(encoding="utf-8")
    assert "zz-sensitive-zz" not in snap_text
    for name in DOC_NAMES:
        assert "zz-sensitive-zz" not in (repo / "docs" / name).read_text(encoding="utf-8")
    assert "Ghi chú lệnh" in (repo / "docs" / "DATA_DICTIONARY.md").read_text(encoding="utf-8")
    meta = json.loads(_out(repo, "run_meta.json").read_text(encoding="utf-8"))
    assert meta["mode"] == "docs-only"


def test_docs_only_without_meanings_file_writes_regeneration_result(repo: Path) -> None:
    assert _discover(repo, lambda target, *, secrets: _InfoSession(), []) == pipeline.EXIT_OK
    code = pipeline.run_docs_only(
        _cfg(), ArtifactWriter(repo), GitRunner(repo, runner=_git_runner),
        repo / "discovery" / "output" / "confirmed_meanings.json", out=lambda s: None,
    )
    assert code == pipeline.EXIT_OK
    regen = json.loads(_out(repo, "regeneration_result.json").read_text(encoding="utf-8"))
    assert regen["warnings"] == [pipeline.NO_MEANINGS_FILE_WARNING]


@pytest.mark.parametrize("mutate", [
    lambda d: d.update(status="UNREACHABLE"),
    lambda d: d.update(schema_version=1),
    lambda d: d.update(source_schema="other"),
])
def test_docs_only_rejects_invalid_snapshot(repo: Path, mutate: Any) -> None:
    assert _discover(repo, lambda target, *, secrets: _InfoSession(), []) == pipeline.EXIT_OK
    snap_path = _out(repo, "ccp_snapshot.json")
    data = json.loads(snap_path.read_text(encoding="utf-8"))
    mutate(data)
    snap_path.write_text(json.dumps(data), encoding="utf-8")
    code = pipeline.run_docs_only(
        _cfg(), ArtifactWriter(repo), GitRunner(repo, runner=_git_runner), None, out=lambda s: None,
    )
    assert code == pipeline.EXIT_INPUT


def test_docs_only_missing_snapshot_exit2(repo: Path) -> None:
    code = pipeline.run_docs_only(
        _cfg(), ArtifactWriter(repo), GitRunner(repo, runner=_git_runner), None, out=lambda s: None,
    )
    assert code == pipeline.EXIT_INPUT


def test_docs_only_signature_has_no_connect_factory() -> None:
    import inspect

    assert "connect_factory" not in inspect.signature(pipeline.run_docs_only).parameters
    assert FailingConnectFactory().calls == 0


def test_pipeline_import_does_not_load_psycopg2() -> None:
    code = (
        "import sys; import dwh_discovery.pipeline; "
        "bad = [m for m in ('psycopg2', 'dwh_discovery.connection', 'dwh_discovery.sql_catalog') "
        "if m in sys.modules]; print(bad); sys.exit(1 if bad else 0)"
    )
    proc = subprocess.run([sys.executable, "-c", code], cwd=Path(pipeline.__file__).parent.parent,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stdout + proc.stderr
