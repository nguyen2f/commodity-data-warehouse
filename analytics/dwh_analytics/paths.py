"""Đường dẫn của Git_Repo, Local_Only_Artifact Phase 4 và đầu vào Phase 1/2/3.

Git_Repo tính từ vị trí file này (``analytics/dwh_analytics/paths.py``). Committable_File giữ đường
dẫn cố định; Local_Only_Artifact, Persistent_DWH_Dir, ``docs`` và Env_File lấy từ Env_Resolver
(``discovery/dwh_discovery/environment.py``, dwh-env-config design mục 4). ``resolve_layout`` không
bao giờ raise: lỗi môi trường cho Unresolved_Layout và mã lỗi trong ``ENV_RESOLUTION`` để Env_Guard
đọc lại. DEV dùng Legacy_Layout nên mọi đường dẫn giữ nguyên như trước.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

__all__ = [
    "ANALYTICS_DIR",
    "ANALYTICS_LOCAL_DIR",
    "ANALYTICS_PACKAGE_DIR",
    "ASSETS_DIR",
    "CHECKPOINT_P4_PATH",
    "CONFIRMED_MEANINGS_PATH",
    "DASHBOARD_DIR",
    "DASHBOARD_PATH",
    "DASHBOARD_REPORT_PATH",
    "DISCOVERY_DIR",
    "DISCOVERY_OUTPUT_DIR",
    "DOCS_DIR",
    "ENV_PATH",
    "ENV_RESOLUTION",
    "ETL_DIR",
    "KPI_RESULTS_PATH",
    "LOCAL_GUIDE_PATH",
    "MANIFEST_PATH",
    "MART_APPLY_PATH",
    "MIGRATIONS_DIR",
    "MOCKUP_DIR",
    "MOCKUP_PATH",
    "OPS_SOURCE_RECON_PATH",
    "PERSISTENT_DWH_DIR",
    "POWERBI_DIR",
    "RECONCILIATION_PATH",
    "REPO_ROOT",
    "RUN_LOG_PATH",
    "SNAPSHOT_PATH",
    "SOURCE_MAPPING_PATH",
    "VIEW_MANIFEST_PATH",
    "VIEW_MIGRATION_NAME",
    "VIEW_MIGRATION_PATH",
    "WAREHOUSE_DIR",
    "WAREHOUSE_LOCAL_DIR",
]

# analytics/dwh_analytics/paths.py -> parents[0] = dwh_analytics, [1] = analytics, [2] = Git_Repo
REPO_ROOT: Path = Path(__file__).resolve().parents[2]


def _load_environment() -> ModuleType:
    """Import ``dwh_discovery.environment`` không sinh bytecode (PA-EC-09).

    Đặt ``sys.dont_write_bytecode = True`` trước, append ``<repo>/discovery`` vào **cuối**
    ``sys.path`` (không che module đã có), rồi trả lại giá trị cũ của ``dont_write_bytecode``.
    """
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        entry = str((REPO_ROOT / "discovery").resolve())
        if entry not in sys.path:
            sys.path.append(entry)
        return importlib.import_module("dwh_discovery.environment")
    finally:
        sys.dont_write_bytecode = previous


environment = _load_environment()
_RES: Any = environment.resolve_layout(REPO_ROOT)
_ROOTS: Any = _RES.roots
# Env_Resolution lúc import (mã lỗi ``ENV_*`` khi không xác định được môi trường).
ENV_RESOLUTION: Any = _RES

# Phase4_Committable_File
ANALYTICS_DIR: Path = REPO_ROOT / "analytics"
ANALYTICS_PACKAGE_DIR: Path = ANALYTICS_DIR / "dwh_analytics"
VIEW_MANIFEST_PATH: Path = ANALYTICS_DIR / "view_manifest.json"
POWERBI_DIR: Path = ANALYTICS_DIR / "powerbi"

# Local_Only_Artifact Phase 4 (Env_Local_Root ``analytics_local``; DEV = ``analytics/local/``)
ANALYTICS_LOCAL_DIR: Path = _ROOTS.analytics_local
MOCKUP_DIR: Path = ANALYTICS_LOCAL_DIR / "mockup"
MOCKUP_PATH: Path = MOCKUP_DIR / "index.html"
KPI_RESULTS_PATH: Path = ANALYTICS_LOCAL_DIR / "kpi_results.json"
RECONCILIATION_PATH: Path = ANALYTICS_LOCAL_DIR / "reconciliation.json"
MART_APPLY_PATH: Path = ANALYTICS_LOCAL_DIR / "mart_apply.json"
CHECKPOINT_P4_PATH: Path = ANALYTICS_LOCAL_DIR / "checkpoint_report_p4.md"
RUN_LOG_PATH: Path = ANALYTICS_LOCAL_DIR / "run.log"

# Dashboard HTML cục bộ (dwh-html-dashboard): Dashboard_HTML và Dashboard_Report là Local_Only_Artifact
DASHBOARD_DIR: Path = ANALYTICS_LOCAL_DIR / "dashboard"
DASHBOARD_PATH: Path = DASHBOARD_DIR / "index.html"
DASHBOARD_REPORT_PATH: Path = ANALYTICS_LOCAL_DIR / "dashboard_checkpoint.md"
# Tài sản JS/CSS nhúng nội tuyến (Committable)
ASSETS_DIR: Path = ANALYTICS_PACKAGE_DIR / "assets"

# Local_Power_BI_Guide (Env_Local_Root ``docs``; DEV = ``docs/``, bị .gitignore bỏ qua qua ``docs/*.md``)
DOCS_DIR: Path = _ROOTS.docs
LOCAL_GUIDE_PATH: Path = DOCS_DIR / "POWER_BI_GUIDE.md"

# Env_Secret_File (chỉ đọc trong bộ nhớ; không in, không ghi; chỉ dùng khi Env_Guard đạt)
ENV_PATH: Path = _RES.secret_file or (REPO_ROOT / ".env")

# Đầu vào Phase 1 (chỉ đọc; Env_Local_Root ``discovery_output``)
DISCOVERY_DIR: Path = REPO_ROOT / "discovery"
DISCOVERY_OUTPUT_DIR: Path = _ROOTS.discovery_output
SNAPSHOT_PATH: Path = DISCOVERY_OUTPUT_DIR / "ccp_snapshot.json"
CONFIRMED_MEANINGS_PATH: Path = DISCOVERY_OUTPUT_DIR / "confirmed_meanings.json"

# Đầu vào Phase 2 (chỉ đọc, trừ View_Migration là file Phase 4) và Persistent_DWH
WAREHOUSE_DIR: Path = REPO_ROOT / "warehouse"
WAREHOUSE_LOCAL_DIR: Path = _ROOTS.warehouse_local
MIGRATIONS_DIR: Path = WAREHOUSE_DIR / "migrations"
VIEW_MIGRATION_NAME: str = "007_create_analytics_views.sql"
VIEW_MIGRATION_PATH: Path = MIGRATIONS_DIR / VIEW_MIGRATION_NAME
MANIFEST_PATH: Path = WAREHOUSE_DIR / "schema_manifest.json"
SOURCE_MAPPING_PATH: Path = WAREHOUSE_LOCAL_DIR / "source_mapping.json"
PERSISTENT_DWH_DIR: Path = _ROOTS.persistent_dwh

# Phase 3 (chỉ import)
ETL_DIR: Path = REPO_ROOT / "etl"

# Source_Reconciliation_File của Phase 5 (chỉ đọc, tùy chọn; không import dwh_ops - PA-HD-10, D14)
OPS_SOURCE_RECON_PATH: Path = _ROOTS.ops_local / "source_reconciliation.json"
