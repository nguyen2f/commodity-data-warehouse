"""Property test cho sơ đồ ER và bảng "Cặp cột cùng tên chưa xác định khóa" (design component 20).

Mỗi kịch bản sinh một tập cặp đầu mút bảng–cột phân biệt (theo cặp không thứ tự). Mỗi cặp được
gán một loại nhóm phản ánh cách ``relationships`` sinh quan hệ:

- ``FK``: một FK vật lý (``LIVE``, ``PHYSICAL_FK``, ``key_side = True``).
- ``FK_BOTH``: hai FK vật lý ngược chiều giữa cùng hai đầu mút.
- ``INF_ONE``: một quan hệ ``INFERRED`` có Key_Side_Column ở phía cha.
- ``INF_BOTH``: hai quan hệ ``INFERRED`` ngược chiều (cả hai phía là Key_Side_Column).
- ``NONKEY``: một quan hệ ``INFERRED`` không phía nào là Key_Side_Column.

Tên bảng/cột gồm ký tự đặc biệt cho Mermaid/Markdown (``"``, ``#``, ``|``, ``;``, ``{``, xuống
dòng, khoảng trắng, Unicode). Tên cột không chứa ``,`` và ``>`` để nhãn cạnh
``<cột con> -> <cột cha> (<tag>, <quy tắc>)`` parse lại được duy nhất.
"""

from __future__ import annotations

import re
from collections import Counter
from types import SimpleNamespace

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_discovery.docgen.discovery_doc import _section_relationships
from dwh_discovery.docgen.markdown import (
    NON_KEY_PAIRS_HEADERS,
    er_mermaid,
    fenced,
    md_unescape,
    non_key_pairs_table,
)
from dwh_discovery.models import Relationship

# ---------------------------------------------------------------------------
# Generator
# ---------------------------------------------------------------------------

_SPECIAL = '"#|;{}[]\n\t :().`\\<&é中_'
_TABLE_ALPHABET = st.sampled_from(list("abcdefXYZ019") + list(_SPECIAL) + ["-", ">", ","])
_COLUMN_ALPHABET = st.sampled_from(list("abcdefXYZ019") + list(_SPECIAL))

table_names = st.one_of(
    st.sampled_from(["orders", "ordershist", "matchorders", "accounts", "members"]),
    st.text(_TABLE_ALPHABET, min_size=1, max_size=8),
)
column_names = st.one_of(
    st.sampled_from(["orderid", "acctno", "account", "membercode", "member_code", "symbol"]),
    st.text(_COLUMN_ALPHABET, min_size=1, max_size=8),
)
endpoints = st.tuples(table_names, st.lists(column_names, min_size=1, max_size=2).map(tuple))

GROUP_TYPES = ("FK", "FK_BOTH", "INF_ONE", "INF_BOTH", "NONKEY")
INFERRED_RULES = ("EXACT", "UNDERSCORE_INSENSITIVE", "KEY_SUFFIX", "ALIAS")


def _rel(child, parent, *, kind, tag, rule, key_side, key_kind):
    (ct, cc), (pt, pc) = child, parent
    return Relationship(
        from_table=ct, from_columns=list(cc), to_table=pt, to_columns=list(pc),
        kind=kind, source_tag=tag, match_rule=rule,
        key_side=key_side, key_side_kind=key_kind if key_side else None,
        composite_key=key_side and len(pc) > 1,
        child_rows=None, non_null_rows=None, orphan_rows=None, orphan_ratio=None,
        orphan_method="TIMEOUT" if key_side else "NOT_APPLICABLE", note=None,
    )


@st.composite
def scenarios(draw):
    groups = draw(st.lists(
        st.tuples(endpoints, endpoints, st.sampled_from(GROUP_TYPES)).filter(lambda g: g[0] != g[1]),
        max_size=10,
        unique_by=lambda g: frozenset({g[0], g[1]}),
    ))
    rels: list[Relationship] = []
    expected = []  # (unordered key, gtype, a, b)
    for a, b, gtype in groups:
        rule = draw(st.sampled_from(INFERRED_RULES))
        kkind = draw(st.sampled_from(["PK", "UNIQUE", "UNIQUE_INDEX"]))
        if gtype in ("FK", "FK_BOTH"):
            rels.append(_rel(a, b, kind="FK", tag="LIVE", rule="PHYSICAL_FK", key_side=True, key_kind=kkind))
            if gtype == "FK_BOTH":
                rels.append(_rel(b, a, kind="FK", tag="LIVE", rule="PHYSICAL_FK", key_side=True, key_kind=kkind))
        elif gtype in ("INF_ONE", "INF_BOTH"):
            rels.append(_rel(a, b, kind="INFERRED", tag="INFERRED", rule=rule, key_side=True, key_kind=kkind))
            if gtype == "INF_BOTH":
                rels.append(_rel(b, a, kind="INFERRED", tag="INFERRED", rule=rule, key_side=True, key_kind=kkind))
        else:
            rels.append(_rel(a, b, kind="INFERRED", tag="INFERRED", rule=rule, key_side=False, key_kind=None))
        expected.append((frozenset({a, b}), gtype, a, b))
    rels = draw(st.permutations(rels))
    return rels, expected


# ---------------------------------------------------------------------------
# Parse output
# ---------------------------------------------------------------------------

_NAME = r'[A-Za-z_][A-Za-z0-9_]*|"[^"\n]*"'
_EDGE_RE = re.compile(
    rf'^    ({_NAME}) \|\|(--|\.\.)(o\{{|\|\|) ({_NAME}) : ("[^"\n]*")$'
)
_SAFE_QUOTED_INNER = re.compile(r"(?:[A-Za-z0-9_ .,:()\-]|#\d+;)*")
_LABEL_RE = re.compile(r"^(.*) -> (.*) \((LIVE|INFERRED), ([A-Z_/]+)\)$", re.DOTALL)


def _decode(token: str) -> str:
    if token.startswith('"'):
        inner = token[1:-1]
        assert _SAFE_QUOTED_INNER.fullmatch(inner), f"tên/nhãn Mermaid không an toàn: {token!r}"
        return re.sub(r"#(\d+);", lambda m: chr(int(m.group(1))), inner)
    return token


def _cols(text: str) -> tuple[str, ...]:
    return tuple(text.split(", "))


def parse_er(text: str) -> list[dict]:
    lines = text.rstrip("\n").split("\n")
    assert lines[0] == "erDiagram"
    edges = []
    for line in lines[1:]:
        if line.strip().startswith("%%"):
            continue
        m = _EDGE_RE.match(line)
        assert m, f"dòng cạnh ER sai định dạng: {line!r}"
        ptoken, style, right, ctoken, label = m.groups()
        lm = _LABEL_RE.match(_decode(label))
        assert lm, f"nhãn cạnh sai định dạng: {label!r}"
        ccols, pcols, tag, rules = lm.groups()
        edges.append({
            "parent": (_decode(ptoken), _cols(pcols)),
            "child": (_decode(ctoken), _cols(ccols)),
            "style": style, "bidirectional": right == "||", "tag": tag, "rules": rules,
        })
    return edges


def parse_table(text: str) -> list[list[str]]:
    lines = text.rstrip("\n").split("\n")
    header = [c for c in lines[0][2:-2].split(" | ")]
    assert [md_unescape(h) for h in header] == list(NON_KEY_PAIRS_HEADERS)
    rows = []
    for line in lines[2:]:
        cells = line[2:-2].split(" | ")
        assert len(cells) == len(NON_KEY_PAIRS_HEADERS)
        rows.append([md_unescape(c) for c in cells])
    return rows


# ---------------------------------------------------------------------------
# Property 14
# ---------------------------------------------------------------------------


# Feature: dwh-phase1-database-discovery, Property 14: Sơ đồ ER và bảng cặp chưa xác định khóa phân hoạch đúng các quan hệ
@settings(max_examples=100, deadline=None)
@given(scenarios())
def test_er_and_non_key_table_partition_relationships(scenario):
    """**Validates: Requirements 7.6, 7.7, 15.5**"""
    rels, expected = scenario
    er_text = er_mermaid(rels)
    table_text = non_key_pairs_table(rels)

    # --- ER: mỗi nhóm FK / key_side đúng một cạnh; NONKEY không có cạnh ---
    edges = parse_er(er_text)
    edge_keys = Counter(frozenset({e["parent"], e["child"]}) for e in edges)
    er_expected = {key: (gtype, a, b) for key, gtype, a, b in expected if gtype != "NONKEY"}
    assert set(edge_keys) == set(er_expected)
    assert all(n == 1 for n in edge_keys.values())

    for e in edges:
        gtype, a, b = er_expected[frozenset({e["parent"], e["child"]})]
        live = gtype.startswith("FK")
        assert e["tag"] == ("LIVE" if live else "INFERRED")
        assert e["style"] == ("--" if live else "..")
        both = gtype.endswith("BOTH")
        assert e["bidirectional"] == both
        if not both:
            # Một chiều: phía cha (Key_Side_Column / bảng được tham chiếu) là đầu mút b.
            assert e["parent"] == b and e["child"] == a

    # --- Bảng cặp chưa xác định khóa: mỗi NONKEY đúng một dòng ---
    rows = parse_table(table_text)
    got_rows = Counter((r[0], r[1], r[2], r[3]) for r in rows)
    want_rows = Counter(
        (a[0], ", ".join(a[1]), b[0], ", ".join(b[1]))
        for _, gtype, a, b in expected if gtype == "NONKEY"
    )
    assert got_rows == want_rows
    assert all(r[5] == "INFERRED" for r in rows)

    # Không quan hệ NONKEY nào lọt vào ER (đã kiểm qua tập khóa), không cạnh ER nào lọt vào bảng.
    er_pairs = {(e["child"][0], ", ".join(e["child"][1]), e["parent"][0], ", ".join(e["parent"][1]))
                for e in edges}
    assert not (er_pairs & set(got_rows))

    # --- DATABASE_DISCOVERY.md mục 5 nhúng đúng hai khối trên ---
    section = _section_relationships(SimpleNamespace(relationships=rels))
    er_part = section.split("### 5.3. Sơ đồ ER", 1)[1].split("### 5.4.", 1)[0]
    nk_part = section.split("### 5.4. Cặp cột cùng tên chưa xác định khóa", 1)[1]
    assert fenced(er_text, "mermaid") in er_part
    assert nk_part.rstrip("\n").endswith(table_text.rstrip("\n"))
