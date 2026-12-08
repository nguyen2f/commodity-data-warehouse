"""Đường dẫn của Git_Repo và Local_Work_Dir.

Mọi đường dẫn tính từ vị trí của file này (``warehouse/dwh_warehouse/paths.py``). Committable inputs
(``MIGRATIONS_DIR``, ``MANIFEST_PATH``, ``COMPOSE_PATH``) cố định. Local_Work_Dir, đầu vào Phase 1,
Design_Doc và ``ENV_PATH`` lấy từ Env_Resolver dùng chung (``discovery/dwh_discovery/environment.py``,
dwh-env-config D-EC-1/D-EC-3): ``dev`` = Legacy_Layout (đường dẫn cũ), ``stg``/``uat`` = thư mục anh
em có hậu tố ``.<tên>``. ``resolve_layout`` không bao giờ raise; kết quả (gồm mã lỗi nếu có) lưu ở
``ENV_RESOLUTION`` để Env_Guard đọc lại. Module này không raise lúc import.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from types import ModuleType

__all__ = [
    "CHECKPOINT_REPORT_PATH",
    "COMPOSE_PATH",
    "CONFIRMED_MEANINGS_PATH",
    "DESIGN_DOC_PATH",
    "DISCOVERY_DIR",
    "DISCOVERY_OUTPUT_DIR",
    "DOCS_DIR",
    "ENV_PATH",
    "ENV_RESOLUTION",
    "LOCAL_PG_ROOT",
    "LOCAL_WORK_DIR",
    "MANIFEST_PATH",
    "MIGRATIONS_DIR",
    "PERSISTENT_DWH_DIR",
    "REPO_ROOT",
    "RUN_LOG_PATH",
    "SNAPSHOT_PATH",
    "SOURCE_MAPPING_PATH",
    "VERIFICATION_REPORT_PATH",
    "WAREHOUSE_DIR",
    "environment",
]

# warehouse/dwh_warehouse/paths.py -> parents[0] = dwh_warehouse, [1] = warehouse, [2] = Git_Repo
REPO_ROOT: Path = Path(__file__).resolve().parents[2]
DISCOVERY_DIR: Path = REPO_ROOT / "discovery"


def _load_environment() -> ModuleType:
    """Import ``dwh_discovery.environment`` (PA-EC-09): không sinh bytecode, append ``discovery``."""
    sys.dont_write_bytecode = True
    entry = str(DISCOVERY_DIR)
    if entry not in sys.path and str(DISCOVERY_DIR.resolve()) not in sys.path:
        sys.path.append(entry)
    return importlib.import_module("dwh_discovery.environment")


environment: ModuleType = _load_environment()

# Env_Resolution của Git_Repo (không bao giờ raise; lỗi → Unresolved_Layout + ``error``).
ENV_RESOLUTION = environment.resolve_layout(REPO_ROOT)
_ROOTS = ENV_RESOLUTION.roots

# Phase2_Committable_File
WAREHOUSE_DIR: Path = REPO_ROOT / "warehouse"
MIGRATIONS_DIR: Path = WAREHOUSE_DIR / "migrations"
MANIFEST_PATH: Path = WAREHOUSE_DIR / "schema_manifest.json"
COMPOSE_PATH: Path = REPO_ROOT / "docker-compose.yml"

# Local_Work_Dir = Warehouse_Local_Root của Active_Environment (DEV: ``warehouse/local``)
LOCAL_WORK_DIR: Path = _ROOTS.warehouse_local
LOCAL_PG_ROOT: Path = LOCAL_WORK_DIR / "pg"
PERSISTENT_DWH_DIR: Path = _ROOTS.persistent_dwh
SOURCE_MAPPING_PATH: Path = LOCAL_WORK_DIR / "source_mapping.json"
VERIFICATION_REPORT_PATH: Path = LOCAL_WORK_DIR / "verification_report.json"
CHECKPOINT_REPORT_PATH: Path = LOCAL_WORK_DIR / "checkpoint_report_p2.md"
RUN_LOG_PATH: Path = LOCAL_WORK_DIR / "run.log"

# Đầu vào Phase 1 (chỉ đọc; DEV: ``discovery/output``)
DISCOVERY_OUTPUT_DIR: Path = _ROOTS.discovery_output
SNAPSHOT_PATH: Path = DISCOVERY_OUTPUT_DIR / "ccp_snapshot.json"
CONFIRMED_MEANINGS_PATH: Path = DISCOVERY_OUTPUT_DIR / "confirmed_meanings.json"

# Design_Doc (Local_Only_Artifact theo mẫu docs/*.md; DEV: ``docs``)
DOCS_DIR: Path = _ROOTS.docs
DESIGN_DOC_PATH: Path = DOCS_DIR / "DATA_WAREHOUSE_DESIGN.md"

# Env_Secret_File đã chọn (chỉ dùng khi Env_Guard đạt); DEV không có file nào → ``.env``.
ENV_PATH: Path = ENV_RESOLUTION.secret_file or (REPO_ROOT / ".env")
