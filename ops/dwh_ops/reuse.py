"""Dùng lại module của Phase 1 (``dwh_discovery``), Phase 2 (``dwh_warehouse``), Phase 3
(``etl_pipeline``) và Phase 4 (``dwh_analytics``) – design mục 1.

``load_reused`` đặt ``sys.dont_write_bytecode = True`` **trước** khi import để không sinh
``__pycache__`` mới trong ``discovery/``, ``warehouse/``, ``etl/`` và ``analytics/`` (Req 1.7), thêm
bốn thư mục đó vào **cuối** ``sys.path`` (không che module nào đã có), rồi import đúng các tên Phase 5
cần. Module này không sửa file nào của Phase 1–4 (Req 1.6).

Ranh giới (Req 1.4): không lấy ``SourceReader``, ``extract_table``, ``run_pipeline`` hay
``run_pipeline_detailed`` của Phase 3; ETL chỉ chạy qua Step subprocess ``etl_pipeline run``. Module
``etl_pipeline.source_reader`` được nạp chỉ để dùng ``EtlSqlSource``, ``cast_type_sql``,
``bind_text`` và ``pii_columns_from_snapshot``. Kết nối CCP_DB chỉ qua ``connection.open_readonly``
của Phase 1 (Req 1.1).
"""

from __future__ import annotations

import importlib
import sys
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from types import ModuleType
from typing import Any, Callable

from .paths import ANALYTICS_DIR, DISCOVERY_DIR, ETL_DIR, WAREHOUSE_DIR

__all__ = [
    "PHASE1_MODULES",
    "PHASE1_PACKAGE",
    "PHASE2_MODULES",
    "PHASE2_PACKAGE",
    "PHASE3_MODULES",
    "PHASE3_PACKAGE",
    "PHASE4_MODULES",
    "PHASE4_PACKAGE",
    "Reused",
    "load_reused",
    "reused",
]

PHASE1_PACKAGE = "dwh_discovery"
PHASE1_MODULES: tuple[str, ...] = (
    "config",
    "connection",
    "sql_guard",
    "sql_catalog",
    "masking",
    "secret_scan",
    "private_ip",
    "git_guard",
    "environment",
)
PHASE2_PACKAGE = "dwh_warehouse"
PHASE2_MODULES: tuple[str, ...] = ("migrations", "hygiene", "phase1", "embedded_pg")
PHASE3_PACKAGE = "etl_pipeline"
# Khóa là tên thuộc tính trong ``Reused``; giá trị là module con của ``etl_pipeline``.
PHASE3_MODULES: dict[str, str] = {
    "extract_plan": "extract_plan",
    "source_reader": "source_reader",
    "transform_rows": "transform.rows",
    "config_etl": "config_etl",
    "dwh_target": "dwh_target",
    "hygiene_etl": "hygiene_etl",
}
PHASE4_PACKAGE = "dwh_analytics"
PHASE4_MODULES: tuple[str, ...] = ("local_dwh", "hygiene_p4", "view_lint", "view_manifest")


@dataclass(frozen=True)
class Reused:
    """Namespace module và hàm Phase 1–4 mà Ops_Tool dùng lại."""

    # --- Phase 1: module ---
    config: ModuleType
    connection: ModuleType
    sql_guard: ModuleType
    sql_catalog: ModuleType
    masking: ModuleType
    secret_scan: ModuleType
    private_ip: ModuleType
    git_guard: ModuleType
    environment: ModuleType
    # --- Phase 1: hàm/lớp ---
    load_config: Callable[..., Any]
    parse_env_file: Callable[[str], dict[str, str]]
    open_readonly: Callable[..., Any]
    ReadOnlySession: type
    SourceUnavailable: type
    QueryError: type
    QueryTimeout: type
    guard_check: Callable[..., Any]
    GuardViolation: type
    render_composable: Callable[..., str]
    escape_percent_in_identifiers: Callable[..., Any]
    render_preview: Callable[..., str]
    mask: Callable[..., str]
    find_secrets: Callable[..., Any]
    find_private_ips: Callable[[str], list[tuple[int, str]]]
    GitRunner: type
    GitGuardViolation: type
    resolve_layout: Callable[..., Any]
    run_guard: Callable[..., Any]
    emit_guard: Callable[..., Any]
    roots_for: Callable[..., Any]
    marker_decision: Callable[..., Any]
    # --- Phase 2: module ---
    migrations: ModuleType
    hygiene: ModuleType
    phase1: ModuleType
    embedded_pg: ModuleType
    # --- Phase 2: hàm/lớp ---
    lint: Callable[[str, str], list[Any]]
    load_migration_set: Callable[[Path], Any]
    run_hygiene_p2: Callable[..., Any]
    source_names_from_snapshot: Callable[..., Any]
    find_source_refs: Callable[..., list[tuple[int, str]]]
    find_code_literals: Callable[..., list[int]]
    read_scan_secrets: Callable[..., Any]
    load_phase1_modules: Callable[..., Any]
    PsutilProcesses: type
    # --- Phase 3: module ---
    extract_plan: ModuleType
    source_reader: ModuleType
    transform_rows: ModuleType
    config_etl: ModuleType
    dwh_target: ModuleType
    hygiene_etl: ModuleType
    # --- Phase 3: hàm/lớp ---
    build_extract_plan: Callable[..., Any]
    validate_plan_against_snapshot: Callable[..., list[str]]
    load_plan_inputs: Callable[..., Any]
    ExtractPlanError: type
    EtlSqlSource: type
    cast_type_sql: Callable[[str], str]
    bind_text: Callable[[Any], str | None]
    pii_columns_from_snapshot: Callable[..., dict[str, frozenset[str]]]
    build_row_mappings: Callable[..., Any]
    read_dwh_config: Callable[..., Any]
    PersistentEmbeddedTarget: type
    DwhTargetError: type
    apply_migrations: Callable[..., Any]
    verify_schema: Callable[..., list[str]]
    run_hygiene_p3: Callable[..., Any]
    # --- Phase 4: module ---
    local_dwh: ModuleType
    hygiene_p4: ModuleType
    view_lint: ModuleType
    view_manifest: ModuleType
    # --- Phase 4: hàm/lớp ---
    open_target: Callable[..., Any]
    open_read_only: Callable[..., Any]
    refuse_external: Callable[..., None]
    read_env: Callable[..., dict[str, str]]
    safe_message: Callable[..., str]
    Refused: type
    DwhStartFailed: type
    LocalDwhDeps: type
    default_local_deps: Callable[[], Any]
    evict_stale_server: Callable[[Any, Any], int]
    find_host_literals: Callable[[str], list[int]]
    find_quoted_code_values: Callable[..., list[int]]
    run_hygiene_p4: Callable[..., Any]
    load_snapshot: Callable[..., Any]
    lint_views: Callable[..., list[Any]]
    dwh_tables_from_manifest: Callable[..., frozenset[str]]
    load_view_manifest: Callable[..., Any]


def _ensure_on_path(directory: Path) -> None:
    entry = str(Path(directory).resolve())
    if entry not in sys.path:
        sys.path.append(entry)


def _import_all(package: str, names: tuple[str, ...]) -> dict[str, ModuleType]:
    return {name: importlib.import_module(f"{package}.{name}") for name in names}


def load_reused(
    discovery_dir: Path = DISCOVERY_DIR,
    warehouse_dir: Path = WAREHOUSE_DIR,
    etl_dir: Path = ETL_DIR,
    analytics_dir: Path = ANALYTICS_DIR,
) -> Reused:
    """Import module Phase 1–4 (không sinh bytecode) và trả namespace ``Reused``."""
    sys.dont_write_bytecode = True
    for directory in (discovery_dir, warehouse_dir, etl_dir, analytics_dir):
        _ensure_on_path(directory)

    p1 = _import_all(PHASE1_PACKAGE, PHASE1_MODULES)
    p2 = _import_all(PHASE2_PACKAGE, PHASE2_MODULES)
    p3 = {attr: importlib.import_module(f"{PHASE3_PACKAGE}.{mod}") for attr, mod in PHASE3_MODULES.items()}
    p4 = _import_all(PHASE4_PACKAGE, PHASE4_MODULES)

    conn = p1["connection"]
    guard = p1["sql_guard"]
    catalog = p1["sql_catalog"]
    env_mod = p1["environment"]
    hyg2 = p2["hygiene"]
    plan = p3["extract_plan"]
    reader = p3["source_reader"]
    target = p3["dwh_target"]
    local = p4["local_dwh"]
    hyg4 = p4["hygiene_p4"]

    return Reused(
        **p1,
        **p2,
        **p3,
        **p4,
        # Phase 1
        load_config=p1["config"].load_config,
        parse_env_file=p1["config"].parse_env_file,
        open_readonly=conn.open_readonly,
        ReadOnlySession=conn.ReadOnlySession,
        SourceUnavailable=conn.SourceUnavailable,
        QueryError=conn.QueryError,
        QueryTimeout=conn.QueryTimeout,
        guard_check=guard.check,
        GuardViolation=guard.GuardViolation,
        render_composable=catalog.render_composable,
        escape_percent_in_identifiers=catalog.escape_percent_in_identifiers,
        render_preview=catalog.render_preview,
        mask=p1["masking"].mask,
        find_secrets=p1["secret_scan"].find_secrets,
        find_private_ips=p1["private_ip"].find_private_ips,
        GitRunner=p1["git_guard"].GitRunner,
        GitGuardViolation=p1["git_guard"].GitGuardViolation,
        resolve_layout=env_mod.resolve_layout,
        run_guard=env_mod.run_guard,
        emit_guard=env_mod.emit_guard,
        roots_for=env_mod.roots_for,
        marker_decision=env_mod.marker_decision,
        # Phase 2
        lint=p2["migrations"].lint,
        load_migration_set=p2["migrations"].load_migration_set,
        run_hygiene_p2=hyg2.run_hygiene,
        source_names_from_snapshot=hyg2.source_names_from_snapshot,
        find_source_refs=hyg2.find_source_refs,
        find_code_literals=hyg2.find_code_literals,
        read_scan_secrets=hyg2.read_scan_secrets,
        load_phase1_modules=p2["phase1"].load_phase1_modules,
        PsutilProcesses=p2["embedded_pg"].PsutilProcesses,
        # Phase 3
        build_extract_plan=plan.build_extract_plan,
        validate_plan_against_snapshot=plan.validate_plan_against_snapshot,
        load_plan_inputs=plan.load_plan_inputs,
        ExtractPlanError=plan.ExtractPlanError,
        EtlSqlSource=reader.EtlSqlSource,
        cast_type_sql=reader.cast_type_sql,
        bind_text=reader.bind_text,
        pii_columns_from_snapshot=reader.pii_columns_from_snapshot,
        build_row_mappings=p3["transform_rows"].build_row_mappings,
        read_dwh_config=p3["config_etl"].read_dwh_config,
        PersistentEmbeddedTarget=target.PersistentEmbeddedTarget,
        DwhTargetError=target.DwhTargetError,
        apply_migrations=target.apply_migrations,
        verify_schema=target.verify_schema,
        run_hygiene_p3=p3["hygiene_etl"].run_hygiene,
        # Phase 4
        open_target=local.open_target,
        open_read_only=local.open_read_only,
        refuse_external=local.refuse_external,
        read_env=local.read_env,
        safe_message=local.safe_message,
        Refused=local.Refused,
        DwhStartFailed=local.DwhStartFailed,
        LocalDwhDeps=local.LocalDwhDeps,
        default_local_deps=local.default_local_deps,
        evict_stale_server=local.evict_stale_server,
        find_host_literals=hyg4.find_host_literals,
        find_quoted_code_values=hyg4.find_quoted_code_values,
        run_hygiene_p4=hyg4.run_hygiene,
        load_snapshot=hyg4.load_snapshot,
        lint_views=p4["view_lint"].lint_views,
        dwh_tables_from_manifest=p4["view_lint"].dwh_tables_from_manifest,
        load_view_manifest=p4["view_manifest"].load_view_manifest,
    )


@lru_cache(maxsize=1)
def reused() -> Reused:
    """``load_reused()`` với đường dẫn mặc định, chỉ import một lần mỗi tiến trình."""
    return load_reused()
