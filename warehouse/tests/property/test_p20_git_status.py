"""Property 20: Đánh giá trạng thái git của Local_Only_Artifact.

**Validates: Requirements 22.6, 22.7, 22.8**

Đường dẫn được sinh kèm nhãn local-only biết trước theo cách dựng (không suy từ mã đang kiểm):

- local-only: ``.env`` / ``.env.<x>`` (trừ ``.env.example``) ở mọi cấp, ``docs/<tên>.md``,
  ``discovery/output/**`` (Phase 1), ``warehouse/local/**`` (Phase 2, gồm 4 đường dẫn bắt buộc);
- file thường: ``.env.example``, ``docs/<thư mục>/<tên>.md``, ``warehouse/localx/...``,
  ``warehouse/local`` (không có ``/``), ``discovery/outputx/...``, ``README.md``...

Hai test property:

1. ``evaluate_git`` (hàm thuần) với tập bắt buộc, tập ignored, danh sách tracked, entry
   ``git status`` (rename/copy có path gốc, ``??``, ``!!``, staged, chỉ sửa worktree) và cờ
   ``git_ok``, đường dẫn ở dạng thường, ``./`` hoặc ``\\``: kết quả bằng đúng tập finding kỳ vọng,
   finding chỉ có ``file``/``line``/``kind``/``severity``, và đạt khi và chỉ khi không có ERROR.
2. ``run_hygiene`` với ``GitRunner`` Phase 1 chạy trên ``FakeGitRunner`` (không gọi git thật) và
   một thư mục rỗng trong ``tmp_path``: mỗi lệnh git có thể thành công hoặc lỗi (exit khác 0/1,
   không tìm thấy git, ``OSError``). Khi ``check-ignore`` lỗi, H04 chỉ có ``GIT_UNAVAILABLE``,
   không có ``NOT_IGNORED`` suy ra từ tập rỗng.

Không chạy git trên Git_Repo thật, không đọc ``.env``, không kết nối database.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable

from hypothesis import given, settings
from hypothesis import strategies as st
import pytest

from dwh_warehouse.hygiene import (
    CHECK_IDS,
    CMD_COMMITTABLE,
    CMD_STATUS,
    CMD_TRACKED,
    REQUIRED_IGNORED,
    GitInputs,
    HygieneResult,
    evaluate_git,
    is_local_only_path,
    run_hygiene,
)
from dwh_warehouse.models import HygieneFinding
from dwh_warehouse.phase1 import load_phase1_modules
from tests.conftest import FakeGitRunner

PHASE1 = load_phase1_modules()
from dwh_discovery.models import StatusEntry  # noqa: E402  (sys.path do load_phase1_modules thêm)

H01, H02, H03, H04, H05 = CHECK_IDS
GIT_UNAVAILABLE_FILE = "."
NOT_STAGED_INDEX = frozenset({" ", "?", "!"})

# Snapshot tổng hợp: tên ghép lúc chạy, không trùng tên nguồn thật.
SNAPSHOT = {
    "source_schema": "zz" + "_p20_schema",
    "core_tables": {"zz" + "_p20_table": {}},
    "allcode": {"values": []},
}

# ---------------------------------------------------------------------------
# Strategy đường dẫn có nhãn
# ---------------------------------------------------------------------------

_SEG = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_-", min_size=1, max_size=8)
_DIRS = st.lists(_SEG, max_size=3)
_SUBPATH = st.lists(_SEG, min_size=1, max_size=3).map("/".join)


def _join(dirs: Iterable[str], name: str) -> str:
    return "/".join([*dirs, name])


_LOCAL_ONLY = st.one_of(
    _DIRS.map(lambda d: _join(d, ".env")),
    st.tuples(
        _DIRS,
        st.one_of(_SEG.filter(lambda s: s != "example"), st.sampled_from(["local", "example.bak", "prod"])),
    ).map(lambda t: _join(t[0], ".env." + t[1])),
    _SEG.map(lambda s: f"docs/{s}.md"),
    _SUBPATH.map(lambda s: "discovery/output/" + s),
    _SUBPATH.map(lambda s: "warehouse/local/" + s),
    st.sampled_from(REQUIRED_IGNORED),
)

_REGULAR = st.one_of(
    _DIRS.map(lambda d: _join(d, ".env.example")),
    st.tuples(_SEG, _SEG).map(lambda t: f"docs/{t[0]}/{t[1]}.md"),
    _SEG.map(lambda s: f"docs/{s}.txt"),
    st.tuples(_SEG.filter(lambda s: s != "local"), _SEG).map(lambda t: f"warehouse/{t[0]}/{t[1]}.py"),
    st.tuples(_SEG, _SEG).map(lambda t: f"warehouse/local{t[0]}/{t[1]}"),
    _SEG.map(lambda s: f"warehouse/dwh_warehouse/local/{s}.py"),
    st.tuples(_SEG.filter(lambda s: s != "output"), _SEG).map(lambda t: f"discovery/{t[0]}/{t[1]}"),
    st.tuples(st.sampled_from(["src", "tests", "scripts"]), _SEG).map(lambda t: f"{t[0]}/{t[1]}.sql"),
    st.sampled_from(
        [
            "README.md",
            ".gitignore",
            "docker-compose.yml",
            ".envrc",
            "x.env",
            "docs",
            "warehouse/local",
            "discovery/output",
            "warehouse/schema_manifest.json",
            "warehouse/migrations/001_init.sql",
        ]
    ),
)

# (đường dẫn chuẩn, là local-only)
_LABELED = st.one_of(_LOCAL_ONLY.map(lambda p: (p, True)), _REGULAR.map(lambda p: (p, False)))
_ANY_PATH = _LABELED.map(lambda t: t[0])

_VARIANT = st.sampled_from(["plain", "dot", "backslash"])


def _raw(path: str, variant: str) -> str:
    if variant == "dot":
        return "./" + path
    if variant == "backslash":
        return path.replace("/", "\\")
    return path


_CODES_PLAIN = ["??", "!!", " M", " D", " T", "M ", "MM", "MD", "A ", "AM", "AD", "D ", "T ", "UU", "AA", "DU"]
_CODES_RENAME = ["R ", "RM", "RD", "C ", "CM", " R"]

# (mã XY, (path, nhãn), (path gốc, nhãn) | None)
_STATUS = st.one_of(
    st.tuples(st.sampled_from(_CODES_PLAIN), _LABELED, st.none()),
    st.tuples(st.sampled_from(_CODES_RENAME), _LABELED, _LABELED),
)


# ---------------------------------------------------------------------------
# Kỳ vọng
# ---------------------------------------------------------------------------


def _finding(file: str, kind: str) -> HygieneFinding:
    return HygieneFinding(file=file, line=None, kind=kind, severity="ERROR")


def _sorted(pairs: Iterable[tuple[str, str]]) -> list[HygieneFinding]:
    return sorted((_finding(f, k) for f, k in set(pairs)), key=lambda x: (x.file, x.kind))


def _expected_status(code: str, path: tuple[str, bool], orig: tuple[str, bool] | None) -> tuple[str, str] | None:
    if path[1]:
        local = path[0]
    elif orig is not None and orig[1]:
        local = orig[0]
    else:
        return None
    if code == "??":
        return (local, "UNTRACKED_VISIBLE")
    if code[0] not in NOT_STAGED_INDEX:
        return (local, "STAGED")
    return None


# ---------------------------------------------------------------------------
# Property 20a: evaluate_git (hàm thuần)
# ---------------------------------------------------------------------------


@settings(max_examples=400, deadline=None)
@given(data=st.data())
def test_evaluate_git_matches_expected_findings(data: st.DataObject) -> None:
    """**Validates: Requirements 22.6, 22.7, 22.8**"""
    required = data.draw(
        st.lists(st.one_of(st.sampled_from(REQUIRED_IGNORED), _ANY_PATH), unique=True, max_size=7), label="required"
    )
    ignored_canon = [p for p in required if data.draw(st.booleans(), label=f"ignored:{p}")]
    ignored_canon += data.draw(st.lists(_ANY_PATH, max_size=4), label="ignored_extra")
    tracked = data.draw(st.lists(st.tuples(_LABELED, _VARIANT), max_size=8), label="tracked")
    status = data.draw(st.lists(_STATUS, max_size=8), label="status")
    git_ok = data.draw(st.booleans(), label="git_ok")

    required_raw = tuple(_raw(p, data.draw(_VARIANT)) for p in required)
    ignored_raw = frozenset(_raw(p, data.draw(_VARIANT)) for p in ignored_canon)
    tracked_raw = tuple(_raw(p, v) for (p, _), v in tracked)
    entries = tuple(
        StatusEntry(code[0], code[1], path[0], None if orig is None else orig[0]) for code, path, orig in status
    )

    # Nhãn dựng sẵn khớp is_local_only_path (gồm warehouse/local/** và mọi dạng ./, \).
    for (p, label), v in tracked:
        assert is_local_only_path(_raw(p, v)) is label, p
    for _, path, orig in status:
        assert is_local_only_path(path[0]) is path[1], path[0]
        if orig is not None:
            assert is_local_only_path(orig[0]) is orig[1], orig[0]

    expected: set[tuple[str, str]] = set()
    ignored_set = set(ignored_canon)
    expected |= {(p, "NOT_IGNORED") for p in required if p not in ignored_set}
    expected |= {(p, "TRACKED") for (p, label), _ in tracked if label}
    expected |= {e for e in (_expected_status(*s) for s in status) if e is not None}
    if not git_ok:
        expected.add((GIT_UNAVAILABLE_FILE, "GIT_UNAVAILABLE"))

    got = evaluate_git(
        GitInputs(required=required_raw, ignored=ignored_raw, tracked=tracked_raw, status=entries, git_ok=git_ok)
    )

    assert sorted(got, key=lambda x: (x.file, x.kind)) == _sorted(expected)
    assert len(got) == len(set(got))
    for f in got:
        assert f.severity == "ERROR" and f.line is None
        assert [fld.name for fld in dataclasses.fields(f)] == ["file", "line", "kind", "severity"]

    h04 = tuple(f for f in got if f.kind == "NOT_IGNORED")
    h05 = tuple(f for f in got if f.kind != "NOT_IGNORED")
    result = HygieneResult(steps={H04: h04, H05: h05}, files_scanned={})
    assert result.passed is (not expected)


def test_evaluate_git_examples_phase1_and_phase2_artifacts() -> None:
    entries = (
        StatusEntry("?", "?", "warehouse/local/run.log", None),
        StatusEntry("A", " ", "docs/DATA_WAREHOUSE_DESIGN.md", None),
        StatusEntry("R", " ", "notes.txt", ".env.local"),
        StatusEntry(" ", "M", "README.md", None),
        StatusEntry("!", "!", "warehouse/local/pg/x", None),
        StatusEntry("?", "?", "warehouse/localx/y.txt", None),
    )
    got = evaluate_git(
        GitInputs(
            required=REQUIRED_IGNORED,
            ignored=frozenset(REQUIRED_IGNORED[1:]),
            tracked=(".env", "discovery/output/a.json", "warehouse/local/source_mapping.json", ".env.example"),
            status=entries,
            git_ok=True,
        )
    )
    assert {(f.file, f.kind) for f in got} == {
        (REQUIRED_IGNORED[0], "NOT_IGNORED"),
        (".env", "TRACKED"),
        ("discovery/output/a.json", "TRACKED"),
        ("warehouse/local/source_mapping.json", "TRACKED"),
        ("warehouse/local/run.log", "UNTRACKED_VISIBLE"),
        ("docs/DATA_WAREHOUSE_DESIGN.md", "STAGED"),
        (".env.local", "STAGED"),
    }
    clean = evaluate_git(
        GitInputs(required=REQUIRED_IGNORED, ignored=frozenset(REQUIRED_IGNORED), tracked=(), status=(), git_ok=True)
    )
    assert clean == []


# ---------------------------------------------------------------------------
# Property 20b: run_hygiene với FakeGitRunner
# ---------------------------------------------------------------------------

_FAILURES = st.sampled_from(["exit128", "exit2", "notfound", "oserror"])


def _failure_response(kind: str) -> object:
    if kind == "exit128":
        return (128, b"", b"fatal")
    if kind == "exit2":
        return (2, b"")
    if kind == "notfound":
        return FileNotFoundError("git")
    return PermissionError("git")


def _nul(paths: Iterable[str]) -> bytes:
    return b"".join(p.encode("utf-8") + b"\x00" for p in paths)


def _status_bytes(status: Iterable[tuple[str, tuple[str, bool], tuple[str, bool] | None]]) -> bytes:
    out = b""
    for code, path, orig in status:
        out += f"{code} {path[0]}".encode("utf-8") + b"\x00"
        if orig is not None:
            out += orig[0].encode("utf-8") + b"\x00"
    return out


@pytest.fixture(scope="module")
def empty_repo(tmp_path_factory: pytest.TempPathFactory):
    return tmp_path_factory.mktemp("p20_repo")


@settings(max_examples=200, deadline=None)
@given(
    committable_fail=st.one_of(st.none(), _FAILURES),
    ignore_fail=st.one_of(st.none(), _FAILURES),
    ignored_mask=st.lists(st.booleans(), min_size=len(REQUIRED_IGNORED), max_size=len(REQUIRED_IGNORED)),
    tracked_fail=st.one_of(st.none(), _FAILURES),
    tracked=st.lists(_LABELED, max_size=6),
    status_fail=st.one_of(st.none(), _FAILURES),
    status=st.lists(_STATUS, max_size=6),
)
def test_run_hygiene_git_steps_with_fake_git(
    empty_repo,
    committable_fail,
    ignore_fail,
    ignored_mask,
    tracked_fail,
    tracked,
    status_fail,
    status,
) -> None:
    """**Validates: Requirements 22.6, 22.7, 22.8**"""
    ignored = [p for p, keep in zip(REQUIRED_IGNORED, ignored_mask) if keep]
    responses: dict[tuple[str, ...], object] = {
        CMD_COMMITTABLE: _failure_response(committable_fail) if committable_fail else (0, _nul(["absent/a.txt"])),
        PHASE1.CHECK_IGNORE: _failure_response(ignore_fail) if ignore_fail else (0 if ignored else 1, _nul(ignored)),
        CMD_TRACKED: _failure_response(tracked_fail) if tracked_fail else (0, _nul(p for p, _ in tracked)),
        CMD_STATUS: _failure_response(status_fail) if status_fail else (0, _status_bytes(status)),
    }
    fake = FakeGitRunner(responses)
    runner = PHASE1.GitRunner(empty_repo, runner=fake, base_env={})

    result = run_hygiene(
        empty_repo, SNAPSHOT, PHASE1, git=runner, env_path=empty_repo / ".env", environ={}
    )

    # Chỉ 4 lệnh chỉ đọc, đúng thứ tự, chỉ trên repo tạm; check-ignore nhận đúng 4 đường dẫn bắt buộc.
    assert fake.called_args == [CMD_COMMITTABLE, PHASE1.CHECK_IGNORE, CMD_TRACKED, CMD_STATUS]
    repo_str = str(empty_repo.resolve())
    for call in fake.calls:
        assert call.argv[call.argv.index("-C") + 1] == repo_str
    assert fake.calls[1].kwargs["input"] == _nul(REQUIRED_IGNORED)

    unavailable = (GIT_UNAVAILABLE_FILE, "GIT_UNAVAILABLE")

    # H04: NOT_IGNORED chỉ khi check-ignore chạy được; lỗi thì chỉ GIT_UNAVAILABLE.
    if ignore_fail:
        exp_h04 = {unavailable}
    else:
        exp_h04 = {(p, "NOT_IGNORED") for p in REQUIRED_IGNORED if p not in ignored}

    # H05: TRACKED từ ls-files, STAGED/UNTRACKED_VISIBLE từ status, GIT_UNAVAILABLE khi một lệnh lỗi.
    exp_h05: set[tuple[str, str]] = set()
    if not tracked_fail:
        exp_h05 |= {(p, "TRACKED") for p, label in tracked if label}
    if not status_fail:
        exp_h05 |= {e for e in (_expected_status(*s) for s in status) if e is not None}
    if tracked_fail or status_fail:
        exp_h05.add(unavailable)

    def pairs(check_id: str) -> list[tuple[str, str]]:
        return sorted((f.file, f.kind) for f in result.steps[check_id])

    assert pairs(H04) == sorted(exp_h04)
    assert pairs(H05) == sorted(exp_h05)
    for check_id in (H04, H05):
        for f in result.steps[check_id]:
            assert f.severity == "ERROR" and f.line is None

    for check_id in (H01, H02):
        has_unavailable = unavailable in {(f.file, f.kind) for f in result.steps[check_id] if f.severity == "ERROR"}
        assert has_unavailable is bool(committable_fail)
    assert [f for f in result.steps[H02] if f.kind != "GIT_UNAVAILABLE"] == []
    assert result.steps[H03] == ()

    expected_pass = not (exp_h04 or exp_h05 or committable_fail)
    assert result.passed is expected_pass
    statuses = {c.check_id: c.status for c in result.check_results()}
    assert (statuses[H04] == "PASSED") is (not exp_h04)
    assert (statuses[H05] == "PASSED") is (not exp_h05)
