"""Unit test cho các hàm thuần của ``dwh_discovery.environment`` (dwh-env-config, task 1.9).

Phạm vi: Environment_Map_File thật hợp lệ, ràng buộc import (chỉ thư viện chuẩn, không
import module khác của ``dwh_discovery``) và ví dụ cố định cho ``validate_map``,
``parse_head``, ``select_secret``, ``same_source_as_dev``, ``roots_for``.
Hàm I/O (``read_head``, ``resolve_layout``, ``run_guard``...) thuộc ``test_env_guard.py``.
Host trong test là tên giả, không phải địa chỉ thật.
"""

from __future__ import annotations

import ast
import copy
import json
import sys
from pathlib import Path

import pytest

from dwh_discovery import environment as env_mod
from dwh_discovery.environment import (
    ENV_BRANCH_DETACHED,
    ENV_HEAD_INVALID,
    ENV_MAP_INVALID,
    ENV_PROD_UNSUPPORTED,
    ENV_SECRET_FILE_MISSING,
    HEAD_BRANCH,
    HEAD_DETACHED,
    HEAD_INVALID,
    LEGACY_LAYOUT,
    MapError,
    ResolveError,
    SourceEndpoint,
    parse_head,
    roots_for,
    same_source_as_dev,
    select_secret,
    validate_map,
)

MODULE_PATH = Path(env_mod.__file__).resolve()
GIT_REPO = MODULE_PATH.parents[2]
REAL_MAP_PATH = GIT_REPO / "config" / "environments.json"
REPO = Path("repo")

BASE_MAP = {
    "format": "dwh-environments",
    "version": 1,
    "branches": [
        {"pattern": "dev", "environment": "dev"},
        {"pattern": "stg", "environment": "stg"},
        {"pattern": "uat", "environment": "uat"},
        {"pattern": "feature/*", "environment": "dev"},
    ],
    "environments": {
        "dev": {"lookback_days": 7},
        "stg": {"lookback_days": 7},
        "uat": {"lookback_days": 7},
    },
}


def _map(**changes):
    doc = copy.deepcopy(BASE_MAP)
    doc.update(changes)
    return doc


# --------------------------------------------------------------------------- map thật


def test_real_environment_map_validates():
    doc = json.loads(REAL_MAP_PATH.read_text(encoding="utf-8"))
    m = validate_map(doc)
    assert set(m.lookback_days) == {"dev", "stg", "uat"}
    exact = {r.pattern: r.environment for r in m.branches if not r.is_prefix}
    assert exact["stg"] == "stg"
    assert exact["uat"] == "uat"
    assert all(r.environment == "dev" for r in m.branches if r.is_prefix)


# --------------------------------------------------------------------------- import


def _imported_modules() -> list[tuple[str, int]]:
    """(tên module, level) của mọi import trong environment.py."""
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
    found: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend((alias.name, 0) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            found.append((node.module or "", node.level))
    return found


def test_imports_only_stdlib():
    for name, level in _imported_modules():
        assert level == 0, f"relative import: {name}"
        top = name.split(".")[0]
        assert top == "__future__" or top in sys.stdlib_module_names, name


def test_does_not_import_other_dwh_discovery_modules():
    for name, level in _imported_modules():
        assert level == 0
        assert not name.startswith("dwh_discovery"), name


# --------------------------------------------------------------------------- validate_map


def test_validate_map_base_ok():
    m = validate_map(BASE_MAP)
    assert m.lookback_days["dev"] == 7


def test_prod_environment_key_unsupported():
    doc = copy.deepcopy(BASE_MAP)
    doc["environments"]["prod"] = {"lookback_days": 7}
    with pytest.raises(MapError) as exc:
        validate_map(doc)
    assert exc.value.code == ENV_PROD_UNSUPPORTED


def test_prod_branch_rule_unsupported():
    doc = copy.deepcopy(BASE_MAP)
    doc["branches"].append({"pattern": "main", "environment": "prod"})
    with pytest.raises(MapError) as exc:
        validate_map(doc)
    assert exc.value.code == ENV_PROD_UNSUPPORTED


@pytest.mark.parametrize(
    "doc",
    [
        _map(format="other"),
        _map(version=2),
        _map(extra=1),
        _map(branches=BASE_MAP["branches"] + [{"pattern": "rel/*", "environment": "stg"}]),
        _map(branches=BASE_MAP["branches"] + [{"pattern": "stg-2", "environment": "stg"}]),
        _map(environments={**BASE_MAP["environments"], "dev": {"lookback_days": 91}}),
    ],
    ids=["format", "version", "unknown_key", "prefix_non_dev", "two_exact_stg", "lookback"],
)
def test_invalid_maps(doc):
    with pytest.raises(MapError) as exc:
        validate_map(doc)
    assert exc.value.code == ENV_MAP_INVALID


# --------------------------------------------------------------------------- parse_head


def test_head_branch():
    res = parse_head("ref: refs/heads/feature/x\n")
    assert (res.kind, res.branch, res.error) == (HEAD_BRANCH, "feature/x", None)


def test_head_commit_id_is_detached():
    res = parse_head("0123456789abcdef0123456789abcdef01234567\n")
    assert res.kind == HEAD_DETACHED
    assert res.error == ENV_BRANCH_DETACHED


@pytest.mark.parametrize(
    "text", ["garbage", "", "ref: refs/heads/", "ref: refs/heads/a b\n", "0123abc\n"]
)
def test_head_garbage_is_invalid(text):
    res = parse_head(text)
    assert res.kind == HEAD_INVALID
    assert res.error == ENV_HEAD_INVALID


# --------------------------------------------------------------------------- select_secret


def test_select_secret_stg_missing():
    choice = select_secret("stg", lambda p: p.name == ".env", REPO)
    assert choice.path is None
    assert choice.error == ENV_SECRET_FILE_MISSING
    assert choice.expected_name == ".env.stg"


def test_select_secret_stg_present():
    choice = select_secret("stg", lambda p: p.name == ".env.stg", REPO)
    assert choice.path == REPO / ".env.stg"
    assert choice.error is None


def test_select_secret_dev_falls_back_to_legacy():
    choice = select_secret("dev", lambda p: p.name == ".env", REPO)
    assert choice.path == REPO / ".env"
    assert choice.error is None


def test_select_secret_dev_none_without_error():
    choice = select_secret("dev", lambda p: False, REPO)
    assert choice.path is None
    assert choice.error is None


# --------------------------------------------------------------------------- same_source_as_dev


def test_same_source_true_when_tuple_matches():
    dev = SourceEndpoint("db-a.example", "5432", "ccp")
    sel = SourceEndpoint("DB-A.example ", 5432, "ccp")
    assert same_source_as_dev(sel, dev) is True


@pytest.mark.parametrize(
    "sel",
    [
        SourceEndpoint("db-b.example", "5432", "ccp"),
        SourceEndpoint("db-a.example", "5433", "ccp"),
        SourceEndpoint("db-a.example", "5432", "ccp_stg"),
    ],
)
def test_same_source_false_when_any_part_differs(sel):
    dev = SourceEndpoint("db-a.example", "5432", "ccp")
    assert same_source_as_dev(sel, dev) is False


def test_same_source_false_without_dev():
    assert same_source_as_dev(SourceEndpoint("db-a.example", "5432", "ccp"), None) is False


def test_source_endpoint_repr_hides_host():
    assert "db-a.example" not in repr(SourceEndpoint("db-a.example", "5432", "ccp"))


# --------------------------------------------------------------------------- roots_for


def test_roots_for_dev_is_legacy_layout():
    roots = roots_for("dev", REPO)
    for name, parts in LEGACY_LAYOUT.items():
        assert getattr(roots, name) == REPO.joinpath(*parts)
    assert roots.persistent_dwh == REPO / "warehouse" / "local" / "dwh_pg"


def test_roots_for_stg_has_suffix():
    roots = roots_for("stg", REPO)
    assert roots.discovery_output == REPO / "discovery" / "output.stg"
    assert roots.warehouse_local == REPO / "warehouse" / "local.stg"
    assert roots.docs == REPO / "docs.stg"
    assert all(path.name.endswith(".stg") for _, path in roots.items())


def test_roots_for_none_is_unresolved():
    roots = roots_for(None, REPO)
    assert all(path.name.endswith(".unresolved") for _, path in roots.items())
    assert roots.etl_local == REPO / "etl" / "local.unresolved"


def test_roots_for_prod_refused():
    with pytest.raises(ResolveError) as exc:
        roots_for("prod", REPO)
    assert exc.value.code == ENV_PROD_UNSUPPORTED
