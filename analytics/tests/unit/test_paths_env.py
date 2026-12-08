"""``dwh_analytics.paths`` lấy Env_Local_Root từ Env_Resolver (dwh-env-config Req 4.4, 4.6, 13.1)."""

from __future__ import annotations

import pytest

from dwh_analytics import paths

REPO = paths.REPO_ROOT


def test_local_paths_follow_env_resolution() -> None:
    res = paths.ENV_RESOLUTION
    roots = paths.environment.roots_for(res.environment, REPO)
    assert roots == res.roots
    assert paths.ANALYTICS_LOCAL_DIR == roots.analytics_local
    assert paths.DISCOVERY_OUTPUT_DIR == roots.discovery_output
    assert paths.WAREHOUSE_LOCAL_DIR == roots.warehouse_local
    assert paths.PERSISTENT_DWH_DIR == roots.persistent_dwh
    assert paths.DOCS_DIR == roots.docs
    assert paths.OPS_SOURCE_RECON_PATH == roots.ops_local / "source_reconciliation.json"
    assert paths.DASHBOARD_PATH == roots.analytics_local / "dashboard" / "index.html"


def test_committable_paths_unchanged() -> None:
    assert paths.VIEW_MANIFEST_PATH == REPO / "analytics" / "view_manifest.json"
    assert paths.MIGRATIONS_DIR == REPO / "warehouse" / "migrations"
    assert paths.MANIFEST_PATH == REPO / "warehouse" / "schema_manifest.json"
    assert paths.ASSETS_DIR == REPO / "analytics" / "dwh_analytics" / "assets"


def test_dev_uses_legacy_layout() -> None:
    if paths.ENV_RESOLUTION.environment != "dev":
        pytest.skip("nhánh hiện tại không ánh xạ dev")
    assert paths.ANALYTICS_LOCAL_DIR == REPO / "analytics" / "local"
    assert paths.DASHBOARD_PATH == REPO / "analytics" / "local" / "dashboard" / "index.html"
    assert paths.DISCOVERY_OUTPUT_DIR == REPO / "discovery" / "output"
    assert paths.SNAPSHOT_PATH == REPO / "discovery" / "output" / "ccp_snapshot.json"
    assert paths.PERSISTENT_DWH_DIR == REPO / "warehouse" / "local" / "dwh_pg"
    assert paths.SOURCE_MAPPING_PATH == REPO / "warehouse" / "local" / "source_mapping.json"
    assert paths.DOCS_DIR == REPO / "docs"
    assert paths.OPS_SOURCE_RECON_PATH == REPO / "ops" / "local" / "source_reconciliation.json"
    assert paths.ENV_PATH in {REPO / ".env", REPO / ".env.dev"}  # chỉ so đường dẫn, không đọc file
