"""Property test cho ``dwh_discovery.publication.evaluate`` và ``render_report``.

Mô hình tham chiếu dựa trên hai kho đường dẫn đã gán nhãn sẵn (Local_Only_Artifact hay
không), độc lập với ``is_local_only_path``. Đường dẫn có thể được biến dạng bằng ``\\`` hoặc
tiền tố ``./``; biến dạng không đổi nhãn.

Chỉ dùng hàm thuần: không chạy git, không đụng filesystem. Giá trị Secret và chuỗi IP được
dựng lúc chạy (IP từ số nguyên), nên file này không chứa literal IP hay password.
"""

from __future__ import annotations

from collections import Counter

from hypothesis import example, given, settings
from hypothesis import strategies as st

from dwh_discovery import publication as pub
from dwh_discovery.models import PublicationFinding, PublicationInputs, StatusEntry

# Kho đường dẫn có nhãn. Không đường dẫn nào chứa dạng "số.số.số.số" hay ký tự của Secret.
LOCAL_ONLY_POOL = (
    ".env",
    ".env.local",
    ".env.prod",
    "sub/.env",
    "docs/A.md",
    "docs/B.md",
    "docs/SOURCE_SCHEMA.md",
    "docs/DATA_DICTIONARY.md",
    "discovery/output/x.json",
    "discovery/output/confirmed_meanings.json",
    "discovery/output/a/b.csv",
    "discovery/output/run.log",
)
NON_LOCAL_POOL = (
    ".env.example",
    "sub/.env.example",
    "docs/.gitkeep",
    "docs/sub/X.md",
    "README.md",
    "plan.md",
    "moved.txt",
    "discovery/sql/Q01_relations.sql",
    "discovery/outputx/a.json",
    "discovery/dwh_discovery/publication.py",
    "src/main.py",
)
ALL_POOL = LOCAL_ONLY_POOL + NON_LOCAL_POOL

CONTENT_KINDS = ("PRIVATE_IP", "PASSWORD_VALUE", "CONNECTION_URI", "PASSWORD_ASSIGNMENT")
STATUS_CHARS = (" ", "M", "A", "D", "R", "C", "U", "T", "?", "!")
NOT_STAGED = {" ", "?", "!"}

# Ký tự Secret không xuất hiện trong kho đường dẫn hay tên kind.
SECRET_ALPHABET = "QWZJKV#%&~"


def _ref_norm(p: str) -> str:
    p = p.replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def _ref_local(p: str) -> bool:
    return _ref_norm(p) in LOCAL_ONLY_POOL


@st.composite
def variant(draw, base: str) -> str:
    kind = draw(st.sampled_from(["plain", "plain", "plain", "backslash", "dot"]))
    if kind == "backslash":
        return base.replace("/", "\\")
    if kind == "dot":
        return "./" + base
    return base


def pool_path(pool: tuple[str, ...]) -> st.SearchStrategy[str]:
    return st.sampled_from(pool).flatmap(lambda b: variant(b))


@st.composite
def content_findings(draw) -> list[PublicationFinding]:
    items = draw(
        st.lists(
            st.tuples(st.sampled_from(NON_LOCAL_POOL), st.integers(1, 500), st.sampled_from(CONTENT_KINDS)),
            max_size=5,
        )
    )
    return [PublicationFinding(file=f, line=ln, kind=k, severity="ERROR") for f, ln, k in items]


@st.composite
def status_entries(draw) -> list[StatusEntry]:
    out: list[StatusEntry] = []
    for _ in range(draw(st.integers(0, 6))):
        if draw(st.booleans()):
            x, y = "?", "?"
        else:
            x = draw(st.sampled_from(STATUS_CHARS))
            y = draw(st.sampled_from(STATUS_CHARS))
        path = draw(pool_path(ALL_POOL))
        orig = draw(pool_path(ALL_POOL)) if (x in "RC" or y in "RC" or draw(st.booleans())) else None
        out.append(StatusEntry(index_status=x, worktree_status=y, path=path, orig_path=orig))
    return out


@st.composite
def publication_inputs(draw) -> PublicationInputs:
    git_ok = draw(st.booleans())
    local_present = draw(st.lists(st.sampled_from(LOCAL_ONLY_POOL), unique=True, max_size=len(LOCAL_ONLY_POOL)))
    if git_ok or draw(st.booleans()):
        ignored = set(draw(st.lists(pool_path(ALL_POOL), max_size=12)))
    else:
        ignored = set()  # git hỏng: run_publication_check truyền tập ignored rỗng
    return PublicationInputs(
        committable_files=draw(st.lists(st.sampled_from(NON_LOCAL_POOL), unique=True)),
        content_findings=draw(content_findings()),
        local_only_present=local_present,
        ignored=ignored,
        tracked=draw(st.lists(pool_path(ALL_POOL), unique=True, max_size=8)),
        status=draw(status_entries()),
        git_ok=git_ok,
    )


def _reference(inputs: PublicationInputs) -> tuple[Counter, int]:
    ignored = {_ref_norm(p) for p in inputs.ignored}
    exp: Counter = Counter()
    for f in inputs.content_findings:
        exp[(f.kind, f.file, f.line, f.severity)] += 1
    for p in inputs.local_only_present:
        if _ref_norm(p) not in ignored:
            exp[("NOT_IGNORED", p, None, "ERROR")] += 1
    for p in inputs.tracked:
        if _ref_local(p):
            exp[("TRACKED", p, None, "ERROR")] += 1
    for e in inputs.status:
        if _ref_local(e.path):
            local = e.path
        elif e.orig_path is not None and _ref_local(e.orig_path):
            local = e.orig_path
        else:
            continue
        if e.index_status == "?" and e.worktree_status == "?":
            exp[("UNTRACKED_VISIBLE", local, None, "ERROR")] += 1
        elif e.index_status not in NOT_STAGED:
            exp[("STAGED", local, None, "ERROR")] += 1
    if ".env.example" in ignored:
        exp[("ENV_EXAMPLE_IGNORED", ".env.example", None, "WARN")] += 1
    if not inputs.git_ok:
        exp[("GIT_UNAVAILABLE", pub.GIT_UNAVAILABLE_FILE, None, "ERROR")] += 1
    confirmed = sum(1 for p in inputs.local_only_present if _ref_norm(p) in ignored)
    return exp, confirmed


def _ip(value: int) -> str:
    return ".".join(str((value >> s) & 0xFF) for s in (24, 16, 8, 0))


_PRIVATE_10 = st.integers(10 << 24, (10 << 24) | 0xFFFFFF)

_EX_RENAME = PublicationInputs(
    committable_files=["README.md"],
    content_findings=[PublicationFinding("README.md", 2, "PRIVATE_IP", "ERROR")],
    local_only_present=["docs/A.md"],
    ignored={".env.example", "docs\\A.md"},
    tracked=["docs/B.md"],
    status=[
        StatusEntry("R", " ", "moved.txt", "discovery/output/x.json"),
        StatusEntry("!", "!", "discovery/output/run.log", None),
        StatusEntry("?", "?", "./.env", None),
    ],
    git_ok=True,
)
_EX_GIT_DOWN = PublicationInputs(
    committable_files=[],
    content_findings=[],
    local_only_present=[".env", "docs/A.md"],
    ignored=set(),
    tracked=[],
    status=[],
    git_ok=False,
)
_EX_WARN_ONLY = PublicationInputs(
    committable_files=["README.md"],
    content_findings=[],
    local_only_present=[".env"],
    ignored={".env", "./.env.example"},
    tracked=["README.md"],
    status=[StatusEntry(" ", "M", "README.md", None)],
    git_ok=True,
)


# Feature: dwh-phase1-database-discovery, Property 29: Kết luận Publication_Check khớp mô hình tham chiếu
@settings(max_examples=200, deadline=None)
@given(
    inputs=publication_inputs(),
    secret=st.text(alphabet=SECRET_ALPHABET, min_size=4, max_size=16),
    ip_value=_PRIVATE_10,
)
@example(inputs=_EX_RENAME, secret="QWZJ#", ip_value=(10 << 24) | 1)
@example(inputs=_EX_GIT_DOWN, secret="KV%&~", ip_value=(10 << 24) | 0xFFFFFF)
@example(inputs=_EX_WARN_ONLY, secret="ZZZZ", ip_value=(10 << 24) | 0x010203)
def test_p29_evaluate_matches_reference_model(inputs: PublicationInputs, secret: str, ip_value: int) -> None:
    """**Validates: Requirements 21.1, 21.5, 21.6, 21.7, 21.8**"""
    expected, confirmed = _reference(inputs)

    result = pub.evaluate(inputs)

    got = Counter((f.kind, f.file, f.line, f.severity) for f in result.findings)
    assert got == expected
    assert result.passed is (not any(sev == "ERROR" for (_, _, _, sev) in expected))
    assert result.committable_scanned == len(inputs.committable_files)
    assert result.local_only_confirmed == confirmed
    if not inputs.git_ok:
        assert result.passed is False

    # Báo cáo vi phạm: đúng một dòng "<kind> <file>[:<line>]" cho mỗi finding, không gì khác.
    report = pub.render_report(result)
    assert report == [
        f"{f.kind} {f.file}" if f.line is None else f"{f.kind} {f.file}:{f.line}" for f in result.findings
    ]
    text = "\n".join(report)
    assert secret not in text
    assert _ip(ip_value) not in text
