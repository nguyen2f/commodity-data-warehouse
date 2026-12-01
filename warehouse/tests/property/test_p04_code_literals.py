"""Property 4: Literal trùng giá trị mã (Req 22.5).

Với mọi tập giá trị mã và văn bản SQL chứa literal ngẫu nhiên (một số bằng giá trị mã, một số là chuỗi
con hoặc chuỗi chứa giá trị mã, một số giá trị mã chỉ nằm trong comment hoặc quoted identifier),
``find_code_literals`` trả đúng tập số dòng (tăng dần, không trùng) có literal **bằng** một giá trị mã,
và kết quả chỉ gồm số dòng, không chứa giá trị nào.

Kèm ví dụ cho bước H3 của ``run_hygiene`` trên Git_Repo tạm: literal trùng → ``CODE_VALUE_LITERAL``,
văn bản không tách được token → ``LEX_ERROR`` kèm số dòng.

Giá trị mã trong file này là tổng hợp (sinh từ bảng chữ cái riêng lúc chạy), không lấy từ Allcode_Table.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_warehouse.hygiene import find_code_literals, run_hygiene
from dwh_warehouse.sql_lexer import SqlLexError, render_string_literal

# Bảng chữ cái tổng hợp nhỏ để chuỗi con / chuỗi chứa của giá trị mã hay trùng một giá trị mã khác.
# Không có "/", "*", "$", "\n" để giá trị mã đặt được trong comment và dollar-quote mà không phá cú pháp.
_CODE_ALPHABET = "QXZJ79_"

_code_sets = st.frozensets(st.text(alphabet=_CODE_ALPHABET, min_size=1, max_size=4), min_size=1, max_size=5)

_whitespace = st.sampled_from([" ", "\t", "\n", "\r\n", "  \n\n", "\n \t", "\f"])
_separator = st.lists(
    st.one_of(_whitespace, st.just("/* nhiễu */"), st.just("-- nhiễu\n")), min_size=1, max_size=3
).map("".join)

_noise = st.sampled_from(["SELECT", "INSERT", "VALUES", "E", "e", "a$b", "$1", ",", "(", ")", "=", ";", "1", "1.5"])


def _render_escape(value: str) -> str:
    """Literal ``E'...'``: escape ``\\`` và ``'`` bằng backslash."""
    return "E'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


@st.composite
def _literal_value(draw: st.DrawFn, codes: list[str]) -> str:
    """Giá trị literal: bằng mã, chuỗi con thật sự, chuỗi chứa, khác hoa thường, đệm trắng, ngẫu nhiên."""
    code = draw(st.sampled_from(codes))
    kind = draw(st.sampled_from(["exact", "substring", "superstring", "case", "padded", "random"]))
    if kind == "exact":
        return code
    if kind == "substring":
        i = draw(st.integers(0, len(code)))
        j = draw(st.integers(i, len(code)))
        if (i, j) == (0, len(code)):
            j -= 1
        return code[i:j]
    if kind == "superstring":
        affix = st.text(alphabet=_CODE_ALPHABET + " '-\n", max_size=2)
        prefix, suffix = draw(affix), draw(affix)
        if not prefix and not suffix:
            suffix = draw(st.sampled_from(list(_CODE_ALPHABET)))
        return prefix + code + suffix
    if kind == "case":
        return code.lower()
    if kind == "padded":
        return draw(st.sampled_from([" ", "\t", "\n"])) + code
    return draw(st.text(max_size=6))


@st.composite
def _hidden_code(draw: st.DrawFn, codes: list[str]) -> str:
    """Giá trị mã chỉ nằm trong comment hoặc quoted identifier (không phải string literal)."""
    code = draw(st.sampled_from(codes))
    quoted = render_string_literal(code)
    ident = '"' + code.replace('"', '""') + '"'
    return draw(
        st.sampled_from(
            [
                f"-- {quoted} {ident}\n",
                f"/* {quoted} */",
                f"/* /* {quoted} */ {ident} */",
                f"/*\n{quoted}\n*/",
                ident,
            ]
        )
    )


@st.composite
def sql_documents(draw: st.DrawFn) -> tuple[frozenset[str], str, list[int]]:
    """Trả (tập giá trị mã, văn bản SQL, danh sách dòng mong đợi tăng dần không trùng)."""
    codes = draw(_code_sets)
    ordered = sorted(codes)
    kinds = draw(st.lists(st.sampled_from(["lit", "lit", "hidden", "noise"]), max_size=12))

    parts: list[str] = []
    expected: set[int] = set()
    for index, kind in enumerate(kinds):
        if index > 0:
            parts.append(draw(_separator))
        if kind == "lit":
            value = draw(_literal_value(ordered))
            forms = ["standard", "escape"] + (["dollar"] if "$" not in value else [])
            form = draw(st.sampled_from(forms))
            if form == "standard":
                text = render_string_literal(value)
            elif form == "escape":
                text = _render_escape(value)
            else:
                tag = draw(st.sampled_from(["", "q", "body"]))
                text = f"${tag}${value}${tag}$"
            if value in codes:
                expected.add("".join(parts).count("\n") + 1)
            parts.append(text)
        elif kind == "hidden":
            parts.append(draw(_hidden_code(ordered)))
        else:
            parts.append(draw(_noise))
    return codes, "".join(parts), sorted(expected)


# Feature: dwh-phase2-star-schema, Property 4: Literal trùng giá trị mã
@settings(max_examples=300, deadline=None)
@given(sql_documents())
def test_p04_find_code_literals_matches_reference(doc: tuple[frozenset[str], str, list[int]]) -> None:
    """**Validates: Requirements 22.5**"""
    codes, sql, expected = doc
    result = find_code_literals(sql, codes)
    assert result == expected
    assert all(type(line) is int for line in result)
    # set và frozenset cho cùng kết quả
    assert find_code_literals(sql, set(codes)) == expected


def test_p04_unterminated_literal_raises_lex_error_with_line() -> None:
    """**Validates: Requirements 22.5**"""
    code = "QX" + "7"
    sql = f"SELECT 1;\nSELECT {render_string_literal(code)};\nSELECT 'không đóng\n"
    with pytest.raises(SqlLexError) as info:
        find_code_literals(sql, {code})
    assert info.value.line == 3


# ---------------------------------------------------------------------------
# H3 trong run_hygiene (Git_Repo tạm, git và Phase 1 giả; không đọc .env thật)
# ---------------------------------------------------------------------------


class _StubGit:
    """``GitRunner`` giả: mọi lệnh thành công, stdout rỗng."""

    def run(self, args: Any, stdin: bytes | None = None) -> SimpleNamespace:
        return SimpleNamespace(ok=True, stdout=b"")


def _phase1_stub() -> SimpleNamespace:
    return SimpleNamespace(
        find_secrets=lambda rel, text, values: [],
        find_private_ips=lambda text: [],
        parse_env_file=lambda text: {},
        parse_nul_list=lambda data: [p for p in data.decode("utf-8").split("\x00") if p],
        parse_status_z=lambda data: [],
        CHECK_IGNORE=("check-ignore", "-z", "--stdin"),
    )


def test_p04_run_hygiene_h3_reports_code_literals_and_lex_errors(tmp_path: Path) -> None:
    """**Validates: Requirements 22.5**"""
    code = "ZJ" + "9"
    other = "Q" + "_X"
    mig = tmp_path / "warehouse" / "migrations"
    mig.mkdir(parents=True)
    (mig / "001_ok.sql").write_text(
        "-- " + render_string_literal(code) + "\n"
        "INSERT INTO t (c) VALUES (" + render_string_literal(code + "1") + ");\n"
        "INSERT INTO t (c) VALUES (" + render_string_literal(code) + ");\n"
        'SELECT "' + other + '" FROM t;\n'
        "SELECT $$" + other + "$$;\n",
        encoding="utf-8",
    )
    (mig / "002_broken.sql").write_text("SELECT 1;\n\nSELECT /* không đóng\n", encoding="utf-8")
    (mig / "003_clean.sql").write_text("SELECT " + render_string_literal(code.lower()) + ";\n", encoding="utf-8")
    (mig / "notes.txt").write_text(render_string_literal(code) + "\n", encoding="utf-8")

    snapshot = {
        "source_schema": "synthetic_src",
        "core_tables": {"synthetic_table": {}},
        "allcode": {"values": [{"cdval": code}, {"cdval": other}, {"cdval": None}]},
    }
    result = run_hygiene(
        tmp_path,
        snapshot,
        _phase1_stub(),
        git=_StubGit(),
        env_path=tmp_path / "absent.env",
        environ={},
    )

    h3 = result.steps["H03_CODE_LITERALS"]
    assert [(f.file, f.line, f.kind, f.severity) for f in h3] == [
        ("warehouse/migrations/001_ok.sql", 3, "CODE_VALUE_LITERAL", "ERROR"),
        ("warehouse/migrations/001_ok.sql", 5, "CODE_VALUE_LITERAL", "ERROR"),
        ("warehouse/migrations/002_broken.sql", 3, "LEX_ERROR", "ERROR"),
    ]
    assert result.files_scanned["H03_CODE_LITERALS"] == 3
    for f in h3:
        assert code not in f.file and other not in f.file
    assert [c.status for c in result.check_results() if c.check_id == "H03_CODE_LITERALS"] == ["FAILED"]
