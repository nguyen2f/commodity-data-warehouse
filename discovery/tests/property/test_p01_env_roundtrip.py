"""Property test cho Env_File parser và thứ tự ưu tiên biến môi trường.

# Feature: dwh-phase1-database-discovery, Property 1: Env file round trip và thứ tự ưu tiên

**Validates: Requirements 1.1, 1.2**

- Round trip: tập cặp ``KEY=VALUE`` hợp lệ (value có ``=``, khoảng trắng, dấu nháy, Unicode)
  render thành văn bản ``.env`` rồi ``parse_env_file`` cho lại đúng tập cặp ban đầu.
- Thứ tự ưu tiên: biến có mặt ở cả Env_File và biến môi trường thì ``load_config`` dùng giá trị
  biến môi trường; biến môi trường rỗng/chỉ khoảng trắng/placeholder ``<...>`` là chưa đặt nên
  giá trị Env_File được dùng.

Env_File chỉ được ghi trong ``tmp_path``; ``environ`` luôn là dict do test dựng, không đọc
``os.environ`` hay ``.env`` thật. Mọi host/password là giá trị do hypothesis sinh lúc chạy.
"""

from __future__ import annotations

from pathlib import Path

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from dwh_discovery.config import is_unset, load_config, parse_env_file

# Ký tự mà str.splitlines() coi là xuống dòng: value hợp lệ trong .env không chứa chúng.
_LINE_BREAKS = "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"
_QUOTES = ("'", '"')

_line_text = st.text(
    alphabet=st.characters(blacklist_categories=("Cs",), blacklist_characters=_LINE_BREAKS),
    max_size=40,
)

# Value có chủ đích chứa '=', khoảng trắng hai đầu, dấu nháy và Unicode.
_values = st.one_of(
    _line_text,
    st.builds(
        lambda a, b: f"{a}={b}",
        _line_text,
        _line_text,
    ),
    st.builds(lambda q, s: f"{q}{s}{q}", st.sampled_from(_QUOTES), _line_text),
    st.builds(lambda s: f"  {s}\t", _line_text),
)

_keys = st.from_regex(r"[A-Za-z_][A-Za-z0-9_]{0,20}", fullmatch=True)

_comments = st.builds(
    lambda indent, body: f"{indent}#{body}",
    st.sampled_from(["", " ", "\t"]),
    _line_text,
)


def _is_bare_safe(value: str) -> bool:
    """Value ghi không cần nháy mà parser vẫn trả nguyên văn."""
    if value != value.strip():
        return False
    return not (len(value) >= 2 and value[0] in _QUOTES and value[-1] == value[0])


@st.composite
def _env_documents(draw: st.DrawFn) -> tuple[dict[str, str], str]:
    """Sinh (tập cặp mong đợi, văn bản .env đã render)."""
    pairs = draw(st.dictionaries(_keys, _values, max_size=12))
    lines: list[str] = []
    for key, value in pairs.items():
        lines.extend(draw(st.lists(st.one_of(_comments, st.just("")), max_size=2)))
        style = draw(st.sampled_from(["double", "single", "bare"]))
        if style == "bare" and not _is_bare_safe(value):
            style = "double"
        rendered = value if style == "bare" else (
            f'"{value}"' if style == "double" else f"'{value}'"
        )
        prefix = draw(st.sampled_from(["", "export "]))
        lhs_pad = draw(st.sampled_from(["", " "]))
        rhs_pad = draw(st.sampled_from(["", " "]))
        tail = draw(st.sampled_from(["", " ", "\t"]))
        lines.append(f"{prefix}{key}{lhs_pad}={rhs_pad}{rendered}{tail}")
    lines.extend(draw(st.lists(_comments, max_size=2)))
    newline = draw(st.sampled_from(["\n", "\r\n"]))
    text = newline.join(lines) + draw(st.sampled_from(["", newline]))
    if draw(st.booleans()):
        text = "\ufeff" + text
    return pairs, text


@settings(max_examples=100, deadline=None)
@given(doc=_env_documents())
def test_parse_env_file_round_trip(doc: tuple[dict[str, str], str]) -> None:
    pairs, text = doc
    assert parse_env_file(text) == pairs


# ---------------------------------------------------------------------------
# Thứ tự ưu tiên: biến môi trường > Env_File
# ---------------------------------------------------------------------------

_set_text = _line_text.filter(lambda v: not is_unset(v))
_unset_env_values = st.sampled_from(["", "   ", "\t", "<placeholder>", " <chua_dat> "])

# tên biến -> (strategy sinh giá trị dạng chuỗi, hàm chuẩn hóa giá trị mong đợi, getter từ AppConfig)
_VAR_SPECS = {
    "CCP_DB_HOST": (_set_text, str.strip, lambda c: c.ccp.host),
    "CCP_DB_PORT": (st.integers(1, 65535).map(str), int, lambda c: c.ccp.port),
    "CCP_DB_NAME": (_set_text, str.strip, lambda c: c.ccp.dbname),
    "CCP_DB_USER": (_set_text, str.strip, lambda c: c.ccp.user),
    "CCP_DB_PASSWORD": (_set_text, lambda v: v, lambda c: c.ccp.password),
    "SOURCE_SCHEMA": (_set_text, str.strip, lambda c: c.source_schema),
    "ENV_LABEL": (_set_text, str.strip, lambda c: c.env_label),
    "BASELINE_PG_VERSION": (_set_text, str.strip, lambda c: c.baseline.pg_version),
    "CCP_BASELINE_TABLE_COUNT": (
        st.integers(0, 10**6).map(str),
        int,
        lambda c: c.baseline.table_count,
    ),
}


@st.composite
def _precedence_cases(draw: st.DrawFn) -> tuple[dict[str, str], dict[str, str], dict[str, object]]:
    """Sinh (giá trị Env_File, environ, giá trị mong đợi sau chuẩn hóa)."""
    file_vars: dict[str, str] = {}
    environ: dict[str, str] = {}
    expected: dict[str, object] = {}
    for name, (strategy, normalize, _getter) in _VAR_SPECS.items():
        file_value = draw(strategy)
        file_vars[name] = file_value
        state = draw(st.sampled_from(["absent", "override", "unset"]))
        if state == "override":
            env_value = draw(strategy)
            environ[name] = env_value
            expected[name] = normalize(env_value)
        else:
            if state == "unset":
                environ[name] = draw(_unset_env_values)
            expected[name] = normalize(file_value)
    return file_vars, environ, expected


@settings(
    max_examples=100,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(case=_precedence_cases())
def test_load_config_environ_overrides_env_file(
    tmp_path: Path,
    case: tuple[dict[str, str], dict[str, str], dict[str, object]],
) -> None:
    file_vars, environ, expected = case
    env_path = tmp_path / "test.env"
    # Mọi value được bao bằng nháy kép để giữ nguyên khoảng trắng hai đầu (round trip ở trên).
    text = "\n".join(f'{key}="{value}"' for key, value in file_vars.items()) + "\n"
    env_path.write_text(text, encoding="utf-8")

    cfg = load_config(env_path, environ=environ)

    for name, (_strategy, _normalize, getter) in _VAR_SPECS.items():
        assert getter(cfg) == expected[name], name
    assert cfg.targets == (cfg.ccp,)
