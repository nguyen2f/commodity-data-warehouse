"""Property test cho ``dwh_discovery.git_guard`` (Property 27).

Test không bao giờ gọi git thật: ``GitRunner`` luôn nhận ``FakeGitRunner`` làm ``runner``.
Repo được phép là thư mục tạm (không cần là git repo vì subprocess bị thay).
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from hypothesis import event, given, settings
from hypothesis import strategies as st

from dwh_discovery import git_guard as gg
from tests.conftest import FakeGitRunner

# Mô hình tham chiếu chép từ design (component 24), không đọc từ module, để test cũng kiểm
# tra các hằng số của guard.
SPEC_ALLOWED_GIT: frozenset[tuple[str, ...]] = frozenset(
    {
        ("status", "--porcelain=v1", "-z", "--untracked-files=all"),
        ("ls-files", "-z"),
        ("ls-files", "-z", "--cached", "--others", "--exclude-standard"),
        ("check-ignore", "-z", "--stdin"),
    }
)
SPEC_CHECK_IGNORE = ("check-ignore", "-z", "--stdin")
SPEC_FIXED_PREFIX = ("--no-pager", "--no-optional-locks", "-c", "core.fsmonitor=false")
SPEC_STRIPPED_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_CONFIG_PARAMETERS")

SUBCOMMANDS = (
    "add", "commit", "push", "config", "remote", "reset", "checkout", "update-index",
    "stash", "gc", "log", "status", "ls-files", "check-ignore", "rm", "clean", "fetch",
    "pull", "tag", "branch", "show", "diff", "rev-parse", "worktree",
)
OPTIONS = (
    "-c", "-C", "--git-dir", "--work-tree", "--exec-path", "--output", "--output=x",
    "-z", "--stdin", "--cached", "--others", "--exclude-standard", "--porcelain=v1",
    "--porcelain", "--untracked-files=all", "--untracked-files=no", "core.fsmonitor=false",
    "alias.x=!sh", ".", "--", "-Z", "--STDIN", "--no-pager",
)

# Tên thiết bị Windows: Path.resolve có thể trỏ ra ngoài repo (\\.\nul), không phải
# đường dẫn tương đối hợp lệ cho test.
WINDOWS_RESERVED = {"con", "prn", "aux", "nul"} | {f"{p}{i}" for p in ("com", "lpt") for i in range(10)}


# ---------------------------------------------------------------------------
# Fixture: repo tạm (module scope để dùng được với hypothesis)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def repos(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    root = tmp_path_factory.mktemp("p27")
    allowed = root / "repo"
    (allowed / "sub").mkdir(parents=True)
    (allowed / ".git").mkdir()
    other = root / "other"
    other.mkdir()
    return {"allowed": allowed, "other": other, "root": root}


def repo_variant(repos: dict[str, Path], label: str):
    """(đường dẫn truyền vào guard, có phải chính Git_Repo được phép không)."""
    a = repos["allowed"]
    return {
        "SAME": (a, True),
        "SAME_STR": (str(a), True),
        "SAME_DOT": (a / ".", True),
        "SAME_VIA_SUB": (a / "sub" / "..", True),
        "SUBDIR": (a / "sub", False),
        "DOTGIT": (a / ".git", False),
        "PARENT": (a.parent, False),
        "OTHER": (repos["other"], False),
        "OTHER_VIA_DOTDOT": (a / ".." / "other", False),
    }[label]


REPO_LABELS = (
    "SAME", "SAME_STR", "SAME_DOT", "SAME_VIA_SUB",
    "SUBDIR", "DOTGIT", "PARENT", "OTHER", "OTHER_VIA_DOTDOT",
)


# ---------------------------------------------------------------------------
# Generators
# ---------------------------------------------------------------------------


@st.composite
def mutated_template(draw: st.DrawFn) -> list:
    tpl = list(draw(st.sampled_from(sorted(SPEC_ALLOWED_GIT))))
    op = draw(st.sampled_from(["drop", "add", "swap", "case", "replace", "prefix_opt"]))
    if op == "drop" and tpl:
        del tpl[draw(st.integers(0, len(tpl) - 1))]
    elif op == "add":
        tpl.insert(draw(st.integers(0, len(tpl))), draw(st.sampled_from(OPTIONS + SUBCOMMANDS)))
    elif op == "swap" and len(tpl) >= 2:
        i = draw(st.integers(0, len(tpl) - 2))
        tpl[i], tpl[i + 1] = tpl[i + 1], tpl[i]
    elif op == "case":
        i = draw(st.integers(0, len(tpl) - 1))
        tpl[i] = tpl[i].upper()
    elif op == "replace":
        i = draw(st.integers(0, len(tpl) - 1))
        tpl[i] = draw(st.sampled_from(OPTIONS + SUBCOMMANDS))
    else:  # prefix_opt: option toàn cục chèn trước subcommand
        tpl = [draw(st.sampled_from(["-c", "-C", "--git-dir=x", "--work-tree=x", "--exec-path=x"])), *tpl]
    return tpl


random_argv = st.lists(
    st.one_of(
        st.sampled_from(SUBCOMMANDS),
        st.sampled_from(OPTIONS),
        st.text(alphabet=st.characters(blacklist_characters="\x00", blacklist_categories=("Cs",)), max_size=12),
    ),
    max_size=6,
)

non_str_argv = st.lists(
    st.one_of(st.sampled_from(sorted(SPEC_ALLOWED_GIT)).flatmap(lambda t: st.sampled_from(t)),
              st.binary(max_size=5), st.integers(), st.none()),
    min_size=1, max_size=5,
).filter(lambda xs: not all(isinstance(x, str) for x in xs))

args_strategy = st.one_of(
    st.sampled_from(sorted(SPEC_ALLOWED_GIT)).map(list),
    st.sampled_from(sorted(SPEC_ALLOWED_GIT)),  # tuple
    st.just(list(SPEC_CHECK_IGNORE)),  # tăng phủ luật stdin
    st.just(SPEC_CHECK_IGNORE),
    mutated_template(),
    random_argv,
    non_str_argv,
)

segment = st.from_regex(r"\A[A-Za-z0-9_][A-Za-z0-9_.\-]{0,10}\Z", fullmatch=True).filter(
    lambda s: ".." not in s and s.lower().split(".")[0] not in WINDOWS_RESERVED
)
good_paths = st.lists(segment, min_size=1, max_size=4).map("/".join)

BAD_PATHS = (
    "..", "../x", "a/../b", "a/..", "x..y", "-x", "--stdin", "-", "a\nb", "a\rb", "\nx",
    "/abs", "/etc/passwd", "\\abs", "\\\\server\\share", "C:\\x", "C:x", "c:/x", "a:b",
    ":x", "",
)
# b"\xff\xfe" không phải UTF-8; nằm chung danh sách để không chiếm quá nhiều ví dụ.
bad_entries = st.sampled_from([p.encode("utf-8") for p in BAD_PATHS] + [b"\xff\xfe"])

entries = st.lists(
    st.one_of(good_paths.map(lambda p: (p.encode("utf-8"), True)), bad_entries.map(lambda b: (b, False))),
    min_size=1, max_size=5,
)


@st.composite
def stdin_strategy(draw: st.DrawFn):
    """(stdin, stdin hợp lệ cho check-ignore theo mô hình tham chiếu)."""
    kind = draw(st.sampled_from(["entries", "entries", "entries", "none", "empty", "str", "only_nul"]))
    if kind == "none":
        return None, False
    if kind == "empty":
        return b"", False
    if kind == "only_nul":
        return b"\x00", False
    if kind == "str":
        return draw(good_paths), False  # str thay vì bytes
    items = draw(entries)
    data = b"\x00".join(b for b, _ in items)
    if draw(st.booleans()):
        data += b"\x00"
    return data, all(ok for _, ok in items)


env_strategy = st.dictionaries(
    st.sampled_from(SPEC_STRIPPED_ENV + ("PATH", "HOME", "GIT_OPTIONAL_LOCKS", "GIT_TERMINAL_PROMPT", "LANG")),
    st.text(alphabet="abcxyz0123/\\:", max_size=8),
    max_size=6,
)


def expected_allowed(args, stdin, stdin_ok: bool, repo_ok: bool) -> bool:
    if not repo_ok:
        return False
    if not isinstance(args, (list, tuple)) or not all(isinstance(a, str) for a in args):
        return False
    argv = tuple(args)
    if argv not in SPEC_ALLOWED_GIT:
        return False
    if argv == SPEC_CHECK_IGNORE:
        return stdin_ok
    return stdin is None


# ---------------------------------------------------------------------------
# Property 27
# ---------------------------------------------------------------------------


# Feature: dwh-phase1-database-discovery, Property 27: Git guard chỉ cho phép lệnh git chỉ đọc trong allow-list
@settings(max_examples=500, deadline=None)
@given(
    # Repo đúng chiếm khoảng nửa số ví dụ để các luật argv/stdin được kiểm tra đủ.
    repo_label=st.one_of(st.sampled_from(REPO_LABELS[:4]), st.sampled_from(REPO_LABELS)),
    args=args_strategy,
    stdin_info=stdin_strategy(),
    use_check_ignore_stdin=st.booleans(),
    base_env=env_strategy,
)
def test_git_guard_allowlist(repos, repo_label, args, stdin_info, use_check_ignore_stdin, base_env):
    """**Validates: Requirements 20.5, 21.9, 21.10**"""
    repo, repo_ok = repo_variant(repos, repo_label)
    stdin, stdin_ok = stdin_info
    # Với lệnh không phải check-ignore, thường truyền stdin=None để vùng "được chấp nhận"
    # được phủ đủ; vẫn giữ một phần stdin khác None để kiểm tra luật STDIN_NOT_ALLOWED.
    is_ci = isinstance(args, (list, tuple)) and tuple(args) == SPEC_CHECK_IGNORE
    if not is_ci and not use_check_ignore_stdin:
        stdin = None

    allowed = repos["allowed"]
    want = expected_allowed(args, stdin, stdin_ok, repo_ok)

    decision = gg.check(repo, args, stdin, allowed)
    event("allowed" if decision.allowed else f"denied:{decision.reason}")
    assert decision.allowed == want, (repo_label, args, stdin, decision.reason)
    if not want:
        assert decision.reason

    fake = FakeGitRunner()
    runner = gg.GitRunner(allowed, runner=fake, base_env=base_env)

    if not want:
        with pytest.raises(gg.GitGuardViolation):
            runner.run(args, stdin=stdin, repo=repo)
        assert fake.call_count == 0
        return

    result = runner.run(args, stdin=stdin, repo=repo)
    assert result.ok
    assert fake.call_count == 1
    call = fake.calls[0]

    n = len(SPEC_FIXED_PREFIX)
    assert call.argv[0] == "git"
    assert tuple(call.argv[1:1 + n]) == SPEC_FIXED_PREFIX
    assert call.argv[1 + n] == "-C"
    assert os.path.normcase(call.argv[2 + n]) == os.path.normcase(str(allowed.resolve()))
    assert call.argv[3 + n:] == list(args)
    assert len(call.argv) == 3 + n + len(args)

    kw = call.kwargs
    assert kw.get("shell") is False
    assert kw.get("input") == stdin
    env = kw["env"]
    for name in SPEC_STRIPPED_ENV:
        assert name not in env
    assert env["GIT_OPTIONAL_LOCKS"] == "0"
    assert env["GIT_TERMINAL_PROMPT"] == "0"
