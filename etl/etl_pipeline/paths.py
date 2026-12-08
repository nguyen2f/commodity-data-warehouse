"""Đường dẫn của Git_Repo, Local_Work_Dir Phase 3 và đầu vào Phase 1/Phase 2.

Committable inputs (``SQL_DIR``, ``MIGRATIONS_DIR``, ``MANIFEST_PATH``...) tính từ vị trí file này
(``etl/etl_pipeline/paths.py``). Local_Only_Artifact (``ETL_LOCAL_DIR``, ``WAREHOUSE_LOCAL_DIR``,
``PERSISTENT_DWH_DIR``, ``DISCOVERY_OUTPUT_DIR``...) và Env_Secret_File (``ENV_PATH``) lấy từ
Env_Resolver (``discovery/dwh_discovery/environment.py``) theo nhánh git hiện tại:
``dev`` → Legacy_Layout (đường dẫn cũ, ``.env.dev`` hoặc ``.env``); ``stg``/``uat`` → thư mục
anh em ``.<tên>``; lỗi → Unresolved_Layout và ``ENV_RESOLUTION.error`` mang mã ``ENV_*`` để
Env_Guard đọc lại. ``resolve_layout`` không bao giờ raise nên import module này không raise.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from types import ModuleType

__all__ = [
    "ANALYSIS_PATH",
    "CHECKPOINT_P3_PATH",
    "CONFIRMED_MEANINGS_PATH",
    "DISCOVERY_DIR",
    "DISCOVERY_OUTPUT_DIR",
    "ENV_PATH",
    "ENV_RESOLUTION",
    "ETL_DIR",
    "ETL_LOCAL_DIR",
    "ETL_PACKAGE_DIR",
    "EXTRACT_PLAN_PATH",
    "MANIFEST_PATH",
    "MIGRATIONS_DIR",
    "PERSISTENT_DWH_DIR",
    "REPO_ROOT",
    "RUN_LOG_PATH",
    "SNAPSHOT_PATH",
    "SOURCE_MAPPING_PATH",
    "SQL_DIR",
    "WAREHOUSE_DIR",
    "WAREHOUSE_LOCAL_DIR",
    "environment",
]

# etl/etl_pipeline/paths.py -> parents[0] = etl_pipeline, [1] = etl, [2] = Git_Repo
REPO_ROOT: Path = Path(__file__).resolve().parents[2]

# Phase3_Committable_File
ETL_DIR: Path = REPO_ROOT / "etl"
ETL_PACKAGE_DIR: Path = ETL_DIR / "etl_pipeline"
SQL_DIR: Path = ETL_PACKAGE_DIR / "sql"

# Thư mục package của Phase 1/Phase 2 (Committable)
DISCOVERY_DIR: Path = REPO_ROOT / "discovery"
WAREHOUSE_DIR: Path = REPO_ROOT / "warehouse"
MIGRATIONS_DIR: Path = WAREHOUSE_DIR / "migrations"
MANIFEST_PATH: Path = WAREHOUSE_DIR / "schema_manifest.json"


def _load_environment() -> ModuleType:
    """Import ``dwh_discovery.environment`` (chỉ thư viện chuẩn) mà không sinh bytecode.

    Thêm ``<Git_Repo>/discovery`` vào cuối ``sys.path`` cùng dạng với ``reuse._ensure_on_path``
    để ``reuse`` không thêm lần nữa; khôi phục ``sys.dont_write_bytecode`` sau khi import.
    """
    entry = str(DISCOVERY_DIR.resolve())
    if entry not in sys.path:
        sys.path.append(entry)
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        return importlib.import_module("dwh_discovery.environment")
    finally:
        sys.dont_write_bytecode = previous


environment: ModuleType = _load_environment()

# Env_Resolution của Git_Repo (không raise; lỗi → Unresolved_Layout + mã ENV_*)
ENV_RESOLUTION = environment.resolve_layout(REPO_ROOT)
_ROOTS = ENV_RESOLUTION.roots

# Local_Work_Dir Phase 3 (Env_Local_Root ``etl_local``)
ETL_LOCAL_DIR: Path = _ROOTS.etl_local
EXTRACT_PLAN_PATH: Path = ETL_LOCAL_DIR / "extract_plan.json"
CHECKPOINT_P3_PATH: Path = ETL_LOCAL_DIR / "checkpoint_report_p3.md"
RUN_LOG_PATH: Path = ETL_LOCAL_DIR / "run.log"

# Env_Secret_File (chỉ đọc giá trị trong bộ nhớ; không in, không ghi). Chỉ dùng khi Env_Guard đạt.
ENV_PATH: Path = ENV_RESOLUTION.secret_file or (REPO_ROOT / environment.LEGACY_ENV_FILE)

# Đầu vào Phase 1 (chỉ đọc; Env_Local_Root ``discovery_output``)
DISCOVERY_OUTPUT_DIR: Path = _ROOTS.discovery_output
SNAPSHOT_PATH: Path = DISCOVERY_OUTPUT_DIR / "ccp_snapshot.json"
ANALYSIS_PATH: Path = DISCOVERY_OUTPUT_DIR / "analysis.json"
CONFIRMED_MEANINGS_PATH: Path = DISCOVERY_OUTPUT_DIR / "confirmed_meanings.json"

# Đầu vào Phase 2 (chỉ đọc) và Persistent_DWH_Dir (Env_Local_Root ``warehouse_local``)
WAREHOUSE_LOCAL_DIR: Path = _ROOTS.warehouse_local
SOURCE_MAPPING_PATH: Path = WAREHOUSE_LOCAL_DIR / "source_mapping.json"
PERSISTENT_DWH_DIR: Path = _ROOTS.persistent_dwh
