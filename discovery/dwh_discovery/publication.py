"""Publication_Check cho repo public (Requirement 21, design component 25, D11, D12).

Chạy sau mỗi lần sinh hoặc sinh lại Discovery_Docs, theo 8 bước:

1. Committable_File = ``git ls-files -z --cached --others --exclude-standard`` (D12), bỏ đường
   dẫn không còn trên filesystem.
2. Quét nội dung Committable_File (Req 21.5): ``private_ip.find_private_ips`` +
   ``secret_scan.find_secrets`` → finding ``PRIVATE_IP | PASSWORD_VALUE | CONNECTION_URI |
   PASSWORD_ASSIGNMENT``.
3. Liệt kê Local_Only_Artifact hiện có trên filesystem: ``.env`` (và ``.env.*`` ở gốc, trừ
   ``.env.example``), ``docs/*.md``, mọi file dưới ``discovery/output/`` (gồm
   Confirmed_Meanings_File) và mọi file dưới ``docs.<env>/``, ``discovery/output.<env>/`` của
   stg/uat (dwh-env-config Req 11.2, không phụ thuộc nhánh).
4. ``git check-ignore -z --stdin`` (Req 21.6): Local_Only_Artifact không bị ignore →
   ``NOT_IGNORED``.
5. ``git ls-files -z`` (Req 21.7): đường dẫn tracked thỏa ``is_local_only_path`` → ``TRACKED``.
6. ``git status --porcelain=v1 -z --untracked-files=all`` (Req 21.7): entry local-only ``??`` →
   ``UNTRACKED_VISIBLE``; cột index khác `` ``/``?``/``!`` → ``STAGED``.
7. ``.env.example`` bị ignore → ``ENV_EXAMPLE_IGNORED`` (WARN).
8. ``evaluate``: ``passed`` khi và chỉ khi không có finding ``ERROR``. Git không chạy được →
   ``GIT_UNAVAILABLE`` (ERROR).

Mọi lệnh git đi qua ``git_guard.GitRunner`` (Req 21.9); module không chạy lệnh git ghi nào.
Báo cáo vi phạm có dạng ``<kind> <file>[:<line>]`` (Req 21.8): không bao giờ chứa giá trị
Secret, chuỗi IP hay nội dung dòng.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from dwh_discovery.environment import VALID_ENVS, roots_for
from dwh_discovery.git_guard import CHECK_IGNORE, GitRunner
from dwh_discovery.models import (
    PublicationFinding,
    PublicationInputs,
    PublicationResult,
    StatusEntry,
)
from dwh_discovery.private_ip import find_private_ips
from dwh_discovery.secret_scan import find_secrets

__all__ = [
    "CMD_COMMITTABLE",
    "CMD_STATUS",
    "CMD_TRACKED",
    "ENV_EXAMPLE",
    "GIT_UNAVAILABLE_FILE",
    "collect_local_only",
    "evaluate",
    "is_local_only_path",
    "parse_nul_list",
    "parse_status_z",
    "render_report",
    "run_publication_check",
    "scan_committable",
]

CMD_COMMITTABLE: tuple[str, ...] = ("ls-files", "-z", "--cached", "--others", "--exclude-standard")
CMD_TRACKED: tuple[str, ...] = ("ls-files", "-z")
CMD_STATUS: tuple[str, ...] = ("status", "--porcelain=v1", "-z", "--untracked-files=all")

ENV_FILE = ".env"
ENV_EXAMPLE = ".env.example"
DOCS_DIR = "docs"
OUTPUT_PREFIX = "discovery/output/"

# Thư mục anh em của stg/uat (dwh-env-config PA-EC-06, Req 11.2), không phụ thuộc nhánh hiện tại:
# mọi file dưới ``docs.<env>/`` (mẫu ``/docs.*/``) và ``discovery/output.<env>/`` (mẫu
# ``discovery/output.*/``). ``dev`` giữ Legacy_Layout ``docs/*.md`` và ``discovery/output/``.
_NAMESPACED_ROOTS = tuple(roots_for(e, Path()) for e in VALID_ENVS if e != "dev")
NAMESPACED_PREFIXES: tuple[str, ...] = tuple(
    prefix
    for r in _NAMESPACED_ROOTS
    for prefix in (r.docs.as_posix() + "/", r.discovery_output.as_posix() + "/")
)

# ``file`` của finding GIT_UNAVAILABLE (không gắn với file cụ thể; "." là gốc Git_Repo).
GIT_UNAVAILABLE_FILE = "."

# Cột index của ``git status --porcelain`` không có nghĩa "đã staged".
_NOT_STAGED_INDEX = frozenset({" ", "?", "!"})


# ---------------------------------------------------------------------------
# Hàm thuần
# ---------------------------------------------------------------------------


def _norm(relpath: str) -> str:
    """Chuẩn hóa đường dẫn tương đối về dạng ``/``, bỏ tiền tố ``./``."""
    p = relpath.replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def is_local_only_path(relpath: str) -> bool:
    """``True`` khi ``relpath`` (tương đối Git_Repo) là Local_Only_Artifact.

    - ``.env`` hoặc ``.env.*`` (trừ ``.env.example``) ở bất kỳ cấp nào, khớp ngữ nghĩa mẫu
      ``.env`` / ``.env.*`` không có ``/`` trong ``.gitignore``;
    - ``docs/<tên>.md`` ngay dưới ``docs/`` (mẫu ``docs/*.md`` không khớp thư mục con);
    - mọi file dưới ``discovery/output/``;
    - mọi file dưới ``docs.<env>/`` và ``discovery/output.<env>/`` của stg/uat (``NAMESPACED_PREFIXES``).
    """
    p = _norm(relpath)
    if not p or p.endswith("/"):
        return False
    name = p.rsplit("/", 1)[-1]
    if name == ENV_FILE or (name.startswith(ENV_FILE + ".") and name != ENV_EXAMPLE):
        return True
    parts = p.split("/")
    if len(parts) == 2 and parts[0] == DOCS_DIR and parts[1].endswith(".md") and len(parts[1]) > 3:
        return True
    return any(p.startswith(prefix) and len(p) > len(prefix) for prefix in (OUTPUT_PREFIX, *NAMESPACED_PREFIXES))


def _decode_path(raw: bytes) -> str:
    return raw.decode("utf-8", errors="replace")


def parse_nul_list(out: bytes) -> list[str]:
    """Tách output ``-z`` của git thành danh sách đường dẫn (bỏ phần tử rỗng)."""
    return [_decode_path(x) for x in (out or b"").split(b"\x00") if x]


def parse_status_z(out: bytes) -> list[StatusEntry]:
    """Parse ``git status --porcelain=v1 -z``.

    Mỗi entry là ``XY <path>\\0``; với rename/copy (``R``/``C`` ở cột X hoặc Y) git ghi thêm
    đường dẫn gốc ngay sau: ``XY <path mới>\\0<path gốc>\\0``.
    """
    entries: list[StatusEntry] = []
    tokens = (out or b"").split(b"\x00")
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if not tok:
            continue
        if len(tok) < 4 or tok[2:3] != b" ":
            continue  # dòng không đúng định dạng: bỏ qua
        x = chr(tok[0])
        y = chr(tok[1])
        path = _decode_path(tok[3:])
        orig: str | None = None
        if x in "RC" or y in "RC":
            if i < len(tokens) and tokens[i]:
                orig = _decode_path(tokens[i])
            i += 1
        entries.append(StatusEntry(index_status=x, worktree_status=y, path=path, orig_path=orig))
    return entries


def _local_only_of(entry: StatusEntry) -> str | None:
    if is_local_only_path(entry.path):
        return entry.path
    if entry.orig_path is not None and is_local_only_path(entry.orig_path):
        return entry.orig_path
    return None


def evaluate(inputs: PublicationInputs) -> PublicationResult:
    """Kết luận Publication_Check từ dữ liệu đã thu thập (hàm thuần, Property 29)."""
    findings: list[PublicationFinding] = list(inputs.content_findings)
    ignored = {_norm(p) for p in inputs.ignored}

    for path in inputs.local_only_present:
        if _norm(path) not in ignored:
            findings.append(PublicationFinding(file=path, line=None, kind="NOT_IGNORED", severity="ERROR"))

    for path in inputs.tracked:
        if is_local_only_path(path):
            findings.append(PublicationFinding(file=path, line=None, kind="TRACKED", severity="ERROR"))

    for entry in inputs.status:
        local = _local_only_of(entry)
        if local is None:
            continue
        if entry.index_status == "?" and entry.worktree_status == "?":
            findings.append(PublicationFinding(file=local, line=None, kind="UNTRACKED_VISIBLE", severity="ERROR"))
        elif entry.index_status not in _NOT_STAGED_INDEX:
            findings.append(PublicationFinding(file=local, line=None, kind="STAGED", severity="ERROR"))

    if ENV_EXAMPLE in ignored:
        findings.append(PublicationFinding(file=ENV_EXAMPLE, line=None, kind="ENV_EXAMPLE_IGNORED", severity="WARN"))

    if not inputs.git_ok:
        findings.append(
            PublicationFinding(file=GIT_UNAVAILABLE_FILE, line=None, kind="GIT_UNAVAILABLE", severity="ERROR")
        )

    findings.sort(key=lambda f: (f.file, f.line or 0, f.kind))
    confirmed = sum(1 for p in inputs.local_only_present if _norm(p) in ignored)
    return PublicationResult(
        passed=not any(f.severity == "ERROR" for f in findings),
        findings=findings,
        committable_scanned=len(inputs.committable_files),
        local_only_confirmed=confirmed,
        gitignore_added=[],
    )


def render_report(result: PublicationResult) -> list[str]:
    """Mỗi finding một dòng ``<kind> <file>[:<line>]`` (Req 21.8). Không có giá trị nào khác."""
    lines: list[str] = []
    for f in result.findings:
        loc = f.file if f.line is None else f"{f.file}:{f.line}"
        lines.append(f"{f.kind} {loc}")
    return lines


# ---------------------------------------------------------------------------
# Thu thập dữ liệu (filesystem + git qua GitRunner)
# ---------------------------------------------------------------------------


def _decode_text(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def scan_committable(root: Path, files: Iterable[str], secrets: Iterable[str | None]) -> list[PublicationFinding]:
    """Bước 2: quét nội dung Committable_File tìm Private_IP_Pattern và Secret.

    File nhị phân (có byte NUL), symlink và file không đọc được không được quét.
    """
    secret_list = [s for s in secrets if s]
    findings: list[PublicationFinding] = []
    for rel in files:
        full = root / rel
        try:
            if full.is_symlink() or not full.is_file():
                continue
            data = full.read_bytes()
        except OSError:
            continue
        if b"\x00" in data:
            continue
        text = _decode_text(data)
        for line, kind in find_private_ips(text):
            findings.append(PublicationFinding(file=rel, line=line, kind=kind, severity="ERROR"))  # type: ignore[arg-type]
        for sf in find_secrets(rel, text, secret_list):
            findings.append(PublicationFinding(file=rel, line=sf.line, kind=sf.kind, severity="ERROR"))
    return findings


def collect_local_only(root: Path) -> list[str]:
    """Bước 3: Local_Only_Artifact hiện có trên filesystem (đường dẫn tương đối, dạng ``/``)."""
    found: list[str] = []
    try:
        for child in root.iterdir():
            if child.is_file() and is_local_only_path(child.name):
                found.append(child.name)
    except OSError:
        pass
    docs = root / DOCS_DIR
    if docs.is_dir():
        for child in docs.iterdir():
            rel = f"{DOCS_DIR}/{child.name}"
            if child.is_file() and is_local_only_path(rel):
                found.append(rel)
    for prefix in (OUTPUT_PREFIX, *NAMESPACED_PREFIXES):
        output = root / prefix.rstrip("/")
        if output.is_dir():
            for child in output.rglob("*"):
                if child.is_file():
                    found.append(child.relative_to(root).as_posix())
    return sorted(set(found))


def _stdin_safe(rel: str) -> bool:
    """Đường dẫn gửi được qua ``check-ignore --stdin`` mà Git guard chấp nhận."""
    return (
        bool(rel)
        and not rel.startswith(("-", "/"))
        and ".." not in rel
        and ":" not in rel
        and "\n" not in rel
        and "\r" not in rel
        and "\x00" not in rel
    )


def _check_ignore(git: GitRunner, paths: list[str]) -> tuple[set[str], bool]:
    safe = [p for p in paths if _stdin_safe(p)]
    if not safe:
        return set(), True
    stdin = b"".join(p.encode("utf-8") + b"\x00" for p in safe)
    res = git.run(CHECK_IGNORE, stdin=stdin)
    if not res.ok:
        return set(), False
    return {_norm(p) for p in parse_nul_list(res.stdout)}, True


def run_publication_check(
    root: Path,
    secrets: Iterable[str | None],
    git: GitRunner,
    gitignore_added: Iterable[str] = (),
) -> PublicationResult:
    """Chạy đủ 8 bước của Publication_Check trên Git_Repo ``root``.

    ``git`` phải là ``GitRunner`` có ``allowed_repo`` bằng ``root``. ``GitGuardViolation`` được
    raise lên (exit 3). ``gitignore_added`` là các mẫu ``.gitignore`` đã append ở bước P0.
    """
    root = Path(root)
    git_ok = True

    # 1. Committable_File
    res = git.run(CMD_COMMITTABLE)
    committable: list[str] = []
    if res.ok:
        committable = sorted({p for p in parse_nul_list(res.stdout) if (root / p).exists()})
    else:
        git_ok = False

    # 2. Quét nội dung
    content = scan_committable(root, committable, secrets)

    # 3. Local_Only_Artifact hiện có
    local_only = collect_local_only(root)

    # 4. check-ignore (kèm .env.example cho bước 7)
    probe = list(local_only)
    if (root / ENV_EXAMPLE).is_file():
        probe.append(ENV_EXAMPLE)
    ignored, ok = _check_ignore(git, probe)
    git_ok = git_ok and ok

    # 5. ls-files
    res = git.run(CMD_TRACKED)
    tracked = parse_nul_list(res.stdout) if res.ok else []
    git_ok = git_ok and res.ok

    # 6. status
    res = git.run(CMD_STATUS)
    status = parse_status_z(res.stdout) if res.ok else []
    git_ok = git_ok and res.ok

    # 7 + 8. Kết luận
    result = evaluate(
        PublicationInputs(
            committable_files=committable,
            content_findings=content,
            local_only_present=local_only,
            ignored=ignored,
            tracked=tracked,
            status=status,
            git_ok=git_ok,
        )
    )
    result.gitignore_added = list(gitignore_added)
    return result
