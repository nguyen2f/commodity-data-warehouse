"""Unit test cho ``secret_scan`` (Requirement 19).

Password, connection URI và phép gán mật khẩu đều được ghép lúc chạy để mã test không
chứa literal mà Publication_Check/secret scan thật có thể báo.
"""

from __future__ import annotations

import secrets as _rnd
from pathlib import Path
from urllib.parse import quote

from dwh_discovery.secret_scan import find_secrets, scan

KW = "pass" + "word"


def _pw(alphabet: str = "abcdefgh0123456789", n: int = 10) -> str:
    return "".join(_rnd.choice(alphabet) for _ in range(n))


def _kinds(findings) -> set[tuple[int, str]]:
    return {(f.line, f.kind) for f in findings}


def test_password_value_standalone_contexts() -> None:
    pw = _pw()
    text = "\n".join([
        "nothing here",
        f'x = "{pw}"',
        f"{pw}",
        f"PG_{KW.upper()}_X {pw} end",
        f"value:{pw}",
    ])
    lines = {f.line for f in find_secrets("a.md", text, [pw]) if f.kind == "PASSWORD_VALUE"}
    assert lines == {2, 3, 4, 5}


def test_password_value_url_encoded() -> None:
    pw = "ab@cd/" + _pw()
    text = "first\nseen " + quote(pw, safe="") + " here\n"
    f = find_secrets("x.txt", text, [pw])
    assert (2, "PASSWORD_VALUE") in _kinds(f)


def test_coincidental_substring_in_longer_token_is_ignored() -> None:
    pw = "".join(_rnd.choice("0123456789") for _ in range(6))
    alphabet = "0123456789abcdefABCDEF"
    text = f'DIGITS = "x{pw}y"\nHEX = "{alphabet}{pw}{alphabet}"\nW = "_{pw}_"\n'
    lines = {f.line for f in find_secrets("m.py", text, [pw]) if f.kind == "PASSWORD_VALUE"}
    assert lines == {3}  # '_' là ranh giới; dính chữ/số ở một phía thì không tính


def test_connection_uri_and_libpq() -> None:
    pw = _pw()
    uri = "postgres" + "ql://" + "u" + ":" + pw + "@" + "h" + "/db"
    libpq = f"host=h dbname=d {KW}={pw}"
    placeholder = f"host=h {KW}=<{KW}>"
    text = f"{uri}\n{libpq}\n{placeholder}\n"
    f = find_secrets("c.md", text, [])
    assert {(n, k) for n, k in _kinds(f) if k == "CONNECTION_URI"} == {(1, "CONNECTION_URI"), (2, "CONNECTION_URI")}


def test_password_assignment_placeholder_and_masked_are_ignored() -> None:
    v = _pw()
    text = "\n".join([
        f"CCP_DB_{KW.upper()}=<{KW}>",
        f"{KW}: <gia tri mau co khoang trang>",
        f"{KW}=***",
        f'{KW}=""',
        f"{KW}={v}",
        f"PWD : {v}",
    ])
    lines = {f.line for f in find_secrets("e.txt", text, []) if f.kind == "PASSWORD_ASSIGNMENT"}
    assert lines == {5, 6}


def test_python_assignment_only_in_string_literals() -> None:
    v = _pw()
    src = "\n".join([
        f"{KW} = target_{v}",           # mã Python, không phải string literal
        f"# {KW}={v}",                  # comment
        f'x = "{KW}={v}"',              # string literal
        '"""doc',
        f"{KW}: {v}",
        '"""',
        f'y = f"{{a}} {KW}={v}"',       # phần văn bản của f-string
    ])
    lines = {f.line for f in find_secrets("p.py", src, []) if f.kind == "PASSWORD_ASSIGNMENT"}
    assert lines == {3, 5, 7}


def test_python_docstring_and_kwargs_not_flagged_but_value_is() -> None:
    pw = _pw()
    src = "\n".join([
        "def f(t):",
        f'    """Chua {KW}: khong log."""',
        f"    return dict(host=t.host, user=t.user, {KW}=t.{KW})",
        f'CONN = "host=h user=u {KW}={pw}"',
        f'"""{pw}"""',
    ])
    got = _kinds(find_secrets("q.py", src, [pw]))
    assert (2, "PASSWORD_ASSIGNMENT") not in got
    assert not any(n == 3 for n, _ in got)
    assert (4, "CONNECTION_URI") in got and (4, "PASSWORD_ASSIGNMENT") in got
    assert (5, "PASSWORD_VALUE") in got


def test_scan_excludes_env_and_git_skips_binary(tmp_path: Path) -> None:
    pw = _pw()
    (tmp_path / ".env").write_text(f"CCP_DB_{KW.upper()}={pw}\n", encoding="utf-8")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text(pw, encoding="utf-8")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "DATABASE_DISCOVERY.md").write_text(f"a\nb {pw}\n", encoding="utf-8")
    out = tmp_path / "discovery" / "output"
    out.mkdir(parents=True)
    (out / "confirmed_meanings.json").write_text(f'{{"x": "{pw}"}}', encoding="utf-8")
    (out / "blob.bin").write_bytes(b"\x00" + pw.encode())
    (tmp_path / "ok.txt").write_text("clean\n", encoding="utf-8")

    res = scan(tmp_path, [pw, None, ""], exclude=set())
    got = {(f.file, f.line, f.kind) for f in res.findings}
    assert got == {
        ("docs/DATABASE_DISCOVERY.md", 2, "PASSWORD_VALUE"),
        ("discovery/output/confirmed_meanings.json", 1, "PASSWORD_VALUE"),
    }
    assert res.passed is False
    assert "discovery/output/blob.bin" in res.skipped_files
    for f in res.findings:
        assert pw not in repr(f)


def test_scan_passes_and_exclude_dir(tmp_path: Path) -> None:
    pw = _pw()
    (tmp_path / "skip").mkdir()
    (tmp_path / "skip" / "a.txt").write_text(pw, encoding="utf-8")
    (tmp_path / "b.txt").write_text("nothing\n", encoding="utf-8")
    res = scan(tmp_path, [pw], exclude={tmp_path / "skip"})
    assert res.passed is True and res.findings == []


def test_password_assignment_env_var_reference_not_flagged() -> None:
    name = "DWH_" + "DB_" + KW.upper()
    refs = ["${" + name + "}", "$" + name, '"${' + name + '}"', "'$" + name + "'"]
    lines = []
    for r in refs:
        lines += [f"      POSTGRES_{KW.upper()}: {r}", f"{KW.upper()}={r}", f"{KW}:   {r}"]
    assert [f for f in find_secrets("c.yml", "\n".join(lines), []) if f.kind == "PASSWORD_ASSIGNMENT"] == []


def test_password_assignment_non_pure_env_reference_still_flagged() -> None:
    v = _pw()
    bad = [v, "${VAR:-" + v + "}", "abc${VAR}", "${VAR}" + v, "${VAR", "$1" + v, '"${VAR}\'']
    text = "\n".join(f"{KW}: {b}" for b in bad)
    lines = {f.line for f in find_secrets("c.yml", text, []) if f.kind == "PASSWORD_ASSIGNMENT"}
    assert lines == set(range(1, len(bad) + 1))
