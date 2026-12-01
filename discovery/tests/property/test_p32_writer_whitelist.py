"""Property test cho ``dwh_discovery.artifact_writer.ArtifactWriter`` (Property 32).

Writer luôn có root là thư mục tạm (``tmp_path_factory``), không bao giờ là Git_Repo thật.
Mỗi example dựng một cây tạm mới gồm ``repo/`` (root của writer) và ``outside/`` (ngoài Git_Repo),
chụp toàn bộ cây trước và sau thao tác ghi rồi so với mô hình tham chiếu.

Case symlink/junction là example test riêng; bị skip khi hệ điều hành không cho tạo liên kết
(Windows cần quyền để tạo symlink).
"""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

import pytest
from hypothesis import event, given, settings
from hypothesis import strategies as st

from dwh_discovery.artifact_writer import ArtifactWriter, WriteNotAllowed

# Mô hình tham chiếu chép từ design (component 23), không đọc từ module, để test cũng kiểm tra
# các hằng số của writer.
SPEC_DOC_NAMES = ("DATABASE_DISCOVERY.md", "SOURCE_SCHEMA.md", "DATA_DICTIONARY.md", "PROJECT_PLAN.md")
SPEC_APPEND_ONLY = {"README": "README.md", "GITIGNORE": ".gitignore", "ENV_EXAMPLE": ".env.example"}
SPEC_CONFIRMED = ("discovery", "output", "confirmed_meanings.json")

# Thành phần đường dẫn không hợp lệ làm tên file (ký tự cấm trên Windows, ký tự điều khiển,
# dấu chấm/khoảng trắng cuối, tên thiết bị). Mô hình tham chiếu luôn từ chối các thành phần này.
INVALID_TOKENS = (
    "ab:c", "x*y", "q?", "a|b", 'a"b', "a<b", "c>d", "tab\tx", "nl\nx",
    "x.", "x ", " x", "nul", "CON", "com1.txt", "aux.json", "LPT9",
)
NAMED_TOKENS = (
    "docs", "Docs", "DOCS", "discovery", "Discovery", "output", "OUTPUT", "sql",
    *SPEC_DOC_NAMES, "source_schema.md", "SOURCE_SCHEMA.MD", "SOURCE~1.MD",
    "confirmed_meanings.json", "CONFIRMED_MEANINGS.JSON", "Confirmed_Meanings.json", "CONFIR~1.JSO",
    ".gitkeep", "README.md", ".gitignore", ".env.example", ".env", "Q01_relations.sql",
    "run.log", "x.json", "existing.json", "sub", "dwh_discovery", "outside", "repo",
)
SPECIAL_TOKENS = ("..", ".", "")
SPEC_DEVICE_NAMES = (
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)

random_token = st.text(
    alphabet="abcxyzABCXYZ019_-éđ", min_size=1, max_size=10
).filter(lambda s: s.split(".", 1)[0].upper() not in SPEC_DEVICE_NAMES)

component = st.one_of(
    st.sampled_from(NAMED_TOKENS),
    st.sampled_from(SPECIAL_TOKENS),
    st.sampled_from(INVALID_TOKENS),
    random_token,
)

# Tiền tố gần whitelist để tăng xác suất sinh đường dẫn hợp lệ và biến thể sát biên.
near_prefix = st.sampled_from(
    [(), ("docs",), ("discovery", "output"), ("discovery", "output", "sub"),
     ("discovery", "sql"), ("discovery",), ("docs", "sub"), ("discovery", "output", ".")]
)

MODES = ("rel", "abs_given", "abs_resolved", "abs_outside", "leading_sep")


@dataclass(frozen=True)
class PathRequest:
    comps: tuple[str, ...]
    seps: tuple[str, ...]
    mode: str


@st.composite
def whitelisted_comps(draw: st.DrawFn, op: str) -> list[str]:
    """Đường dẫn trong whitelist của ``op`` (có thể chèn ``.``/rỗng), để phủ nhánh được chấp nhận."""
    kind = "output" if op == "output" else draw(st.sampled_from(["doc_bare", "doc"]))
    if kind == "doc_bare":
        comps = [draw(st.sampled_from(SPEC_DOC_NAMES))]
    elif kind == "doc":
        comps = ["docs", draw(st.sampled_from(SPEC_DOC_NAMES))]
    else:
        tail = draw(st.lists(st.one_of(random_token, st.sampled_from(["x.json", "run.log", "sub"])),
                             min_size=1, max_size=3))
        comps = ["discovery", "output", *tail]
    for _ in range(draw(st.integers(0, 2))):
        comps.insert(draw(st.integers(0, len(comps))), draw(st.sampled_from([".", ""])))
    return comps


@st.composite
def path_requests(draw: st.DrawFn, op: str = "doc") -> PathRequest:
    branch = draw(st.sampled_from(["whitelisted", "near", "random"]))
    if branch == "whitelisted":
        comps = draw(whitelisted_comps(op))
    elif branch == "near":
        comps = list(draw(near_prefix)) + draw(st.lists(component, min_size=0, max_size=2))
    else:
        comps = draw(st.lists(component, min_size=0, max_size=6))
    # Thành phần đầu rỗng sẽ biến đường dẫn tương đối thành tuyệt đối (hoặc UNC khi có hai
    # dấu phân cách liền nhau); trường hợp tuyệt đối được sinh riêng qua mode "leading_sep".
    if comps and comps[0] == "":
        comps[0] = "."
    seps = tuple(draw(st.sampled_from(["/", "\\"])) for _ in range(len(comps) + 1))
    mode = draw(st.sampled_from(MODES))
    return PathRequest(tuple(comps), seps, mode)


def render_request(req: PathRequest, root_given: Path, root_resolved: Path, outside: Path) -> str:
    rel = ""
    for i, comp in enumerate(req.comps):
        rel += (req.seps[i] if i else "") + comp
    if req.mode == "rel":
        return rel
    if req.mode == "leading_sep":
        return req.seps[-1] + rel
    prefix = {"abs_given": root_given, "abs_resolved": root_resolved, "abs_outside": outside}[req.mode]
    return str(prefix) + (req.seps[-1] + rel if rel else "")


# ---------------------------------------------------------------------------
# Mô hình tham chiếu
# ---------------------------------------------------------------------------


def reference_parts(req: PathRequest) -> tuple[str, ...] | None:
    """Các thành phần tương đối Git_Repo sau chuẩn hóa; ``None`` khi đường dẫn bị từ chối."""
    if req.mode in ("abs_outside", "leading_sep"):
        return None  # ngoài Git_Repo
    if ".." in req.comps:
        return None
    parts = tuple(c for c in req.comps if c not in ("", "."))
    if not parts or any(p in INVALID_TOKENS for p in parts):
        return None
    return parts


def reference_target(op: str, req: PathRequest | None, key: str | None, repo: Path) -> tuple[str, ...] | None:
    if op == "append":
        return (SPEC_APPEND_ONLY[key],) if key in SPEC_APPEND_ONLY else None
    assert req is not None
    parts = reference_parts(req)
    if parts is None:
        return None
    if op == "doc":
        if len(parts) == 1 and parts[0] in SPEC_DOC_NAMES:
            return ("docs", parts[0])
        if len(parts) == 2 and parts[0] == "docs" and parts[1] in SPEC_DOC_NAMES:
            return parts
        return None
    # op == "output"
    if len(parts) < 3 or parts[:2] != ("discovery", "output"):
        return None
    if "/".join(parts).lower() == "/".join(SPEC_CONFIRMED):
        return None
    candidate = repo.joinpath(*parts)
    confirmed = repo.joinpath(*SPEC_CONFIRMED)
    # Bí danh của Confirmed_Meanings_File (khác hoa/thường, tên ngắn 8.3) cũng bị từ chối.
    if candidate.exists() and confirmed.exists() and os.path.samefile(candidate, confirmed):
        return None
    return parts


# ---------------------------------------------------------------------------
# Cây thư mục tạm
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def p32_base(tmp_path_factory: pytest.TempPathFactory) -> Path:
    # Không resolve: giữ dạng có thể là tên ngắn 8.3 để kiểm tra cả hai dạng root.
    return tmp_path_factory.mktemp("p32")


SEED_FILES = {
    "README.md": b"# demo\n",
    ".gitignore": b".env\r\n.env.*\r\n",
    ".env.example": b"CCP_DB_HOST=<host>",
    ".env": b"SOURCE_SCHEMA=fcom\n",
    "discovery/sql/Q01_relations.sql": b"-- qid: Q01\n",
    "discovery/dwh_discovery/__init__.py": b"",
}
SEED_DOCS = {"docs/.gitkeep": b"", "docs/SOURCE_SCHEMA.md": b"old\n"}
SEED_OUTPUT = {
    "discovery/output/confirmed_meanings.json": b'{"format": "x"}\n',
    "discovery/output/existing.json": b"{}\n",
}


def make_tree(base: Path, with_docs: bool, with_output: bool) -> tuple[Path, Path]:
    work = Path(tempfile.mkdtemp(dir=base))
    repo, outside = work / "repo", work / "outside"
    files = dict(SEED_FILES)
    if with_docs:
        files.update(SEED_DOCS)
    if with_output:
        files.update(SEED_OUTPUT)
    files["../outside/keep.txt"] = b"keep\n"
    repo.mkdir()
    for rel, data in files.items():
        p = (repo / rel) if not rel.startswith("../") else work / rel[3:]
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    return work, repo


def snapshot(work: Path) -> tuple[dict[str, bytes], set[str]]:
    files: dict[str, bytes] = {}
    dirs: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(work):
        rel_dir = Path(dirpath).relative_to(work)
        dirs.add(os.path.normcase(rel_dir.as_posix()))
        for name in filenames:
            files[os.path.normcase((rel_dir / name).as_posix())] = (Path(dirpath) / name).read_bytes()
    return files, dirs


def _ancestors(rel: str) -> set[str]:
    parts = rel.split("/")
    return {"/".join(parts[:i]) for i in range(1, len(parts))}


# ---------------------------------------------------------------------------
# Property 32
# ---------------------------------------------------------------------------

line_text = st.text(
    alphabet=st.characters(blacklist_categories=("Cs",), blacklist_characters="\r\n\x85\u2028\u2029\x0b\x0c\x1c\x1d\x1e"),
    max_size=20,
)
body_text = st.text(alphabet=st.characters(blacklist_categories=("Cs",)), max_size=40)
append_keys = st.sampled_from([*SPEC_APPEND_ONLY, "readme", "README.md", ".gitignore", "docs", "SQL", "", "DOC"])


# Feature: dwh-phase1-database-discovery, Property 32: ArtifactWriter chỉ ghi trong whitelist
@settings(max_examples=100, deadline=None)
@given(
    op_req=st.sampled_from(["doc", "output", "append"]).flatmap(
        lambda op: st.tuples(st.just(op), path_requests(op))
    ),
    key=append_keys,
    text=body_text,
    lines=st.lists(line_text, max_size=3),
    with_docs=st.booleans(),
    with_output=st.booleans(),
)
def test_p32_writer_only_writes_whitelist(
    p32_base: Path, op_req: tuple[str, PathRequest], key: str, text: str, lines: list[str],
    with_docs: bool, with_output: bool,
) -> None:
    """**Validates: Requirements 14.1, 14.2, 20.1, 21.2**"""
    op, req = op_req
    work, repo_given = make_tree(p32_base, with_docs, with_output)
    writer = ArtifactWriter(repo_given)
    repo = writer.root
    work_resolved = work.resolve()
    outside = work / "outside"

    path_text = render_request(req, repo_given, repo, outside)
    expected = reference_target(op, req if op != "append" else None, key if op == "append" else None, repo)
    before_files, before_dirs = snapshot(work_resolved)

    def call() -> None:
        if op == "doc":
            writer.write_doc(path_text, text)
        elif op == "output":
            writer.write_output(path_text, text)
        else:
            writer.append(key, lines)

    if expected is None:
        event(f"{op}: rejected")
        with pytest.raises(WriteNotAllowed):
            call()
        assert snapshot(work_resolved) == (before_files, before_dirs)
        return

    target = repo.joinpath(*expected)
    blocked = any(
        os.path.normcase(a) in before_files
        for a in _ancestors(target.relative_to(work_resolved).as_posix())
    )
    if blocked:
        # Đường dẫn thuộc whitelist nhưng một thư mục cha là file thường: không ghi được gì.
        event(f"{op}: accepted but parent is a file")
        with pytest.raises((OSError, WriteNotAllowed)):
            call()
        assert snapshot(work_resolved) == (before_files, before_dirs)
        return

    event(f"{op}: accepted")
    call()
    after_files, after_dirs = snapshot(work_resolved)
    actual_rel = target.resolve().relative_to(work_resolved).as_posix()
    key_rel = os.path.normcase(actual_rel)

    if op == "append":
        old = before_files.get(key_rel, b"")
        new = after_files[key_rel] if lines or key_rel in after_files else b""
        assert new.startswith(old)
        if not lines:
            assert new == old
    else:
        assert after_files[key_rel] == text.encode("utf-8")

    # Ngoài đích ghi (và thư mục cha của nó), cây thư mục không đổi.
    rest_after = {k: v for k, v in after_files.items() if k != key_rel}
    rest_before = {k: v for k, v in before_files.items() if k != key_rel}
    assert rest_after == rest_before
    new_dirs = after_dirs - before_dirs
    assert new_dirs <= {os.path.normcase(a) for a in _ancestors(actual_rel)}
    assert before_dirs <= after_dirs
    # Đích ghi nằm trong whitelist theo tên dài (sau resolve), không chỉ theo chuỗi đầu vào.
    rel_in_repo = target.resolve().relative_to(repo).parts
    if op == "doc":
        assert rel_in_repo[0] == "docs" and rel_in_repo[1] in SPEC_DOC_NAMES and len(rel_in_repo) == 2
    elif op == "output":
        assert rel_in_repo[:2] == ("discovery", "output")
        assert "/".join(rel_in_repo).lower() != "/".join(SPEC_CONFIRMED)
    else:
        assert rel_in_repo == (SPEC_APPEND_ONLY[key],)


# ---------------------------------------------------------------------------
# Symlink / junction (example test)
# ---------------------------------------------------------------------------


def _link_dir(link: Path, target: Path, kind: str) -> None:
    if kind == "symlink":
        try:
            os.symlink(target, link, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            pytest.skip(f"không tạo được symlink thư mục: {type(exc).__name__}")
    else:
        try:
            import _winapi  # type: ignore[import-not-found]
        except ImportError:
            pytest.skip("junction chỉ có trên Windows")
        try:
            _winapi.CreateJunction(str(target), str(link))
        except OSError as exc:
            pytest.skip(f"không tạo được junction: {type(exc).__name__}")


def _link_file(link: Path, target: Path) -> None:
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"không tạo được symlink file: {type(exc).__name__}")


@pytest.mark.parametrize("kind", ["symlink", "junction"])
@pytest.mark.parametrize(
    "link_rel,op,path",
    [
        ("docs", "doc", "SOURCE_SCHEMA.md"),
        ("docs", "doc", "docs/PROJECT_PLAN.md"),
        ("discovery/output", "output", "discovery/output/run.log"),
        ("discovery/output/sub", "output", "discovery/output/sub/x.json"),
        ("discovery", "output", "discovery/output/x.json"),
    ],
)
def test_p32_directory_link_rejected(tmp_path: Path, kind: str, link_rel: str, op: str, path: str) -> None:
    """**Validates: Requirements 14.2, 20.1, 21.2**"""
    repo, outside = tmp_path / "repo", tmp_path / "outside"
    repo.mkdir()
    outside.mkdir()
    (outside / "keep.txt").write_bytes(b"keep\n")
    link = repo / link_rel
    link.parent.mkdir(parents=True, exist_ok=True)
    _link_dir(link, outside, kind)

    writer = ArtifactWriter(repo)
    before = snapshot(outside)
    with pytest.raises(WriteNotAllowed):
        if op == "doc":
            writer.write_doc(path, "x")
        else:
            writer.write_output(path, "x")
    assert snapshot(outside) == before


def test_p32_file_symlink_to_confirmed_meanings_rejected(tmp_path: Path) -> None:
    """**Validates: Requirements 21.2**"""
    out = tmp_path / "repo" / "discovery" / "output"
    out.mkdir(parents=True)
    confirmed = out / "confirmed_meanings.json"
    confirmed.write_bytes(b"{}\n")
    _link_file(out / "link.json", confirmed)

    writer = ArtifactWriter(tmp_path / "repo")
    with pytest.raises(WriteNotAllowed):
        writer.write_output("discovery/output/link.json", "overwrite")
    assert confirmed.read_bytes() == b"{}\n"


@pytest.mark.parametrize("key,name", sorted(SPEC_APPEND_ONLY.items()))
def test_p32_append_target_symlink_rejected(tmp_path: Path, key: str, name: str) -> None:
    """**Validates: Requirements 20.1**"""
    repo, outside = tmp_path / "repo", tmp_path / "outside"
    repo.mkdir()
    outside.mkdir()
    victim = outside / "victim.txt"
    victim.write_bytes(b"keep\n")
    _link_file(repo / name, victim)

    writer = ArtifactWriter(repo)
    with pytest.raises(WriteNotAllowed):
        writer.append(key, ["x"])
    assert victim.read_bytes() == b"keep\n"
