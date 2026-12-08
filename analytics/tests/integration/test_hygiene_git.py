"""Vệ sinh công bố Phase 4 (``hygiene_p4.run_hygiene``) trên repo git tạm với git thật (task 9.3).

Fixture ``_build_repo`` tự ``git init`` một repo mới trong ``tmp_path`` (không bao giờ là Git_Repo
thật), dựng bố cục ``analytics/dwh_analytics/``, ``analytics/powerbi/``, ``analytics/tests/``,
``analytics/local/``, ``warehouse/migrations/``, ``docs/`` và ghi một ``.env`` giả có giá trị sinh lúc
chạy. ``.gitignore`` và ``README.md`` của repo tạm được append phần Phase 4 bằng ``apply_appends``
trước khi commit. Phase1_Snapshot là snapshot tổng hợp với tên sinh lúc chạy. Mật khẩu, host, IP,
URI kết nối, tên schema nguồn, ``<bảng>.<cột>`` và giá trị mã trong file vi phạm đều được ghép lúc
chạy, nên file test này không chứa literal nào trong số đó (Req 14.5).

Lệnh git ghi (``init``, ``add``, ``commit``) chỉ do fixture chạy trên repo tạm, với
``GIT_CONFIG_GLOBAL`` trỏ tới ``os.devnull``, ``GIT_CONFIG_NOSYSTEM=1`` và danh tính commit truyền
qua ``-c``. Mã được kiểm thử chỉ gọi git qua ``GitRunner`` của Phase 1; test ghi lại argv, xác nhận
từng lệnh thuộc allow-list chỉ đọc và byte của toàn bộ ``.git/`` không đổi sau ``run_hygiene``.

**Validates: Requirements 1.4, 13.1, 13.4, 13.5, 14.5**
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

from dwh_analytics.hygiene_p4 import (
    GITIGNORE_PATTERN,
    README_HEADING,
    REQUIRED_IGNORED,
    apply_appends,
    run_hygiene,
)
from dwh_analytics.paths import REPO_ROOT

pytestmark = pytest.mark.git

_BASE_IGNORE = (
    ".env",
    ".env.*",
    "!.env.example",
    "docs/*.md",
    "discovery/output/",
    "warehouse/local/",
    "etl/local/",
    # Env_Local_Root của stg/uat (dwh-env-config Req 11.1), như `.gitignore` thật.
    "discovery/output.*/",
    "warehouse/local.*/",
    "etl/local.*/",
    "analytics/local.*/",
    "/docs.*/",
)
BASE_GITIGNORE = "\n".join([*_BASE_IGNORE, ""])
BASE_README = "# Repo tạm cho test hygiene Phase 4\n"

VIEW_MIGRATION = "warehouse/migrations/007_create_analytics_views.sql"
OTHER_MIGRATION = "warehouse/migrations/001_tmp.sql"  # ngoài phạm vi Phase 4
TEST_MIGRATION_SET = "warehouse/tests/unit/test_migration_set.py"
OUT_OF_SCOPE = "etl/notes.md"
KPI_RESULTS = "analytics/local/kpi_results.json"
LOCAL_GUIDE = "docs/POWER_BI_GUIDE.md"

CONNECTION_PQ = "analytics/powerbi/connection_template.pq"
MEASURES_DAX = "analytics/powerbi/measures.dax"
POWERBI_README = "analytics/powerbi/README.md"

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


# ---------------------------------------------------------------------------
# Giá trị giả sinh lúc chạy
# ---------------------------------------------------------------------------


def _dotted(*octets: int) -> str:
    return ".".join(str(o) for o in octets)


def _private_ip() -> str:
    """IPv4 thuộc dải 10/8, ghép từ số nguyên lúc chạy."""
    rnd = random.Random(secrets.randbits(32))
    return _dotted(10, rnd.randint(0, 255), rnd.randint(0, 255), rnd.randint(1, 254))


def _public_ip() -> str:
    """IPv4 thuộc TEST-NET-2 (không private), ghép lúc chạy."""
    return _dotted(198, 51, 100, random.Random(secrets.randbits(32)).randint(1, 254))


LOOPBACK_NAME = "local" + "host"
IPV6_LOOPBACK = ":" * 2 + "1"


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
        self.uri_user = "u" + secrets.token_hex(4)
        self.uri_secret = "s" + secrets.token_hex(8)
        self.assigned = "v" + secrets.token_hex(6)
        self.private_ip = _private_ip()
        self.public_ip = _public_ip()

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
            self.uri_user,
            self.uri_secret,
            self.assigned,
            self.private_ip,
            self.public_ip,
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


# Phase4_Committable_File sạch của repo tạm.
def _clean_files() -> dict[str, str]:
    return {
        "analytics/dwh_analytics/__init__.py": '"""Gói tạm."""\n',
        "analytics/view_manifest.json": '{"format": "dwh-view-manifest", "views": []}\n',
        CONNECTION_PQ: "\n".join(
            [
                "// query: v_calendar",
                "let",
                "    Source = PostgreSQL.Database(DwhServer, DwhDatabase),",
                '    Data = Source{[Schema = "mart", Item = "v_calendar"]}[Data]',
                "in",
                "    Data",
                "",
            ]
        ),
        MEASURES_DAX: "Số lệnh = SUM(v_powerbi_trading_overview[order_count])\n",
        POWERBI_README: "# Hướng dẫn Power BI\n\nTạo tham số DwhServer và DwhDatabase.\n",
        "analytics/tests/test_dummy.py": "def test_x():\n    assert True\n",
        VIEW_MIGRATION: "CREATE SCHEMA IF NOT EXISTS mart;\nCOMMENT ON SCHEMA mart IS 'Tầng phân tích';\n",
        TEST_MIGRATION_SET: '"""Test tạm."""\n',
    }


SCOPE_FILES = (".gitignore", "README.md", *sorted(_clean_files()))


def _build_repo(tmp_path: Path, *, append_phase4: bool = True) -> TmpRepo:
    root = tmp_path / "repo"
    root.mkdir()
    repo = TmpRepo(root, tmp_path)
    v = repo.values
    repo.git("-c", "init.defaultBranch=main", "init", "-q")
    repo.write(".gitignore", BASE_GITIGNORE)
    repo.write("README.md", BASE_README)
    if append_phase4:
        assert apply_appends(root) == (".gitignore", "README.md")
    for rel, text in _clean_files().items():
        repo.write(rel, text)
    # Ngoài phạm vi Phase 4: có vi phạm nhưng không bị quét.
    repo.write(OUT_OF_SCOPE, "\n".join(["# ghi chú", v.private_ip, v.ccp_password, v.schema, ""]))
    repo.write(OTHER_MIGRATION, f"COMMENT ON TABLE dwh.t IS '{v.code}';\n")
    # Local_Only_Artifact: có vi phạm nhưng bị ignore (khi đã append) và không bị quét nội dung.
    repo.write(".env", v.env_text())
    repo.write(KPI_RESULTS, "\n".join(["{", f'"x": "{v.private_ip}", "y": "{v.dwh_password}"', "}", ""]))
    repo.write(LOCAL_GUIDE, f"DwhServer = {LOOPBACK_NAME}:5432\n")
    repo.git("add", "--", *SCOPE_FILES, OUT_OF_SCOPE, OTHER_MIGRATION)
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


def _run(
    repo: TmpRepo,
    reused: Any,
    *,
    snapshot: Any = "default",
    apply_append: bool = False,
    recorder: RecordingRun | None = None,
) -> Any:
    rec = recorder if recorder is not None else RecordingRun()
    runner = reused.GitRunner(repo.root, runner=rec)
    snap = repo.values.snapshot() if snapshot == "default" else snapshot
    before = repo.git_state()
    result = run_hygiene(
        repo.root, snap, git_runner=runner, apply_append=apply_append, reused=reused, environ={}
    )
    assert repo.git_state() == before, ".git/ đổi sau run_hygiene"
    _assert_allow_listed(rec, repo, reused)
    _assert_no_values(repr(result), repo)
    return result


def _assert_no_values(text: str, repo: TmpRepo) -> None:
    for value in repo.values.all:
        assert value not in text


def _assert_allow_listed(recorder: RecordingRun, repo: TmpRepo, reused: Any) -> None:
    git_guard = reused.git_guard
    assert recorder.argvs, "run_hygiene phải gọi git qua GitRunner"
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
    # git check-ignore xác nhận cả 6 Local_Only_Artifact bắt buộc của mỗi môi trường dev, stg, uat bị bỏ
    # qua (Req 13.4; Dashboard_HTML Req 13.2; dwh-env-config Req 11.2).
    assert len(REQUIRED_IGNORED) == 18
    assert "analytics/local/dashboard/index.html" in REQUIRED_IGNORED
    assert _check_ignored(tmp_repo, reused, REQUIRED_IGNORED) == set(REQUIRED_IGNORED)
    # File local-only đang tồn tại không hiện trong danh sách Committable.
    assert _check_ignored(tmp_repo, reused, (KPI_RESULTS, LOCAL_GUIDE, ".env")) == {KPI_RESULTS, LOCAL_GUIDE, ".env"}


# ---------------------------------------------------------------------------
# Vi phạm được chèn
# ---------------------------------------------------------------------------


def test_injected_violations_reported_by_file_line_kind(tmp_repo: TmpRepo, reused: Any) -> None:
    v = tmp_repo.values
    uri = "postgresql" + "://" + v.uri_user + ":" + v.uri_secret + "@" + "db.example.invalid/x"
    assignment = "".join(("pass", "word", ": ", v.assigned))
    leak = "analytics/dwh_analytics/leak.py"
    notes = "analytics/notes_tmp.md"
    ref = "analytics/tests/ref_tmp.py"
    bad_pq = "analytics/powerbi/bad.pq"
    bad_dax = "analytics/powerbi/bad.dax"

    tmp_repo.write(
        leak,
        "\n".join(
            [
                '"""Module tạm."""',
                f'ADDR = "{v.private_ip}"',
                f'VALUE = "{v.ccp_password}"',
                f'URI = "{uri}"',
                # Ngoài analytics/powerbi/: IP công khai và tên loopback không phải vi phạm.
                f'H = "{LOOPBACK_NAME}"',
                f'P = "{v.public_ip}"',
                "",
            ]
        ),
    )
    tmp_repo.write(
        notes,
        "\n".join(
            [
                "# Ghi chú",
                "Nguồn: " + v.ccp_host,
                "Đích: " + v.dwh_host,
                "Giá trị: " + v.dwh_password,
                assignment,
                "",
            ]
        ),
    )
    tmp_repo.write(ref, "\n".join(['"""Tham chiếu."""', f"S = '{v.schema}'", f"C = '{v.table}.colx'", ""]))
    tmp_repo.write(
        bad_pq,
        "\n".join(
            [
                "let",
                f'    Source = PostgreSQL.Database("{v.public_ip}", DwhDatabase),',
                f'    S2 = PostgreSQL.Database("{LOOPBACK_NAME}", DwhDatabase),',
                f'    S3 = PostgreSQL.Database("[{IPV6_LOOPBACK}]", DwhDatabase),',
                f'    S4 = PostgreSQL.Database("{v.private_ip}", DwhDatabase),',
                f'    Rows = Table.SelectRows(Source, each [side_code] = "{v.code}")',
                "in",
                "    Rows",
                "",
            ]
        ),
    )
    tmp_repo.write(
        bad_dax,
        "\n".join(
            [
                "M1 = SUM(v_member_activity[exec_qty])",
                f'M2 = CALCULATE([M1], v_member_activity[member_code] = "{v.code}")',
                f'// ví dụ "{v.code}"',
                "",
            ]
        ),
    )
    sql_line = tmp_repo.append(VIEW_MIGRATION, f"COMMENT ON VIEW mart.v_tmp IS '{v.code}';\n")
    readme_line = tmp_repo.append("README.md", "Máy: " + v.private_ip + "\n")
    gitignore_line = tmp_repo.append(".gitignore", "# " + v.schema + "\n")

    result = _run(tmp_repo, reused)

    assert _triples(result) == {
        (leak, 2, "PRIVATE_IP"),
        (leak, 3, "PASSWORD_VALUE"),
        (leak, 4, "CONNECTION_URI"),
        (notes, 2, "HOST_VALUE"),
        (notes, 3, "HOST_VALUE"),
        (notes, 4, "PASSWORD_VALUE"),
        (notes, 5, "PASSWORD_ASSIGNMENT"),
        (ref, 2, "SOURCE_SCHEMA_NAME"),
        (ref, 3, "SOURCE_COLUMN_REF"),
        (bad_pq, 2, "HOST_LITERAL"),
        (bad_pq, 3, "HOST_LITERAL"),
        (bad_pq, 4, "HOST_LITERAL"),
        (bad_pq, 5, "HOST_LITERAL"),
        (bad_pq, 5, "PRIVATE_IP"),
        (bad_pq, 6, "CODE_VALUE_LITERAL"),
        (bad_dax, 2, "CODE_VALUE_LITERAL"),
        (bad_dax, 3, "CODE_VALUE_LITERAL"),
        (VIEW_MIGRATION, sql_line, "CODE_VALUE_LITERAL"),
        ("README.md", readme_line, "PRIVATE_IP"),
        (".gitignore", gitignore_line, "SOURCE_SCHEMA_NAME"),
    }
    # Finding chỉ có file, dòng, loại (Req 13.5).
    for f in result.findings:
        assert set(vars(f)) == {"file", "line", "kind"}
    # File ngoài phạm vi và Local_Only_Artifact không bị quét.
    reported = {f.file for f in result.findings}
    assert not reported & {OUT_OF_SCOPE, OTHER_MIGRATION, KPI_RESULTS, LOCAL_GUIDE, ".env"}
    assert result.ignored_ok is True


def test_snapshot_missing_or_invalid_still_scans_secrets(tmp_repo: TmpRepo, reused: Any) -> None:
    v = tmp_repo.values
    leak = "analytics/dwh_analytics/leak.py"
    tmp_repo.write(leak, "\n".join(['"""Tạm."""', f'VALUE = "{v.dwh_password}"', f'S = "{v.schema}"', ""]))

    missing = _run(tmp_repo, reused, snapshot=None)
    invalid = _run(tmp_repo, reused, snapshot={"source_schema": v.schema})

    snapshot_rel = "discovery/output/ccp_snapshot.json"
    assert _triples(missing) == {(snapshot_rel, None, "SNAPSHOT_MISSING"), (leak, 2, "PASSWORD_VALUE")}
    assert _triples(invalid) == {(snapshot_rel, None, "SNAPSHOT_INVALID"), (leak, 2, "PASSWORD_VALUE")}


# ---------------------------------------------------------------------------
# .gitignore chưa append
# ---------------------------------------------------------------------------


def test_not_appended_reports_not_ignored_and_local_only_visible(
    tmp_path: Path, git_env: None, reused: Any
) -> None:
    repo = _build_repo(tmp_path, append_phase4=False)
    before = {rel: repo.read(rel) for rel in (".gitignore", "README.md")}

    result = _run(repo, reused, apply_append=False)

    analytics_local = {p for p in REQUIRED_IGNORED if p.startswith(GITIGNORE_PATTERN)}
    assert len(analytics_local) == 5
    assert _triples(result) == {
        *((p, None, "NOT_IGNORED") for p in analytics_local),
        (KPI_RESULTS, None, "LOCAL_ONLY_VISIBLE"),
    }
    assert result.ignored_ok is False
    assert result.appended == ()
    # apply_append=False không ghi file nào.
    assert {rel: repo.read(rel) for rel in before} == before


def test_apply_append_then_passes_and_is_idempotent(tmp_path: Path, git_env: None, reused: Any) -> None:
    repo = _build_repo(tmp_path, append_phase4=False)
    before = {rel: repo.read(rel) for rel in (".gitignore", "README.md")}

    first = _run(repo, reused, apply_append=True)

    assert first.appended == (".gitignore", "README.md")
    assert first.findings == ()
    assert first.ignored_ok is True
    after = {rel: repo.read(rel) for rel in before}
    for rel in before:
        assert after[rel].startswith(before[rel]), f"{rel} bị ghi đè"
        assert len(after[rel]) > len(before[rel])
    assert GITIGNORE_PATTERN in after[".gitignore"].splitlines()
    assert README_HEADING in after["README.md"].splitlines()
    assert _check_ignored(repo, reused, REQUIRED_IGNORED) == set(REQUIRED_IGNORED)

    second = _run(repo, reused, apply_append=True)
    assert second.appended == ()
    assert second.findings == ()
    assert {rel: repo.read(rel) for rel in before} == after
