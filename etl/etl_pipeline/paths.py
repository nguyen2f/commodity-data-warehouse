"""Đường dẫn cố định của Git_Repo, Local_Work_Dir Phase 3 và đầu vào Phase 1/Phase 2.

Mọi đường dẫn tính từ vị trí file này (``etl/etl_pipeline/paths.py``), không đọc biến môi trường
hay tham số dòng lệnh, nên ETL_Tool luôn làm việc trên đúng Git_Repo chứa nó.
"""

from __future__ import annotations

from pathlib import Path

__all__ = [
    "ANALYSIS_PATH",
    "CHECKPOINT_P3_PATH",
    "CONFIRMED_MEANINGS_PATH",
    "DISCOVERY_DIR",
    "DISCOVERY_OUTPUT_DIR",
    "ENV_PATH",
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
]

# etl/etl_pipeline/paths.py -> parents[0] = etl_pipeline, [1] = etl, [2] = Git_Repo
REPO_ROOT: Path = Path(__file__).resolve().parents[2]

# Phase3_Committable_File
ETL_DIR: Path = REPO_ROOT / "etl"
ETL_PACKAGE_DIR: Path = ETL_DIR / "etl_pipeline"
SQL_DIR: Path = ETL_PACKAGE_DIR / "sql"

# Local_Work_Dir Phase 3 (bị .gitignore bỏ qua qua mẫu ``etl/local/``)
ETL_LOCAL_DIR: Path = ETL_DIR / "local"
EXTRACT_PLAN_PATH: Path = ETL_LOCAL_DIR / "extract_plan.json"
CHECKPOINT_P3_PATH: Path = ETL_LOCAL_DIR / "checkpoint_report_p3.md"
RUN_LOG_PATH: Path = ETL_LOCAL_DIR / "run.log"

# Env_File (chỉ đọc giá trị trong bộ nhớ; không in, không ghi)
ENV_PATH: Path = REPO_ROOT / ".env"

# Đầu vào Phase 1 (chỉ đọc)
DISCOVERY_DIR: Path = REPO_ROOT / "discovery"
DISCOVERY_OUTPUT_DIR: Path = DISCOVERY_DIR / "output"
SNAPSHOT_PATH: Path = DISCOVERY_OUTPUT_DIR / "ccp_snapshot.json"
ANALYSIS_PATH: Path = DISCOVERY_OUTPUT_DIR / "analysis.json"
CONFIRMED_MEANINGS_PATH: Path = DISCOVERY_OUTPUT_DIR / "confirmed_meanings.json"

# Đầu vào Phase 2 (chỉ đọc) và Persistent_DWH_Dir (Local_Only_Artifact trong warehouse/local/)
WAREHOUSE_DIR: Path = REPO_ROOT / "warehouse"
WAREHOUSE_LOCAL_DIR: Path = WAREHOUSE_DIR / "local"
MIGRATIONS_DIR: Path = WAREHOUSE_DIR / "migrations"
MANIFEST_PATH: Path = WAREHOUSE_DIR / "schema_manifest.json"
SOURCE_MAPPING_PATH: Path = WAREHOUSE_LOCAL_DIR / "source_mapping.json"
PERSISTENT_DWH_DIR: Path = WAREHOUSE_LOCAL_DIR / "dwh_pg"
