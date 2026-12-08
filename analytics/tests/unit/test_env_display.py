"""Env_Label trong Dashboard_HTML, Dashboard_Mockup và Checkpoint_Report_P4 (dwh-env-config task 6.4).

Req 9.1, 9.2 (và 7.1–7.3 cho Env_Guard của Analytics_Tool).

Mỗi env (``dev``/``stg``/``uat``) dùng một Git_Repo tạm: ``.git/HEAD`` trỏ nhánh cùng tên,
``config/environments.json`` chép từ Environment_Map_File thật, ``.env.<env>`` giả chỉ có ``ENV_LABEL``.
Env_Resolution lấy bằng ``resolve_layout`` thật, Env_Guard là ``run_guard`` thật (Env_Marker chỉ ghi
trong repo tạm). Không kết nối database, không mở trình duyệt, không chạm Git_Repo thật.
"""

from __future__ import annotations

import dataclasses
import json
import re
import shutil
from pathlib import Path
from typing import Any

import pytest

from dwh_analytics import paths
from dwh_analytics.__main__ import main
from dwh_analytics.dashboard_data import build_dashboard_data
from dwh_analytics.dashboard_html import extract_data_block, load_assets, render_dashboard
from dwh_analytics.mockup import SIDE_LABELS, build_pages
from dwh_analytics.report_p4 import EXIT_OK, build_checkpoint_p4
from tests.property.ui_smoke import classes, find_by_id, node_or_skip, run_smoke, shell_tree, text_of
from tests.unit.test_dashboard_cli import FIXED_NOW, Harness, _kpi_results

env_mod = paths.environment
ENVS = ("dev", "stg", "uat")
TITLE_RE = re.compile(r"<title>(.*?)</title>", re.S)
HDR_ENV_RE = re.compile(r'id="hdr-env"')
DASHBOARD_TITLE = "Dashboard DWH – Commodity Exchange &amp; CCP"
MOCKUP_TITLE = "Dashboard_Mockup – Commodity Exchange &amp; CCP DWH"


def _temp_repo(tmp_path: Path, env: str) -> Path:
    repo = tmp_path / ("repo_" + env)
    (repo / ".git").mkdir(parents=True)
    (repo / ".git" / "HEAD").write_text(f"ref: refs/heads/{env}\n", encoding="utf-8")
    (repo / "config").mkdir()
    shutil.copyfile(paths.REPO_ROOT / "config" / "environments.json", repo / "config" / "environments.json")
    if env != "dev":
        (repo / f".env.{env}").write_text(f"ENV_LABEL={env.upper()}\n", encoding="utf-8")
    return repo


def _resolve(tmp_path: Path, env: str) -> Any:
    res = env_mod.resolve_layout(_temp_repo(tmp_path, env), environ={}, use_cache=False)
    assert res.error is None, res.error
    assert (res.environment, res.label, res.branch) == (env, env.upper(), env)
    return res


def _deps(h: Harness, res: Any) -> Any:
    """``Deps`` của Harness với Env_Resolution của repo tạm và ``run_guard`` thật."""
    return dataclasses.replace(h.deps(), env_resolution=res, env_guard=env_mod.run_guard)


def _hdr_env(html: str) -> dict[str, Any]:
    assert len(HDR_ENV_RE.findall(html)) == 1
    slot = find_by_id(shell_tree(html), "hdr-env")
    assert slot is not None
    return slot


# ---------------------------------------------------------------------------
# Dashboard_HTML (Req 9.1): đúng một hdr-env; Env_Label đến từ khóa environment của Dashboard_Data
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("env", ENVS)
def test_dashboard_data_carries_environment_and_single_badge(tmp_path: Path, env: str) -> None:
    res = _resolve(tmp_path, env)
    data = build_dashboard_data(_kpi_results()[0], SIDE_LABELS, None, None, generated_at=FIXED_NOW,
                                environment=res.environment)
    assert data["environment"] == env
    html = render_dashboard(data, load_assets())
    slot = _hdr_env(html)
    assert "env-badge" in classes(slot) and text_of(slot) == ""  # Shell cố định, JS điền lúc chạy
    assert json.loads(extract_data_block(html))["environment"] == env
    assert TITLE_RE.search(html).group(1) == DASHBOARD_TITLE  # <title> giữ cố định


@pytest.mark.parametrize("environment", [None, ""])
def test_dashboard_data_without_environment_has_no_key(environment: Any) -> None:
    data = build_dashboard_data(_kpi_results()[0], SIDE_LABELS, None, None, generated_at=FIXED_NOW,
                                environment=environment)
    assert "environment" not in data


@pytest.mark.node
def test_dashboard_badge_renders_env_label_at_runtime(tmp_path: Path) -> None:
    node = node_or_skip()
    res = _resolve(tmp_path, "dev")
    data = build_dashboard_data(_kpi_results()[0], SIDE_LABELS, None, None, generated_at=FIXED_NOW,
                                environment=res.environment)
    out = run_smoke(render_dashboard(data, load_assets()), [], node=node)
    assert out["error"] is None, out["error"]
    tree = next(s["tree"] for s in out["snapshots"] if s["action"] == -1)
    slot = find_by_id(tree, "hdr-env")
    assert text_of(slot) == res.label == "DEV"
    assert classes(slot) == ["env-badge", "env-dev"]


@pytest.mark.parametrize("env", ENVS)
def test_dashboard_command_writes_environment_per_env(tmp_path: Path, env: str) -> None:
    res = _resolve(tmp_path, env)
    h = Harness(tmp_path)
    assert main(["dashboard"], deps=_deps(h, res), out=h.out.append) == EXIT_OK
    assert h.out[0] == f"ENVIRONMENT {env.upper()} (branch {env})"
    html = h.html_path.read_text(encoding="utf-8")
    _hdr_env(html)
    assert json.loads(extract_data_block(html))["environment"] == env
    assert (res.roots.analytics_local / env_mod.MARKER_NAME).is_file()  # marker chỉ trong repo tạm


# ---------------------------------------------------------------------------
# Dashboard_Mockup (Req 9.2): <title> và header có Env_Label
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("env", ENVS)
def test_mockup_title_and_header_have_env_label(tmp_path: Path, env: str) -> None:
    res = _resolve(tmp_path, env)
    html = build_pages(_kpi_results()[0], SIDE_LABELS, env_label=res.label)
    assert TITLE_RE.search(html).group(1) == f"{MOCKUP_TITLE} [{env.upper()}]"
    assert len(HDR_ENV_RE.findall(html)) == 1
    assert f'<span id="hdr-env" class="env-badge">{env.upper()}</span>' in html


@pytest.mark.parametrize("label", [None, "", "  "])
def test_mockup_without_label_has_no_badge(label: Any) -> None:
    html = build_pages(_kpi_results()[0], SIDE_LABELS, env_label=label)
    assert TITLE_RE.search(html).group(1) == MOCKUP_TITLE
    assert "hdr-env" not in html


@pytest.mark.parametrize("env", ENVS)
def test_mockup_command_uses_env_label(tmp_path: Path, env: str) -> None:
    res = _resolve(tmp_path, env)
    h = Harness(tmp_path)
    d = _deps(h, res)
    assert main(["mockup"], deps=d, out=h.out.append) == EXIT_OK
    assert h.out[0] == f"ENVIRONMENT {env.upper()} (branch {env})"
    pages = list(Path(d.mockup_dir).glob("*.html"))
    assert len(pages) == 1
    html = pages[0].read_text(encoding="utf-8")
    assert TITLE_RE.search(html).group(1) == f"{MOCKUP_TITLE} [{env.upper()}]"


# ---------------------------------------------------------------------------
# Checkpoint_Report_P4 (Req 9.3) và Env_Guard từ chối (Req 7.2)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("env", ENVS)
def test_checkpoint_p4_has_environment_line_after_title(env: str) -> None:
    lines = build_checkpoint_p4(None, None, None, None, env_label=env.upper()).splitlines()
    assert lines[0].startswith("# Checkpoint_Report_P4")
    assert lines[2] == f"Môi trường: {env.upper()}"
    assert "Môi trường:" not in build_checkpoint_p4(None, None, None, None)


def test_marker_mismatch_refuses_and_writes_nothing(tmp_path: Path) -> None:
    res = _resolve(tmp_path, "stg")
    env_mod.write_marker(res.roots.analytics_local, "uat")
    h = Harness(tmp_path)
    before = sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*"))
    assert main(["mockup"], deps=_deps(h, res), out=h.out.append) == env_mod.GUARD_EXIT_CODE
    assert len(h.out) == 1 and h.out[0].startswith("ENV_REFUSED ENV_MARKER_MISMATCH")
    assert sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*")) == before
    assert h.calls == []
