"""Property 18: Quét Secret, IP, host không lộ giá trị.

**Validates: Requirements 16.6, 21.10, 22.2, 22.3, 22.8, 22.9**

Mọi mật khẩu, host, IP và phép gán mật khẩu trong test được sinh hoặc ghép lúc chạy; IP dựng từ số
nguyên. File này không chứa literal nào khớp mẫu Secret, Private_IP_Pattern hay connection string,
nên tự qua được bước H1 của chính ``run_hygiene``.

Dữ liệu dựng theo quy tắc của ``secret_scan``/``private_ip`` (Phase 1) và D19:

- Mật khẩu và host được chèn tại ranh giới token (hai ký tự kề bên không phải chữ/số), ở dạng
  nguyên văn, URL-encoded, trong URI ``postgres(ql)://`` hoặc trong chuỗi kết nối libpq.
- Host là hostname (nhãn bắt đầu bằng chữ cái, có ít nhất một dấu chấm) hoặc IP thuộc dải 10/8;
  IP chèn riêng thuộc dải 172.16/12 hoặc 192.168/16, nên hai loại không thể trùng nhau.
- Filler gồm chữ cái Hy Lạp (không phải ASCII) và dấu phân cách không thuộc bảng chữ mật khẩu.
- Dòng mồi không sinh finding: placeholder ``<...>``, giá trị đã che, URI không có mật khẩu, IP
  công cộng và IP sát dải riêng, chuỗi 5 nhóm số, mật khẩu/host dán liền chữ cái (sai ranh giới
  token; host là IP vẫn là PRIVATE_IP).
- Trong Compose_File ở gốc Git_Repo, dòng có phép gán mật khẩu được xếp ``ENV_VAR_REFERENCE``
  (INFO) khi và chỉ khi mọi giá trị gán trên dòng là ``${TÊN}`` thuần, cho phép một cặp nháy YAML.
  ``${TÊN}y``, ``α${TÊN}``, ``${TÊN:-x}``, ``$TÊN``, ``${tên}``, nháy lệch, hai cặp nháy, giá trị thật
  vẫn là ``PASSWORD_ASSIGNMENT`` (ERROR). Cùng dòng đó ở file khác (kể cả
  ``warehouse/docker-compose.yml``) luôn là ERROR.

Kịch bản trùng ngẫu nhiên (một biến thể mật khẩu/host xuất hiện đúng ranh giới token ở dòng không
định chèn) bị loại bằng ``assume``. Giá trị mật khẩu/host được đọc qua ``read_scan_secrets`` từ một
file env tạm trong ``tmp_path`` và một mapping thay ``os.environ``; test không đọc ``.env`` thật.
"""

from __future__ import annotations

import contextlib
import dataclasses
import importlib
import io
import ipaddress
import logging
import random
import string
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, quote_plus

from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

from dwh_warehouse.hygiene import COMPOSE_RELPATH, HOST_VARS, PASSWORD_VARS, read_scan_secrets, scan_text
from dwh_warehouse.models import HygieneFinding, ScanSecrets
from dwh_warehouse.phase1 import load_phase1_modules

P1 = load_phase1_modules()
_masking = importlib.import_module("dwh_discovery.masking")
MASK: str = _masking.MASK
secret_variants = _masking.secret_variants

# ---------------------------------------------------------------------------
# Từ khóa và đoạn cố định (ghép lúc chạy)
# ---------------------------------------------------------------------------

_KW_PASSWORD = "pass" + "word"
_KW_PASSWD = "pass" + "wd"
_KW_PWD = "p" + "wd"
_KEYWORD_MARKERS = (_KW_PWD, "pass" + "w")
_SCHEMES = ("postgres" + "://", "postgres" + "ql://")
_LIBPQ_HOST = "ho" + "st="
_LIBPQ_PORT = " po" + "rt=" + str(5432) + " "
_PLACEHOLDER = "<" + "chua dat" + ">"

ASSIGN_KEYS = (
    "POSTGRES_" + _KW_PASSWORD.upper(),
    "PGADMIN_DEFAULT_" + _KW_PASSWORD.upper(),
    "DB_" + _KW_PWD.upper(),
    _KW_PASSWD,
    _KW_PASSWORD.capitalize(),
    "my_" + _KW_PASSWD,
)
ASSIGN_OPS = (": ", ":", "=", " = ")
INDENTS = ("", "      ", "  - ")
URI_TAILS = ("", ":" + str(5432), "/dbname", ":" + str(5432) + "/dbname")
NONREF_SUFFIXES = ("y", "0", "_1", "α")
DEFAULT_WORD = "dflt"

DECOY_LINES = (
    _KW_PASSWORD + " = " + _PLACEHOLDER,
    _KW_PWD.upper() + ": " + MASK,
    _KW_PASSWD + "=<" + "placeholder>",
    _SCHEMES[1] + "localhost/dbname",
    "      POSTGRES_USER: ${DWH_DB_USER}",
)

COMPOSE_SPELLINGS = (COMPOSE_RELPATH, "./" + COMPOSE_RELPATH, ".\\" + COMPOSE_RELPATH)
OTHER_PATHS = (
    "README.md",
    ".env.example",
    "docs/DATA_WAREHOUSE_DESIGN.md",
    "warehouse/" + COMPOSE_RELPATH,
    "warehouse/migrations/001_create_schema.sql",
    "warehouse/notes.txt",
)
ALL_PATHS = (COMPOSE_RELPATH, *OTHER_PATHS)

ERROR_KINDS = ("PRIVATE_IP", "PASSWORD_VALUE", "CONNECTION_URI", "PASSWORD_ASSIGNMENT", "HOST_VALUE")
INFO_KIND = "ENV_VAR_REFERENCE"


def _repr_vocabulary() -> str:
    """Mọi đoạn văn bản có thể có trong ``repr`` của finding/``ScanSecrets`` (để lọc giá trị trùng)."""
    parts = [repr(ScanSecrets()), str(ScanSecrets())]
    for path in ALL_PATHS + COMPOSE_SPELLINGS:
        for kind in (*ERROR_KINDS, INFO_KIND):
            for sev in ("ERROR", "INFO"):
                parts.append(repr(HygieneFinding(file=path, line=0, kind=kind, severity=sev)))  # type: ignore[arg-type]
    return "\n".join(parts)


FIXED_FRAGMENTS = "\n".join(
    [
        *DECOY_LINES,
        *ASSIGN_KEYS,
        *(k.lower() for k in ASSIGN_KEYS),
        *(k.upper() for k in ASSIGN_KEYS),
        *_SCHEMES,
        _LIBPQ_HOST,
        _LIBPQ_PORT,
        *URI_TAILS,
        *NONREF_SUFFIXES,
        DEFAULT_WORD,
        *PASSWORD_VARS,
        *HOST_VARS,
        "${",
        _repr_vocabulary(),
    ]
)

# ---------------------------------------------------------------------------
# IP dựng từ số nguyên
# ---------------------------------------------------------------------------


def _base(a: int, b: int, c: int = 0, d: int = 0) -> int:
    return (a << 24) | (b << 16) | (c << 8) | d


def _ip(value: int) -> str:
    return str(ipaddress.IPv4Address(value))


def _ip_in(base: int, host_bits: int) -> st.SearchStrategy[str]:
    return st.integers(0, (1 << host_bits) - 1).map(lambda off: _ip(base + off))


HOST_IP = _ip_in(_base(10, 0), 24)
LINE_IP = st.one_of(_ip_in(_base(172, 16), 20), _ip_in(_base(192, 168), 16))
PUBLIC_IP = st.one_of(
    _ip_in(_base(192, 0, 2), 8),
    _ip_in(_base(198, 51, 100), 8),
    _ip_in(_base(172, 15), 16),
    _ip_in(_base(172, 32), 16),
    _ip_in(_base(192, 169), 16),
    _ip_in(_base(11, 0), 24),
)
IP_SUFFIXES = ("", ":" + str(5432), "/" + str(24), ".")

# ---------------------------------------------------------------------------
# Chiến lược sinh
# ---------------------------------------------------------------------------

SECRET_ALPHABET = string.ascii_letters + string.digits + "!#$^*_-+~"
FILLER_LETTERS = "αβγδεζηθλμνξπρστφχψω"
SEPARATORS = " \t|;,[]{}\"'()"
ENCODERS = (lambda s: s, lambda s: quote(s, safe=""), quote_plus)


def _no_keyword(value: str) -> bool:
    low = value.lower()
    return not any(m in low for m in _KEYWORD_MARKERS)


def _usable_secret(s: str) -> bool:
    if s in MASK or not any(c in string.ascii_letters for c in s) or not _no_keyword(s):
        return False
    return not any(v in FIXED_FRAGMENTS for v in secret_variants([s]))


def _usable_host(h: str) -> bool:
    return _no_keyword(h) and not any(v in FIXED_FRAGMENTS for v in secret_variants([h]))


secret_text = st.text(alphabet=SECRET_ALPHABET, min_size=3, max_size=12).filter(_usable_secret)
_label = st.builds(
    lambda a, b: a + b,
    st.sampled_from(string.ascii_lowercase),
    st.text(alphabet=string.ascii_lowercase + string.digits, max_size=5),
)
hostname = st.builds(
    lambda first, mid, tld: first + "".join(sep + lab for sep, lab in mid) + "." + tld,
    _label,
    st.lists(st.tuples(st.sampled_from(".-"), _label), max_size=2),
    _label,
)
host_value = st.one_of(hostname, HOST_IP).filter(_usable_host)

filler_word = st.text(alphabet=FILLER_LETTERS, min_size=1, max_size=6)
separator = st.text(alphabet=SEPARATORS, min_size=1, max_size=2)
filler = st.lists(st.one_of(filler_word, separator), max_size=5).map("".join)
var_name = st.builds(
    lambda a, b: a + b,
    st.sampled_from(string.ascii_uppercase + "_"),
    st.text(alphabet=string.ascii_uppercase + string.digits + "_", max_size=10),
)
lower_var_name = st.builds(
    lambda a, b: a + b,
    st.sampled_from(string.ascii_lowercase),
    st.text(alphabet=string.ascii_lowercase + string.digits + "_", max_size=8),
)


def _is_ip(value: str) -> bool:
    try:
        ipaddress.IPv4Address(value)
    except ValueError:
        return False
    return True


@dataclass(frozen=True)
class Line:
    text: str
    kinds: frozenset[str] = frozenset()  # finding ERROR ngoài phép gán mật khẩu
    assignment: bool | None = None  # None: không có phép gán; True: mọi giá trị là ${TÊN}; False: có giá trị khác
    ips: tuple[str, ...] = ()


@dataclass(frozen=True)
class Ctx:
    passwords: tuple[str, ...]
    hosts: tuple[str, ...]


def _around(draw, core: str) -> str:
    """Đặt ``core`` giữa filler, ngăn bằng dấu phân cách (ranh giới token ở hai phía)."""
    left = "" if draw(st.booleans()) else draw(filler) + draw(separator)
    right = "" if draw(st.booleans()) else draw(separator) + draw(filler)
    return left + core + right


def _host_kinds(host: str) -> tuple[set[str], tuple[str, ...]]:
    if _is_ip(host):
        return {"HOST_VALUE", "PRIVATE_IP"}, (host,)
    return {"HOST_VALUE"}, ()


def line_filler(draw, ctx: Ctx) -> Line:
    return Line(draw(filler))


def line_decoy(draw, ctx: Ctx) -> Line:
    choice = draw(st.integers(0, 4))
    if choice == 0:
        return Line(draw(st.sampled_from(DECOY_LINES)))
    if choice == 1:
        ip = draw(PUBLIC_IP)
        return Line(_around(draw, ip + draw(st.sampled_from(IP_SUFFIXES))), ips=(ip,))
    if choice == 2:  # 5 nhóm số: không phải Private_IP_Pattern
        ip = draw(LINE_IP)
        return Line(_around(draw, ip + "." + str(draw(st.integers(0, 9)))), ips=(ip,))
    if choice == 3:  # host dán liền chữ cái: sai ranh giới token
        host = draw(st.sampled_from(ctx.hosts))
        glued = draw(filler_word) + host + draw(filler_word)
        return Line(glued, frozenset({"PRIVATE_IP"} if _is_ip(host) else ()), ips=(host,) if _is_ip(host) else ())
    pw = draw(st.sampled_from(ctx.passwords))
    if pw[0].isalnum() and pw[-1].isalnum():  # mật khẩu dán liền chữ cái: sai ranh giới token
        return Line(draw(filler_word) + pw + draw(filler_word))
    return Line(draw(filler))


def line_password(draw, ctx: Ctx) -> Line:
    pw = draw(st.sampled_from(ENCODERS))(draw(st.sampled_from(ctx.passwords)))
    return Line(_around(draw, pw), frozenset({"PASSWORD_VALUE"}))


def line_host(draw, ctx: Ctx) -> Line:
    host = draw(st.sampled_from(ctx.hosts))
    kinds, ips = _host_kinds(host)
    return Line(_around(draw, host), frozenset(kinds), ips=ips)


def line_ip(draw, ctx: Ctx) -> Line:
    ip = draw(LINE_IP)
    return Line(_around(draw, ip + draw(st.sampled_from(IP_SUFFIXES))), frozenset({"PRIVATE_IP"}), ips=(ip,))


def _pw_or_word(draw, ctx: Ctx) -> tuple[str, set[str]]:
    if draw(st.booleans()):
        return draw(st.sampled_from(ENCODERS))(draw(st.sampled_from(ctx.passwords))), {"PASSWORD_VALUE"}
    return draw(filler_word), set()


def _host_or_word(draw, ctx: Ctx) -> tuple[str, set[str], tuple[str, ...]]:
    if draw(st.booleans()):
        host = draw(st.sampled_from(ctx.hosts))
        kinds, ips = _host_kinds(host)
        return host, kinds, ips
    return draw(filler_word), set(), ()


def line_uri(draw, ctx: Ctx) -> Line:
    pw, pw_kinds = _pw_or_word(draw, ctx)
    host, host_kinds, ips = _host_or_word(draw, ctx)
    uri = draw(st.sampled_from(_SCHEMES)) + draw(filler_word) + ":" + pw + "@" + host + draw(st.sampled_from(URI_TAILS))
    text = draw(filler) + " " + uri + ("" if draw(st.booleans()) else " " + draw(filler))
    return Line(text, frozenset({"CONNECTION_URI"} | pw_kinds | host_kinds), ips=ips)


def line_libpq(draw, ctx: Ctx) -> Line:
    pw, pw_kinds = _pw_or_word(draw, ctx)
    host, host_kinds, ips = _host_or_word(draw, ctx)
    conn = _LIBPQ_HOST + host + _LIBPQ_PORT + _KW_PASSWORD + "=" + pw
    text = draw(filler) + " " + conn + ("" if draw(st.booleans()) else " " + draw(filler))
    return Line(text, frozenset({"CONNECTION_URI"} | pw_kinds | host_kinds), assignment=False, ips=ips)


def _ref_value(draw) -> str:
    q = draw(st.sampled_from(("", '"', "'")))
    return q + "${" + draw(var_name) + "}" + q


# Giá trị gần giống ``${TÊN}`` nhưng không phải tham chiếu thuần (vẫn là ERROR trong Compose_File).
NEAR_MISS_FORMS = (
    lambda d, n: "${" + n + "}" + d(st.sampled_from(NONREF_SUFFIXES)),  # ${TÊN}y
    lambda d, n: d(filler_word) + "${" + n + "}",  # α${TÊN}
    lambda d, n: "${" + n + ":-" + DEFAULT_WORD + "}",  # giá trị mặc định
    lambda d, n: "$" + n,  # không có ngoặc
    lambda d, n: "${" + d(lower_var_name) + "}",  # tên chữ thường
    lambda d, n: '"${' + n + "}'",  # nháy lệch
    lambda d, n: '""${' + n + '}""',  # hai cặp nháy
    lambda d, n: '"${' + n + "}",  # nháy một phía
    lambda d, n: "${}",  # không có tên
)


def _nonref_value(draw, ctx: Ctx) -> tuple[str, set[str]]:
    if draw(st.booleans()):
        return draw(st.sampled_from(NEAR_MISS_FORMS))(draw, draw(var_name)), set()
    if draw(st.booleans()):
        return draw(filler_word), set()
    q = draw(st.sampled_from(("", '"', "'")))
    pw = draw(st.sampled_from(ENCODERS))(draw(st.sampled_from(ctx.passwords)))
    return q + pw + q, {"PASSWORD_VALUE"}


def line_assignment(draw, ctx: Ctx) -> Line:
    n = draw(st.integers(1, 2))
    parts: list[str] = []
    flags: list[bool] = []
    kinds: set[str] = set()
    for _ in range(n):
        if draw(st.booleans()):
            value, is_ref = _ref_value(draw), True
        else:
            value, extra = _nonref_value(draw, ctx)
            kinds |= extra
            is_ref = False
        parts.append(draw(st.sampled_from(ASSIGN_KEYS)) + draw(st.sampled_from(ASSIGN_OPS)) + value)
        flags.append(is_ref)
    text = draw(st.sampled_from(INDENTS)) + " ".join(parts)
    return Line(text, frozenset(kinds), assignment=all(flags))


BUILDERS = {
    "F": line_filler,
    "D": line_decoy,
    "V": line_password,
    "H": line_host,
    "I": line_ip,
    "U": line_uri,
    "L": line_libpq,
    "A": line_assignment,
}
WEIGHTS_OTHER = "FFDDVHIULA"
WEIGHTS_COMPOSE = "FDVHIUAAAA"


def _token_occurs(line: str, needle: str) -> bool:
    """Quy tắc ranh giới token của ``secret_scan`` (ký tự đầu/cuối chữ số-chữ cái không kề chữ/số)."""
    pos = line.find(needle)
    while pos != -1:
        end = pos + len(needle)
        left_ok = not (needle[0].isalnum() and pos > 0 and line[pos - 1].isalnum())
        right_ok = not (needle[-1].isalnum() and end < len(line) and line[end].isalnum())
        if left_ok and right_ok:
            return True
        pos = line.find(needle, pos + 1)
    return False


@dataclass(frozen=True)
class FileCase:
    rel: str  # đường dẫn chuẩn hóa (dùng để ghi file và so finding)
    spelling: str  # đường dẫn truyền cho scan_text
    data: bytes


@dataclass(frozen=True)
class Scenario:
    env_text: str
    environ: dict[str, str]
    passwords: tuple[str, ...]
    hosts: tuple[str, ...]
    files: tuple[FileCase, ...]
    expected: frozenset[tuple[str, int, str, str]]
    ips: frozenset[str] = field(default_factory=frozenset)


def _unique(values: list[str]) -> tuple[str, ...]:
    out: list[str] = []
    for v in values:
        if v not in out:
            out.append(v)
    return tuple(out)


@st.composite
def scenarios(draw) -> Scenario:
    ccp_pw = draw(secret_text)
    exch_pw = draw(st.one_of(st.none(), st.just(""), st.just(_PLACEHOLDER), secret_text))
    ccp_host = draw(host_value)
    exch_host = draw(st.one_of(st.none(), st.just(""), host_value))
    exch_in_file = draw(st.booleans())
    host_pad = draw(st.sampled_from(("", " ", "\t")))

    ccp_pw_var, exch_pw_var = PASSWORD_VARS
    ccp_host_var, exch_host_var = HOST_VARS
    env_lines = [f"{ccp_pw_var}={ccp_pw}", f"{ccp_host_var}={ccp_host}"]
    environ: dict[str, str] = {}
    for var, value in ((exch_pw_var, exch_pw), (exch_host_var, exch_host)):
        if value is None:
            continue
        if exch_in_file:
            env_lines.append(f"{var}={value}")
        else:
            environ[var] = value if var == exch_pw_var else host_pad + value + host_pad

    usable = lambda v: bool(v) and v != _PLACEHOLDER  # noqa: E731
    passwords = _unique([ccp_pw] + ([exch_pw] if usable(exch_pw) else []))
    hosts = _unique([ccp_host] + ([exch_host] if usable(exch_host) else []))
    ctx = Ctx(passwords, hosts)
    pw_needles = secret_variants(passwords)
    host_needles = secret_variants(hosts)

    # Compose_File có mặt ở đa số kịch bản để quy tắc D19 được thử thường xuyên.
    others = draw(st.lists(st.sampled_from(OTHER_PATHS), max_size=3, unique=True))
    with_compose = draw(st.sampled_from((True, True, True, False))) or not others
    rels = ([COMPOSE_RELPATH] if with_compose else []) + others
    rels = draw(st.permutations(rels))
    files: list[FileCase] = []
    expected: set[tuple[str, int, str, str]] = set()
    ips: set[str] = set()
    for rel in rels:
        is_compose = rel == COMPOSE_RELPATH
        spelling = draw(st.sampled_from(COMPOSE_SPELLINGS)) if is_compose else rel
        weights = WEIGHTS_COMPOSE if is_compose else WEIGHTS_OTHER
        lines = [BUILDERS[draw(st.sampled_from(weights))](draw, ctx) for _ in range(draw(st.integers(1, 10)))]
        for lineno, ln in enumerate(lines, start=1):
            # Loại trùng ngẫu nhiên: biến thể mật khẩu/host đúng ranh giới token ở dòng không định chèn.
            if "PASSWORD_VALUE" not in ln.kinds:
                assume(not any(_token_occurs(ln.text, v) for v in pw_needles))
            if "HOST_VALUE" not in ln.kinds:
                assume(not any(_token_occurs(ln.text, v) for v in host_needles))
            for kind in ln.kinds:
                expected.add((rel, lineno, kind, "ERROR"))
            if ln.assignment is not None:
                if is_compose and ln.assignment:
                    expected.add((rel, lineno, INFO_KIND, "INFO"))
                else:
                    expected.add((rel, lineno, "PASSWORD_ASSIGNMENT", "ERROR"))
            ips.update(ln.ips)
        newline = draw(st.sampled_from(("\n", "\r\n")))
        text = newline.join(ln.text for ln in lines) + (newline if draw(st.booleans()) else "")
        files.append(FileCase(rel=rel, spelling=spelling, data=text.encode("utf-8")))

    return Scenario(
        env_text="\n".join(env_lines) + "\n",
        environ=environ,
        passwords=passwords,
        hosts=hosts,
        files=tuple(files),
        expected=frozenset(expected),
        ips=frozenset(ips),
    )


# ---------------------------------------------------------------------------
# Thu stdout, stderr, log trong lúc quét
# ---------------------------------------------------------------------------


class _ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


@dataclass
class _Captured:
    out: io.StringIO = field(default_factory=io.StringIO)
    err: io.StringIO = field(default_factory=io.StringIO)
    handler: _ListHandler = field(default_factory=_ListHandler)

    def texts(self) -> list[str]:
        return [self.out.getvalue(), self.err.getvalue(), *self.handler.messages]


@contextlib.contextmanager
def _capture() -> Iterator[_Captured]:
    cap = _Captured()
    root = logging.getLogger()
    old_level = root.level
    root.addHandler(cap.handler)
    root.setLevel(logging.DEBUG)
    try:
        with contextlib.redirect_stdout(cap.out), contextlib.redirect_stderr(cap.err):
            yield cap
    finally:
        root.removeHandler(cap.handler)
        root.setLevel(old_level)


def _sort_key(f: HygieneFinding) -> tuple[str, int, str, str]:
    return (f.file, f.line or 0, f.kind, f.severity)


def _assert_no_leak(texts: list[str], values: list[str]) -> None:
    for text in texts:
        for v in values:
            assert v not in text, "giá trị Secret/host/IP xuất hiện trong đầu ra"


# ---------------------------------------------------------------------------
# Property 18
# ---------------------------------------------------------------------------


# Feature: dwh-phase2-star-schema, Property 18: Quét Secret, IP, host không lộ giá trị
@settings(
    max_examples=100,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow, HealthCheck.filter_too_much],
)
@given(sc=scenarios())
def test_p18_scan_text_finds_exact_positions_without_leaking(tmp_path_factory, sc: Scenario) -> None:
    """**Validates: Requirements 16.6, 21.10, 22.2, 22.3, 22.8, 22.9**"""
    root: Path = tmp_path_factory.mktemp("repo")
    env_path = root / "scan_values.env"  # file env tạm, không phải Env_File thật
    env_path.write_text(sc.env_text, encoding="utf-8")

    findings: list[HygieneFinding] = []
    with _capture() as cap:
        secrets = read_scan_secrets(env_path, P1.parse_env_file, sc.environ)
        for case in sc.files:
            full = root / case.rel
            full.parent.mkdir(parents=True, exist_ok=True)
            full.write_bytes(case.data)
            text = full.read_bytes().decode("utf-8")
            result = scan_text(case.spelling, text, secrets, P1.find_secrets, P1.find_private_ips)
            # Mỗi (file, line, kind, severity) tối đa một lần, đã sắp xếp.
            assert result == sorted(result, key=_sort_key)
            assert len(result) == len(set(result))
            assert all(f.file == case.rel for f in result)
            findings.extend(result)

    # Giá trị đọc đúng từ file env tạm + environ (bỏ rỗng/placeholder, host đã strip).
    assert set(secrets.passwords) == set(sc.passwords)
    assert set(secrets.hosts) == set(sc.hosts)

    # (1) Đúng tập (file, dòng, kind, severity) đã chèn.
    got = {(f.file, f.line, f.kind, f.severity) for f in findings}
    assert got == set(sc.expected)

    # (2) Mức: chỉ ENV_VAR_REFERENCE là INFO, và chỉ trong Compose_File ở gốc.
    for f in findings:
        assert isinstance(f.line, int) and f.line >= 1
        if f.kind == INFO_KIND:
            assert f.severity == "INFO" and f.file == COMPOSE_RELPATH
        else:
            assert f.kind in ERROR_KINDS and f.severity == "ERROR"

    # (3) Không lộ giá trị: finding chỉ có 4 trường; repr finding/ScanSecrets, stdout, stderr, log sạch.
    assert [fld.name for fld in dataclasses.fields(HygieneFinding)] == ["file", "line", "kind", "severity"]
    values = [*sc.passwords, *secret_variants(sc.passwords), *sc.hosts, *sc.ips]
    _assert_no_leak([repr(f) for f in findings] + [repr(secrets), str(secrets), *cap.texts()], values)
    assert cap.out.getvalue() == "" and cap.err.getvalue() == ""


# ---------------------------------------------------------------------------
# Ví dụ cụ thể: ${TÊN} trong Compose_File (INFO), giá trị thật trong Compose_File (ERROR)
# ---------------------------------------------------------------------------


def _runtime_secret(rng: random.Random, length: int = 16) -> str:
    alphabet = string.ascii_letters + string.digits
    while True:
        value = "".join(rng.choice(alphabet) for _ in range(length))
        if any(c in string.ascii_letters for c in value) and _usable_secret(value):
            return value


def _compose_example(pw: str, host: str, ip: str, loopback: str) -> tuple[str, dict[int, set[tuple[str, str]]]]:
    key_pg = ASSIGN_KEYS[0]
    key_admin = ASSIGN_KEYS[1]
    ref_pg = "${DWH_DB_" + _KW_PASSWORD.upper() + "}"
    ref_admin = "${PGADMIN_DEFAULT_" + _KW_PASSWORD.upper() + "}"
    lines = [
        "services:",
        "  postgres_dwh:",
        "    environment:",
        "      " + key_pg + ": " + ref_pg,  # 4: ${TÊN} thuần
        "      " + key_admin + ': "' + ref_admin + '"',  # 5: một cặp nháy YAML
        "      OTHER_" + _KW_PASSWORD.upper() + ": " + pw,  # 6: giá trị thật
        "      X_" + _KW_PASSWORD.upper() + ": " + ref_pg + "y",  # 7: ${TÊN}y
        "      - DB_" + _KW_PWD.upper() + "=" + ref_pg + " " + _KW_PASSWD + "=" + "αβγ",  # 8: một ref, một thật
        "      - DB_" + _KW_PWD.upper() + "=" + ref_pg + " " + _KW_PASSWD + "=" + ref_admin,  # 9: hai ref
        "    ports:",
        '      - "' + loopback + ":5433:5432" + '"',  # 11: loopback, không phải IP riêng
        "    # " + host,  # 12
        "    # " + ip,  # 13
        "      " + key_pg + ": '" + ref_pg + "'",  # 14: nháy đơn YAML
    ]
    expected = {
        4: {(INFO_KIND, "INFO")},
        5: {(INFO_KIND, "INFO")},
        6: {("PASSWORD_ASSIGNMENT", "ERROR"), ("PASSWORD_VALUE", "ERROR")},
        7: {("PASSWORD_ASSIGNMENT", "ERROR")},
        8: {("PASSWORD_ASSIGNMENT", "ERROR")},
        9: {(INFO_KIND, "INFO")},
        12: {("HOST_VALUE", "ERROR")},
        13: {("PRIVATE_IP", "ERROR")},
        14: {(INFO_KIND, "INFO")},
    }
    # Mọi dạng gần giống ${TÊN}: vẫn là PASSWORD_ASSIGNMENT (ERROR) trong Compose_File.
    near_miss = [
        ref_pg + "y",
        "α" + ref_pg,
        "${DWH_DB_" + _KW_PASSWORD.upper() + ":-" + DEFAULT_WORD + "}",
        "$DWH_DB_" + _KW_PASSWORD.upper(),
        "${dwh_db_" + _KW_PASSWORD + "}",
        '"' + ref_pg + "'",
        '""' + ref_pg + '""',
        '"' + ref_pg,
        "${}",
    ]
    for value in near_miss:
        lines.append("      " + key_pg + ": " + value)
        expected[len(lines)] = {("PASSWORD_ASSIGNMENT", "ERROR")}
    return "\n".join(lines) + "\n", expected


def test_p18_compose_env_reference_info_and_real_value_error() -> None:
    rng = random.Random(18)
    pw = _runtime_secret(rng)
    host = "db" + _runtime_secret(rng, 6).lower() + "." + "internal"
    ip = _ip(_base(10, rng.randrange(256), rng.randrange(256), rng.randrange(1, 255)))
    loopback = _ip(_base(127, 0, 0, 1))
    secrets = ScanSecrets(passwords=[pw], hosts=[host])
    text, expected = _compose_example(pw, host, ip, loopback)

    with _capture() as cap:
        compose = scan_text(COMPOSE_RELPATH, text, secrets, P1.find_secrets, P1.find_private_ips)
        other = scan_text("README.md", text, secrets, P1.find_secrets, P1.find_private_ips)

    got = {}
    for f in compose:
        got.setdefault(f.line, set()).add((f.kind, f.severity))
    assert got == expected

    # Ngoài Compose_File, cùng các dòng ${TÊN} vẫn là PASSWORD_ASSIGNMENT (ERROR).
    got_other = {}
    for f in other:
        got_other.setdefault(f.line, set()).add((f.kind, f.severity))
    expected_other = {
        n: {("PASSWORD_ASSIGNMENT", "ERROR") if k == INFO_KIND else (k, s) for k, s in kinds}
        for n, kinds in expected.items()
    }
    assert got_other == expected_other

    _assert_no_leak([repr(f) for f in compose + other] + [repr(secrets), *cap.texts()], [pw, host, ip])
