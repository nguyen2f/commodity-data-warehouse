"""``dwh_ops.paths`` lấy Env_Local_Root từ Env_Resolver (dwh-env-config Req 4.4, 4.6, 13.1)."""

from __future__ import annotations

import pytest

from dwh_ops import paths

REPO = paths.REPO_ROOT


def test_local_paths_follow_env_resolution() -> None:
    res = paths.ENV_RESOLUTION
    roots = paths.environment.roots_for(res.environment, REPO)
    assert roots == res.roots
    assert paths.OPS_LOCAL_DIR == roots.ops_local
    assert paths.LOCK_PATH.parent == roots.ops_local
    assert paths.SCHEDULER_XML_PATH.parent.parent == roots.ops_local
    assert paths.ANALYTICS_LOCAL_DIR == roots.analytics_local
    assert paths.PHASE4_RECONCILIATION_PATH == roots.analytics_local / "reconciliation.json"
    assert paths.DISCOVERY_OUTPUT_DIR == roots.discovery_output
    assert paths.WAREHOUSE_LOCAL_DIR == roots.warehouse_local
    assert paths.PERSISTENT_DWH_DIR == roots.persistent_dwh
    assert paths.DOCS_DIR == roots.docs


def test_committable_paths_unchanged() -> None:
    ops = REPO / "ops"
    assert paths.JOBS_DIR == ops / "jobs"
    assert paths.JOB_PATH("daily_chain") == ops / "jobs" / "daily_chain.json"
    assert paths.HEALTH_THRESHOLDS_PATH == ops / "health_thresholds.json"
    assert paths.RECON_MANIFEST_PATH == ops / "recon_manifest.json"
    assert paths.OPERATION_GUIDE_PATH == ops / "README.md"
    assert paths.PROMOTION_CHECKLIST_PATH == ops / "PROMOTION_CHECKLIST.md"
    assert paths.README_PATH == REPO / "README.md"
    assert paths.GITIGNORE_PATH == REPO / ".gitignore"
    assert paths.VIEW_MANIFEST_PATH == REPO / "analytics" / "view_manifest.json"


def test_dev_uses_legacy_layout() -> None:
    if paths.ENV_RESOLUTION.environment != "dev":
        pytest.skip("nhánh hiện tại không ánh xạ dev")
    assert paths.OPS_LOCAL_DIR == REPO / "ops" / "local"
    assert paths.HISTORY_PATH == REPO / "ops" / "local" / "run_history.jsonl"
    assert paths.ANALYTICS_LOCAL_DIR == REPO / "analytics" / "local"
    assert paths.DISCOVERY_OUTPUT_DIR == REPO / "discovery" / "output"
    assert paths.PERSISTENT_DWH_DIR == REPO / "warehouse" / "local" / "dwh_pg"
    assert paths.DOCS_DIR == REPO / "docs"
    assert paths.ENV_PATH in {REPO / ".env", REPO / ".env.dev"}  # chỉ so đường dẫn, không đọc file
