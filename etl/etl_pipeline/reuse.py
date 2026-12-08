"""Dùng lại module của Phase 1 (``discovery/dwh_discovery``) và Phase 2 (``warehouse/dwh_warehouse``).

``load_reused_modules`` đặt ``sys.dont_write_bytecode = True`` **trước** khi import để không sinh
``__pycache__`` mới trong ``discovery/`` và ``warehouse/`` (Req 22.1), thêm ``<Git_Repo>/discovery`` và
``<Git_Repo>/warehouse`` vào cuối ``sys.path`` (không che module nào đã có), rồi import qua API công
khai của hai phase trước (Req 22.4). Module này không sửa file nào của Phase 1/Phase 2 (Req 22.2).

Phase 1: ``config``, ``connection``, ``sql_guard``, ``masking``, ``secret_scan``, ``private_ip``,
``git_guard``, ``environment`` (Env_Resolver: ``resolve_layout``, ``run_guard``, ``roots_for``,
``marker_decision``); hằng ``UPDATE_NAME_TOKENS`` của ``watermark`` (``update_name_tokens``, dùng chọn
Change_Column). Phase 2: ``embedded_pg``, ``runner``, ``migrations``, ``catalog``, ``manifest``,
``hygiene``. ``connection`` và ``catalog`` import ``psycopg2`` ở mức module nên cần
``psycopg2-binary`` trong môi trường chạy.
"""

from __future__ import annotations

import importlib
import sys
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any, Callable

from .paths import DISCOVERY_DIR, WAREHOUSE_DIR

__all__ = [
    "PHASE1_MODULES",
    "PHASE1_PACKAGE",
    "PHASE2_MODULES",
    "PHASE2_PACKAGE",
    "ReusedModules",
    "load_reused_modules",
]

PHASE1_PACKAGE = "dwh_discovery"
PHASE1_MODULES: tuple[str, ...] = (
    "config",
    "connection",
    "sql_guard",
    "masking",
    "secret_scan",
    "private_ip",
    "git_guard",
    "environment",
)
PHASE2_PACKAGE = "dwh_warehouse"
PHASE2_MODULES: tuple[str, ...] = ("embedded_pg", "runner", "migrations", "catalog", "manifest", "hygiene")


@dataclass(frozen=True)
class ReusedModules:
    """Namespace các module và hàm Phase 1/Phase 2 mà ETL_Tool dùng lại."""

    # --- module Phase 1 ---
    config: ModuleType
    connection: ModuleType
    sql_guard: ModuleType
    masking: ModuleType
    secret_scan: ModuleType
    private_ip: ModuleType
    git_guard: ModuleType
    environment: ModuleType
    # --- module Phase 2 ---
    embedded_pg: ModuleType
    runner: ModuleType
    migrations: ModuleType
    catalog: ModuleType
    manifest: ModuleType
    hygiene: ModuleType
    # --- Phase 1: hàm/lớp dùng trực tiếp ---
    load_config: Callable[..., Any]
    parse_env_file: Callable[[str], dict[str, str]]
    open_readonly: Callable[..., Any]
    GuardedCursor: type
    SourceUnavailable: type
    guard_check: Callable[..., Any]
    GuardViolation: type
    mask: Callable[..., str]
    find_secrets: Callable[..., Any]
    find_private_ips: Callable[[str], list[tuple[int, str]]]
    GitRunner: type
    CHECK_IGNORE: tuple[str, ...]
    update_name_tokens: tuple[str, ...]
    resolve_layout: Callable[..., Any]
    run_guard: Callable[..., Any]
    roots_for: Callable[..., Any]
    marker_decision: Callable[..., Any]
    # --- Phase 2: hàm/lớp dùng trực tiếp ---
    pgserver_factory: Callable[..., Any]
    EmbeddedPgUnavailable: type
    check_server_info: Callable[..., Any]
    MigrationRunner: type
    TargetRejected: type
    load_migration_set: Callable[[Path], Any]
    read_catalog: Callable[..., Any]
    row_counts: Callable[..., dict[str, int]]
    load_manifest: Callable[[Path], Any]
    to_catalog_shape: Callable[..., Any]
    manifest_diff: Callable[..., Any]
    source_names_from_snapshot: Callable[..., Any]
    find_source_refs: Callable[..., list[tuple[int, str]]]
    find_code_literals: Callable[..., list[int]]


def _ensure_on_path(directory: Path) -> None:
    entry = str(Path(directory).resolve())
    if entry not in sys.path:
        sys.path.append(entry)


def _import_all(package: str, names: tuple[str, ...]) -> dict[str, ModuleType]:
    return {name: importlib.import_module(f"{package}.{name}") for name in names}


def load_reused_modules(
    discovery_dir: Path = DISCOVERY_DIR,
    warehouse_dir: Path = WAREHOUSE_DIR,
) -> ReusedModules:
    """Import module Phase 1/Phase 2 (không sinh bytecode) và trả namespace ``ReusedModules``."""
    sys.dont_write_bytecode = True
    _ensure_on_path(discovery_dir)
    _ensure_on_path(warehouse_dir)

    p1 = _import_all(PHASE1_PACKAGE, PHASE1_MODULES)
    p2 = _import_all(PHASE2_PACKAGE, PHASE2_MODULES)

    return ReusedModules(
        **p1,
        **p2,
        load_config=p1["config"].load_config,
        parse_env_file=p1["config"].parse_env_file,
        open_readonly=p1["connection"].open_readonly,
        GuardedCursor=p1["connection"].GuardedCursor,
        SourceUnavailable=p1["connection"].SourceUnavailable,
        guard_check=p1["sql_guard"].check,
        GuardViolation=p1["sql_guard"].GuardViolation,
        mask=p1["masking"].mask,
        find_secrets=p1["secret_scan"].find_secrets,
        find_private_ips=p1["private_ip"].find_private_ips,
        GitRunner=p1["git_guard"].GitRunner,
        CHECK_IGNORE=tuple(p1["git_guard"].CHECK_IGNORE),
        update_name_tokens=tuple(importlib.import_module(f"{PHASE1_PACKAGE}.watermark").UPDATE_NAME_TOKENS),
        resolve_layout=p1["environment"].resolve_layout,
        run_guard=p1["environment"].run_guard,
        roots_for=p1["environment"].roots_for,
        marker_decision=p1["environment"].marker_decision,
        pgserver_factory=p2["embedded_pg"].pgserver_factory,
        EmbeddedPgUnavailable=p2["embedded_pg"].EmbeddedPgUnavailable,
        check_server_info=p2["embedded_pg"].check_server_info,
        MigrationRunner=p2["runner"].MigrationRunner,
        TargetRejected=p2["runner"].TargetRejected,
        load_migration_set=p2["migrations"].load_migration_set,
        read_catalog=p2["catalog"].read_catalog,
        row_counts=p2["catalog"].row_counts,
        load_manifest=p2["manifest"].load_manifest,
        to_catalog_shape=p2["manifest"].to_catalog_shape,
        manifest_diff=p2["manifest"].diff,
        source_names_from_snapshot=p2["hygiene"].source_names_from_snapshot,
        find_source_refs=p2["hygiene"].find_source_refs,
        find_code_literals=p2["hygiene"].find_code_literals,
    )
