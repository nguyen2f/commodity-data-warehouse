"""Hygiene Phase 3 (H1–H5) và lệnh ``hygiene`` trên repo git tạm với git thật (task 13.2).

Fixture ``_build_repo`` tự ``git init`` một repo mới trong ``tmp_path`` (không bao giờ là Git_Repo
thật), dựng bố cục ``etl/etl_pipeline/``, ``etl/etl_pipeline/sql/``, ``etl/tests/``, ``etl/local/``,
``warehouse/local/dwh_pg/`` và ghi một ``.env`` giả có giá trị sinh lúc chạy. Phase1_Snapshot là
snapshot tổng hợp với tên sinh lúc chạy. IP nội bộ, mật khẩu, URI kết nối, tên nguồn và giá trị mã
trong file vi phạm đều được ghép lúc chạy, nên file test này không chứa literal nào trong số đó.

Lệnh git ghi (``init``, ``add``, ``add -f``, ``commit``) chỉ do fixture chạy trên repo tạm, với
``GIT_CONFIG_GLOBAL`` trỏ tới ``os.devnull``, ``GIT_CONFIG_NOSYSTEM=1`` và danh tính commit truyền
qua ``-c``. Mã được kiểm thử chỉ gọi git qua ``GitRunner`` của Phase 1; test ghi lại argv, xác nhận
từng lệnh thuộc allow-list và byte của toàn bộ ``.git/`` không đổi sau ``run_hygiene``.

**Validates: Requirements 18.1, 18.2, 18.3, 18.4, 18.5, 19.4**
"""

from __future__ import annotations

import json
import os
import random
import re
import secrets
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from etl_pipeline.hygiene_etl import (
    CHECK_IDS,
    GITIGNORE_PATTERN,
    REQUIRED_IGNORED,
    hygiene_command,
    run_hygiene,
)
from etl_pipeline.paths import REPO_ROOT

pytestmark = pytest.mark.git

H01, H02, H03, H04, H05 = CHECK_IDS

_BASE_IGNORE = [
    ".env",
    ".env.*",
    "!.env.example",
    "docs/*.md",
    "discovery/output/",
    "warehouse/local/",
    # Env_Local_Root của stg/uat (dwh-env-config Req 11.1), như `.gitignore` thật.
    "discovery/output.*/",
    "warehouse/local.*/",
    "etl/local.*/",
    "/docs.*/",
]
GITIGNORE = "\n".join([*_BASE_IGNORE, GITIGNORE_PATTERN, ""])
# Không có etl/local/ để thử Local_Only_Artifact Phase 3 không bị ignore (trạng thái trước task 16).
GITIGNORE_WITHOUT_ETL_LOCAL = "\n".join([*_BASE_IGNORE, ""])

EXTRACT_PLAN = "etl/local/extract_plan.json"
CHECKPOINT = "etl/local/checkpoint_report_p3.md"
RUN_LOG = "etl/local/run.log"
ETL_LOCAL_FILES = (EXTRACT_PLAN, CHECKPOINT, RUN_LOG)
PG_VERSION = "warehouse/local/dwh_pg/PG_VERSION"

# Phase3_Committable_File sạch của repo tạm.
SCOPE_FILES = (
    ".gitignore",
    "README.md",
    ".env.example",
    "etl/etl_pipeline/__init__.py",
    "etl/etl_pipeline/sql/extract_full.sql",
    "etl/tests/test_dummy.py",
)
# Committable nhưng ngoài phạm vi Phase 3 (không bị hygiene_etl quét).
OUT_OF_SCOPE = "warehouse/notes.md"

_REDIRECT_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_NAMESPACE",
    "GIT_CONFIG",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
)
_SECRET_ENV_VARS = (
    "CCP_DB_PASSWORD",
    "EXCHANGE_DB_PASSWORD",
    "DWH_DB_PASSWORD",
    "CCP_DB_HOST",
    "EXCHANGE_DB_HOST",
    "DWH_DB_HOST",
)
_IDENTITY = ("-c", "user.name=hygiene-test", "-c", "user.email=hygiene-test@example.invalid")
_OUT_LINE = re.compile(r"^(ERROR|INFO) \S+ [A-Z_]+$")


# ---------------------------------------------------------------------------
# Giá trị giả sinh lúc chạy
# ---------------------------------------------------------------------------


def _private_ip() -> str:
    """IPv4 thuộc dải 10/8, ghép từ số nguyên lúc chạy."""
    rnd = random.Random(secrets.randbits(32))
    octets = (10, rnd.randint(0, 255), rnd.randint(0, 255), rnd.randint(1, 254))
    return ".".join(str(o) for o in octets)


class FakeValues:
    """Mật khẩu, host, tên nguồn, giá trị mã giả; chỉ tồn tại trong bộ nhớ test và repo tạm."""

    def __init__(self) -> None:
        self.ccp_password = "Zq" + secrets.token_hex(12)
        self.dwh_password = "Yk" + secrets.token_hex(12)
        self.ccp_host = "h" + secrets.token_hex(8) + ".invalid"
        self.dwh_host = "g" + secrets.token_hex(8) + ".invalid"
        self.schema = "srcx_" + secrets.token_hex(4)
        self.table = "tblx_" + secrets.token_hex(4)
        self.code = "CDX" + secrets.token_hex(4).upper()

    @property
    def all(self) -> tuple[str, ...]:
        return (
            self.ccp_password,
            self.dwh_password,
            self.ccp_host,
            self.dwh_host,
            self.schema,
            self.table,
            self.code,
        )

    def snapshot(self) -> dict[str, Any]:
        return {
            "source_schema": self.schema,
            "core_tables": {self.table: {"columns": []}},
            "allcode": {"values": [{"cdval": self.code}]},
        }

    def env_text(self) -> str:
        pairs = (
            ("CCP_DB_PASSWORD", self.ccp_password),
            ("DWH_DB_PASSWORD", self.dwh_password),
            ("CCP_DB_HOST", self.ccp_host),
            ("DWH_DB_HOST", self.dwh_host),
        )
        return "".join("=".join(p) + "\n" for p in pairs)


# ---------------------------------------------------------------------------
# Repo tạm
# ---------------------------------------------------------------------------


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
    except ValueError:
        return False
    return True


class TmpRepo:
    """Repo git tạm; mọi lệnh git ghi chỉ chạy được trên repo này."""

    def __init__(self, root: Path, tmp_path: Path) -> None:
        self.root = root
        self.tmp_path = tmp_path
        self.values = FakeValues()

    def _assert_safe(self) -> None:
        assert _is_within(self.root, self.tmp_path), "repo tạm phải nằm trong tmp_path"
        assert not _is_within(self.root, REPO_ROOT), "không được chạy git ghi trong Git_Repo thật"

    def git(self, *args: str) -> subprocess.CompletedProcess:
        self._assert_safe()
        return subprocess.run(
            ["git", *_IDENTITY, "-c", "commit.gpgsign=false", "-C", str(self.root), *args],
            shell=False,
            capture_output=True,
            check=True,
            timeout=60,
        )

    def write(self, rel: str, text: str) -> None:
        full = self.root / rel
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(text, encoding="utf-8", newline="\n")

    def append(self, rel: str, text: str) -> None:
        with open(self.root / rel, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(text)

    def git_state(self) -> dict[str, bytes]:
        git_dir = self.root / ".git"
        return {
            p.relative_to(git_dir).as_posix(): p.read_bytes() for p in sorted(git_dir.rglob("*")) if p.is_file()
        }

    def snapshot_path(self) -> Path:
        path = self.tmp_path / "snapshot.json"
        path.write_text(json.dumps(self.values.snapshot()), encoding="utf-8")
        return path


def _build_repo(tmp_path: Path, gitignore: str) -> TmpRepo:
    root = tmp_path / "repo"
    root.mkdir()
    repo = TmpRepo(root, tmp_path)
    v = repo.values
    repo.git("-c", "init.defaultBranch=main", "init", "-q")
    repo.write(".gitignore", gitignore)
    repo.write("README.md", "# Repo tạm cho test hygiene Phase 3\n")
    repo.write(".env.example", "CCP_DB_HOST=<host>\n")
    repo.write("etl/etl_pipeline/__init__.py", '"""Gói tạm."""\n')
    repo.write("etl/etl_pipeline/sql/extract_full.sql", "SELECT a, b\nFROM t\nWHERE c = 'ok';\n")
    repo.write("etl/tests/test_dummy.py", "def test_x():\n    assert True\n")
    # Ngoài phạm vi Phase 3: có vi phạm nhưng không thuộc etl/** hay 3 file gốc.
    repo.write(OUT_OF_SCOPE, "\n".join(["# ghi chú", _private_ip(), v.ccp_password, v.schema, ""]))
    # Local-only: Env_File và file trong etl/local/ có vi phạm nhưng không bị quét nội dung.
    repo.write(".env", v.env_text())
    for rel in ETL_LOCAL_FILES:
        repo.write(rel, "\n".join(["x", _private_ip(), v.dwh_password, f"{v.table}.colx", ""]))
    repo.write(PG_VERSION, "16\n")
    repo.git("add", "--", *SCOPE_FILES, OUT_OF_SCOPE)
    repo.git("commit", "-q", "-m", "init")
    return repo


class RecordingRun:
    """Thay ``subprocess.run`` cho ``GitRunner``: ghi argv rồi chạy git thật."""

    def __init__(self) -> None:
        self.argvs: list[list[str]] = []

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        self.argvs.append(list(argv))
        return subprocess.run(argv, **kwargs)


# ---------------------------------------------------------------------------
# Fixtures và tiện ích
# ---------------------------------------------------------------------------


@pytest.fixture
def git_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cô lập git khỏi cấu hình global/system; bỏ biến Secret khỏi môi trường tiến trình."""
    assert shutil.which("git") is not None, "cần git trong PATH cho test @pytest.mark.git"
    for name in (*_REDIRECT_VARS, *_SECRET_ENV_VARS):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")


@pytest.fixture
def tmp_repo(tmp_path: Path, git_env: None) -> TmpRepo:
    return _build_repo(tmp_path, GITIGNORE)


def _run(repo: TmpRepo, reused: Any, recorder: RecordingRun | None = None) -> Any:
    git = None if recorder is None else reused.GitRunner(repo.root, runner=recorder)
    before = repo.git_state()
    result = run_hygiene(repo.root, repo.values.snapshot(), git_runner=git, reused=reused, environ={})
    assert repo.git_state() == before, ".git/ đổi sau run_hygiene"
    _assert_no_values(repr(result.findings) + repr(result.check_results()), repo)
    return result


def _assert_no_values(text: str, repo: TmpRepo) -> None:
    for value in repo.values.all:
        assert value not in text


def _assert_allow_listed(recorder: RecordingRun, repo: TmpRepo, reused: Any) -> None:
    git_guard = reused.git_guard
    assert recorder.argvs, "run_hygiene phải gọi git qua GitRunner"
    fixed = list(git_guard.FIXED_PREFIX)
    seen: set[tuple[str, ...]] = set()
    for argv in recorder.argvs:
        assert argv[0] == "git"
        assert argv[1 : 1 + len(fixed)] == fixed
        i = 1 + len(fixed)
        assert argv[i] == "-C"
        assert os.path.normcase(str(Path(argv[i + 1]).resolve())) == os.path.normcase(str(repo.root.resolve()))
        args = tuple(argv[i + 2 :])
        assert args in git_guard.ALLOWED_GIT, args
        seen.add(args)
    assert seen == set(git_guard.ALLOWED_GIT)


def _triples(result: Any, check_id: str) -> set[tuple[str, int | None, str]]:
    return {(f.file, f.line, f.kind) for f in result.steps[check_id]}


def _statuses(result: Any) -> dict[str, str]:
    return {c.check_id: c.status for c in result.check_results()}


def _check_ignored(repo: TmpRepo, reused: Any, paths: tuple[str, ...]) -> set[str]:
    """Đường dẫn bị ignore theo ``git check-ignore -z --stdin`` (qua GitRunner Phase 1)."""
    stdin = b"".join(p.encode("utf-8") + b"\x00" for p in paths)
    res = reused.GitRunner(repo.root).run(tuple(reused.CHECK_IGNORE), stdin=stdin)
    assert res.ok
    return {p for p in res.stdout.decode("utf-8").split("\x00") if p}


# ---------------------------------------------------------------------------
# run_hygiene
# ---------------------------------------------------------------------------


def test_clean_repo_passes_and_etl_local_ignored(tmp_repo: TmpRepo, reused: Any) -> None:
    recorder = RecordingRun()
    result = _run(tmp_repo, reused, recorder)

    _assert_allow_listed(recorder, tmp_repo, reused)
    assert result.errors == []
    assert result.passed
    assert _statuses(result) == {cid: "PASSED" for cid in CHECK_IDS}
    # Chỉ Phase3_Committable_File được quét; etl/local/** và warehouse/** nằm ngoài phạm vi.
    assert result.files_scanned[H01] == len(SCOPE_FILES)
    assert result.files_scanned[H02] == len(SCOPE_FILES)
    assert result.files_scanned[H03] == 1
    assert result.files_scanned[H04] == len(REQUIRED_IGNORED)
    # .env giả có đủ mật khẩu và host nên không có INFO NO_SECRET_VALUES.
    assert result.steps[H01] == ()
    # git check-ignore xác nhận etl/local/ và Persistent_DWH_Dir bị ignore.
    assert _check_ignored(tmp_repo, reused, (*REQUIRED_IGNORED, RUN_LOG)) == {*REQUIRED_IGNORED, RUN_LOG}


def test_injected_violations_reported_by_file_line(tmp_repo: TmpRepo, reused: Any) -> None:
    v = tmp_repo.values
    other_user = "u" + secrets.token_hex(4)
    other_secret = "s" + secrets.token_hex(8)
    uri = "postgresql" + "://" + other_user + ":" + other_secret + "@" + "db.example.invalid/x"
    leak = "etl/etl_pipeline/leak.py"
    notes = "etl/notes_tmp.md"
    ref = "etl/etl_pipeline/ref.py"
    bad_sql = "etl/etl_pipeline/sql/extract_bad.sql"
    sample_sql = "etl/tests/sample.sql"

    tmp_repo.write(
        leak,
        "\n".join(['"""Module tạm."""', f'ADDR = "{_private_ip()}"', f'VALUE = "{v.dwh_password}"', f'URI = "{uri}"', ""]),
    )
    tmp_repo.write(
        notes,
        "\n".join(
            [
                "# Ghi chú",
                "Đích: " + v.dwh_host,
                "Giá trị: " + v.ccp_password,
                "".join(("pass", "word", ": ", "v", secrets.token_hex(6))),
                "",
            ]
        ),
    )
    tmp_repo.write(ref, "\n".join(['"""Tham chiếu."""', f"S = '{v.schema}'", f"C = '{v.table}.colx'", ""]))
    sql_text = "\n".join(["SELECT a", "FROM t", f"WHERE b = '{v.code}';", ""])
    tmp_repo.write(bad_sql, sql_text)
    tmp_repo.write(sample_sql, sql_text)
    tmp_repo.append("README.md", "Máy: " + _private_ip() + "\n")

    recorder = RecordingRun()
    result = _run(tmp_repo, reused, recorder)

    _assert_allow_listed(recorder, tmp_repo, reused)
    assert not result.passed
    assert _triples(result, H01) == {
        ("README.md", 2, "PRIVATE_IP"),
        (leak, 2, "PRIVATE_IP"),
        (leak, 3, "PASSWORD_VALUE"),
        (leak, 4, "CONNECTION_URI"),
        (notes, 2, "HOST_VALUE"),
        (notes, 3, "PASSWORD_VALUE"),
        (notes, 4, "PASSWORD_ASSIGNMENT"),
    }
    assert _triples(result, H02) == {(ref, 2, "SOURCE_SCHEMA_NAME"), (ref, 3, "SOURCE_COLUMN_REF")}
    # H3 chỉ xét khung SQL trích xuất etl/etl_pipeline/sql/*.sql.
    assert _triples(result, H03) == {(bad_sql, 3, "CODE_VALUE_LITERAL")}
    assert result.steps[H04] == ()
    assert result.steps[H05] == ()
    assert all(f.severity == "ERROR" for f in result.errors)
    assert _statuses(result) == {H01: "FAILED", H02: "FAILED", H03: "FAILED", H04: "PASSED", H05: "PASSED"}


def test_hygiene_command_reports_without_values(tmp_repo: TmpRepo) -> None:
    v = tmp_repo.values
    tmp_repo.write("etl/etl_pipeline/leak.py", f'"""Tạm."""\nVALUE = "{v.dwh_password}"\nS = "{v.schema}"\n')
    lines: list[str] = []

    code = hygiene_command(
        tmp_repo.root,
        apply=False,
        snapshot_path=tmp_repo.snapshot_path(),
        env_path=tmp_repo.root / ".env",
        out=lines.append,
    )

    assert code == 4
    assert lines[-1] == "HYGIENE FAILED"
    assert "ERROR etl/etl_pipeline/leak.py:2 PASSWORD_VALUE" in lines
    assert "ERROR etl/etl_pipeline/leak.py:3 SOURCE_SCHEMA_NAME" in lines
    assert all(_OUT_LINE.match(line) for line in lines[:-1]), lines
    _assert_no_values("\n".join(lines), tmp_repo)


def test_force_added_extract_plan_reported(tmp_repo: TmpRepo, reused: Any) -> None:
    tmp_repo.git("add", "-f", "--", EXTRACT_PLAN)

    result = _run(tmp_repo, reused)

    assert not result.passed
    assert _triples(result, H05) == {(EXTRACT_PLAN, None, "STAGED"), (EXTRACT_PLAN, None, "TRACKED")}
    # File đã tracked không còn được check-ignore báo là ignored.
    assert _triples(result, H04) == {(EXTRACT_PLAN, None, "NOT_IGNORED")}
    # Nội dung etl/local/** không thuộc phạm vi H1/H2 dù đã tracked.
    assert result.steps[H01] == ()
    assert result.steps[H02] == ()


def test_etl_local_not_ignored_reported(tmp_path: Path, git_env: None, reused: Any) -> None:
    repo = _build_repo(tmp_path, GITIGNORE_WITHOUT_ETL_LOCAL)

    result = _run(repo, reused)

    assert not result.passed
    assert _triples(result, H04) == {(EXTRACT_PLAN, None, "NOT_IGNORED"), (CHECKPOINT, None, "NOT_IGNORED")}
    assert _triples(result, H05) == {(p, None, "UNTRACKED_VISIBLE") for p in ETL_LOCAL_FILES}
    # etl/local/** hiện ra trong ls-files --others nhưng vẫn bị loại khỏi phạm vi quét nội dung.
    assert result.steps[H01] == ()
    assert result.steps[H02] == ()
    assert result.files_scanned[H01] == len(SCOPE_FILES)
    assert _statuses(result)[H04] == "FAILED"
    assert _statuses(result)[H05] == "FAILED"


def test_hygiene_command_appends_then_passes(tmp_path: Path, git_env: None, reused: Any) -> None:
    repo = _build_repo(tmp_path, GITIGNORE_WITHOUT_ETL_LOCAL)
    targets = (".gitignore", ".env.example", "README.md")
    before = {rel: (repo.root / rel).read_bytes() for rel in targets}
    git_before = repo.git_state()
    lines: list[str] = []

    code = hygiene_command(
        repo.root,
        apply=True,
        snapshot_path=repo.snapshot_path(),
        env_path=repo.root / ".env",
        out=lines.append,
    )

    assert code == 0, lines
    assert [line for line in lines if line.startswith("APPENDED ")] == [f"APPENDED {rel}" for rel in targets]
    assert lines[-1] == "HYGIENE PASSED"
    _assert_no_values("\n".join(lines), repo)
    after = {rel: (repo.root / rel).read_bytes() for rel in targets}
    for rel in targets:
        assert after[rel].startswith(before[rel]), f"{rel} bị ghi đè"
        assert len(after[rel]) > len(before[rel])
    assert repo.git_state() == git_before
    # Sau khi append, git check-ignore xác nhận etl/local/ bị ignore.
    assert _check_ignored(repo, reused, (*REQUIRED_IGNORED, RUN_LOG)) == {*REQUIRED_IGNORED, RUN_LOG}

    # Lần hai: không append gì thêm, vẫn đạt.
    lines.clear()
    code = hygiene_command(
        repo.root,
        apply=True,
        snapshot_path=repo.snapshot_path(),
        env_path=repo.root / ".env",
        out=lines.append,
    )
    assert code == 0, lines
    assert not any(line.startswith("APPENDED ") for line in lines)
    assert {rel: (repo.root / rel).read_bytes() for rel in targets} == after
