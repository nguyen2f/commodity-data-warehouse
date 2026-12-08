"""Unit test cho lớp I/O của ``dwh_discovery.environment`` (dwh-env-config, task 2.2).

Phạm vi: ``read_head``, ``load_map``, ``resolve_layout``, ``run_guard``, ``emit_guard``,
``write_marker``, ``read_root_state``, ``dev_secret_path``. Mọi test dùng repo tạm
(``tmp_path``) với ``.git/HEAD``, ``config/environments.json`` và ``.env.*`` giả; không đọc
``.env`` thật, không gọi git, không kết nối database. Giá trị giả được ghép lúc chạy.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from dwh_discovery import environment as env_mod
from dwh_discovery.environment import (
    ENV_BRANCH_DETACHED,
    ENV_BRANCH_UNMAPPED,
    ENV_EXPECTED_MISMATCH,
    ENV_GIT_LAYOUT_UNSUPPORTED,
    ENV_HEAD_INVALID,
    ENV_LABEL_MISMATCH,
    ENV_MAP_INVALID,
    ENV_MAP_MISSING,
    ENV_MARKER_INVALID,
    ENV_MARKER_MISMATCH,
    ENV_MARKER_MISSING,
    ENV_SECRET_FILE_MISSING,
    ENV_SOURCE_SAME_AS_DEV,
    EXPLANATIONS,
    GUARD_EXIT_CODE,
    HEAD_BRANCH,
    HEAD_DETACHED,
    MARKER_MAX_BYTES,
    MARKER_NAME,
    GitLayoutError,
    MapError,
    clear_cache,
    dev_secret_path,
    emit_guard,
    environment_line,
    load_map,
    read_head,
    read_root_state,
    refused_line,
    resolve_layout,
    run_guard,
    write_marker,
)

MAP_DOC = {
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

# Giá trị giả, ghép lúc chạy (không phải host thật).
HOST_A = "db-a" + ".example"
HOST_B = "db-b" + ".example"
FAKE_DB = "fake" + "_db"
FAKE_PASSWORD = "not-a-real-" + "pw-1234"
COMMIT = "0123456789abcdef" * 2 + "01234567"


def _secret(label: str | None, host: str) -> str:
    lines = [] if label is None else [f"ENV_LABEL={label}"]
    lines += [
        f"CCP_DB_HOST={host}",
        "CCP_DB_PORT=5432",
        f"CCP_DB_NAME={FAKE_DB}",
        f"CCP_DB_PASSWORD={FAKE_PASSWORD}",
    ]
    return "\n".join(lines) + "\n"


def make_repo(
    root: Path,
    branch: str | None = "stg",
    *,
    head: str | None = None,
    map_doc: object = MAP_DOC,
    secrets: dict[str, str] | None = None,
) -> Path:
    """Repo tạm: ``.git/HEAD``, ``config/environments.json`` và các Env_Secret_File giả."""
    (root / ".git").mkdir(parents=True)
    text = head if head is not None else f"ref: refs/heads/{branch}\n"
    (root / ".git" / "HEAD").write_text(text, encoding="utf-8", newline="")
    if map_doc is not None:
        (root / "config").mkdir()
        payload = map_doc if isinstance(map_doc, str) else json.dumps(map_doc)
        (root / "config" / "environments.json").write_text(payload, encoding="utf-8")
    for name, body in (secrets or {}).items():
        (root / name).write_text(body, encoding="utf-8")
    return root


def stg_repo(root: Path, **kw) -> Path:
    secrets = kw.pop("secrets", None) or {
        ".env.stg": _secret("STG", HOST_B),
        ".env": _secret(None, HOST_A),
    }
    return make_repo(root, "stg", secrets=secrets, **kw)


def snapshot(root: Path) -> dict[str, bytes | None]:
    return {
        p.relative_to(root).as_posix(): (p.read_bytes() if p.is_file() else None)
        for p in sorted(root.rglob("*"))
    }


def resolve(repo: Path, environ: dict[str, str] | None = None):
    return resolve_layout(repo, environ or {}, use_cache=False)


def assert_no_secret(*texts: str) -> None:
    for text in texts:
        for value in (HOST_A, HOST_B, FAKE_DB, FAKE_PASSWORD, "5432"):
            assert value not in text


@pytest.fixture(autouse=True)
def _fresh_cache():
    clear_cache()
    yield
    clear_cache()


# --------------------------------------------------------------------------- read_head / load_map


def test_read_head_branch_and_detached(tmp_path):
    repo = make_repo(tmp_path, "feature/x")
    assert read_head(repo).kind == HEAD_BRANCH
    assert read_head(repo).branch == "feature/x"
    (repo / ".git" / "HEAD").write_text(COMMIT + "\n", encoding="utf-8")
    assert read_head(repo).kind == HEAD_DETACHED


def test_read_head_git_file_raises(tmp_path):
    (tmp_path / ".git").write_text("gitdir: ../elsewhere\n", encoding="utf-8")
    with pytest.raises(GitLayoutError) as exc:
        read_head(tmp_path)
    assert exc.value.code == ENV_GIT_LAYOUT_UNSUPPORTED


def test_load_map_missing_and_invalid(tmp_path):
    repo = make_repo(tmp_path / "a", map_doc=None)
    with pytest.raises(MapError) as exc:
        load_map(repo)
    assert exc.value.code == ENV_MAP_MISSING
    repo = make_repo(tmp_path / "b", map_doc="{not json")
    with pytest.raises(MapError) as exc:
        load_map(repo)
    assert exc.value.code == ENV_MAP_INVALID
    assert load_map(make_repo(tmp_path / "c")).lookback_days["stg"] == 7


# --------------------------------------------------------------------------- resolve_layout


def test_resolve_valid_branches(tmp_path):
    res = resolve(stg_repo(tmp_path / "s"))
    assert (res.error, res.environment, res.label, res.branch) == (None, "stg", "STG", "stg")
    assert res.secret_file.name == ".env.stg"
    assert res.roots.warehouse_local == tmp_path / "s" / "warehouse" / "local.stg"

    res = resolve(make_repo(tmp_path / "f", "feature/abc"))
    assert (res.error, res.environment, res.label) == (None, "dev", "DEV")
    assert res.secret_file is None  # dev không có secret: không lỗi
    assert res.roots.docs == tmp_path / "f" / "docs"


@pytest.mark.parametrize(
    "kwargs, code",
    [
        ({"head": COMMIT + "\n"}, ENV_BRANCH_DETACHED),
        ({"head": "garbage"}, ENV_HEAD_INVALID),
        ({"branch": "hotfix/x"}, ENV_BRANCH_UNMAPPED),
        ({"map_doc": None}, ENV_MAP_MISSING),
        ({"map_doc": "[1,"}, ENV_MAP_INVALID),
        ({"branch": "stg"}, ENV_SECRET_FILE_MISSING),
    ],
)
def test_resolve_errors_unresolved_layout(tmp_path, kwargs, code):
    res = resolve(make_repo(tmp_path, **kwargs))
    assert res.error == code
    assert res.environment is None and res.label is None and res.secret_file is None
    for _, path in res.roots.items():
        assert path.name.endswith(".unresolved")


def test_resolve_git_layout_unsupported(tmp_path):
    (tmp_path / ".git").write_text("gitdir: ../elsewhere\n", encoding="utf-8")
    res = resolve(tmp_path)
    assert res.error == ENV_GIT_LAYOUT_UNSUPPORTED
    assert res.roots.ops_local.name == "local.unresolved"


def test_resolve_expected_mismatch(tmp_path):
    repo = make_repo(tmp_path, "dev")
    res = resolve(repo, {"DWH_ENV_EXPECTED": "stg"})
    assert res.error == ENV_EXPECTED_MISMATCH
    assert res.environment is None
    assert resolve(repo, {"DWH_ENV_EXPECTED": "dev"}).error is None


def test_resolve_never_raises_on_odd_input(tmp_path):
    res = resolve_layout(tmp_path / "nothing-here", {}, use_cache=False)
    assert res.error is not None


def test_resolve_cache_keyed_by_repo_and_expected(tmp_path):
    repo = make_repo(tmp_path, "dev")
    first = resolve_layout(repo, {})
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/hotfix/y\n", encoding="utf-8")
    assert resolve_layout(repo, {}) is first  # cache
    assert resolve_layout(repo, {}, use_cache=False).error == ENV_BRANCH_UNMAPPED
    assert resolve_layout(repo, {"DWH_ENV_EXPECTED": "dev"}).error == ENV_BRANCH_UNMAPPED
    clear_cache()
    assert resolve_layout(repo, {}).error == ENV_BRANCH_UNMAPPED


# --------------------------------------------------------------------------- run_guard: marker


def test_guard_writes_markers_on_empty_stg_roots(tmp_path):
    repo = stg_repo(tmp_path)
    res = resolve(repo)
    roots = [res.roots.warehouse_local, res.roots.persistent_dwh, res.roots.docs]
    guard = run_guard(res, roots)
    assert not guard.refused
    assert set(guard.markers_written) == {r / MARKER_NAME for r in roots}
    for root in roots:
        doc = json.loads((root / MARKER_NAME).read_text(encoding="utf-8"))
        assert doc["environment"] == "stg"
    # Lần hai: marker đã có → OK, không ghi thêm.
    again = run_guard(res, roots)
    assert not again.refused and again.markers_written == ()


def test_guard_adopts_legacy_dev_but_not_legacy_docs(tmp_path):
    repo = make_repo(tmp_path, "dev")
    res = resolve(repo)
    wh, docs = res.roots.warehouse_local, res.roots.docs
    wh.mkdir(parents=True)
    (wh / "existing.txt").write_text("x", encoding="utf-8")
    docs.mkdir()
    (docs / "readme.md").write_text("x", encoding="utf-8")
    guard = run_guard(res, [wh, docs])
    assert not guard.refused
    assert guard.markers_written == (wh / MARKER_NAME,)
    assert not (docs / MARKER_NAME).exists()


def test_guard_stg_nonempty_root_without_marker_refused(tmp_path):
    res = resolve(stg_repo(tmp_path))
    root = res.roots.etl_local
    root.mkdir(parents=True)
    (root / "data.txt").write_text("x", encoding="utf-8")
    guard = run_guard(res, [root])
    assert guard.refused and guard.code == ENV_MARKER_MISSING
    assert not (root / MARKER_NAME).exists()


def test_guard_marker_mismatch_writes_nothing(tmp_path):
    repo = stg_repo(tmp_path)
    res = resolve(repo)
    empty_root, foreign = res.roots.analytics_local, res.roots.ops_local
    write_marker(foreign, "uat", "2024-01-01T00:00:00Z")
    before = snapshot(repo)
    guard = run_guard(res, [empty_root, foreign])
    assert guard.refused and guard.code == ENV_MARKER_MISMATCH
    assert guard.markers_written == ()
    assert snapshot(repo) == before
    assert not empty_root.exists()


def test_guard_read_root_mismatch(tmp_path):
    repo = stg_repo(tmp_path)
    res = resolve(repo)
    other = res.roots.warehouse_local
    write_marker(other, "dev", "2024-01-01T00:00:00Z")
    target = res.roots.ops_local
    guard = run_guard(res, [target], [other])
    assert guard.refused and guard.code == ENV_MARKER_MISMATCH
    assert not target.exists()


def test_guard_read_root_without_marker_is_fine(tmp_path):
    res = resolve(stg_repo(tmp_path))
    other = res.roots.warehouse_local
    other.mkdir(parents=True)
    (other / "f.txt").write_text("x", encoding="utf-8")
    guard = run_guard(res, [], [other])
    assert not guard.refused
    assert not (other / MARKER_NAME).exists()


@pytest.mark.parametrize(
    "content",
    [
        b'{"environment": "stg"' + b" " * MARKER_MAX_BYTES + b"}",  # quá 4096 byte
        b"not json at all",
        b'{"format": "dwh-env-marker", "version": 1, "environment": "prod", "created_at": "x"}',
    ],
)
def test_guard_marker_invalid(tmp_path, content):
    repo = stg_repo(tmp_path)
    res = resolve(repo)
    root = res.roots.warehouse_local
    root.mkdir(parents=True)
    (root / MARKER_NAME).write_bytes(content)
    before = snapshot(repo)
    guard = run_guard(res, [root])
    assert guard.refused and guard.code == ENV_MARKER_INVALID
    assert snapshot(repo) == before


# --------------------------------------------------------------------------- run_guard: secret


def test_guard_propagates_resolution_error(tmp_path):
    repo = make_repo(tmp_path, "stg")  # thiếu .env.stg
    res = resolve(repo)
    before = snapshot(repo)
    guard = run_guard(res, [res.roots.ops_local])
    assert guard.refused and guard.code == ENV_SECRET_FILE_MISSING
    assert snapshot(repo) == before


@pytest.mark.parametrize("label", ["UAT", None, "DEV"])
def test_guard_label_mismatch(tmp_path, label):
    repo = stg_repo(tmp_path, secrets={".env.stg": _secret(label, HOST_B)})
    res = resolve(repo)
    before = snapshot(repo)
    guard = run_guard(res, [res.roots.ops_local])
    assert guard.refused and guard.code == ENV_LABEL_MISMATCH
    assert guard.variables == ("ENV_LABEL",)
    assert snapshot(repo) == before
    assert_no_secret(guard.detail, repr(guard))


def test_guard_label_case_insensitive_and_dev_absent_ok(tmp_path):
    res = resolve(stg_repo(tmp_path / "s", secrets={".env.stg": _secret("stg", HOST_B)}))
    assert not run_guard(res, []).refused
    res = resolve(make_repo(tmp_path / "d", "dev", secrets={".env": _secret(None, HOST_A)}))
    assert not run_guard(res, []).refused


def test_guard_source_same_as_dev(tmp_path):
    repo = stg_repo(
        tmp_path,
        secrets={".env.stg": _secret("STG", HOST_A.upper()), ".env": _secret(None, HOST_A)},
    )
    res = resolve(repo)
    before = snapshot(repo)
    guard = run_guard(res, [res.roots.ops_local])
    assert guard.refused and guard.code == ENV_SOURCE_SAME_AS_DEV
    assert set(guard.variables) == {"CCP_DB_HOST", "CCP_DB_PORT", "CCP_DB_NAME"}
    assert snapshot(repo) == before
    lines: list[str] = []
    assert emit_guard(res, guard, lines.append) == GUARD_EXIT_CODE
    assert_no_secret(guard.detail, repr(guard), repr(res), *lines)


def test_guard_explicit_secret_text_overrides_file(tmp_path):
    res = resolve(stg_repo(tmp_path))
    guard = run_guard(res, [], [], _secret("STG", HOST_B), dev_secret_text=_secret(None, HOST_B))
    assert guard.code == ENV_SOURCE_SAME_AS_DEV
    assert not run_guard(res, [], [], _secret("STG", HOST_B), dev_secret_text=None).refused
    assert run_guard(res, [], [], None).code == ENV_LABEL_MISMATCH


# --------------------------------------------------------------------------- emit_guard / lines


def test_emit_guard_refused_one_line(tmp_path):
    res = resolve(make_repo(tmp_path, "dev"), {"DWH_ENV_EXPECTED": "stg"})
    lines: list[str] = []
    assert emit_guard(res, None, lines.append) == GUARD_EXIT_CODE == 3
    assert len(lines) == 1
    assert lines[0].startswith(f"ENV_REFUSED {ENV_EXPECTED_MISMATCH} ")
    assert EXPLANATIONS[ENV_EXPECTED_MISMATCH] in lines[0]
    assert "\n" not in lines[0]


def test_emit_guard_refused_by_guard_and_ok(tmp_path):
    res = resolve(stg_repo(tmp_path))
    root = res.roots.ops_local
    write_marker(root, "uat", "2024-01-01T00:00:00Z")
    lines: list[str] = []
    assert emit_guard(res, run_guard(res, [root]), lines.append) == 3
    assert lines == [refused_line(ENV_MARKER_MISMATCH, run_guard(res, [root]).detail)]
    assert lines[0].startswith("ENV_REFUSED ENV_MARKER_MISMATCH")

    ok_lines: list[str] = []
    assert emit_guard(res, run_guard(res, [res.roots.etl_local]), ok_lines.append) == 0
    assert ok_lines == ["ENVIRONMENT STG (branch stg)"] == [environment_line(res)]


def test_explanations_cover_all_env_codes():
    codes = {v for k, v in vars(env_mod).items() if k.startswith("ENV_") and isinstance(v, str)
             and v == k}
    assert codes <= set(EXPLANATIONS)


# --------------------------------------------------------------------------- helpers I/O


def test_write_marker_exclusive_and_read_root_state(tmp_path):
    root = tmp_path / "r"
    assert read_root_state(root).exists is False and read_root_state(root).empty is True
    path = write_marker(root, "uat", "2024-01-01T00:00:00Z")
    state = read_root_state(root)
    assert state.exists and not state.empty and state.marker.is_regular_file
    with pytest.raises(FileExistsError):
        write_marker(root, "stg", "2024-01-02T00:00:00Z")
    assert json.loads(path.read_text(encoding="utf-8"))["environment"] == "uat"
    (tmp_path / "plain").write_text("x", encoding="utf-8")
    assert read_root_state(tmp_path / "plain").marker.is_regular_file is False


def test_dev_secret_path(tmp_path):
    assert dev_secret_path(tmp_path) is None
    (tmp_path / ".env").write_text(_secret(None, HOST_A), encoding="utf-8")
    assert dev_secret_path(tmp_path) == tmp_path / ".env"
    (tmp_path / ".env.dev").write_text(_secret(None, HOST_A), encoding="utf-8")
    assert dev_secret_path(tmp_path) == tmp_path / ".env.dev"
