"""Property test: cột được Confirmed_Meanings_File xác nhận là PII bị xóa giá trị trước khi sinh lại.

Cách dựng kịch bản:

1. Một lần cho cả module: chạy ``pipeline.run_discover`` trên repo tạm với ``FakeSession`` (không
   DB) để có ``ccp_snapshot.json`` + ``run_meta.json`` hợp lệ. Hai Core_Tables có cột mà
   classifier đánh dấu PII (``phone``, ``email``) và cột không PII thuộc nhiều lớp giá trị (mã,
   định danh, văn bản tự do, ngày).
2. Mỗi example: chép snapshot sang repo tạm mới, gắn sentinel duy nhất vào ``min``/``max``,
   ``pg_stats.most_common_vals`` và ``observed_values`` của **mọi** cột (kể cả cột PII của
   classifier, coi như bị "rò"), sinh Confirmed_Meanings_File với tập con cột ``is_pii = true``
   và tập con cột PII của classifier ``is_pii = false``, rồi gọi ``pipeline.run_docs_only`` với
   ``FakeGitRunner`` (không git thật, không kết nối DB).
3. Kiểm tra snapshot trên đĩa, 4 Discovery_Docs và ``regeneration_result.json``.

``max_examples = 30``: mỗi example ghi khoảng 12 file (snapshot, docs, template, kết quả quét
Secret, Publication_Check, Checkpoint_Report) và quét Secret toàn repo tạm, nên chậm hơn nhiều
so với property thuần. 30 example vẫn phủ được các tổ hợp tập con của 7 cột.

Dữ liệu là dữ liệu bịa; password giả được ghép lúc chạy.
"""

# Feature: dwh-phase1-database-discovery, Property 33: Cột được xác nhận là PII bị xóa giá trị trước khi sinh lại

from __future__ import annotations

import json
import subprocess
import tempfile
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from dwh_discovery import pipeline
from dwh_discovery.artifact_writer import DOC_NAMES, ArtifactWriter
from dwh_discovery.config import AppConfig
from dwh_discovery.confirmed_meanings import PII_UNSET_IGNORED_MESSAGE
from dwh_discovery.connection import SessionInfo
from dwh_discovery.git_guard import GitRunner
from dwh_discovery.models import Baseline, DbTarget

from tests.conftest import FakeGitRunner, FakeSession

SCHEMA = "fcom"
PASSWORD = "pw-" + "fake-" + "p33"  # ghép lúc chạy

# (bảng, cột, kiểu information_schema, type_sql, độ dài)
COLUMNS: tuple[tuple[str, str, str, str, int | None], ...] = (
    ("orders", "orderid", "character varying", "character varying(20)", 20),
    ("orders", "status", "character varying", "character varying(2)", 2),
    ("orders", "remark", "text", "text", None),
    ("orders", "phone", "character varying", "character varying(20)", 20),
    ("commodity", "symbol", "character varying", "character varying(20)", 20),
    ("commodity", "txdate", "date", "date", None),
    ("commodity", "email", "character varying", "character varying(50)", 50),
)
CLASSIFIER_PII = frozenset({"orders.phone", "commodity.email"})
ALL_KEYS = tuple(f"{t}.{c}" for t, c, *_ in COLUMNS)
NON_PII_KEYS = tuple(k for k in ALL_KEYS if k not in CLASSIFIER_PII)

# Diễn giải chỉ gồm chữ và khoảng trắng: không thể khớp mẫu Secret hay Private IP.
MEANINGS = ("", "   ", "Ghi chú lệnh", "Số điện thoại khách hàng", "Mã trạng thái", "Ngày giao dịch")


# ---------------------------------------------------------------------------
# Snapshot nền (một lần cho module)
# ---------------------------------------------------------------------------


def _stats(relid: int, name: str, reltuples: int) -> dict[str, Any]:
    return {
        "relid": relid, "rel_name": name, "reltuples": reltuples, "has_stats": True,
        "n_live_tup": reltuples, "n_dead_tup": 0, "n_tup_ins": reltuples, "n_tup_upd": 0,
        "n_tup_del": 0, "last_vacuum": None, "last_autovacuum": None,
        "last_analyze": datetime(2026, 1, 1, tzinfo=timezone.utc), "last_autoanalyze": None,
        "total_bytes": 16384, "heap_bytes": 8192, "index_bytes": 8192,
    }


def _responses() -> dict[str, Any]:
    cols, attrs = [], []
    ordinal: dict[str, int] = {}
    for table, name, dtype, type_sql, max_len in COLUMNS:
        ordinal[table] = ordinal.get(table, 0) + 1
        not_null = (table, name) == ("orders", "orderid")
        cols.append({
            "table_name": table, "column_name": name, "ordinal_position": ordinal[table],
            "data_type": dtype, "udt_name": None, "character_maximum_length": max_len,
            "numeric_precision": None, "numeric_scale": None, "datetime_precision": None,
            "is_nullable": "NO" if not_null else "YES", "column_default": None, "is_identity": "NO",
        })
        attrs.append({
            "table_name": table, "attnum": ordinal[table], "attname": name, "type_sql": type_sql,
            "attnotnull": not_null, "attidentity": "", "attgenerated": "", "default_expr": None,
        })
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
        "Q02_columns": cols,
        "Q02D_attributes": attrs,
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
        "Q14_distinct_values": [{"v": "1"}],
    }


class _InfoSession(FakeSession):
    def __init__(self) -> None:
        super().__init__(_responses(), strict=False)
        self.info = SessionInfo(
            dbname="ccp", server_version="16.6 (test)", version="PostgreSQL 16.6",
            discovered_at=datetime(2026, 1, 15, tzinfo=timezone.utc), is_superuser=True,
            session_settings={"transaction_read_only": "on", "is_superuser": "on",
                              "server_version": "16.6 (test)"},
        )


class _IgnoreAllGit(FakeGitRunner):
    """``FakeGitRunner`` mà ``check-ignore`` xác nhận mọi đường dẫn bị ignore (Publication_Check đạt)."""

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        result = super().__call__(argv, **kwargs)
        if "check-ignore" in argv:
            result.stdout = kwargs.get("input") or b""
        return result


def _cfg() -> AppConfig:
    return AppConfig(
        ccp=DbTarget(host="db.example.invalid", port=5432, dbname="ccp", user="u", password=PASSWORD),
        source_schema=SCHEMA, env_label="TEST",
        baseline=Baseline(table_count=None, pg_version=None, pk=None),
        secrets=[PASSWORD],
    )


def _new_repo(root: Path) -> Path:
    (root / "docs").mkdir(parents=True)
    (root / "docs" / ".gitkeep").write_text("", encoding="utf-8")
    return root


def _out(repo: Path, name: str) -> Path:
    return repo / "discovery" / "output" / name


@lru_cache(maxsize=1)
def _base() -> tuple[str, str]:
    """(nội dung ``ccp_snapshot.json``, nội dung ``run_meta.json``) sau một lần khám phá giả."""
    with tempfile.TemporaryDirectory() as tmp:
        repo = _new_repo(Path(tmp))
        lines: list[str] = []
        code = pipeline.run_discover(
            _cfg(), ArtifactWriter(repo), lambda target, *, secrets: _InfoSession(),
            GitRunner(repo, runner=_IgnoreAllGit()), out=lines.append,
        )
        assert code == pipeline.EXIT_OK, lines
        return (_out(repo, "ccp_snapshot.json").read_text(encoding="utf-8"),
                _out(repo, "run_meta.json").read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Sentinel
# ---------------------------------------------------------------------------


def _sentinels(idx: int) -> dict[str, Any]:
    """Giá trị duy nhất, độ rộng cố định, chỉ chữ và số (``md_escape`` không biến đổi)."""
    def s(tag: str) -> str:
        return f"QQPZ{idx:02d}{tag}ZQ"

    return {
        "min": s("MIN0"), "max": s("MAX0"),
        "mcv": [s("MCV0"), s("MCV1")],
        "obs": [s("OBS0"), s("OBS1")],
    }


def _all_values(sv: dict[str, Any]) -> list[str]:
    return [sv["min"], sv["max"], *sv["mcv"], *sv["obs"]]


def _columns(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        f"{t['name']}.{c['name']}": c
        for t in data["core_tables"].values()
        for c in t["columns"]
    }


def _inject(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Gắn sentinel vào mọi cột của snapshot (JSON); trả ``khóa cột -> sentinel``."""
    out: dict[str, dict[str, Any]] = {}
    for idx, key in enumerate(ALL_KEYS):
        col = _columns(data)[key]
        sv = _sentinels(idx)
        p = col["profile"]
        p["min_value"], p["max_value"], p["minmax_status"] = sv["min"], sv["max"], "VALUE"
        p["observed_values"] = list(sv["obs"])
        p["observed_truncated"] = False
        p["pg_stats"] = {"null_frac": 0.0, "n_distinct": 2.0, "n_distinct_abs": 2.0,
                         "most_common_vals": list(sv["mcv"])}
        out[key] = sv
    return out


# ---------------------------------------------------------------------------
# Generator
# ---------------------------------------------------------------------------


def _case_variant(key: str) -> st.SearchStrategy[str]:
    return st.sampled_from([key, key.upper(), key.title()])


@st.composite
def scenarios(draw: st.DrawFn) -> tuple[set[str], set[str], dict[str, dict[str, Any]], set[str]]:
    """(cột xác nhận PII, cột PII classifier đặt false, mục ``columns`` JSON, cột chỉ có meaning)."""
    confirm_pii = draw(st.sets(st.sampled_from(NON_PII_KEYS), min_size=1))
    unset_pii = draw(st.sets(st.sampled_from(sorted(CLASSIFIER_PII))))
    # Cột không PII khác có thể chỉ được giải nghĩa (is_pii = false), không bị xóa giá trị.
    rest = [k for k in NON_PII_KEYS if k not in confirm_pii]
    meaning_only = draw(st.sets(st.sampled_from(rest))) if rest else set()

    columns: dict[str, dict[str, Any]] = {}
    for key in sorted(confirm_pii | unset_pii | meaning_only):
        raw_key = draw(_case_variant(key))
        columns[raw_key] = {"meaning": draw(st.sampled_from(MEANINGS)), "is_pii": key in confirm_pii}
    return confirm_pii, unset_pii, columns, meaning_only


# ---------------------------------------------------------------------------
# Property
# ---------------------------------------------------------------------------


@settings(max_examples=30, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(scenario=scenarios())
def test_confirmed_pii_values_removed_before_regeneration(scenario: Any) -> None:
    """**Validates: Requirements 13.5, 13.8**"""
    confirm_pii, unset_pii, columns, meaning_only = scenario
    snapshot_text, meta_text = _base()
    base = json.loads(snapshot_text)
    base_cols = _columns(base)
    # Tiền điều kiện của kịch bản: classifier đã đánh dấu đúng hai cột PII.
    assert {k for k, c in base_cols.items() if c["is_pii"]} == CLASSIFIER_PII
    classifier_reason = {k: base_cols[k]["pii_reason"] for k in CLASSIFIER_PII}

    sentinels = _inject(base)

    with tempfile.TemporaryDirectory() as tmp:
        repo = _new_repo(Path(tmp))
        out_dir = repo / "discovery" / "output"
        out_dir.mkdir(parents=True)
        _out(repo, "ccp_snapshot.json").write_text(json.dumps(base, ensure_ascii=False), encoding="utf-8")
        _out(repo, "run_meta.json").write_text(meta_text, encoding="utf-8")
        meanings = _out(repo, "confirmed_meanings.json")
        meanings.write_text(json.dumps({
            "format": "dwh-phase1-confirmed-meanings", "version": 1,
            "confirmed_by": "DE", "confirmed_at": "2026-01-16",
            "columns": columns,
        }, ensure_ascii=False), encoding="utf-8")

        git = _IgnoreAllGit()
        lines: list[str] = []
        code = pipeline.run_docs_only(
            _cfg(), ArtifactWriter(repo), GitRunner(repo, runner=git), meanings, out=lines.append,
        )
        assert code == pipeline.EXIT_OK, lines

        snap_text = _out(repo, "ccp_snapshot.json").read_text(encoding="utf-8")
        snap_cols = _columns(json.loads(snap_text))
        docs = {name: (repo / "docs" / name).read_text(encoding="utf-8") for name in DOC_NAMES}
        regen = json.loads(_out(repo, "regeneration_result.json").read_text(encoding="utf-8"))

    redacted = confirm_pii | CLASSIFIER_PII
    for key in redacted:
        p = snap_cols[key]["profile"]
        assert snap_cols[key]["is_pii"] is True, key
        assert p["min_value"] is None and p["max_value"] is None, key
        assert p["observed_values"] is None, key
        assert p["pg_stats"] is None or p["pg_stats"]["most_common_vals"] is None, key
        for value in _all_values(sentinels[key]):
            assert value not in snap_text, (key, value)
            for name, text in docs.items():
                assert value not in text, (key, value, name)

    # Req 13.8: is_pii = false không gỡ cờ PII của classifier, lý do giữ nguyên.
    for key in CLASSIFIER_PII:
        assert snap_cols[key]["pii_reason"] == classifier_reason[key], key
    assert regen["pii_unset_ignored"] == sorted(unset_pii)
    for key in unset_pii:
        assert f"{key}: {PII_UNSET_IGNORED_MESSAGE}" in regen["warnings"], key
    assert regen["pii_added"] == sorted(confirm_pii)

    # Đối chứng: cột không bị xác nhận PII vẫn giữ giá trị trong snapshot, nên sentinel đã thật sự
    # được nạp và việc xóa ở trên không phải ngẫu nhiên.
    for key in NON_PII_KEYS:
        if key in confirm_pii:
            continue
        assert snap_cols[key]["is_pii"] is False, key
        assert snap_cols[key]["profile"]["min_value"] == sentinels[key]["min"], key
        assert sentinels[key]["min"] in snap_text, key
    if meaning_only:
        assert set(regen["applied"]) >= {
            k for k in meaning_only
            if next(v for rk, v in columns.items() if rk.lower() == k)["meaning"].strip()
        }
