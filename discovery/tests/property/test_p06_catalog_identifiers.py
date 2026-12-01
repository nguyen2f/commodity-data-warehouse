"""Property test cho catalog truy vấn với identifier bất kỳ (Property 6).

Mỗi ví dụ chọn một qid trong ``discovery/sql`` và dựng lời gọi đầy đủ theo placeholder và bind
param của câu lệnh: identifier (``{schema}``, ``{table}``, ``{col}``...), ``{exprs}`` dựng bằng
``build_exprs`` từ template cố định (1..25 biểu thức, cột ngẫu nhiên), ``{cols}`` dựng bằng
``column_list``, ``{sample}`` là ``SAMPLE_NONE`` hoặc ``SAMPLE_SYSTEM``, và bind param theo kiểu.
Chuỗi SQL cuối cùng được dựng bằng ``sql_catalog.preview`` (thuần Python, cùng quy trình với
``mogrify``, gồm cả bước ``%`` → ``%%`` trong identifier khi câu lệnh có bind param).

Kiểm tra chống injection bằng so sánh cấu trúc: cùng lời gọi được dựng hai lần, một lần với
identifier ngẫu nhiên và một lần với tên sentinel an toàn ``s<i>x``. Hai dãy token (tokenizer của
``sql_guard``) phải giống hệt nhau, trừ token ``QIDENT`` của sentinel thứ ``i`` phải có giá trị
đã unescape bằng identifier ngẫu nhiên thứ ``i``. Như vậy mỗi identifier xuất hiện đúng ở vị trí
placeholder, dưới dạng **một** token quoted identifier, và không thêm/bớt token nào khác.

Không kết nối DB.
"""

# Feature: dwh-phase1-database-discovery, Property 6: Query trong catalog với identifier bất kỳ qua guard và không bị injection

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from hypothesis import HealthCheck, event, given, settings
from hypothesis import strategies as st

from dwh_discovery import sql_catalog as cat
from dwh_discovery import sql_guard as g

QIDS = cat.qids()

# Kiểu bind param theo tên (khớp các file trong discovery/sql). Bind param mới chưa có ở đây
# làm test fail để người viết query bổ sung generator.
TEXT_PARAMS = frozenset({"schema", "name"})
TEXT_LIST_PARAMS = frozenset({"tables", "names"})
INT_LIST_PARAMS = frozenset({"relids"})
INT_PARAMS = frozenset({"limit"})

# Template biểu thức theo qid (design component 5): Q11 dùng biểu thức một cột, Q12 dùng biểu
# thức kiểm tra khóa. Qid khác có {exprs} (nếu sau này có) dùng mọi template.
ONE_COL_KINDS = ("NON_NULL_COUNT", "DISTINCT_COUNT", "MIN_TEXT", "MAX_TEXT")
KEY_KINDS = ("DISTINCT_COUNT", "NULL_ROWS", "DISTINCT_TUPLE")
ALL_KINDS = ("NON_NULL_COUNT", "DISTINCT_COUNT", "MIN_TEXT", "MAX_TEXT", "NULL_ROWS", "DISTINCT_TUPLE")
KINDS_BY_QID = {"Q11_column_profile": ONE_COL_KINDS, "Q12_key_uniqueness": KEY_KINDS}
ARITY = {
    "NON_NULL_COUNT": (1, 1), "DISTINCT_COUNT": (1, 1), "MIN_TEXT": (1, 1), "MAX_TEXT": (1, 1),
    "NULL_ROWS": (1, 3), "DISTINCT_TUPLE": (2, 3),
}

# ---------------------------------------------------------------------------
# Generator identifier và chuỗi
# ---------------------------------------------------------------------------

TRICKY_PIECES = (
    '"', '""', "'", "''", ";", "--", "/*", "*/", "%", "%%", "%s", "%(limit)s", "%(schema)s",
    "{", "}", "{schema}", "$", "$$", "$1$", "\\", "\n", "\r\n", "\t", " ", "(", ")", ",", ".",
    "::", "E'", "insert", "INSERT", "drop", "DROP TABLE x", "into", "delete", "copy", "do",
    "pg_sleep(1)", "set_config", "select", "union", "commit", "x\" ; DROP TABLE t; --",
    "\"); DELETE FROM t; --", "ñ", "Đơn_hàng", "表", "🙂", "\u200b", "\u00a0",
)

_chars = st.characters(exclude_characters="\x00", exclude_categories=("Cs",))

tricky_text = st.lists(
    st.one_of(st.sampled_from(TRICKY_PIECES), st.text(_chars, min_size=1, max_size=4)),
    min_size=1,
    max_size=6,
).map("".join)

identifiers = st.one_of(
    st.text(_chars, min_size=1, max_size=30),
    st.sampled_from(TRICKY_PIECES),
    tricky_text,
)

bind_texts = st.one_of(st.text(_chars, max_size=30), tricky_text)


# ---------------------------------------------------------------------------
# Lời gọi trừu tượng: identifier tham chiếu theo chỉ số trong danh sách ``names``
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CallSpec:
    qid: str
    n_names: int
    idents: dict[str, int]                      # placeholder → chỉ số tên
    exprs: tuple[tuple[str, tuple[int, ...]], ...] | None
    cols: tuple[int, ...] | None
    sample: Any | None
    params: dict[str, Any]


def _materialize(spec: CallSpec, names: list[str]) -> tuple[dict, dict, dict]:
    idents = {k: names[i] for k, i in spec.idents.items()}
    fragments: dict[str, Any] = {}
    if spec.exprs is not None:
        fragments["exprs"] = cat.build_exprs(
            [cat.Expr(kind, tuple(names[i] for i in idx)) for kind, idx in spec.exprs]
        ).fragment
    if spec.cols is not None:
        fragments["cols"] = cat.column_list([names[i] for i in spec.cols])
    if spec.sample is not None:
        fragments["sample"] = spec.sample
    return dict(spec.params), idents, fragments


@st.composite
def call_specs(draw: st.DrawFn) -> tuple[CallSpec, list[str]]:
    qid = draw(st.sampled_from(QIDS))
    e = cat.entry(qid)
    names: list[str] = []

    def new_name() -> int:
        names.append(draw(identifiers))
        return len(names) - 1

    idents = {p: new_name() for p in sorted(e.placeholders & cat.IDENT_PLACEHOLDERS)}

    exprs = None
    if "exprs" in e.placeholders:
        kinds = KINDS_BY_QID.get(qid, ALL_KINDS)
        n = draw(st.integers(1, cat.MAX_EXPRS_PER_STATEMENT))
        items = []
        for _ in range(n):
            kind = draw(st.sampled_from(kinds))
            lo, hi = ARITY[kind]
            arity = draw(st.integers(lo, hi))
            items.append((kind, tuple(new_name() for _ in range(arity))))
        exprs = tuple(items)

    cols = None
    if "cols" in e.placeholders:
        cols = tuple(new_name() for _ in range(draw(st.integers(1, 6))))

    sample = draw(st.sampled_from(cat.SAMPLE_FRAGMENTS)) if "sample" in e.placeholders else None

    params: dict[str, Any] = {}
    for b in sorted(e.bind_params):
        if b in TEXT_PARAMS:
            params[b] = draw(bind_texts)
        elif b in TEXT_LIST_PARAMS:
            params[b] = draw(st.lists(bind_texts, max_size=5))
        elif b in INT_LIST_PARAMS:
            params[b] = draw(st.lists(st.integers(0, 2**32 - 1), max_size=5))
        elif b in INT_PARAMS:
            params[b] = draw(st.integers(0, 10**6))
        else:
            raise AssertionError(f"{qid}: bind param chưa có generator: {b}")

    spec = CallSpec(qid, len(names), idents, exprs, cols, sample, params)
    return spec, names


def _sentinels(n: int) -> list[str]:
    return [f"s{i}x" for i in range(n)]


# ---------------------------------------------------------------------------
# Property 6
# ---------------------------------------------------------------------------


@settings(max_examples=500, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(call_specs())
def test_catalog_query_with_arbitrary_identifiers_passes_guard_without_injection(case):
    """**Validates: Requirements 3.1, 3.3**"""
    spec, names = case
    event(spec.qid)

    params, idents, fragments = _materialize(spec, names)
    rendered = cat.preview(spec.qid, params or None, idents, fragments)

    sentinels = _sentinels(spec.n_names)
    s_params, s_idents, s_fragments = _materialize(spec, sentinels)
    baseline = cat.preview(spec.qid, s_params or None, s_idents, s_fragments)
    sentinel_to_name = dict(zip(sentinels, names))

    assert len(rendered) == len(baseline) >= 1
    for stmt, base in zip(rendered, baseline):
        # (1) Guard chấp nhận câu lệnh cuối cùng.
        decision = g.check(stmt)
        assert decision.allowed, (spec.qid, decision.reason, stmt)

        # (2) Không injection: dãy token khớp dãy token của bản sentinel.
        toks = g.tokenize(stmt)
        base_toks = g.tokenize(base)
        assert len(toks) == len(base_toks), (spec.qid, stmt)
        for t, b in zip(toks, base_toks):
            assert t.kind == b.kind, (spec.qid, t, b)
            if b.kind == "QIDENT" and b.value in sentinel_to_name:
                assert t.value == sentinel_to_name[b.value], (spec.qid, t, b)
            else:
                assert t.value == b.value, (spec.qid, t, b)

        # Bind param chuỗi xuất hiện nguyên vẹn dưới dạng STRING token.
        strings = [t.value for t in toks if t.kind == "STRING"]
        for v in params.values():
            for item in (v if isinstance(v, list) else [v]):
                if isinstance(item, str):
                    assert item in strings, (spec.qid, item)

    # (3) Mọi identifier được sinh đều xuất hiện ít nhất một lần dưới dạng QIDENT.
    all_qidents = {t.value for stmt in rendered for t in g.tokenize(stmt) if t.kind == "QIDENT"}
    for name in names:
        assert name in all_qidents, (spec.qid, name)
