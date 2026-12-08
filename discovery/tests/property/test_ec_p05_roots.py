"""Property test cho ``dwh_discovery.environment.roots_for`` (Property 5: Env_Local_Root theo môi
trường rời nhau).

Hàm thuần, không chạm đĩa: gốc Git_Repo là đường dẫn tương đối bịa, không tồn tại trên máy.
Không đọc file ``.env*`` nào.
"""

from __future__ import annotations

from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_discovery.environment import LEGACY_LAYOUT, VALID_ENVS, roots_for

# ---------------------------------------------------------------------------
# Generators
# ---------------------------------------------------------------------------

_SEGMENT = st.text(alphabet="abcxyz019_-.", min_size=1, max_size=8).filter(
    lambda s: s not in {".", ".."}
)

repos = st.lists(_SEGMENT, min_size=1, max_size=4).map(lambda parts: Path("fake_repo", *parts))

# Mọi "môi trường" roots_for nhận: ba Environment_Name và None (Unresolved_Layout).
_ALL_ENVS: tuple[str | None, ...] = (*VALID_ENVS, None)


def _is_inside(a: Path, b: Path) -> bool:
    """True khi ``a`` bằng ``b`` hoặc nằm trong ``b`` (so theo thành phần đường dẫn)."""
    return a.parts[: len(b.parts)] == b.parts


def _all_paths(env: str | None, repo: Path) -> list[Path]:
    roots = roots_for(env, repo)
    return [p for _, p in roots.items()] + [roots.persistent_dwh]


# ---------------------------------------------------------------------------
# Property 5
# ---------------------------------------------------------------------------


@settings(max_examples=200, deadline=None)
@given(repos)
def test_dev_is_legacy_layout(repo: Path) -> None:
    """**Validates: Requirements 4.1**"""
    roots = roots_for("dev", repo)
    names = [n for n, _ in roots.items()]
    assert names == list(LEGACY_LAYOUT)
    for name, path in roots.items():
        assert path == repo.joinpath(*LEGACY_LAYOUT[name])
    assert roots.persistent_dwh == repo / "warehouse" / "local" / "dwh_pg"


@settings(max_examples=200, deadline=None)
@given(repos, st.sampled_from(("stg", "uat")))
def test_stg_uat_are_suffixed_siblings(repo: Path, env: str) -> None:
    """**Validates: Requirements 4.2**"""
    dev = roots_for("dev", repo)
    roots = roots_for(env, repo)
    for (name, path), (_, legacy) in zip(roots.items(), dev.items()):
        # Anh em của root Legacy: cùng thư mục cha, tên = "<name>.<env>".
        assert path.parent == legacy.parent
        assert path.name == f"{legacy.name}.{env}"
    assert roots.docs == repo / f"docs.{env}"
    assert roots.persistent_dwh == repo / "warehouse" / f"local.{env}" / "dwh_pg"


@settings(max_examples=200, deadline=None)
@given(
    repos,
    st.lists(st.sampled_from(_ALL_ENVS), min_size=2, max_size=2, unique=True),
)
def test_roots_of_different_envs_are_disjoint(repo: Path, pair: list[str | None]) -> None:
    """**Validates: Requirements 4.5**"""
    a_env, b_env = pair
    a_paths = _all_paths(a_env, repo)
    b_paths = _all_paths(b_env, repo)
    for a in a_paths:
        for b in b_paths:
            assert a != b, (a_env, b_env, a)
            assert not _is_inside(a, b), (a_env, b_env, a, b)
            assert not _is_inside(b, a), (a_env, b_env, a, b)
    # Mọi root nằm trong Git_Repo.
    for p in a_paths + b_paths:
        assert _is_inside(p, repo) and p != repo
