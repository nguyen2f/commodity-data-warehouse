"""Điều phối Discovery_Tool: chế độ khám phá và chế độ ``--docs-only`` (design component 26).

Req 2.4, 2.6, 13.5, 13.8, 14.3, 17.6–17.8, 19.1, 20.4, 21.2, 21.5–21.7; design D17, D18.

``run_discover(cfg, writer, connect_factory, git)`` theo flowchart chế độ khám phá:

1. ``connect_factory(cfg.ccp, secrets=cfg.secrets)`` (mặc định ``connection.open_readonly``):
   mở phiên read-only, chạy Q00 và xác nhận ``transaction_read_only = on``.
2. Inventory (Q01, Q04, Q04P, Q05) → đếm chính xác (Q10) → Core_Tables (Q02, Q02D, Q03, Q05,
   Q06, Q07) → Q08 cho Core_Tables vắng mặt → mốc môi trường.
3. PII classifier → profiler (Q11) + ``pg_stats`` (Q09) → Candidate_Business_Key (Q12) cho bảng
   không có PK → quan hệ + orphan check (Q13) → ``allcode`` (Q15–Q18) + giá trị quan sát (Q14).
4. Ghi ``ccp_snapshot.json`` (đã redact PII) và ``run_meta.json``.
5. Phân tích thuần (``build_model``) → ``analysis.json`` → 4 Discovery_Docs →
   ``confirmed_meanings.template.json`` → quét Secret (``secret_scan.json``) → Publication_Check
   (``publication_check.json``) → Checkpoint_Report, rồi kết thúc (Req 20.4).

``SourceUnavailable`` ở bất kỳ bước nào (kể cả mất kết nối sau một lần kết nối lại): ghi
``connection_status.json``, trả exit 6, không gọi docgen, không ghi đè Discovery_Docs (D17).

``run_docs_only(cfg, writer, git, meanings_path)`` không nhận ``connect_factory`` và không import
``connection`` (D18): đọc ``ccp_snapshot.json`` + ``run_meta.json``, áp dụng
Confirmed_Meanings_File (nếu có), ghi lại snapshot đã redact **trước** docgen, ghi
``regeneration_result.json``, sinh lại cả 4 Discovery_Docs, rồi quét Secret, Publication_Check
và Checkpoint_Report.

Module không import ``psycopg2`` hay ``connection`` ở mức module. Mọi file được ghi qua
``ArtifactWriter`` (``write_output``/``write_doc``); Confirmed_Meanings_File chỉ được đọc.

Exception không thuộc các nhóm có exit code riêng được raise lên để ``__main__`` ghi log
(qua ``MaskingFilter``) và trả exit 1.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import baseline as baseline_mod
from . import code_values, collectors, keys, pii, profiler, relationships, watermark
from .artifact_writer import OUTPUT_DIR, ArtifactWriter
from .business_map import map_business_fields
from .checkpoint import CheckpointNotAllowed, write_and_print
from .config import AppConfig
from .confirmed_meanings import ConfirmedMeaningsError
from .confirmed_meanings import apply as apply_confirmed
from .confirmed_meanings import build_template
from .confirmed_meanings import parse as parse_confirmed
from .confirmed_meanings import render as render_confirmed
from .ddl_builder import build_ddl
from .environment import VALID_ENVS, secret_file_name
from .docgen import render_all
from .docgen.project_plan_doc import decision_impacts
from .errors import QueryTimeout
from .git_guard import GitGuardViolation, GitRunner
from .meanings import annotate_tables, needs_confirmation_summary
from .models import (
    SNAPSHOT_SCHEMA_VERSION,
    Baseline,
    ColumnCodeMapping,
    ConfirmedMeanings,
    ConnectionStatus,
    DbSnapshot,
    DiscoveryModel,
    PublicationResult,
    RegenerationResult,
    SecretScanResult,
    TableInfo,
    from_jsonable,
    to_json,
)
from .publication import render_report, run_publication_check
from .risks import build_risks
from .secret_scan import scan as secret_scan
from .sql_guard import GuardViolation

__all__ = [
    "ANALYSIS_RELPATH",
    "CONNECTION_STATUS_RELPATH",
    "EXIT_GUARD",
    "EXIT_INPUT",
    "EXIT_OK",
    "EXIT_OTHER",
    "EXIT_PUBLICATION",
    "EXIT_SECRET",
    "EXIT_SOURCE_UNAVAILABLE",
    "PUBLICATION_RELPATH",
    "REGENERATION_RELPATH",
    "RUN_META_RELPATH",
    "SECRET_SCAN_RELPATH",
    "SNAPSHOT_RELPATH",
    "TEMPLATE_RELPATH",
    "SnapshotError",
    "build_model",
    "code_mappings_from_snapshot",
    "load_snapshot",
    "run_discover",
    "run_docs_only",
]

log = logging.getLogger("dwh_discovery.pipeline")

# ---------------------------------------------------------------------------
# Exit code (design: bảng exit code)
# ---------------------------------------------------------------------------

EXIT_OK = 0
EXIT_OTHER = 1
EXIT_INPUT = 2
EXIT_GUARD = 3
EXIT_SECRET = 4
EXIT_PUBLICATION = 5
EXIT_SOURCE_UNAVAILABLE = 6

# ---------------------------------------------------------------------------
# File trong discovery/output/ (Local_Only_Artifact), đường dẫn tương đối Git_Repo
# ---------------------------------------------------------------------------

CONNECTION_STATUS_RELPATH = f"{OUTPUT_DIR}/connection_status.json"
SNAPSHOT_RELPATH = f"{OUTPUT_DIR}/ccp_snapshot.json"
RUN_META_RELPATH = f"{OUTPUT_DIR}/run_meta.json"
ANALYSIS_RELPATH = f"{OUTPUT_DIR}/analysis.json"
TEMPLATE_RELPATH = f"{OUTPUT_DIR}/confirmed_meanings.template.json"
REGENERATION_RELPATH = f"{OUTPUT_DIR}/regeneration_result.json"
SECRET_SCAN_RELPATH = f"{OUTPUT_DIR}/secret_scan.json"
PUBLICATION_RELPATH = f"{OUTPUT_DIR}/publication_check.json"

MODE_DISCOVER = "discover"
MODE_DOCS_ONLY = "docs-only"

NO_MEANINGS_FILE_WARNING = (
    "Không có Confirmed_Meanings_File; nhãn CẦN XÁC NHẬN được giữ nguyên"
)

Out = Callable[[str], object]
ConnectFactory = Callable[..., Any]


class SnapshotError(Exception):
    """Snapshot/``run_meta.json`` không dùng được cho ``--docs-only`` (exit 2)."""


# ---------------------------------------------------------------------------
# Tiện ích
# ---------------------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(timezone.utc)


def env_secret_files(root: Path) -> list[Path]:
    """Env_Secret_File ``.env.<env>`` (mọi env trong ``VALID_ENVS``) đang có ở gốc ``root``.

    Chỉ kiểm tra tồn tại, không đọc nội dung. ``root/.env`` đã được ``secret_scan`` loại sẵn.
    """
    found: list[Path] = []
    for env in VALID_ENVS:
        path = Path(root) / secret_file_name(env)
        if path.is_file():
            found.append(path)
    return found


def _write_json(writer: ArtifactWriter, relpath: str, obj: Any) -> Path:
    return writer.write_output(relpath, to_json(obj) + "\n")


def _run_meta(snapshot: DbSnapshot, mode: str) -> dict[str, Any]:
    return {
        "schema_version": snapshot.schema_version,
        "generated_at": _now().isoformat(),
        "discovered_at": snapshot.discovered_at.isoformat(),
        "source_schema": snapshot.source_schema,
        "env_label": snapshot.env_label,
        "mode": mode,
    }


def _redact_all(snapshot: DbSnapshot) -> None:
    """Xóa mọi giá trị của cột PII trong snapshot (Req 8.10, 13.4, 14.3)."""
    for table in snapshot.core_tables.values():
        profiler.redact_pii(table)


def _relation_for(snapshot: DbSnapshot, table: TableInfo):
    for rel in snapshot.relations:
        if rel.schema == table.schema and rel.name == table.name:
            return rel
    return None


# ---------------------------------------------------------------------------
# Phân tích thuần
# ---------------------------------------------------------------------------


def code_mappings_from_snapshot(snapshot: DbSnapshot) -> list[ColumnCodeMapping]:
    """Dựng lại ánh xạ cột mã từ snapshot (không truy vấn DB).

    Cùng quy tắc với ``code_values.collect_code_values``: ``match_columns`` trên
    ``allcode.names`` (rỗng khi ``allcode`` không dùng được), giá trị quan sát lấy từ
    ``ColumnProfile.observed_values`` (Q14 đã lưu), ``observed_unmapped`` là hiệu tập hợp với
    ``cdval`` của ``cdname`` khớp. Cột PII không có ánh xạ và không có giá trị.
    """
    core = snapshot.core_tables
    mappings = code_values.match_columns(core, snapshot.allcode.names)
    cdvals: dict[str, set[str]] = {}
    for v in snapshot.allcode.values:
        cdvals.setdefault(v.cdname.upper(), set()).add(v.cdval)
    by_table = {t.name: t for t in core.values()}
    for m in mappings:
        table = by_table.get(m.table)
        col = next((c for c in table.columns if c.name == m.column), None) if table else None
        if col is None or col.is_pii or col.profile.observed_values is None:
            continue
        observed = list(col.profile.observed_values)
        m.observed_values = observed
        if m.status in ("MAPPED", "AMBIGUOUS") and m.cdname is not None:
            m.observed_unmapped = code_values.observed_unmapped(
                observed, cdvals.get(m.cdname.upper(), set())
            )
    return mappings


def build_model(
    snapshot: DbSnapshot,
    baseline: Baseline,
    *,
    confirmed: ConfirmedMeanings | None = None,
    regeneration: RegenerationResult | None = None,
) -> DiscoveryModel:
    """Phân tích thuần trên snapshot: dựng ``DiscoveryModel`` cho docgen (không kết nối DB).

    Chạy lại ở mọi lần sinh tài liệu (kể cả ``--docs-only``): mốc môi trường và PK baseline
    (từ ``baseline`` hiện tại), ánh xạ cột mã, business map, diễn giải + ``value_class``
    (``annotate_tables``), DDL, watermark, cặp lịch sử, Needs_Confirmation_Column, risk và
    số liệu CD-1..CD-5. ``snapshot`` được cập nhật tại chỗ (``meaning``, ``value_class``,
    ``baseline_diffs``, ``pk_baseline``).
    """
    core = snapshot.core_tables

    snapshot.baseline_diffs = baseline_mod.compare(
        snapshot.table_count,
        snapshot.server_version,
        baseline,
        partition_child_count=snapshot.partition_child_count,
    )
    snapshot.pk_baseline = keys.compare_pk_baseline(keys.actual_primary_keys(core), baseline.pk)

    column_codes = code_mappings_from_snapshot(snapshot)
    bmap = map_business_fields(core)
    annotate_tables(core, column_codes, snapshot.candidate_keys, bmap, confirmed)

    ddl = {}
    for name, table in core.items():
        rel = _relation_for(snapshot, table)
        ddl[name] = build_ddl(table, partkey=rel.partkey if rel is not None else None)

    watermarks = watermark.recommend_all(core)
    history_pairs = watermark.analyze_history_pairs(core, snapshot.relations)
    needs = needs_confirmation_summary(core, column_codes)
    risks = build_risks(
        snapshot, watermarks=watermarks, column_codes=column_codes, business_map=bmap,
    )
    model = DiscoveryModel(
        snapshot=snapshot,
        ddl=ddl,
        watermarks=watermarks,
        history_pairs=history_pairs,
        column_codes=column_codes,
        business_map=bmap,
        needs_confirmation=needs,
        risks=risks,
        decision_impacts=[],
        regeneration=regeneration,
    )
    model.decision_impacts = decision_impacts(model)
    return model


def _analysis_payload(model: DiscoveryModel) -> dict[str, Any]:
    return {
        "schema_version": model.snapshot.schema_version,
        "ddl": model.ddl,
        "watermarks": model.watermarks,
        "history_pairs": model.history_pairs,
        "column_codes": model.column_codes,
        "business_map": model.business_map,
        "needs_confirmation": model.needs_confirmation,
        "risks": model.risks,
        "decision_impacts": model.decision_impacts,
    }


# ---------------------------------------------------------------------------
# Phần chung: sinh tài liệu, quét Secret, Publication_Check, Checkpoint_Report
# ---------------------------------------------------------------------------


def _secret_lines(result: SecretScanResult) -> list[str]:
    return [f"{f.kind} {f.file}:{f.line}" for f in result.findings]


def _generate_and_check(
    cfg: AppConfig,
    writer: ArtifactWriter,
    git: GitRunner,
    model: DiscoveryModel,
    *,
    gitignore_added: Iterable[str],
    out: Out,
) -> int:
    """``analysis.json`` → 4 Discovery_Docs → template → quét Secret → Publication_Check →
    Checkpoint_Report. Trả exit code."""
    _write_json(writer, ANALYSIS_RELPATH, _analysis_payload(model))

    docs = render_all(model)
    for name, text in docs.items():
        writer.write_doc(name, text)
    log.info("Đã sinh %d Discovery_Docs", len(docs))

    template = build_template(model.needs_confirmation)
    writer.write_output(TEMPLATE_RELPATH, render_confirmed(template))

    # Req 19.1: quét mọi file trừ .env, Env_Secret_File (.env.<env>) và .git/, gồm
    # Local_Only_Artifact vừa sinh.
    secret = secret_scan(writer.root, cfg.secrets, exclude=env_secret_files(writer.root))
    _write_json(writer, SECRET_SCAN_RELPATH, secret)

    # Req 21.5–21.7. GitGuardViolation được raise lên caller (exit 3).
    publication: PublicationResult = run_publication_check(
        writer.root, cfg.secrets, git, gitignore_added=gitignore_added,
    )
    _write_json(writer, PUBLICATION_RELPATH, publication)

    try:
        write_and_print(model, secret, publication, writer, out=out)
    except CheckpointNotAllowed as exc:
        # Báo cả hai kiểm tra; chỉ in kind, file, số dòng (Req 19.2, 21.8).
        out(f"Phase 1: chưa đạt. {exc}")
        if not secret.passed:
            out("Quét Secret chưa đạt:")
            for line in _secret_lines(secret):
                out(f"  {line}")
        if not publication.passed:
            out("Publication_Check chưa đạt:")
            for line in render_report(publication):
                out(f"  {line}")
        return EXIT_SECRET if not secret.passed else EXIT_PUBLICATION
    return EXIT_OK


# ---------------------------------------------------------------------------
# Chế độ khám phá
# ---------------------------------------------------------------------------


@dataclass
class _Info:
    dbname: str | None
    server_version: str | None
    discovered_at: datetime
    is_superuser: bool
    session_settings: dict[str, str]


def _session_info(session: Any, cfg: AppConfig) -> _Info:
    info = getattr(session, "info", None)
    discovered_at = getattr(info, "discovered_at", None)
    if not isinstance(discovered_at, datetime):
        discovered_at = _now()
    settings = dict(getattr(info, "session_settings", None) or {})
    return _Info(
        dbname=getattr(info, "dbname", None) or cfg.ccp.dbname,
        server_version=getattr(info, "server_version", None) or settings.get("server_version"),
        discovered_at=discovered_at,
        # Chỉ ghi nhận (Req 2.8); không nhánh nào phụ thuộc giá trị này (Req 2.7).
        is_superuser=getattr(info, "is_superuser", None) is True,
        session_settings={str(k): str(v) for k, v in settings.items()},
    )


def _discover_snapshot(session: Any, cfg: AppConfig) -> DbSnapshot:
    """Mọi truy vấn khám phá trên phiên read-only; trả snapshot đã redact PII."""
    schema = cfg.source_schema
    info = _session_info(session, cfg)

    # Inventory + đếm dòng (Req 4.1, 4.5, 5.1–5.7).
    inventory = collectors.collect_inventory(session, schema)
    collectors.apply_exact_counts(session, inventory)
    present, missing = collectors.split_core_tables(inventory)
    log.info("Inventory: %d relation; Core_Tables có mặt %d, vắng mặt %d",
             len(inventory), len(present), len(missing))

    # Mốc môi trường (Req 2.9, 2.10).
    table_count = baseline_mod.count_tables(inventory)
    partition_children = baseline_mod.count_partition_children(inventory)
    baseline_diffs = baseline_mod.compare(
        table_count, info.server_version, cfg.baseline, partition_child_count=partition_children,
    )

    # Core_Tables (Req 4.2–4.4, 6.1–6.3).
    core = collectors.collect_core_tables(session, schema, present, inventory=inventory)
    missing_core = collectors.locate_missing(session, schema, missing) if missing else []

    # PII trước profiler (Req 13.1, 8.10).
    for table in core.values():
        pii.apply_pii(table)

    # Profiling (Req 8.1–8.7) + pg_stats tách riêng (Req 8.4).
    for table in core.values():
        profiler.profile_table(session, table, large=collectors.is_large_table(table))
    if present:
        try:
            stats_rows = session.query(profiler.PG_STATS_QID, {"schema": schema, "tables": present})
        except QueryTimeout:
            log.warning("Q09 pg_stats vượt timeout; bỏ qua thống kê planner")
            stats_rows = []
        for table in core.values():
            profiler.apply_pg_stats(table, stats_rows)

    # Candidate_Business_Key cho bảng không có PK (Req 6.7–6.9, 6.11).
    candidate_keys = {
        name: keys.find_candidate_keys(session, table)
        for name, table in core.items()
        if not keys.has_primary_key(table)
    }

    # Quan hệ + orphan check (Req 6.10, 7.1–7.5).
    rels = relationships.physical_fks(core) + relationships.inferred_pairs(core)
    relationships.run_orphan_checks(session, rels, core)

    # allcode (Q15–Q18) + giá trị quan sát (Q14) (Req 10.1–10.5).
    codes = code_values.collect_code_values(session, schema, core)

    snapshot = DbSnapshot(
        env_label=cfg.env_label,
        host=cfg.ccp.host,
        port=cfg.ccp.port,
        dbname=info.dbname or cfg.ccp.dbname,
        source_schema=schema,
        status="OK",
        server_version=info.server_version,
        discovered_at=info.discovered_at,
        is_superuser=info.is_superuser,
        session_settings=info.session_settings,
        table_count=table_count,
        partition_child_count=partition_children,
        baseline_diffs=baseline_diffs,
        relations=inventory,
        core_tables=core,
        missing_core=missing_core,
        pk_baseline=keys.compare_pk_baseline(keys.actual_primary_keys(core), cfg.baseline.pk),
        candidate_keys=candidate_keys,
        relationships=rels,
        allcode=codes.allcode,
    )
    _redact_all(snapshot)
    return snapshot


def _default_connect_factory() -> ConnectFactory:
    from .connection import open_readonly  # import muộn: kéo theo psycopg2

    return open_readonly


def run_discover(
    cfg: AppConfig,
    writer: ArtifactWriter,
    connect_factory: ConnectFactory | None,
    git: GitRunner,
    *,
    gitignore_added: Iterable[str] = (),
    out: Out = print,
) -> int:
    """Chế độ khám phá: khám phá CCP_DB, sinh tài liệu và kiểm tra. Trả exit code.

    ``connect_factory(target, *, secrets)`` trả phiên có ``query(...)``, ``info`` và ``close()``
    (mặc định ``connection.open_readonly``). ``gitignore_added``: mẫu ``.gitignore`` đã append ở
    bước P0, chỉ dùng để báo cáo.
    """
    from .connection import QueryError, SourceUnavailable, SqlSourceUnavailable

    factory = connect_factory or _default_connect_factory()
    attempted_at = _now()
    session: Any = None
    try:
        try:
            session = factory(cfg.ccp, secrets=cfg.secrets)
            snapshot = _discover_snapshot(session, cfg)
        finally:
            if session is not None:
                try:
                    session.close()
                except Exception:  # pragma: no cover - đóng kết nối không được làm hỏng kết quả
                    log.warning("Không đóng được phiên CCP_DB")
    except SourceUnavailable as exc:
        # D17: ghi trạng thái, không sinh/ghi đè Discovery_Docs.
        status = ConnectionStatus(status=exc.status, detail_masked=exc.detail_masked,
                                  attempted_at=attempted_at)
        _write_json(writer, CONNECTION_STATUS_RELPATH, status)
        log.error("CCP_DB %s: %s", exc.status, exc.detail_masked or "")
        out(f"CCP_DB {exc.status}; không sinh Discovery_Docs. Chi tiết: {CONNECTION_STATUS_RELPATH}")
        return EXIT_SOURCE_UNAVAILABLE
    except GuardViolation as exc:
        log.error("SQL guard từ chối câu lệnh: %s", exc)
        out(f"SQL guard từ chối câu lệnh; dừng khám phá: {exc}")
        return EXIT_GUARD
    except (SqlSourceUnavailable, QueryError) as exc:
        log.error("Khám phá thất bại: %s", exc)
        out(f"Khám phá thất bại: {exc}")
        return EXIT_OTHER

    _write_json(writer, CONNECTION_STATUS_RELPATH,
                ConnectionStatus(status="OK", detail_masked=None, attempted_at=attempted_at))
    # Snapshot + run_meta trước docgen để --docs-only dùng lại (Req 14.3, 17.6).
    _write_json(writer, SNAPSHOT_RELPATH, snapshot)
    _write_json(writer, RUN_META_RELPATH, _run_meta(snapshot, MODE_DISCOVER))

    model = build_model(snapshot, cfg.baseline)
    try:
        return _generate_and_check(cfg, writer, git, model, gitignore_added=gitignore_added, out=out)
    except GitGuardViolation as exc:
        log.error("Git guard từ chối lệnh: %s", exc)
        out(f"Git guard từ chối lệnh git: {exc}")
        return EXIT_GUARD


# ---------------------------------------------------------------------------
# Chế độ --docs-only
# ---------------------------------------------------------------------------


def _read_json(path: Path, label: str) -> Any:
    if not path.is_file():
        raise SnapshotError(f"không tìm thấy {label}; cần chạy khám phá trước")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SnapshotError(f"{label} không đọc được ({type(exc).__name__})") from None


def _output_file(root: Path, output_root: Path | None, relpath: str) -> Path:
    if output_root is None:
        return root.joinpath(*relpath.split("/"))
    return Path(output_root) / relpath.rsplit("/", 1)[-1]


def load_snapshot(
    root: Path, source_schema: str, *, output_root: Path | None = None
) -> DbSnapshot:
    """Đọc và kiểm tra ``ccp_snapshot.json`` + ``run_meta.json``; raise ``SnapshotError``.

    ``output_root``: Discovery_Output_Root của Active_Environment (mặc định
    ``<root>/discovery/output``). Từ chối khi: thiếu file, ``schema_version`` khác
    ``SNAPSHOT_SCHEMA_VERSION``, ``status`` khác ``OK``, ``source_schema`` khác cấu hình hiện
    tại, hoặc snapshot sai cấu trúc.
    """
    root = Path(root)
    meta = _read_json(_output_file(root, output_root, RUN_META_RELPATH), "run_meta.json")
    data = _read_json(_output_file(root, output_root, SNAPSHOT_RELPATH), "ccp_snapshot.json")
    if not isinstance(meta, Mapping) or not isinstance(data, Mapping):
        raise SnapshotError("run_meta.json hoặc ccp_snapshot.json không phải object JSON")
    for label, obj in (("run_meta.json", meta), ("ccp_snapshot.json", data)):
        version = obj.get("schema_version")
        if version != SNAPSHOT_SCHEMA_VERSION or isinstance(version, bool):
            raise SnapshotError(
                f"{label} có schema_version {version!r}, cần {SNAPSHOT_SCHEMA_VERSION}; "
                "chạy lại khám phá"
            )
    if data.get("status") != "OK":
        raise SnapshotError(f"ccp_snapshot.json có status {data.get('status')!r}, cần 'OK'")
    for label, obj in (("run_meta.json", meta), ("ccp_snapshot.json", data)):
        if obj.get("source_schema") != source_schema:
            raise SnapshotError(
                f"{label} được tạo cho SOURCE_SCHEMA khác cấu hình hiện tại; chạy lại khám phá"
            )
    try:
        snapshot = from_jsonable(DbSnapshot, data)
    except (TypeError, ValueError) as exc:
        raise SnapshotError(f"ccp_snapshot.json sai cấu trúc ({type(exc).__name__})") from None
    return snapshot


def _print_regeneration(result: RegenerationResult, out: Out) -> None:
    out("Kết quả sinh lại từ Confirmed_Meanings_File:")
    for label, items in (
        ("applied", result.applied),
        ("skipped_empty", result.skipped_empty),
        ("unknown_refs", result.unknown_refs),
        ("pii_added", result.pii_added),
        ("pii_unset_ignored", result.pii_unset_ignored),
    ):
        out(f"  {label}: {len(items)}" + (f" ({', '.join(items)})" if items else ""))
    for w in result.warnings:
        out(f"  cảnh báo: {w}")


def run_docs_only(
    cfg: AppConfig,
    writer: ArtifactWriter,
    git: GitRunner,
    meanings_path: Path | str | None,
    *,
    gitignore_added: Iterable[str] = (),
    out: Out = print,
) -> int:
    """Sinh lại 4 Discovery_Docs từ snapshot đã lưu + Confirmed_Meanings_File (không kết nối DB).

    ``meanings_path`` không tồn tại (hoặc ``None``): tài liệu được sinh lại với nhãn
    ``CẦN XÁC NHẬN`` giữ nguyên; ``regeneration_result.json`` vẫn được ghi kèm cảnh báo.
    """
    try:
        snapshot = load_snapshot(
            writer.root, cfg.source_schema, output_root=getattr(writer, "output_root", None),
        )
    except SnapshotError as exc:
        log.error("--docs-only: %s", exc)
        out(f"--docs-only: snapshot không hợp lệ: {exc}")
        return EXIT_INPUT

    confirmed: ConfirmedMeanings | None = None
    regeneration: RegenerationResult | None = None
    path = Path(meanings_path) if meanings_path is not None else None
    if path is not None and path.is_file():
        try:
            confirmed = parse_confirmed(path.read_text(encoding="utf-8"))
        except ConfirmedMeaningsError as exc:
            # Thông điệp chỉ gồm đường dẫn JSON + lý do, không có giá trị meaning.
            log.error("Confirmed_Meanings_File sai định dạng: %s", exc)
            out(f"Confirmed_Meanings_File sai định dạng: {exc}")
            return EXIT_INPUT
        except (OSError, UnicodeDecodeError) as exc:
            log.error("Không đọc được Confirmed_Meanings_File (%s)", type(exc).__name__)
            out(f"Không đọc được Confirmed_Meanings_File ({type(exc).__name__})")
            return EXIT_INPUT
        regeneration = apply_confirmed(snapshot, confirmed)
        _redact_all(snapshot)
        # Req 13.5: snapshot đã redact được ghi lại trước khi docgen chạy.
        _write_json(writer, SNAPSHOT_RELPATH, snapshot)
        _write_json(writer, REGENERATION_RELPATH, regeneration)
        _print_regeneration(regeneration, out)
    else:
        empty = RegenerationResult(
            applied=[], skipped_empty=[], unknown_refs=[], pii_added=[], pii_unset_ignored=[],
            warnings=[NO_MEANINGS_FILE_WARNING],
        )
        _write_json(writer, REGENERATION_RELPATH, empty)
        out(f"--docs-only: {NO_MEANINGS_FILE_WARNING}")

    _write_json(writer, RUN_META_RELPATH, _run_meta(snapshot, MODE_DOCS_ONLY))
    model = build_model(snapshot, cfg.baseline, confirmed=confirmed, regeneration=regeneration)
    try:
        return _generate_and_check(cfg, writer, git, model, gitignore_added=gitignore_added, out=out)
    except GitGuardViolation as exc:
        log.error("Git guard từ chối lệnh: %s", exc)
        out(f"Git guard từ chối lệnh git: {exc}")
        return EXIT_GUARD
