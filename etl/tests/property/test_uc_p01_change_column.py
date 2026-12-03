"""Property 1: Chọn Change_Column đúng quy tắc.

Feature: dwh-etl-update-capture, Property 1: Chọn Change_Column đúng quy tắc

*Với mọi* mục bảng snapshot sinh ngẫu nhiên (tên cột, ``attnum``, ``type_sql``, ``is_pii``), mọi
Watermark_Column và mọi tập token, ``select_change_column`` trả ``None`` khi và chỉ khi không có cột
nào là TIMESTAMP, không PII, khác Watermark_Column và chứa một token; ngược lại trả đúng ứng viên có
``attnum`` nhỏ nhất; và khi Change_Column khác ``None``, ``build_extract_plan`` đặt nó vào cột đọc
của TablePlan và vào JSON của Extract_Plan.

**Validates: Requirements 2.1, 2.2, 2.3, 2.4**

Mọi tên schema/bảng/cột và token là chuỗi tổng hợp sinh lúc chạy (tiền tố ``s_``, ``t_``, ``c_``,
``w_``, ``k_``), không dùng tên nguồn thật hay token thật của Phase 1.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from etl_pipeline.extract_plan import build_extract_plan, render_extract_plan_json, select_change_column

# Feature: dwh-etl-update-capture, Property 1: Chọn Change_Column đúng quy tắc

_ALPHABET = "abcde"

# type_sql -> có phải TIMESTAMP không (oracle độc lập với watermark_type_of).
_TYPES: dict[str, bool] = {
    "timestamp": True,
    "timestamp without time zone": True,
    "timestamp(6) with time zone": True,
    "TIMESTAMP WITH TIME ZONE": True,
    " timestamp(3) ": True,
    "date": False,
    "text": False,
    "character varying(20)": False,
    "numeric(18,2)": False,
    "bigint": False,
    "time without time zone": False,
}


@dataclass(frozen=True)
class _Col:
    name: str
    attnum: int
    type_sql: str | None  # None: cột chỉ có trong ``columns`` (snapshot không có type_sql)
    is_pii: bool


def _random_case(draw: st.DrawFn, s: str) -> str:
    flags = draw(st.lists(st.booleans(), min_size=len(s), max_size=len(s)))
    return "".join(ch.upper() if up else ch for ch, up in zip(s, flags))


_tokens = st.lists(st.text(alphabet=_ALPHABET, min_size=1, max_size=3).map(lambda s: "u" + s), max_size=3)


@st.composite
def _col_name(draw: st.DrawFn, prefix: str, tokens: list[str]) -> str:
    """Tên ``prefix + [token] + đuôi``, chữ hoa/thường ngẫu nhiên; có thể không chứa token nào."""
    middle = draw(st.sampled_from(tokens)) if tokens and draw(st.booleans()) else ""
    tail = draw(st.text(alphabet=_ALPHABET + "u", max_size=3))
    return prefix + _random_case(draw, middle + tail)


@st.composite
def _columns(draw: st.DrawFn, tokens: list[str], prefix: str = "c_") -> list[_Col]:
    names = draw(st.lists(_col_name(prefix, tokens), max_size=8, unique=True))
    attnums = draw(st.lists(st.integers(1, 200), min_size=len(names), max_size=len(names), unique=True))
    cols: list[_Col] = []
    for name, attnum in zip(names, attnums):
        type_sql = draw(st.none() | st.sampled_from(sorted(_TYPES)))
        cols.append(_Col(name=name, attnum=attnum, type_sql=type_sql, is_pii=draw(st.booleans())))
    return cols


def _entry(schema: str, table: str, cols: list[_Col]) -> dict[str, Any]:
    """Mục ``core_tables``: cột có ``type_sql`` nằm trong ``attributes`` (và ``columns`` mang ``is_pii``);
    cột không có ``type_sql`` chỉ nằm trong ``columns`` với ``ordinal`` = ``attnum``."""
    attributes = [{"name": c.name, "attnum": c.attnum, "type_sql": c.type_sql} for c in cols if c.type_sql is not None]
    columns = [{"name": c.name, "ordinal": c.attnum, "is_pii": c.is_pii} for c in cols]
    return {"name": table, "schema": schema, "attributes": attributes, "columns": columns}


def _expected(cols: list[_Col], watermark: str, tokens: list[str]) -> str | None:
    candidates = [
        c
        for c in cols
        if c.type_sql is not None
        and _TYPES[c.type_sql]
        and not c.is_pii
        and c.name != watermark
        and any(tok.lower() in c.name.lower() for tok in tokens)
    ]
    return min(candidates, key=lambda c: c.attnum).name if candidates else None


@st.composite
def selection_case(draw: st.DrawFn) -> tuple[dict[str, Any], str, list[str], str | None]:
    tokens = draw(_tokens)
    cols = draw(_columns(tokens))
    names = [c.name for c in cols]
    watermark = draw(st.sampled_from(names)) if names and draw(st.booleans()) else draw(_col_name("w_", tokens))
    entry = _entry("s_" + draw(st.text(_ALPHABET, min_size=1, max_size=3)), "t_x", cols)
    return entry, watermark, tokens, _expected(cols, watermark, tokens)


@settings(max_examples=100, deadline=None)
@given(selection_case())
def test_uc_p01_select_change_column(case: tuple[dict[str, Any], str, list[str], str | None]) -> None:
    """Feature: dwh-etl-update-capture, Property 1: Chọn Change_Column đúng quy tắc."""
    entry, watermark, tokens, expected = case
    assert select_change_column(entry, watermark, tokens) == expected


# ---------------------------------------------------------------------------
# build_extract_plan đặt Change_Column vào cột đọc và JSON của Extract_Plan
# ---------------------------------------------------------------------------


@st.composite
def build_case(draw: st.DrawFn) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], list[str], str | None]:
    tokens = draw(_tokens)
    extras = draw(_columns(tokens))
    used = {c.attnum for c in extras}
    free = [n for n in range(1, 300) if n not in used]
    wm_attnum, key_attnum = draw(st.lists(st.sampled_from(free), min_size=2, max_size=2, unique=True))
    watermark = _Col(draw(_col_name("w_", tokens)), wm_attnum, "timestamp", False)
    key = _Col(draw(_col_name("k_", tokens)), key_attnum, "text", False)
    cols = [watermark, key, *extras]

    table = "t_" + draw(st.text(_ALPHABET, min_size=1, max_size=3))
    snapshot = {"core_tables": {table: _entry("s_" + table, table, cols)}}
    mapping = {
        "load_start_date": "2024-01-01",
        "columns": [
            {
                "dwh_table": "dim_" + table,
                "dwh_column": "d_key",
                "classification": "SOURCE_COLUMN",
                "role": "NATURAL_KEY",
                "source": {"table": table, "column": key.name},
            }
        ],
    }
    analysis = {"watermarks": [{"table": table, "primary": watermark.name, "fallback": None}]}
    return snapshot, mapping, analysis, tokens, _expected(cols, watermark.name, tokens)


@settings(max_examples=100, deadline=None)
@given(build_case())
def test_uc_p01_build_plan_carries_change_column(
    case: tuple[dict[str, Any], dict[str, Any], dict[str, Any], list[str], str | None],
) -> None:
    """Feature: dwh-etl-update-capture, Property 1: Chọn Change_Column đúng quy tắc."""
    snapshot, mapping, analysis, tokens, expected = case
    plan = build_extract_plan(snapshot, mapping, analysis, update_tokens=tokens)
    (tp,) = plan.tables
    assert tp.change_column == expected

    rendered = json.loads(render_extract_plan_json(plan))
    (table_json,) = rendered["tables"]
    assert "change_column" in table_json
    assert table_json["change_column"] == expected
    if expected is not None:
        assert expected in tp.column_names
        assert expected in tp.referenced_columns()
        assert expected in [c["name"] for c in table_json["columns"]]
