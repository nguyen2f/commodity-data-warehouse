"""Đường dẫn cố định của Git_Repo và Local_Work_Dir.

Mọi đường dẫn tính từ vị trí của file này (``warehouse/dwh_warehouse/paths.py``), không đọc biến
môi trường hay tham số dòng lệnh, nên Warehouse_Tool luôn làm việc trên đúng Git_Repo chứa nó.
"""

from __future__ import annotations

from pathlib import Path

__all__ = [
    "CHECKPOINT_REPORT_PATH",
    "COMPOSE_PATH",
    "CONFIRMED_MEANINGS_PATH",
    "DESIGN_DOC_PATH",
    "DISCOVERY_DIR",
    "DISCOVERY_OUTPUT_DIR",
    "DOCS_DIR",
    "LOCAL_PG_ROOT",
    "LOCAL_WORK_DIR",
    "MANIFEST_PATH",
    "MIGRATIONS_DIR",
    "REPO_ROOT",
    "RUN_LOG_PATH",
    "SNAPSHOT_PATH",
    "SOURCE_MAPPING_PATH",
    "VERIFICATION_REPORT_PATH",
    "WAREHOUSE_DIR",
]

# warehouse/dwh_warehouse/paths.py -> parents[0] = dwh_warehouse, [1] = warehouse, [2] = Git_Repo
REPO_ROOT: Path = Path(__file__).resolve().parents[2]

# Phase2_Committable_File
WAREHOUSE_DIR: Path = REPO_ROOT / "warehouse"
MIGRATIONS_DIR: Path = WAREHOUSE_DIR / "migrations"
MANIFEST_PATH: Path = WAREHOUSE_DIR / "schema_manifest.json"
COMPOSE_PATH: Path = REPO_ROOT / "docker-compose.yml"

# Local_Work_Dir (bị .gitignore bỏ qua sau bước append ``warehouse/local/``)
LOCAL_WORK_DIR: Path = WAREHOUSE_DIR / "local"
LOCAL_PG_ROOT: Path = LOCAL_WORK_DIR / "pg"
SOURCE_MAPPING_PATH: Path = LOCAL_WORK_DIR / "source_mapping.json"
VERIFICATION_REPORT_PATH: Path = LOCAL_WORK_DIR / "verification_report.json"
CHECKPOINT_REPORT_PATH: Path = LOCAL_WORK_DIR / "checkpoint_report_p2.md"
RUN_LOG_PATH: Path = LOCAL_WORK_DIR / "run.log"

# Đầu vào Phase 1 (chỉ đọc)
DISCOVERY_DIR: Path = REPO_ROOT / "discovery"
DISCOVERY_OUTPUT_DIR: Path = DISCOVERY_DIR / "output"
SNAPSHOT_PATH: Path = DISCOVERY_OUTPUT_DIR / "ccp_snapshot.json"
CONFIRMED_MEANINGS_PATH: Path = DISCOVERY_OUTPUT_DIR / "confirmed_meanings.json"

# Design_Doc (Local_Only_Artifact theo mẫu docs/*.md)
DOCS_DIR: Path = REPO_ROOT / "docs"
DESIGN_DOC_PATH: Path = DOCS_DIR / "DATA_WAREHOUSE_DESIGN.md"
