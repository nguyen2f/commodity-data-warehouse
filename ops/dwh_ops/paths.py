"""Đường dẫn của Git_Repo, file Phase 5 và đầu vào Phase 1–4 (design mục 1).

Git_Repo tính từ vị trí file này (``ops/dwh_ops/paths.py``). Committable_File giữ đường dẫn cố định;
Local_Only_Artifact, Persistent_DWH_Dir, ``docs`` và Env_File lấy từ Env_Resolver
(``discovery/dwh_discovery/environment.py``, dwh-env-config design mục 4). ``resolve_layout`` không
bao giờ raise: lỗi môi trường cho Unresolved_Layout và mã lỗi trong ``ENV_RESOLUTION`` để Env_Guard
đọc lại. DEV dùng Legacy_Layout nên mọi đường dẫn giữ nguyên như trước. File này không chứa đường
dẫn tuyệt đối của máy.
"""

from __future__ import annotations

import importlib
import re
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

__all__ = [
    "ANALYSIS_PATH",
    "ANALYTICS_DIR",
    "ANALYTICS_LOCAL_DIR",
    "CHECKPOINT_P5_PATH",
    "DISCOVERY_DIR",
    "DISCOVERY_OUTPUT_DIR",
    "DOCS_DIR",
    "ENV_PATH",
    "ENV_RESOLUTION",
    "ETL_DIR",
    "GITIGNORE_PATH",
    "HEALTH_PATH",
    "HEALTH_THRESHOLDS_PATH",
    "HISTORY_PATH",
    "JOBS_DIR",
    "JOB_PATH",
    "LOCAL_GUIDE_PATH",
    "LOCK_PATH",
    "MANIFEST_PATH",
    "MIGRATIONS_DIR",
    "OPERATION_GUIDE_PATH",
    "OPS_DIR",
    "OPS_LOCAL_DIR",
    "OPS_PACKAGE_DIR",
    "OPS_REPORT_PATH",
    "PERSISTENT_DWH_DIR",
    "PHASE4_RECONCILIATION_PATH",
    "PROMOTION_CHECKLIST_PATH",
    "PROMOTION_CHECK_PATH",
    "README_PATH",
    "RECON_MANIFEST_PATH",
    "REGISTER_SCRIPT_NAME",
    "REGISTER_SCRIPT_PATH",
    "REPO_ROOT",
    "RUNS_DIR",
    "RUN_LOG_PATH",
    "SCHEDULER_DIR",
    "SCHEDULER_XML_NAME",
    "SCHEDULER_XML_PATH",
    "SNAPSHOT_PATH",
    "SOURCE_MAPPING_PATH",
    "SOURCE_RECON_PATH",
    "SQL_DIR",
    "TESTS_LOG_DIR",
    "TEST_RESULTS_PATH",
    "VIEW_MANIFEST_PATH",
    "WAREHOUSE_DIR",
    "WAREHOUSE_LOCAL_DIR",
]

# ops/dwh_ops/paths.py -> parents[0] = dwh_ops, [1] = ops, [2] = Git_Repo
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

# Phase5_Committable_File
OPS_DIR: Path = REPO_ROOT / "ops"
OPS_PACKAGE_DIR: Path = OPS_DIR / "dwh_ops"
SQL_DIR: Path = OPS_PACKAGE_DIR / "sql"
JOBS_DIR: Path = OPS_DIR / "jobs"
HEALTH_THRESHOLDS_PATH: Path = OPS_DIR / "health_thresholds.json"
RECON_MANIFEST_PATH: Path = OPS_DIR / "recon_manifest.json"
OPERATION_GUIDE_PATH: Path = OPS_DIR / "README.md"
PROMOTION_CHECKLIST_PATH: Path = OPS_DIR / "PROMOTION_CHECKLIST.md"

# Committable_File ngoài ops/ (chỉ append)
README_PATH: Path = REPO_ROOT / "README.md"
GITIGNORE_PATH: Path = REPO_ROOT / ".gitignore"

# Local_Only_Artifact Phase 5 (Env_Local_Root ``ops_local``; DEV = ``ops/local/``)
OPS_LOCAL_DIR: Path = _ROOTS.ops_local
LOCK_PATH: Path = OPS_LOCAL_DIR / "chain.lock"
HISTORY_PATH: Path = OPS_LOCAL_DIR / "run_history.jsonl"
RUNS_DIR: Path = OPS_LOCAL_DIR / "runs"
OPS_REPORT_PATH: Path = OPS_LOCAL_DIR / "ops_report.md"
RUN_LOG_PATH: Path = OPS_LOCAL_DIR / "run.log"
SOURCE_RECON_PATH: Path = OPS_LOCAL_DIR / "source_reconciliation.json"
HEALTH_PATH: Path = OPS_LOCAL_DIR / "health.json"
TEST_RESULTS_PATH: Path = OPS_LOCAL_DIR / "test_results.json"
TESTS_LOG_DIR: Path = OPS_LOCAL_DIR / "tests"
PROMOTION_CHECK_PATH: Path = OPS_LOCAL_DIR / "promotion_check.json"
CHECKPOINT_P5_PATH: Path = OPS_LOCAL_DIR / "checkpoint_report_p5.md"
SCHEDULER_DIR: Path = OPS_LOCAL_DIR / "scheduler"
SCHEDULER_XML_NAME: str = "dwh_daily_chain.xml"
REGISTER_SCRIPT_NAME: str = "register_task.ps1"
SCHEDULER_XML_PATH: Path = SCHEDULER_DIR / SCHEDULER_XML_NAME
REGISTER_SCRIPT_PATH: Path = SCHEDULER_DIR / REGISTER_SCRIPT_NAME

# Local_Operation_Guide (Env_Local_Root ``docs``; DEV = ``docs/``, bị .gitignore bỏ qua qua ``docs/*.md``)
DOCS_DIR: Path = _ROOTS.docs
LOCAL_GUIDE_PATH: Path = DOCS_DIR / "OPERATION_GUIDE.md"

# Env_Secret_File (chỉ đọc trong bộ nhớ; không in, không ghi; chỉ dùng khi Env_Guard đạt)
ENV_PATH: Path = _RES.secret_file or (REPO_ROOT / ".env")

# Đầu vào Phase 1 (chỉ đọc; Env_Local_Root ``discovery_output``)
DISCOVERY_DIR: Path = REPO_ROOT / "discovery"
DISCOVERY_OUTPUT_DIR: Path = _ROOTS.discovery_output
SNAPSHOT_PATH: Path = DISCOVERY_OUTPUT_DIR / "ccp_snapshot.json"
ANALYSIS_PATH: Path = DISCOVERY_OUTPUT_DIR / "analysis.json"

# Đầu vào Phase 2 (chỉ đọc) và Persistent_DWH
WAREHOUSE_DIR: Path = REPO_ROOT / "warehouse"
WAREHOUSE_LOCAL_DIR: Path = _ROOTS.warehouse_local
MIGRATIONS_DIR: Path = WAREHOUSE_DIR / "migrations"
MANIFEST_PATH: Path = WAREHOUSE_DIR / "schema_manifest.json"
SOURCE_MAPPING_PATH: Path = WAREHOUSE_LOCAL_DIR / "source_mapping.json"
PERSISTENT_DWH_DIR: Path = _ROOTS.persistent_dwh

# Phase 3 (chỉ import / chạy bằng subprocess)
ETL_DIR: Path = REPO_ROOT / "etl"

# Phase 4 (chỉ import / chạy bằng subprocess)
ANALYTICS_DIR: Path = REPO_ROOT / "analytics"
ANALYTICS_LOCAL_DIR: Path = _ROOTS.analytics_local
VIEW_MANIFEST_PATH: Path = ANALYTICS_DIR / "view_manifest.json"
PHASE4_RECONCILIATION_PATH: Path = ANALYTICS_LOCAL_DIR / "reconciliation.json"

_JOB_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


def JOB_PATH(name: str) -> Path:  # noqa: N802 - tên hằng theo design mục 1
    """Đường dẫn Job_Definition ``ops/jobs/<name>.json``.

    ``name`` chỉ gồm chữ thường, chữ số, ``_`` và ``-`` (không cho thoát khỏi ``ops/jobs/``);
    ngược lại raise ``ValueError``.
    """
    if not isinstance(name, str) or _JOB_NAME_RE.fullmatch(name) is None:
        raise ValueError("JOB_NAME_INVALID")
    return JOBS_DIR / f"{name}.json"
