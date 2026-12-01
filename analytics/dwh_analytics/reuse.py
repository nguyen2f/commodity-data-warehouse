"""Dùng lại module của Phase 1 (``dwh_discovery``), Phase 2 (``dwh_warehouse``) và Phase 3 (``etl_pipeline``).

``load_reused`` đặt ``sys.dont_write_bytecode = True`` **trước** khi import để không sinh
``__pycache__`` mới trong ``discovery/``, ``warehouse/`` và ``etl/`` (Req 1.6), thêm ba thư mục đó
vào **cuối** ``sys.path`` (không che module nào đã có), rồi import đúng các tên Phase 4 cần. Module
này không sửa file nào của Phase 1/2/3 (Req 1.5).

Ranh giới (Req 1.2): không import lớp kết nối CCP_DB của Phase 1, Source_Reader, Extractor hay hàm
chạy Pipeline của Phase 3. Riêng ``pipeline.side_codes_from_meanings`` là hàm thuần được lấy theo
tên; module ``etl_pipeline.pipeline`` tự import module của Phase 3 khi được nạp, nhưng Analytics_Tool
không gọi hàm nào mở kết nối nguồn.
"""

from __future__ import annotations

import importlib
import sys
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from types import ModuleType
from typing import Any, Callable

from .paths import DISCOVERY_DIR, ETL_DIR, WAREHOUSE_DIR

__all__ = [
    "PHASE1_MODULES",
    "PHASE1_PACKAGE",
    "PHASE2_MODULES",
    "PHASE2_PACKAGE",
    "PHASE3_MODULES",
    "PHASE3_PACKAGE",
    "Reused",
    "load_reused",
    "reused",
]

PHASE1_PACKAGE = "dwh_discovery"
PHASE1_MODULES: tuple[str, ...] = ("config", "masking", "secret_scan", "private_ip", "git_guard")
PHASE2_PACKAGE = "dwh_warehouse"
PHASE2_MODULES: tuple[str, ...] = ("migrations", "sql_lexer", "catalog", "hygiene", "calendar_model")
PHASE3_PACKAGE = "etl_pipeline"
# Khóa là tên thuộc tính trong ``Reused``; giá trị là module con của ``etl_pipeline``.
PHASE3_MODULES: dict[str, str] = {
    "dwh_target": "dwh_target",
    "config_etl": "config_etl",
    "pipeline": "pipeline",
    "transform_rows": "transform.rows",
}


@dataclass(frozen=True)
class Reused:
    """Namespace module và hàm Phase 1/2/3 mà Analytics_Tool dùng lại."""

    # --- Phase 1 ---
    config: ModuleType
    masking: ModuleType
    secret_scan: ModuleType
    private_ip: ModuleType
    git_guard: ModuleType
    find_secrets: Callable[..., Any]
    find_private_ips: Callable[[str], list[tuple[int, str]]]
    GitRunner: type
    parse_env_file: Callable[[str], dict[str, str]]
    mask: Callable[..., str]
    # --- Phase 2 ---
    migrations: ModuleType
    sql_lexer: ModuleType
    catalog: ModuleType
    hygiene: ModuleType
    calendar_model: ModuleType
    lint: Callable[[str, str], list[Any]]
    load_migration_set: Callable[[Path], Any]
    tokenize: Callable[[str], list[Any]]
    split_statements: Callable[..., list[list[Any]]]
    SqlLexError: type
    row_counts: Callable[..., dict[str, int]]
    source_names_from_snapshot: Callable[..., Any]
    find_source_refs: Callable[..., list[tuple[int, str]]]
    find_code_literals: Callable[..., list[int]]
    read_scan_secrets: Callable[..., Any]
    # --- Phase 3 ---
    dwh_target: ModuleType
    config_etl: ModuleType
    pipeline: ModuleType
    transform_rows: ModuleType
    PersistentEmbeddedTarget: type
    apply_migrations: Callable[..., Any]
    verify_schema: Callable[..., list[str]]
    DwhTargetError: type
    read_dwh_config: Callable[..., Any]
    side_codes_from_meanings: Callable[..., tuple[str, str]]
    build_row_mappings: Callable[..., Any]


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
) -> Reused:
    """Import module Phase 1/2/3 (không sinh bytecode) và trả namespace ``Reused``."""
    sys.dont_write_bytecode = True
    for directory in (discovery_dir, warehouse_dir, etl_dir):
        _ensure_on_path(directory)

    p1 = _import_all(PHASE1_PACKAGE, PHASE1_MODULES)
    p2 = _import_all(PHASE2_PACKAGE, PHASE2_MODULES)
    p3 = {attr: importlib.import_module(f"{PHASE3_PACKAGE}.{mod}") for attr, mod in PHASE3_MODULES.items()}

    return Reused(
        **p1,
        **p2,
        **p3,
        find_secrets=p1["secret_scan"].find_secrets,
        find_private_ips=p1["private_ip"].find_private_ips,
        GitRunner=p1["git_guard"].GitRunner,
        parse_env_file=p1["config"].parse_env_file,
        mask=p1["masking"].mask,
        lint=p2["migrations"].lint,
        load_migration_set=p2["migrations"].load_migration_set,
        tokenize=p2["sql_lexer"].tokenize,
        split_statements=p2["sql_lexer"].split_statements,
        SqlLexError=p2["sql_lexer"].SqlLexError,
        row_counts=p2["catalog"].row_counts,
        source_names_from_snapshot=p2["hygiene"].source_names_from_snapshot,
        find_source_refs=p2["hygiene"].find_source_refs,
        find_code_literals=p2["hygiene"].find_code_literals,
        read_scan_secrets=p2["hygiene"].read_scan_secrets,
        PersistentEmbeddedTarget=p3["dwh_target"].PersistentEmbeddedTarget,
        apply_migrations=p3["dwh_target"].apply_migrations,
        verify_schema=p3["dwh_target"].verify_schema,
        DwhTargetError=p3["dwh_target"].DwhTargetError,
        read_dwh_config=p3["config_etl"].read_dwh_config,
        side_codes_from_meanings=p3["pipeline"].side_codes_from_meanings,
        build_row_mappings=p3["transform_rows"].build_row_mappings,
    )


@lru_cache(maxsize=1)
def reused() -> Reused:
    """``load_reused()`` với đường dẫn mặc định, chỉ import một lần mỗi tiến trình."""
    return load_reused()
