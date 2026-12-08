"""Vệ sinh công bố Phase 5 (``hygiene_p5.run_hygiene``) và Committable_Fingerprint trên repo git tạm (task 9.4).

Fixture ``_build_repo`` tự ``git init`` một repo mới trong ``tmp_path`` (không bao giờ là Git_Repo
thật), dựng bố cục ``ops/dwh_ops/``, ``ops/jobs/``, ``ops/tests/``, ``ops/local/``, ``docs/`` và ghi một
``.env`` giả có giá trị sinh lúc chạy. ``.gitignore`` và ``README.md`` của repo tạm được append phần
Phase 5 bằng ``apply_appends`` trước khi commit. Phase1_Snapshot là snapshot tổng hợp với tên sinh lúc
chạy. Mật khẩu, host, IP, URI kết nối, đường dẫn ổ đĩa, tên schema nguồn, ``<bảng>.<cột>`` và giá trị mã
trong file vi phạm đều được ghép lúc chạy, nên file này không chứa literal nào trong số đó (Req 16.5).

Lệnh git ghi (``init``, ``add``, ``commit``) chỉ do fixture chạy trên repo tạm, với
``GIT_CONFIG_GLOBAL`` trỏ tới ``os.devnull``, ``GIT_CONFIG_NOSYSTEM=1`` và danh tính commit truyền qua
``-c``. Mã được kiểm thử chỉ gọi git qua ``GitRunner`` của Phase 1; test ghi lại argv, xác nhận từng
lệnh thuộc allow-list chỉ đọc (Req 1.5) và byte của toàn bộ ``.git/`` không đổi sau ``run_hygiene``.

**Validates: Requirements 1.5, 13.3, 15.1, 15.4, 15.5, 16.5**
"""

from __future__ import annotations

import os
import random
import secrets
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from dwh_ops.fingerprint import committable_entries, fingerprint
from dwh_ops.hygiene_p5 import GITIGNORE_PATTERN, README_HEADING, REQUIRED_IGNORED, apply_appends, run_hygiene
from dwh_ops.paths import REPO_ROOT

pytestmark = pytest.mark.git

_BASE_IGNORE = (
    ".env",
    ".env.*",
    "!.env.example",
    "docs/*.md",
    "discovery/output/",
    "warehouse/local/",
    "etl/local/",
    "analytics/local/",
    # Env_Local_Root của stg/uat (dwh-env-config Req 11.1), như `.gitignore` thật.
    "discovery/output.*/",
    "warehouse/local.*/",
    "etl/local.*/",
    "analytics/local.*/",
    "ops/local.*/",
    "/docs.*/",
)
BASE_GITIGNORE = "\n".join([*_BASE_IGNORE, ""])

BS = chr(92)
LOOPBACK_NAME = "local" + "host"
IPV6_LOOPBACK = ":" * 2 + "1"

# Phần trước mục Phase 5 của README.md đã được phase trước nghiệm thu: tên loopback ở đây không bị
# quy tắc riêng Phase 5 báo.
BASE_README = "# Repo tạm cho test hygiene Phase 5\n\nPhase trước: máy chủ " + LOOPBACK_NAME + "\n"

OUT_OF_SCOPE = "etl/notes.md"
HISTORY = "ops/local/run_history.jsonl"
LOCAL_GUIDE = "docs/OPERATION_GUIDE.md"
JOB_JSON = "ops/jobs/daily_chain.json"
OPS_README = "ops/README.md"
SQL_FILE = "ops/dwh_ops/sql/recon_tmp.sql"
TEST_FILE = "ops/tests/test_dummy.py"
PKG_INIT = "ops/dwh_ops/__init__.py"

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
    "DWH_DB_USER",
)
_IDENTITY = ("-c", "user.name=hygiene-test", "-c", "user.email=hygiene-test@example.invalid")


# ---------------------------------------------------------------------------
# Giá trị giả sinh lúc chạy
# ---------------------------------------------------------------------------


def _dotted(*octets: int) -> str:
    return ".".join(str(o) for o in octets)


def _private_ip() -> str:
    rnd = random.Random(secrets.randbits(32))
    return _dotted(10, rnd.randint(0, 255), rnd.randint(0, 255), rnd.randint(1, 254))


def _public_ip() -> str:
    """IPv4 thuộc TEST-NET-2 (không private), ghép lúc chạy."""
    return _dotted(198, 51, 100, random.Random(secrets.randbits(32)).randint(1, 254))


class FakeValues:
    """Mật khẩu, host, tên nguồn, giá trị mã giả; chỉ tồn tại trong bộ nhớ test và repo tạm."""

    def __init__(self) -> None:
        self.ccp_password = "Zq" + secrets.token_hex(12)
        self.ccp_host = "h" + secrets.token_hex(8) + ".invalid"
        self.schema = "srcx_" + secrets.token_hex(4)
        self.table = "tblx_" + secrets.token_hex(4)
        self.code = "CDX" + secrets.token_hex(4).upper()
        self.uri_user = "u" + secrets.token_hex(4)
        self.uri_secret = "s" + secrets.token_hex(8)
        self.assigned = "v" + secrets.token_hex(6)
        self.private_ip = _private_ip()
        self.public_ip = _public_ip()
        self.drive_path = "D" + ":" + BS + "w" + secrets.token_hex(4) + BS + "repo"
        self.home_path = "/" + "home" + "/" + "n" + secrets.token_hex(3)

    @property
    def all(self) -> tuple[str, ...]:
        return (
            self.ccp_password,
            self.ccp_host,
            self.schema,
            self.table,
            self.code,
            self.uri_user,
            self.uri_secret,
            self.assigned,
            self.private_ip,
            self.public_ip,
            self.drive_path,
            self.home_path,
        )

    def snapshot(self) -> dict[str, Any]:
        return {
            "source_schema": self.schema,
            "core_tables": {self.table: {"columns": []}},
            "allcode": {"values": [{"cdval": self.code}]},
        }

    def env_text(self) -> str:
        pairs = (("CCP_DB_PASSWORD", self.ccp_password), ("CCP_DB_HOST", self.ccp_host))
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

    def git(self, *args: str) -> subprocess.CompletedProcess:
        assert _is_within(self.root, self.tmp_path), "repo tạm phải nằm trong tmp_path"
        assert not _is_within(self.root, REPO_ROOT), "không được chạy git ghi trong Git_Repo thật"
        assert args[0] in ("init", "add", "commit", "-c"), args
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

    def read(self, rel: str) -> str:
        return (self.root / rel).read_text(encoding="utf-8")

    def append(self, rel: str, text: str) -> int:
        """Append ``text`` (một dòng, có ``\\n`` cuối); trả số dòng của dòng vừa thêm."""
        before = self.read(rel)
        assert before.endswith("\n")
        with open(self.root / rel, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        return before.count("\n") + 1

    def git_state(self) -> dict[str, bytes]:
        git_dir = self.root / ".git"
        return {
            p.relative_to(git_dir).as_posix(): p.read_bytes() for p in sorted(git_dir.rglob("*")) if p.is_file()
        }


def _clean_files() -> dict[str, str]:
    return {
        PKG_INIT: '"""Gói tạm."""\n',
        JOB_JSON: '{"job": "daily_chain", "steps": [{"id": "health", "timeout_s": 600}]}\n',
        OPS_README: "# Vận hành\n\nChạy `dwh_ops plan` trong thư mục `ops`, log ở `ops/local/runs/`.\n",
        SQL_FILE: "-- qid: tmp\nSELECT count(*) AS n FROM {schema}.{table};\n",
        TEST_FILE: "def test_x():\n    assert True\n",
    }


SCOPE_FILES = (".gitignore", "README.md", *sorted(_clean_files()))


def _build_repo(tmp_path: Path, *, append_phase5: bool = True) -> TmpRepo:
    root = tmp_path / "repo"
    root.mkdir()
    repo = TmpRepo(root, tmp_path)
    v = repo.values
    repo.git("-c", "init.defaultBranch=main", "init", "-q")
    repo.write(".gitignore", BASE_GITIGNORE)
    repo.write("README.md", BASE_README)
    if append_phase5:
        assert apply_appends(root) == (".gitignore", "README.md")
    for rel, text in _clean_files().items():
        repo.write(rel, text)
    # Ngoài phạm vi Phase 5: có vi phạm nhưng không bị quét.
    repo.write(OUT_OF_SCOPE, "\n".join(["# ghi chú", v.private_ip, v.ccp_password, v.schema, v.drive_path, ""]))
    # Local_Only_Artifact: có vi phạm nhưng bị ignore (khi đã append) và không bị quét nội dung.
    repo.write(".env", v.env_text())
    repo.write(HISTORY, '{"x": "' + v.private_ip + '", "p": "' + v.drive_path.replace(BS, BS * 2) + '"}\n')
    repo.write(LOCAL_GUIDE, f"Git_Repo: {v.drive_path}\nDWH: {LOOPBACK_NAME}\n")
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
    return _build_repo(tmp_path)


def _assert_allow_listed(recorder: RecordingRun, repo: TmpRepo, reused: Any) -> None:
    git_guard = reused.git_guard
    assert recorder.argvs, "mã được kiểm thử phải gọi git qua GitRunner"
    fixed = list(git_guard.FIXED_PREFIX)
    for argv in recorder.argvs:
        assert argv[0] == "git"
        assert argv[1 : 1 + len(fixed)] == fixed
        i = 1 + len(fixed)
        assert argv[i] == "-C"
        assert os.path.normcase(str(Path(argv[i + 1]).resolve())) == os.path.normcase(str(repo.root.resolve()))
        args = tuple(argv[i + 2 :])
        assert args in git_guard.ALLOWED_GIT, args
        assert args[0] in ("status", "ls-files", "check-ignore"), args


def _assert_no_values(text: str, repo: TmpRepo) -> None:
    for value in repo.values.all:
        assert value not in text


def _run(repo: TmpRepo, reused: Any, *, apply_append: bool = False) -> Any:
    rec = RecordingRun()
    runner = reused.GitRunner(repo.root, runner=rec)
    before = repo.git_state()
    result = run_hygiene(
        repo.root, repo.values.snapshot(), git_runner=runner, apply_append=apply_append, reused=reused, environ={}
    )
    assert repo.git_state() == before, ".git/ đổi sau run_hygiene"
    _assert_allow_listed(rec, repo, reused)
    _assert_no_values(repr(result), repo)
    _assert_no_values("\n".join(f.render() for f in result.findings), repo)
    return result


def _triples(result: Any) -> set[tuple[str, int | None, str]]:
    return {(f.file, f.line, f.kind) for f in result.findings}


def _check_ignored(repo: TmpRepo, reused: Any, paths: tuple[str, ...]) -> set[str]:
    """Đường dẫn bị ignore theo ``git check-ignore -z --stdin`` (qua GitRunner Phase 1)."""
    stdin = b"".join(p.encode("utf-8") + b"\x00" for p in paths)
    res = reused.GitRunner(repo.root).run(tuple(reused.git_guard.CHECK_IGNORE), stdin=stdin)
    assert res.ok
    return {p for p in res.stdout.decode("utf-8").split("\x00") if p}


# ---------------------------------------------------------------------------
# Repo sạch
# ---------------------------------------------------------------------------


def test_clean_repo_has_no_findings_and_local_only_ignored(tmp_repo: TmpRepo, reused: Any) -> None:
    result = _run(tmp_repo, reused)

    assert result.findings == ()
    assert result.appended == ()
    assert result.ignored_ok is True
    # git check-ignore xác nhận cả 7 Local_Only_Artifact bắt buộc của mỗi môi trường dev, stg, uat bị bỏ
    # qua (Req 15.4; dwh-env-config Req 11.2).
    assert len(REQUIRED_IGNORED) == 21
    assert _check_ignored(tmp_repo, reused, REQUIRED_IGNORED) == set(REQUIRED_IGNORED)
    assert _check_ignored(tmp_repo, reused, (HISTORY, LOCAL_GUIDE, ".env")) == {HISTORY, LOCAL_GUIDE, ".env"}


# ---------------------------------------------------------------------------
# Vi phạm được chèn
# ---------------------------------------------------------------------------


def test_injected_violations_reported_by_file_line_kind(tmp_repo: TmpRepo, reused: Any) -> None:
    v = tmp_repo.values
    uri = "postgresql" + "://" + v.uri_user + ":" + v.uri_secret + "@" + "db.example.invalid/x"
    assignment = "".join(("pass", "word", ": ", v.assigned))
    leak = "ops/dwh_ops/leak.py"

    tmp_repo.write(
        leak,
        "\n".join(
            [
                '"""Module tạm."""',
                f'ADDR = "{v.private_ip}"',
                f'VALUE = "{v.ccp_password}"',
                f'URI = "{uri}"',
                f'H = "{LOOPBACK_NAME}"',
                f'P = "{v.public_ip}"',
                f'D = r"{v.drive_path}"',
                f"S = '{v.schema}'",
                f"C = '{v.table}.colx'",
                "N = '" + v.ccp_host + "'",
                f'V6 = "[{IPV6_LOOPBACK}]"',
                f'HOME = "{v.home_path}"',
                "",
            ]
        ),
    )
    sql_line = tmp_repo.append(SQL_FILE, f"-- {v.code}\nSELECT 1 WHERE side = '{v.code}';\n") + 1
    md_line = tmp_repo.append(OPS_README, assignment + "\n")
    json_line = tmp_repo.append(JOB_JSON, '{"side": "' + v.code + '"}\n')
    readme_line = tmp_repo.append("README.md", "Máy: " + v.private_ip + "\n")
    gitignore_line = tmp_repo.append(".gitignore", "# " + v.schema + "\n")

    result = _run(tmp_repo, reused)

    assert _triples(result) == {
        (leak, 2, "PRIVATE_IP"),
        (leak, 2, "HOST_LITERAL"),
        (leak, 3, "PASSWORD_VALUE"),
        (leak, 4, "CONNECTION_URI"),
        (leak, 5, "HOST_LITERAL"),
        (leak, 6, "HOST_LITERAL"),
        (leak, 7, "LOCAL_PATH"),
        (leak, 8, "SOURCE_SCHEMA_NAME"),
        (leak, 9, "SOURCE_COLUMN_REF"),
        (leak, 10, "HOST_VALUE"),
        (leak, 11, "HOST_LITERAL"),
        (leak, 12, "LOCAL_PATH"),
        (OPS_README, md_line, "PASSWORD_ASSIGNMENT"),
        (SQL_FILE, sql_line, "CODE_VALUE_LITERAL"),
        (JOB_JSON, json_line, "CODE_VALUE_LITERAL"),
        ("README.md", readme_line, "PRIVATE_IP"),
        ("README.md", readme_line, "HOST_LITERAL"),
        (".gitignore", gitignore_line, "SOURCE_SCHEMA_NAME"),
    }
    # Finding chỉ có file, dòng, loại (Req 15.5).
    for f in result.findings:
        assert set(vars(f)) == {"file", "line", "kind"}
    # File ngoài phạm vi và Local_Only_Artifact không bị quét; tên loopback ở phần README của phase
    # trước không bị quy tắc riêng Phase 5 báo.
    reported = {f.file for f in result.findings}
    assert not reported & {OUT_OF_SCOPE, HISTORY, LOCAL_GUIDE, ".env"}
    assert ("README.md", 3, "HOST_LITERAL") not in _triples(result)
    assert result.ignored_ok is True


# ---------------------------------------------------------------------------
# .gitignore chưa append
# ---------------------------------------------------------------------------


def test_not_appended_reports_not_ignored_and_local_only_visible(
    tmp_path: Path, git_env: None, reused: Any
) -> None:
    repo = _build_repo(tmp_path, append_phase5=False)
    before = {rel: repo.read(rel) for rel in (".gitignore", "README.md")}

    result = _run(repo, reused, apply_append=False)

    ops_local = {p for p in REQUIRED_IGNORED if p.startswith(GITIGNORE_PATTERN)}
    assert len(ops_local) == 6
    assert _triples(result) == {
        *((p, None, "NOT_IGNORED") for p in ops_local),
        (HISTORY, None, "LOCAL_ONLY_VISIBLE"),
    }
    assert result.ignored_ok is False
    assert result.appended == ()
    assert {rel: repo.read(rel) for rel in before} == before


def test_apply_append_then_passes_and_is_idempotent(tmp_path: Path, git_env: None, reused: Any) -> None:
    repo = _build_repo(tmp_path, append_phase5=False)
    before = {rel: repo.read(rel) for rel in (".gitignore", "README.md")}

    first = _run(repo, reused, apply_append=True)

    assert first.appended == (".gitignore", "README.md")
    assert first.findings == ()
    assert first.ignored_ok is True
    after = {rel: repo.read(rel) for rel in before}
    for rel in before:
        assert after[rel].startswith(before[rel]), f"{rel} bị ghi đè"
    assert GITIGNORE_PATTERN in after[".gitignore"].splitlines()
    assert README_HEADING in after["README.md"].splitlines()
    assert _check_ignored(repo, reused, REQUIRED_IGNORED) == set(REQUIRED_IGNORED)

    second = _run(repo, reused, apply_append=True)
    assert second.appended == ()
    assert second.findings == ()
    assert {rel: repo.read(rel) for rel in before} == after


# ---------------------------------------------------------------------------
# Committable_Fingerprint (Req 13.3)
# ---------------------------------------------------------------------------


def _fp(repo: TmpRepo, reused: Any) -> tuple[str, list[str]]:
    rec = RecordingRun()
    entries = committable_entries(repo.root, reused.GitRunner(repo.root, runner=rec))
    _assert_allow_listed(rec, repo, reused)
    return fingerprint(entries), [p for p, _ in entries]


def test_fingerprint_changes_when_committable_file_changes(tmp_repo: TmpRepo, reused: Any) -> None:
    before_git = tmp_repo.git_state()
    fp1, paths = _fp(tmp_repo, reused)
    assert set(SCOPE_FILES) | {OUT_OF_SCOPE} <= set(paths)
    assert not {HISTORY, LOCAL_GUIDE, ".env"} & set(paths)

    # Xác định: hai lần tính liền nhau cho cùng kết quả.
    assert _fp(tmp_repo, reused)[0] == fp1

    # Sửa Local_Only_Artifact không đổi fingerprint.
    tmp_repo.write(HISTORY, '{"run_id": "r2"}\n')
    assert _fp(tmp_repo, reused)[0] == fp1

    # Sửa một Committable_File (đã track) → fingerprint đổi.
    tmp_repo.append(TEST_FILE, "# đổi\n")
    fp2, _ = _fp(tmp_repo, reused)
    assert fp2 != fp1

    # File mới chưa track nhưng không bị ignore cũng được tính.
    tmp_repo.write("ops/dwh_ops/new_mod.py", "X = 1\n")
    fp3, paths3 = _fp(tmp_repo, reused)
    assert "ops/dwh_ops/new_mod.py" in paths3
    assert fp3 not in (fp1, fp2)

    assert tmp_repo.git_state() == before_git, ".git/ đổi sau committable_entries"
