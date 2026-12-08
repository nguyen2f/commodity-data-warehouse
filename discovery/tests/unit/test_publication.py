"""Unit test cho ``dwh_discovery.publication`` với ``FakeGitRunner`` (không gọi git thật)."""

from __future__ import annotations

from pathlib import Path

from dwh_discovery import publication as pub
from dwh_discovery.git_guard import CHECK_IGNORE, GitRunner
from dwh_discovery.models import PublicationFinding, PublicationInputs, StatusEntry
from tests.conftest import FakeGitRunner


def _nul(*paths: str) -> bytes:
    return b"".join(p.encode() + b"\x00" for p in paths)


def _ip(*octets: int) -> str:
    # Ghép IP lúc chạy để file test không chứa literal IP.
    return ".".join(str(o) for o in octets)


# ---------------------------------------------------------------------------
# Hàm thuần
# ---------------------------------------------------------------------------


def test_is_local_only_path() -> None:
    yes = [".env", ".env.local", "sub/.env", "docs/SOURCE_SCHEMA.md", "docs\\X.md",
           "discovery/output/x.json", "discovery/output/confirmed_meanings.json", "discovery/output/a/b.csv",
           # Env_Local_Root của stg/uat (dwh-env-config Req 11.2): mọi file dưới thư mục anh em.
           "docs.stg/SOURCE_SCHEMA.md", "docs.uat/sub/x.json", "discovery/output.stg/x.json",
           "discovery/output.uat/confirmed_meanings.json"]
    no = [".env.example", "docs/.gitkeep", "docs/sub/X.md", "docs/.md", "README.md",
          "discovery/sql/Q01.sql", "discovery/output/", "discovery/outputx/a.json", "plan.md",
          "docs.stg/", "discovery/output.stg/", "sub/docs.stg/X.md"]
    assert all(pub.is_local_only_path(p) for p in yes)
    assert not any(pub.is_local_only_path(p) for p in no)


def test_parse_nul_list() -> None:
    assert pub.parse_nul_list(b"") == []
    assert pub.parse_nul_list(_nul("a b.txt", "docs/X.md")) == ["a b.txt", "docs/X.md"]


def test_parse_status_z_rename_has_two_paths() -> None:
    out = b"?? docs/A.md\x00R  new.txt\x00old.txt\x00 M README.md\x00C  c2\x00c1\x00A  .env\x00"
    entries = pub.parse_status_z(out)
    assert entries == [
        StatusEntry("?", "?", "docs/A.md", None),
        StatusEntry("R", " ", "new.txt", "old.txt"),
        StatusEntry(" ", "M", "README.md", None),
        StatusEntry("C", " ", "c2", "c1"),
        StatusEntry("A", " ", ".env", None),
    ]


def test_evaluate_reference_cases() -> None:
    content = [PublicationFinding("src.py", 3, "PRIVATE_IP", "ERROR")]
    inputs = PublicationInputs(
        committable_files=["src.py", "README.md"],
        content_findings=content,
        local_only_present=["docs/A.md", "discovery/output/confirmed_meanings.json"],
        ignored={"discovery/output/confirmed_meanings.json", ".env.example"},
        tracked=["README.md", "docs/B.md"],
        status=[
            StatusEntry("?", "?", "docs/A.md", None),
            StatusEntry("R", " ", "moved.txt", "discovery/output/x.json"),
            StatusEntry("?", "?", "notes.txt", None),
        ],
        git_ok=True,
    )
    res = pub.evaluate(inputs)
    kinds = {(f.kind, f.file, f.line, f.severity) for f in res.findings}
    assert kinds == {
        ("PRIVATE_IP", "src.py", 3, "ERROR"),
        ("NOT_IGNORED", "docs/A.md", None, "ERROR"),
        ("TRACKED", "docs/B.md", None, "ERROR"),
        ("UNTRACKED_VISIBLE", "docs/A.md", None, "ERROR"),
        ("STAGED", "discovery/output/x.json", None, "ERROR"),
        ("ENV_EXAMPLE_IGNORED", ".env.example", None, "WARN"),
    }
    assert res.passed is False
    assert res.committable_scanned == 2
    assert res.local_only_confirmed == 1
    assert pub.render_report(res)[0].split(" ")[0] in {f.kind for f in res.findings}
    assert "PRIVATE_IP src.py:3" in pub.render_report(res)


def test_evaluate_warn_only_passes_and_git_unavailable_fails() -> None:
    base = dict(committable_files=[], content_findings=[], local_only_present=[], tracked=[], status=[])
    ok = pub.evaluate(PublicationInputs(ignored={".env.example"}, git_ok=True, **base))
    assert ok.passed is True and [f.kind for f in ok.findings] == ["ENV_EXAMPLE_IGNORED"]
    bad = pub.evaluate(PublicationInputs(ignored=set(), git_ok=False, **base))
    assert bad.passed is False and [f.kind for f in bad.findings] == ["GIT_UNAVAILABLE"]


# ---------------------------------------------------------------------------
# run_publication_check với FakeGitRunner
# ---------------------------------------------------------------------------


def _make_repo(root: Path, password: str) -> None:
    (root / "docs").mkdir()
    (root / "discovery" / "output").mkdir(parents=True)
    (root / ".env").write_text("CCP_DB_PASSWORD=" + password + "\n", encoding="utf-8")
    (root / ".env.example").write_text("CCP_DB_PASSWORD=<password>\n", encoding="utf-8")
    (root / "README.md").write_text("ok\n", encoding="utf-8")
    (root / "leak.txt").write_text("a\nhost " + _ip(10, 1, 2, 3) + "\n" + password + "\n", encoding="utf-8")
    (root / "docs" / "SOURCE_SCHEMA.md").write_text("# local\n" + password + "\n", encoding="utf-8")
    (root / "docs" / ".gitkeep").write_text("", encoding="utf-8")
    (root / "discovery" / "output" / "confirmed_meanings.json").write_text("{}", encoding="utf-8")


def test_run_publication_check_steps_and_report(tmp_path: Path) -> None:
    password = "Pw" + "Zq81" + "xk"
    _make_repo(tmp_path, password)
    fake = FakeGitRunner({
        pub.CMD_COMMITTABLE: _nul(".env.example", "README.md", "leak.txt", "docs/.gitkeep", "gone.txt"),
        # docs/SOURCE_SCHEMA.md không bị ignore; .env và output thì có.
        CHECK_IGNORE: _nul(".env", "discovery/output/confirmed_meanings.json"),
        pub.CMD_TRACKED: _nul(".env.example", "README.md", "docs/.gitkeep"),
        pub.CMD_STATUS: b"?? docs/SOURCE_SCHEMA.md\x00?? leak.txt\x00",
    })
    git = GitRunner(tmp_path, runner=fake)
    res = pub.run_publication_check(tmp_path, [password], git, gitignore_added=["docs/*.md"])

    called = [c.args for c in fake.calls]
    assert called == [pub.CMD_COMMITTABLE, CHECK_IGNORE, pub.CMD_TRACKED, pub.CMD_STATUS]
    sent = fake.calls[1].kwargs["input"].split(b"\x00")
    assert set(sent) - {b""} == {
        b".env", b".env.example", b"docs/SOURCE_SCHEMA.md", b"discovery/output/confirmed_meanings.json"
    }

    kinds = {(f.kind, f.file, f.line) for f in res.findings}
    assert kinds == {
        ("PRIVATE_IP", "leak.txt", 2),
        ("PASSWORD_VALUE", "leak.txt", 3),
        ("NOT_IGNORED", "docs/SOURCE_SCHEMA.md", None),
        ("UNTRACKED_VISIBLE", "docs/SOURCE_SCHEMA.md", None),
    }
    assert res.passed is False
    assert res.committable_scanned == 4  # gone.txt không tồn tại nên bị bỏ
    assert res.local_only_confirmed == 2
    assert res.gitignore_added == ["docs/*.md"]

    report = "\n".join(pub.render_report(res))
    assert password not in report
    assert _ip(10, 1, 2, 3) not in report
    assert "PASSWORD_VALUE leak.txt:3" in report


def test_run_publication_check_passes_when_clean(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "X.md").write_text("x", encoding="utf-8")
    (tmp_path / "README.md").write_text("ok\n", encoding="utf-8")
    fake = FakeGitRunner({
        pub.CMD_COMMITTABLE: _nul("README.md"),
        CHECK_IGNORE: _nul("docs/X.md"),
        pub.CMD_TRACKED: _nul("README.md"),
        pub.CMD_STATUS: b"",
    })
    res = pub.run_publication_check(tmp_path, ["unused-secret"], GitRunner(tmp_path, runner=fake))
    assert res.passed is True and res.findings == []
    assert res.local_only_confirmed == 1


def test_run_publication_check_git_failure(tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text("ok\n", encoding="utf-8")
    fake = FakeGitRunner({pub.CMD_COMMITTABLE: (128, b"", b"fatal"), pub.CMD_TRACKED: (128, b""),
                          pub.CMD_STATUS: (128, b"")})
    res = pub.run_publication_check(tmp_path, [], GitRunner(tmp_path, runner=fake))
    assert res.passed is False
    assert "GIT_UNAVAILABLE" in {f.kind for f in res.findings}
