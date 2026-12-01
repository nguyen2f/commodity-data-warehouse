"""Property test cho ``dwh_discovery.secret_scan``.

Mọi password, connection URI và phép gán mật khẩu trong test được sinh hoặc ghép lúc chạy;
file này không chứa literal nào khớp mẫu Secret. Cây thư mục được dựng trong ``tmp_path``;
test không đọc ``.env`` thật và không quét Git_Repo thật.

Cách dựng dữ liệu bám theo hành vi đã ghi trong docstring module ``secret_scan``:

- Password được chèn tại ranh giới token: hai ký tự kề bên luôn không phải chữ/số.
- Filler chỉ gồm chữ cái Hy Lạp (không phải ASCII) và dấu phân cách không thuộc bảng chữ
  của password hay của dạng URL-encoded, nên filler không thể chứa hoặc ghép thành password.
- Filler không có ``=``/``:`` nên không tạo phép gán hay URI.
- Không sinh file ``.py`` (quy tắc string literal/docstring của ``.py`` nằm ngoài property này).
- Dòng "mồi" (placeholder ``<...>``, giá trị đã che ``***``, URI không có mật khẩu) phải
  không sinh finding nào.
"""

from __future__ import annotations

import dataclasses
import string
from pathlib import Path
from urllib.parse import quote, quote_plus

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from dwh_discovery.masking import MASK, secret_variants
from dwh_discovery.models import SecretFinding
from dwh_discovery.secret_scan import scan

# Bảng chữ của password: ASCII, không có khoảng trắng, dấu phân cách, ``=``, ``:``, ``@``, ``/``.
SECRET_ALPHABET = string.ascii_letters + string.digits + "!#$^*_-+.~"
# Chữ cái filler: không phải ASCII nên không trùng ký tự nào của password hay URL-encoding.
FILLER_LETTERS = "αβγδεζηθλμνξπρστφχψω"
# Dấu phân cách: không phải chữ/số, không thuộc SECRET_ALPHABET, không phải ``%``, ``=``, ``:``.
SEPARATORS = " \t|;,[]{}\"'()"

ENCODERS = (
    lambda s: s,
    lambda s: quote(s, safe=""),
    lambda s: quote_plus(s),
)

# Ghép lúc chạy để mã nguồn test không chứa literal khớp mẫu Secret.
_KW_PASSWORD = "pass" + "word"
_KW_PASSWD = "pass" + "wd"
_KW_PWD = "p" + "wd"
_URI_SCHEMES = ("postgres" + "://", "postgres" + "ql://")

DECOY_LINES = (
    _KW_PASSWORD + " = <gia tri mau>",
    _KW_PWD.upper() + ": " + MASK,
    _KW_PASSWD + "=<" + "placeholder>",
    _URI_SCHEMES[1] + "localhost/dbname",
)

# Mọi đoạn ASCII cố định có thể xuất hiện trong file được sinh ra (ngoài password chèn vào).
FIXED_FRAGMENTS = "\n".join(
    [
        *DECOY_LINES,
        _KW_PASSWORD,
        _KW_PASSWD,
        _KW_PWD,
        _KW_PASSWORD.upper(),
        _KW_PASSWD.upper(),
        _KW_PWD.upper(),
        _KW_PASSWORD.capitalize(),
        _KW_PASSWD.capitalize(),
        _KW_PWD.capitalize(),
        *_URI_SCHEMES,
        "host=",
        "dbname=",
    ]
)

# Đường dẫn được quét (gồm Local_Only_Artifact và Confirmed_Meanings_File).
SCANNED_PATHS = (
    "README.md",
    "notes.txt",
    "docs/DATABASE_DISCOVERY.md",
    "docs/SOURCE_SCHEMA.md",
    "discovery/output/ccp_snapshot.json",
    "discovery/output/confirmed_meanings.json",
    "discovery/sql/Q00_version.sql",
)
FINDING_KINDS = {"PASSWORD_VALUE", "CONNECTION_URI", "PASSWORD_ASSIGNMENT"}


def _usable_secret(s: str) -> bool:
    if not s or s in MASK:
        return False
    # Không biến thể nào của password được trùng với một đoạn ASCII cố định trong file.
    return not any(v in FIXED_FRAGMENTS for v in secret_variants([s]))


secret_text = st.text(alphabet=SECRET_ALPHABET, min_size=3, max_size=12).filter(_usable_secret)
filler_word = st.text(alphabet=FILLER_LETTERS, min_size=1, max_size=6)
separator = st.text(alphabet=SEPARATORS, min_size=1, max_size=2)
filler = st.lists(st.one_of(filler_word, separator), max_size=5).map("".join)


@st.composite
def secrets_pair(draw) -> tuple[str, str | None]:
    ccp = draw(secret_text)
    exchange = draw(st.one_of(st.none(), st.just(""), secret_text))
    return ccp, exchange


def _value_line(draw, active: list[str]) -> tuple[str, str]:
    secret = draw(st.sampled_from(active))
    variant = draw(st.sampled_from(ENCODERS))(secret)
    left_sep = draw(separator)
    right_sep = draw(separator)
    at_start = draw(st.booleans())
    at_end = draw(st.booleans())
    left = "" if at_start else draw(filler) + left_sep
    right = "" if at_end else right_sep + draw(filler)
    return left + variant + right, "PASSWORD_VALUE"


def _uri_line(draw) -> tuple[str, str]:
    scheme = draw(st.sampled_from(_URI_SCHEMES))
    user = draw(filler_word)
    pw = draw(filler_word)
    host = draw(filler_word)
    uri = scheme + user + ":" + pw + "@" + host
    return draw(filler) + " " + uri + " " + draw(filler), "CONNECTION_URI"


def _assignment_line(draw) -> tuple[str, str]:
    kw = draw(st.sampled_from([_KW_PASSWORD, _KW_PASSWD, _KW_PWD]))
    kw = draw(st.sampled_from([kw, kw.upper(), kw.capitalize()]))
    op = draw(st.sampled_from(["=", " = ", ": ", ":"]))
    value = draw(filler_word)
    return draw(filler) + " " + kw + op + value, "PASSWORD_ASSIGNMENT"


@st.composite
def file_trees(draw):
    ccp, exchange = draw(secrets_pair())
    active = [s for s in (ccp, exchange) if s]
    paths = draw(st.lists(st.sampled_from(SCANNED_PATHS), min_size=1, max_size=4, unique=True))
    files: dict[str, tuple[str, str]] = {}
    expected: set[tuple[str, int, str]] = set()
    for path in paths:
        n_lines = draw(st.integers(1, 10))
        lines: list[str] = []
        for i in range(n_lines):
            kind = draw(st.sampled_from(["F", "F", "D", "V", "U", "A"]))
            if kind == "F":
                lines.append(draw(filler))
                continue
            if kind == "D":
                lines.append(draw(st.sampled_from(DECOY_LINES)))
                continue
            if kind == "V":
                text, k = _value_line(draw, active)
            elif kind == "U":
                text, k = _uri_line(draw)
            else:
                text, k = _assignment_line(draw)
            lines.append(text)
            expected.add((path, i + 1, k))
        newline = draw(st.sampled_from(["\n", "\r\n"]))
        trailing = draw(st.booleans())
        files[path] = (newline.join(lines) + (newline if trailing else ""), newline)
    return ccp, exchange, active, files, expected


def _write(root: Path, rel: str, data: bytes) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)


# Feature: dwh-phase1-database-discovery, Property 25: Secret scanner tìm đúng vị trí, không lộ giá trị
@settings(max_examples=100, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(scenario=file_trees())
def test_p25_secret_scan_finds_exact_positions_without_leaking(tmp_path_factory, scenario) -> None:
    """**Validates: Requirements 15.1, 19.1, 19.2, 19.3**"""
    ccp, exchange, active, files, expected = scenario
    root = tmp_path_factory.mktemp("repo")

    for rel, (text, _) in files.items():
        _write(root, rel, text.encode("utf-8"))

    # Vị trí không được quét: Env_File và .git/ chứa password + URI + phép gán.
    leak = "\n".join(
        [
            " " + active[0] + " ",
            _URI_SCHEMES[0] + "u:" + active[0] + "@h",
            _KW_PASSWORD + "=" + active[0],
        ]
    )
    _write(root, ".env", leak.encode("utf-8"))
    _write(root, ".git/config", leak.encode("utf-8"))
    _write(root, ".git/refs/heads/main", leak.encode("utf-8"))
    # File nhị phân (có NUL) chứa password: bị bỏ qua, không tạo finding.
    _write(root, "discovery/output/blob.bin", b"\x00 " + active[0].encode("utf-8") + b" \x00")

    result = scan(root, [ccp, exchange])

    found_positions = {(f.file, f.line) for f in result.findings}
    expected_positions = {(p, n) for p, n, _ in expected}

    # (1) Đúng tập vị trí đã chèn: không thiếu, không thừa, ngoài .env và .git/.
    assert found_positions == expected_positions
    # Loại finding mong đợi có mặt tại mỗi vị trí đã chèn.
    found_triples = {(f.file, f.line, f.kind) for f in result.findings}
    assert expected <= found_triples
    assert not any(f.file == ".env" or f.file.startswith(".git/") for f in result.findings)
    assert "discovery/output/blob.bin" in result.skipped_files

    # (2) Finding không mang giá trị Secret: chỉ có file, line, kind với giá trị có cấu trúc.
    assert [fld.name for fld in dataclasses.fields(SecretFinding)] == ["file", "line", "kind"]
    for f in result.findings:
        assert f.file in files
        assert isinstance(f.line, int) and f.line >= 1
        assert f.kind in FINDING_KINDS

    # Mỗi (file, line, kind) xuất hiện tối đa một lần, kết quả đã sắp xếp.
    triples = [(f.file, f.line, f.kind) for f in result.findings]
    assert len(triples) == len(set(triples))
    assert triples == sorted(triples)

    # (3) passed đúng khi và chỉ khi không có vị trí nào được chèn.
    assert result.passed == (not expected)
