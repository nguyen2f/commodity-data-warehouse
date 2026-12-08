"""Property test cho ``dwh_discovery.environment.select_secret`` (Property 4: Chọn Env_Secret_File).

Không chạm file thật: ``present`` là callback tra một tập đường dẫn giả sinh ngẫu nhiên; gốc
Git_Repo là đường dẫn tương đối bịa, không tồn tại trên đĩa. Không đọc giá trị ``.env*`` nào.
"""

from __future__ import annotations

from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_discovery.environment import (
    ENV_SECRET_FILE_MISSING,
    LEGACY_ENV_FILE,
    VALID_ENVS,
    select_secret,
)

# ---------------------------------------------------------------------------
# Generators
# ---------------------------------------------------------------------------

_SEGMENT = st.text(alphabet="abcxyz019_-", min_size=1, max_size=8)

# Tên file ``.env*`` có thể nằm ở gốc repo (gồm cả tên không liên quan để gây nhiễu).
_ENV_FILE_NAMES = [
    LEGACY_ENV_FILE,
    *(f"{LEGACY_ENV_FILE}.{e}" for e in VALID_ENVS),
    f"{LEGACY_ENV_FILE}.prod",
    f"{LEGACY_ENV_FILE}.example",
    f"{LEGACY_ENV_FILE}.local",
]

repos = st.lists(_SEGMENT, min_size=1, max_size=3).map(lambda parts: Path("fake_repo", *parts))


@st.composite
def scenarios(draw):
    """(env, repo, tập đường dẫn tồn tại): file ở gốc repo + file mồi ở thư mục con/repo khác."""
    env = draw(st.sampled_from(VALID_ENVS))
    repo = draw(repos)
    at_root = draw(st.sets(st.sampled_from(_ENV_FILE_NAMES)))
    decoy_names = draw(st.sets(st.sampled_from(_ENV_FILE_NAMES)))
    decoy_dir = draw(_SEGMENT)
    present = {repo / n for n in at_root}
    # Cùng tên nhưng ở thư mục con hoặc ở thư mục cha: không được chọn.
    present |= {repo / decoy_dir / n for n in decoy_names}
    present |= {repo.parent / n for n in decoy_names}
    return env, repo, frozenset(present), frozenset(at_root)


# ---------------------------------------------------------------------------
# Property 4
# ---------------------------------------------------------------------------


@settings(max_examples=200, deadline=None)
@given(scenarios())
def test_select_secret_rules(case) -> None:
    """**Validates: Requirements 3.1, 3.2, 3.3**"""
    env, repo, present, at_root = case
    calls: list[Path] = []

    def fake_present(p: Path) -> bool:
        calls.append(p)
        return p in present

    choice = select_secret(env, fake_present, repo)
    own = f"{LEGACY_ENV_FILE}.{env}"

    # Tên mong đợi luôn là ".env.<env>" (chỉ tên file, không đường dẫn hay giá trị).
    assert choice.expected_name == own
    # Chỉ hỏi file ở gốc repo.
    assert all(p.parent == repo for p in calls)

    if own in at_root:  # Req 3.1
        assert choice.path == repo / own
        assert choice.error is None
    elif env == "dev":
        assert choice.error is None
        if LEGACY_ENV_FILE in at_root:  # Req 3.2
            assert choice.path == repo / LEGACY_ENV_FILE
        else:  # không có cả hai: không chọn file, không lỗi (fresh clone)
            assert choice.path is None
    else:  # Req 3.3: stg/uat thiếu file riêng
        assert choice.path is None
        assert choice.error == ENV_SECRET_FILE_MISSING

    # Đường dẫn trả về nằm ở gốc repo và có tồn tại; stg/uat không bao giờ dùng ".env".
    if choice.path is not None:
        assert choice.path.parent == repo
        assert choice.path in present
        assert choice.path.name in {own, LEGACY_ENV_FILE}
    if env != "dev":
        assert choice.path != repo / LEGACY_ENV_FILE
