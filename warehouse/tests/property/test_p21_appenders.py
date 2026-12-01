"""Property 21: Append file đã chấp nhận chỉ thêm vào cuối và idempotent.

**Validates: Requirements 20.4, 22.1, 23.2**

Sinh nội dung ban đầu ngẫu nhiên cho ``.gitignore``, ``.env.example``, ``README.md`` (dòng ngẫu
nhiên, có/không có ``warehouse/local/`` hoặc ``warehouse/local``, có/không có một phần biến DWH,
có/không có heading Phase 2, có/không có xuống dòng cuối, ``\\n`` hoặc ``\\r\\n``, dòng
``EXCHANGE_DB_*``, có/không có BOM, file chưa tồn tại), ghi vào một thư mục con của ``tmp_path``
rồi gọi ``apply_appends`` hai lần. Kiểm tra:

- nội dung ban đầu là tiền tố nguyên vẹn (theo byte) của nội dung mới, các dòng ban đầu giữ nguyên;
- lần áp dụng thứ hai không đổi file nào và ``plan_*`` trên nội dung mới trả ``None``;
- ``.gitignore`` có ``warehouse/local/`` đúng một lần (tính cả dạng không có ``/``);
- ``.env.example`` có mỗi biến của ``ENV_EXAMPLE_VARS`` đúng một lần với giá trị dạng ``<...>``;
- ``README.md`` có heading Phase 2 đúng một lần.

Chỉ ghi trong ``tmp_path``; không đụng file thật của Git_Repo.
"""

from __future__ import annotations

import itertools
import re
from pathlib import Path

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from dwh_warehouse.appenders import (
    APPEND_TARGETS,
    ENV_EXAMPLE_VARS,
    README_HEADING,
    apply_appends,
    plan_env_example,
    plan_gitignore,
    plan_readme,
)

_BOM = "\ufeff"
_GITIGNORE_EQUIVALENTS = {"warehouse/local/", "warehouse/local"}
_PLACEHOLDER_RE = re.compile(r"^<[^<>\r\n]+>$")
_COUNTER = itertools.count()

# ---------------------------------------------------------------------------
# Strategy
# ---------------------------------------------------------------------------

# Ký tự cho dòng ngẫu nhiên: chữ, số, dấu câu, khoảng trắng trong dòng. Loại Cc/Zl/Zp để
# ``str.splitlines`` không tách thêm dòng ngoài ý muốn; loại ``=`` để dòng ngẫu nhiên không
# thành phép gán biến môi trường.
_TEXT = st.text(
    alphabet=st.characters(
        whitelist_categories=("Lu", "Ll", "Nd", "Pc", "Pd", "Po", "Ps", "Pe", "Zs"),
        blacklist_characters="=",
    ),
    max_size=30,
)


def _random_line() -> st.SearchStrategy[str]:
    """Dòng ngẫu nhiên không trùng mẫu ``.gitignore`` hay heading Phase 2 (các dòng này sinh riêng)."""
    return st.one_of(st.just(""), _TEXT, _TEXT.map(lambda s: "# " + s)).filter(
        lambda s: s.strip() not in _GITIGNORE_EQUIVALENTS and s.strip() != README_HEADING
    )


_GITIGNORE_PRESENT = st.sampled_from(
    ["warehouse/local/", "warehouse/local", "  warehouse/local/  ", "\twarehouse/local"]
)
_GITIGNORE_NEAR_MISS = st.sampled_from(
    ["warehouse/local/*", "/warehouse/local/", "# warehouse/local/", "warehouse/localx", ".env", "docs/*.md"]
)

_ENV_OTHER = st.sampled_from(
    [
        "EXCHANGE_DB_HOST=<host_exchange>",
        "EXCHANGE_DB_PORT=<port_exchange>",
        "EXCHANGE_DB_NAME=<ten_database_exchange>",
        "EXCHANGE_DB_USER=<user_exchange>",
        "EXCHANGE_DB_PASSWORD=<mat_khau_exchange>",
        "CCP_DB_NAME=<ten_database_ccp>",
        "# DWH_DB_NAME=<comment_khong_tinh>",
    ]
)
_PLACEHOLDER = st.text(
    alphabet=st.characters(whitelist_categories=("Ll", "Nd"), whitelist_characters="_"),
    min_size=1,
    max_size=12,
).map(lambda s: f"<{s}>")


@st.composite
def _env_dwh_lines(draw: st.DrawFn) -> list[str]:
    """Một phần (có thể rỗng hoặc đủ) biến DWH, mỗi biến tối đa một lần, giá trị ``<...>``."""
    keys = draw(st.lists(st.sampled_from(list(ENV_EXAMPLE_VARS)), unique=True))
    lines = []
    for key in keys:
        prefix = draw(st.sampled_from(["", "export ", "  "]))
        sep = draw(st.sampled_from(["=", " = ", "= "]))
        lines.append(f"{prefix}{key}{sep}{draw(_PLACEHOLDER)}")
    return lines


_README_PRESENT = st.sampled_from([README_HEADING, "  " + README_HEADING, README_HEADING + "  "])
_README_NEAR_MISS = st.sampled_from(
    ["## Kiểm chứng DWH schema (Phase 1)", "# " + README_HEADING, README_HEADING + " cũ", "## Phase 2"]
)


@st.composite
def _assemble(draw: st.DrawFn, special: st.SearchStrategy[list[str]], filler: st.SearchStrategy[str]) -> str | None:
    """Trộn dòng đặc biệt với dòng ngẫu nhiên, chọn kiểu xuống dòng, xuống dòng cuối, BOM.

    Trả ``None`` khi file chưa tồn tại.
    """
    if draw(st.integers(min_value=0, max_value=9)) == 0:
        return None
    lines = draw(st.lists(filler, max_size=8))
    for line in draw(special):
        lines.insert(draw(st.integers(min_value=0, max_value=len(lines))), line)
    nl = draw(st.sampled_from(["\n", "\r\n"]))
    text = nl.join(lines)
    if lines and draw(st.booleans()):
        text += nl
    if draw(st.integers(min_value=0, max_value=7)) == 0:
        text = _BOM + text
    return text


def _optional(line: st.SearchStrategy[str]) -> st.SearchStrategy[list[str]]:
    return st.one_of(st.just([]), line.map(lambda s: [s]))


_GITIGNORE_TEXT = _assemble(
    _optional(_GITIGNORE_PRESENT),
    st.one_of(_random_line(), _GITIGNORE_NEAR_MISS),
)
_ENV_TEXT = _assemble(_env_dwh_lines(), st.one_of(_random_line(), _ENV_OTHER))
_README_TEXT = _assemble(_optional(_README_PRESENT), st.one_of(_random_line(), _README_NEAR_MISS))

# ---------------------------------------------------------------------------
# Kiểm tra độc lập với mã nguồn
# ---------------------------------------------------------------------------


def _decode(data: bytes) -> str:
    text = data.decode("utf-8")
    return text[1:] if text.startswith(_BOM) else text


def _gitignore_count(text: str) -> int:
    return sum(1 for line in text.splitlines() if line.strip() in _GITIGNORE_EQUIVALENTS)


def _env_assignments(text: str) -> list[tuple[str, str]]:
    pairs = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        pairs.append((key, value.strip()))
    return pairs


def _readme_count(text: str) -> int:
    return sum(1 for line in text.splitlines() if line.strip() == README_HEADING)


def _new_repo(tmp_path: Path) -> Path:
    root = tmp_path / f"repo-{next(_COUNTER)}"
    root.mkdir()
    return root


# ---------------------------------------------------------------------------
# Property
# ---------------------------------------------------------------------------


@settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(gitignore=_GITIGNORE_TEXT, env_example=_ENV_TEXT, readme=_README_TEXT)
def test_append_only_and_idempotent(
    tmp_path: Path, gitignore: str | None, env_example: str | None, readme: str | None
) -> None:
    root = _new_repo(tmp_path)
    initial: dict[str, str | None] = {
        "GITIGNORE": gitignore,
        "ENV_EXAMPLE": env_example,
        "README": readme,
    }
    before: dict[str, bytes] = {}
    for key, relpath in APPEND_TARGETS.items():
        content = initial[key]
        if content is None:
            before[key] = b""
            continue
        data = content.encode("utf-8")
        (root / relpath).write_bytes(data)
        before[key] = data

    apply_appends(root)
    after = {key: (root / relpath).read_bytes() for key, relpath in APPEND_TARGETS.items()}

    # Chỉ thêm vào cuối: nội dung ban đầu là tiền tố nguyên vẹn, dòng ban đầu giữ nguyên.
    for key in APPEND_TARGETS:
        assert after[key].startswith(before[key]), key
        old_lines = _decode(before[key]).splitlines() if before[key] else []
        new_lines = _decode(after[key]).splitlines()
        assert new_lines[: len(old_lines)] == old_lines, key
        if after[key] != before[key]:
            assert after[key].endswith(b"\n"), key

    # Idempotent: lần hai không đổi file, plan_* trả None.
    second = apply_appends(root)
    assert second.appended == ()
    assert {key: (root / relpath).read_bytes() for key, relpath in APPEND_TARGETS.items()} == after
    gi_text = after["GITIGNORE"].decode("utf-8")
    env_text = after["ENV_EXAMPLE"].decode("utf-8")
    readme_text = after["README"].decode("utf-8")
    assert plan_gitignore(gi_text) is None
    assert plan_env_example(env_text) is None
    assert plan_readme(readme_text) is None

    # .gitignore: warehouse/local/ đúng một lần (tính cả dạng không có '/').
    assert _gitignore_count(_decode(after["GITIGNORE"])) == 1

    # .env.example: mỗi biến DWH đúng một lần, giá trị dạng <...>.
    pairs = _env_assignments(_decode(after["ENV_EXAMPLE"]))
    for var in ENV_EXAMPLE_VARS:
        values = [value for key, value in pairs if key == var]
        assert len(values) == 1, var
        assert _PLACEHOLDER_RE.match(values[0]), var
    # Các phép gán ban đầu (gồm EXCHANGE_DB_*) vẫn còn nguyên.
    old_pairs = _env_assignments(_decode(before["ENV_EXAMPLE"])) if before["ENV_EXAMPLE"] else []
    assert pairs[: len(old_pairs)] == old_pairs

    # README.md: heading Phase 2 đúng một lần.
    assert _readme_count(_decode(after["README"])) == 1
