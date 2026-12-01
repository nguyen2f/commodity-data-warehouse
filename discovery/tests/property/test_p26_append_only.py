"""Property test cho ``dwh_discovery.artifact_writer`` (Property 26).

Mọi file được ghi trong một thư mục con mới của ``tmp_path`` cho từng ví dụ; test không bao
giờ đụng ``README.md``, ``.gitignore``, ``.env.example`` thật của Git_Repo.
"""

from __future__ import annotations

import itertools
from pathlib import Path

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from dwh_discovery import artifact_writer as aw

# Mô hình tham chiếu chép từ design (component 1, 23), không đọc từ module, để test cũng kiểm
# tra các hằng số của module.
SPEC_GITIGNORE_REQUIRED = (".env", ".env.*", "!.env.example", "docs/*.md", "discovery/output/")
SPEC_OPTIONAL_VARS = {
    "ENV_LABEL": "DEV",
    "CCP_BASELINE_TABLE_COUNT": "<so_bang_trong_schema>",
    "BASELINE_PG_VERSION": "<major.minor>",
    "PK_BASELINE": "<bang:cot1,cot2;bang2:cot>",
}
SPEC_RESERVED_VARS = (
    "EXCHANGE_DB_HOST",
    "EXCHANGE_DB_PORT",
    "EXCHANGE_DB_NAME",
    "EXCHANGE_DB_USER",
    "EXCHANGE_DB_PASSWORD",
)
SPEC_README_HEADING = "## Chạy Discovery_Tool (Phase 1)"
SPEC_UV_PREFIX = "uv run --no-project --with psycopg2-binary"

FILES = {"GITIGNORE": ".gitignore", "ENV_EXAMPLE": ".env.example", "README": "README.md"}

# ---------------------------------------------------------------------------
# Hàm tham chiếu
# ---------------------------------------------------------------------------


def _lines(text: str) -> list[str]:
    """Tách dòng theo ``\\n`` (bỏ ``\\r`` cuối), bỏ BOM đầu file."""
    if text.startswith("\ufeff"):
        text = text[1:]
    return [ln[:-1] if ln.endswith("\r") else ln for ln in text.split("\n")]


def _gitignore_patterns(text: str) -> list[str]:
    out = []
    for ln in _lines(text):
        s = ln.strip()
        if s and not s.startswith("#"):
            out.append(s)
    return out


def _env_key(line: str) -> str | None:
    s = line.strip()
    if not s or s.startswith("#"):
        return None
    key, sep, _ = s.partition("=")
    if not sep:
        return None
    key = key.strip()
    if key.startswith("export "):
        key = key[len("export "):].strip()
    return key or None


def _last(items: list[str], value: str) -> int:
    idx = [i for i, x in enumerate(items) if x == value]
    return idx[-1] if idx else -1


# ---------------------------------------------------------------------------
# Generators
# ---------------------------------------------------------------------------

_SAFE_TEXT = st.text(
    alphabet=st.characters(blacklist_categories=("Cs", "Cc", "Zl", "Zp")), max_size=25
)
_WS = st.sampled_from(["", " ", "  ", "\t"])


def _padded(values) -> st.SearchStrategy[str]:
    return st.builds(lambda a, v, b: a + v + b, _WS, st.sampled_from(values), _WS)


_GITIGNORE_LINE = st.one_of(
    _padded(SPEC_GITIGNORE_REQUIRED),
    st.builds(lambda p: "#" + p, st.sampled_from(SPEC_GITIGNORE_REQUIRED + ("", " note"))),
    st.sampled_from(
        ["", "*.log", "__pycache__/", ".env.local", ".env.example", "docs/", "docs/*.MD",
         "!docs/.gitkeep", "discovery/output", "env", "!.env.*"]
    ),
    _SAFE_TEXT,
)

_ENV_VALUE = st.one_of(
    st.sampled_from(["", "<placeholder>", "DEV", "'quoted'", '"x y"', "a=b", "5432"]), _SAFE_TEXT
)


def _env_assignment(keys) -> st.SearchStrategy[str]:
    return st.builds(
        lambda exp, k, sp1, sp2, v: f"{exp}{k}{sp1}={sp2}{v}",
        st.sampled_from(["", "export "]),
        st.sampled_from(keys),
        _WS,
        _WS,
        _ENV_VALUE,
    )


_OTHER_ENV_LINE = st.one_of(
    _env_assignment(
        SPEC_RESERVED_VARS
        + ("CCP_DB_HOST", "CCP_DB_PORT", "CCP_DB_NAME", "CCP_DB_USER", "CCP_DB_PASSWORD",
           "SOURCE_SCHEMA", "OTHER_VAR")
    ),
    # Biến tùy chọn bị comment hoặc không có "=" không được tính là đã có.
    st.builds(lambda k: f"# {k}=x", st.sampled_from(sorted(SPEC_OPTIONAL_VARS))),
    st.sampled_from(sorted(SPEC_OPTIONAL_VARS)),
    st.sampled_from(["", "# comment", "#"]),
    _SAFE_TEXT.filter(lambda s: _env_key(s) not in SPEC_OPTIONAL_VARS),
)

_README_LINE = st.one_of(
    st.sampled_from(
        ["", "# commodity-data-warehouse", "## Phase 1", "## Chạy Discovery_Tool",
         "## chạy discovery_tool (phase 1)", "```powershell", "```", "- item"]
    ),
    _SAFE_TEXT,
)


@st.composite
def _file_content(draw, lines: list[str]) -> str | None:
    """Ghép dòng với ``\\n`` hoặc ``\\r\\n``; có/không có xuống dòng cuối; ``None`` = file chưa có."""
    if not lines and draw(st.booleans()):
        return None
    nl = draw(st.sampled_from(["\n", "\r\n"]))
    text = nl.join(lines)
    if lines and draw(st.booleans()):
        text += nl
    if draw(st.integers(0, 9)) == 0:
        text = "\ufeff" + text
    return text


@st.composite
def gitignore_texts(draw) -> str | None:
    return draw(_file_content(draw(st.lists(_GITIGNORE_LINE, max_size=12))))


@st.composite
def env_example_texts(draw) -> str | None:
    lines = draw(st.lists(_OTHER_ENV_LINE, max_size=10))
    # Mỗi biến tùy chọn có mặt tối đa một lần, ở vị trí ngẫu nhiên.
    present = draw(st.lists(st.sampled_from(sorted(SPEC_OPTIONAL_VARS)), unique=True))
    for key in present:
        line = draw(_env_assignment((key,)))
        lines.insert(draw(st.integers(0, len(lines))), line)
    return draw(_file_content(lines))


@st.composite
def readme_texts(draw) -> str | None:
    lines = draw(st.lists(_README_LINE, max_size=10))
    if draw(st.booleans()):
        # Mô phỏng lần chạy trước đã append mục chạy Discovery_Tool.
        section = aw.plan_readme("")
        pos = draw(st.integers(0, len(lines)))
        lines[pos:pos] = section
    return draw(_file_content(lines))


# ---------------------------------------------------------------------------
# Property 26
# ---------------------------------------------------------------------------

_COUNTER = itertools.count()


def _plan(key: str, text: str) -> list[str]:
    if key == "GITIGNORE":
        return aw.plan_gitignore(text)
    if key == "ENV_EXAMPLE":
        return aw.plan_env_example(text)
    return aw.plan_readme(text)


def _apply(writer: aw.ArtifactWriter, path: Path, key: str) -> tuple[bytes, list[str]]:
    before = path.read_bytes() if path.exists() else b""
    plan = _plan(key, before.decode("utf-8"))
    writer.append(key, plan)
    return before, plan


def _check_append_only(before: bytes, after: bytes, plan: list[str]) -> str:
    """(a): nội dung cũ là tiền tố; phần thêm là (xuống dòng nối) + các dòng của plan."""
    assert after.startswith(before)
    suffix = after[len(before):]
    if not plan:
        assert suffix == b""
        return ""
    if before and not before.endswith((b"\n", b"\r")):
        assert suffix.startswith((b"\r\n", b"\n"))
        suffix = suffix[2:] if suffix.startswith(b"\r\n") else suffix[1:]
    assert suffix.endswith(b"\n")
    appended = suffix.decode("utf-8")
    assert appended.splitlines() == plan
    return appended


# Feature: dwh-phase1-database-discovery, Property 26: Cập nhật file đã chấp nhận chỉ là append, idempotent và đủ mẫu
@settings(
    max_examples=100,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
@given(gi=gitignore_texts(), env=env_example_texts(), readme=readme_texts())
def test_p26_append_only_idempotent_complete(
    tmp_path: Path, gi: str | None, env: str | None, readme: str | None
) -> None:
    """**Validates: Requirements 1.3, 1.4, 14.4, 14.6, 21.3, 21.4**"""
    root = tmp_path / f"repo{next(_COUNTER)}"
    root.mkdir()
    initial = {"GITIGNORE": gi, "ENV_EXAMPLE": env, "README": readme}
    for key, text in initial.items():
        if text is not None:
            (root / FILES[key]).write_bytes(text.encode("utf-8"))

    writer = aw.ArtifactWriter(root)
    finals: dict[str, str] = {}
    for key, name in FILES.items():
        path = root / name
        before, plan = _apply(writer, path, key)
        after = path.read_bytes() if path.exists() else b""
        appended = _check_append_only(before, after, plan)  # (a)

        # (b) áp dụng lần hai không đổi file.
        _, plan2 = _apply(writer, path, key)
        assert plan2 == []
        assert (path.read_bytes() if path.exists() else b"") == after
        finals[key] = after.decode("utf-8")

        if key == "ENV_EXAMPLE":
            # Giá trị append là placeholder; không bao giờ append Reserved_Variables.
            for line in appended.splitlines():
                k, _, v = line.partition("=")
                assert k in SPEC_OPTIONAL_VARS and v == SPEC_OPTIONAL_VARS[k]
                assert not k.startswith("EXCHANGE_DB_")

    # (c) .gitignore đủ 5 mẫu và "!.env.example" cuối cùng đứng sau ".env.*" cuối cùng.
    patterns = _gitignore_patterns(finals["GITIGNORE"])
    assert set(SPEC_GITIGNORE_REQUIRED) <= set(patterns)
    assert _last(patterns, "!.env.example") > _last(patterns, ".env.*")

    # (d) mỗi biến tùy chọn đúng một lần; dòng EXCHANGE_DB_* ban đầu vẫn còn.
    env_lines = _lines(finals["ENV_EXAMPLE"])
    keys = [_env_key(ln) for ln in env_lines]
    for k in SPEC_OPTIONAL_VARS:
        assert keys.count(k) == 1, k
    original_exchange = [ln for ln in _lines(env or "") if (_env_key(ln) or "").startswith("EXCHANGE_DB_")]
    for ln in original_exchange:
        assert ln in env_lines

    # (e) README có heading đúng một lần cùng lệnh khám phá và lệnh --docs-only bằng uv.
    readme_final = finals["README"]
    assert sum(1 for ln in _lines(readme_final) if ln.strip() == SPEC_README_HEADING) == 1
    for cmd in (aw.DISCOVER_COMMAND, aw.DOCS_ONLY_COMMAND):
        assert cmd.startswith(SPEC_UV_PREFIX)
        assert cmd in readme_final
    assert "--docs-only" in aw.DOCS_ONLY_COMMAND
    assert "--docs-only" not in aw.DISCOVER_COMMAND
