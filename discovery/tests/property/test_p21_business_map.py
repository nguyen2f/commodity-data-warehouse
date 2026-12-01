"""Property test cho đối chiếu trường nghiệp vụ (``business_map``; design component 15).

Mỗi kịch bản sinh một tập bảng (tập con Core_Tables với chữ hoa/thường ngẫu nhiên, cộng bảng
ngoài phạm vi) và cột có tên ngẫu nhiên hoặc là biến thể của một hint tên (chèn ``_``, đổi hoa
thường), comment rỗng hoặc chứa từ khóa gợi ý xen văn bản tiếng Việt ngẫu nhiên. Ngoài bộ gợi ý
thật ``BUSINESS_FIELDS``, test còn sinh bộ gợi ý ngẫu nhiên và gọi ``map_table`` trực tiếp.

Kiểm tra (Property 21):

- mỗi trường nghiệp vụ trong plan có đúng một kết quả, ``MAPPED`` hoặc ``NOT_FOUND``;
- ``MAPPED`` luôn trỏ tới cột có thật (đúng chính tả catalog) của đúng bảng, khớp hint tên hoặc
  từ khóa comment, ``needs_confirmation = True`` và tag ``INFERRED``;
- ``NOT_FOUND`` chỉ khi không cột nào khớp hint tên hay từ khóa comment, và không có tên cột.

Tên bảng/cột/comment đều là giá trị sinh ngẫu nhiên, không lấy từ DB.
"""

# Feature: dwh-phase1-database-discovery, Property 21: Ánh xạ trường nghiệp vụ không tạo tên cột giả định

from __future__ import annotations

import re

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_discovery import business_map as bm
from dwh_discovery.business_map import BUSINESS_FIELDS, BusinessField
from dwh_discovery.models import ColumnInfo, ColumnProfile, TableInfo

ALL_HINTS = sorted({h for fields in BUSINESS_FIELDS.values() for f in fields for h in f.name_hints})
ALL_KEYWORDS = sorted(
    {k for fields in BUSINESS_FIELDS.values() for f in fields for k in f.comment_keywords}
)
FILLER_ALPHABET = "abcdeghklmnostuxyzđưạáồ /-_.,0123"

# ---------------------------------------------------------------------------
# Dựng model
# ---------------------------------------------------------------------------


def _col(name: str, ordinal: int, comment: str | None) -> ColumnInfo:
    return ColumnInfo(
        name=name, ordinal=ordinal, data_type="character varying", udt_name=None,
        char_max_len=20, num_precision=None, num_scale=None, is_nullable=True, default=None,
        is_identity=False, comment=comment, is_pk=False, is_fk=False, is_pii=False,
        pii_reason=None, value_class=None, source_tag="LIVE",
        profile=ColumnProfile(
            total_rows=None, null_count=None, null_ratio=None, distinct_count=None,
            distinct_na=False, min_value=None, max_value=None, minmax_status="VALUE",
            method="FULL", pg_stats=None, observed_values=None, observed_truncated=False,
        ),
        meaning=None,
    )


def _table(name: str, cols: list[ColumnInfo]) -> TableInfo:
    return TableInfo(
        schema="zz_src", name=name, comment=None, source_tag="LIVE", size_class="SMALL",
        row_count=1, row_count_method="EXACT", columns=cols, attributes=[], constraints=[],
        indexes=[], sequences=[],
    )


# ---------------------------------------------------------------------------
# Generators
# ---------------------------------------------------------------------------


@st.composite
def case_variant(draw, text: str) -> str:
    flips = draw(st.lists(st.booleans(), min_size=len(text), max_size=len(text)))
    return "".join(ch.upper() if f else ch for ch, f in zip(text, flips))


@st.composite
def hint_variant(draw, hints: list[str]) -> str:
    """Biến thể của một hint: chèn ``_`` ở vị trí ngẫu nhiên, đổi hoa thường."""
    hint = draw(st.sampled_from(hints))
    out = []
    for ch in hint:
        if draw(st.integers(0, 4)) == 0:
            out.append("_")
        out.append(ch)
    return draw(case_variant("".join(out)))


random_names = st.text(alphabet="abcdeimnorstxz_", min_size=1, max_size=10)


@st.composite
def comments(draw, keywords: list[str]) -> str | None:
    kind = draw(st.integers(0, 2))
    if kind == 0:
        return None
    left = draw(st.text(alphabet=FILLER_ALPHABET, max_size=12))
    right = draw(st.text(alphabet=FILLER_ALPHABET, max_size=12))
    if kind == 1 or not keywords:
        return left + right
    kw = draw(case_variant(draw(st.sampled_from(keywords))))
    # Thường đặt dấu cách quanh từ khóa (khớp ranh giới từ); đôi khi dán liền filler (không khớp).
    sep = draw(st.sampled_from([" ", " ", " ", ""]))
    return left + sep + kw + sep + right


@st.composite
def columns(draw, hints: list[str], keywords: list[str]) -> list[ColumnInfo]:
    names = draw(st.lists(
        st.one_of(hint_variant(hints), random_names) if hints else random_names,
        max_size=8, unique=True,
    ))
    ordinals = draw(st.permutations(list(range(1, len(names) + 1))))
    return [_col(n, o, draw(comments(keywords))) for n, o in zip(names, ordinals)]


@st.composite
def table_sets(draw) -> list[TableInfo]:
    entities = draw(st.lists(st.sampled_from(sorted(BUSINESS_FIELDS)), unique=True, max_size=5))
    extras = draw(st.lists(st.sampled_from(["zz_one", "zz_two", "pnl_x"]), unique=True, max_size=2))
    tables = []
    for name in entities + extras:
        tname = draw(case_variant(name))
        own = BUSINESS_FIELDS.get(name, ())
        # Ưu tiên gợi ý của chính bảng để sinh đủ cả khớp NAME lẫn COMMENT; đôi khi dùng toàn bộ.
        if own and draw(st.booleans()):
            hints = sorted({h for f in own for h in f.name_hints})
            kws = sorted({k for f in own for k in f.comment_keywords})
        else:
            hints, kws = ALL_HINTS, ALL_KEYWORDS
        tables.append(_table(tname, draw(columns(hints, kws))))
    return draw(st.permutations(tables))


norm_token = st.text(alphabet="abcdeimnorstxz", min_size=1, max_size=8)
keyword_token = st.lists(norm_token, min_size=1, max_size=2).map(" ".join)


@st.composite
def custom_fields(draw) -> list[BusinessField]:
    keys = draw(st.lists(st.text(alphabet="abcxyz_", min_size=1, max_size=6), unique=True,
                         min_size=1, max_size=5))
    return [
        BusinessField(
            k,
            tuple(draw(st.lists(norm_token, unique=True, max_size=3))),
            tuple(draw(st.lists(keyword_token, unique=True, max_size=2))),
        )
        for k in keys
    ]


# ---------------------------------------------------------------------------
# Mô hình tham chiếu cho điều kiện khớp
# ---------------------------------------------------------------------------


def ref_name_matches(field: BusinessField, col: ColumnInfo) -> bool:
    return col.name.lower().replace("_", "") in field.name_hints


def ref_comment_matches(field: BusinessField, col: ColumnInfo) -> bool:
    if not col.comment:
        return False
    text = bm.normalize_text(col.comment)
    return any(
        re.search(r"(?<![a-z0-9])" + re.escape(kw) + r"(?![a-z0-9])", text)
        for kw in field.comment_keywords
    )


def check_table_results(results, entity, table: TableInfo | None, fields) -> None:
    assert [(m.entity, m.business_field) for m in results] == [(entity, f.key) for f in fields]
    by_name = {c.name: c for c in table.columns} if table is not None else {}
    for m, f in zip(results, fields):
        assert m.status in ("MAPPED", "NOT_FOUND")
        assert m.source_tag == "INFERRED"
        if m.status == "MAPPED":
            assert table is not None and m.table == table.name
            assert m.column in by_name, "MAPPED trỏ tới cột không tồn tại"
            assert m.needs_confirmation is True
            col = by_name[m.column]
            if m.match_method == "NAME":
                assert ref_name_matches(f, col)
            else:
                assert m.match_method == "COMMENT"
                assert ref_comment_matches(f, col)
                assert not any(ref_name_matches(f, c) for c in table.columns)
        else:
            assert m.column is None and m.match_method is None
            assert m.table == (table.name if table is not None else None)
            if table is not None:
                assert not any(
                    ref_name_matches(f, c) or ref_comment_matches(f, c) for c in table.columns
                ), "NOT_FOUND trong khi có cột khớp gợi ý"


# ---------------------------------------------------------------------------
# Property 21
# ---------------------------------------------------------------------------


@settings(max_examples=100, deadline=None)
@given(tables=table_sets(), as_mapping=st.booleans(), fields=custom_fields(),
       custom_cols=st.data())
def test_p21_business_map_never_invents_columns(tables, as_mapping, fields, custom_cols):
    """**Validates: Requirements 12.1, 12.2, 12.3, 12.4, 12.5**"""
    # Bộ gợi ý thật của plan: mọi (bảng, trường) trong BUSINESS_FIELDS có đúng một kết quả.
    arg = {t.name: t for t in tables} if as_mapping else tables
    result = bm.map_business_fields(arg)
    expected = [(e, f.key) for e, fs in BUSINESS_FIELDS.items() for f in fs]
    assert [(m.entity, m.business_field) for m in result] == expected

    by_lower = {t.name.lower(): t for t in tables}
    for entity, fs in BUSINESS_FIELDS.items():
        part = [m for m in result if m.entity == entity]
        check_table_results(part, entity, by_lower.get(entity), fs)

    # Bộ gợi ý ngẫu nhiên qua map_table.
    hints = sorted({h for f in fields for h in f.name_hints})
    kws = sorted({k for f in fields for k in f.comment_keywords})
    table = _table("zz_custom", custom_cols.draw(columns(hints, kws)))
    check_table_results(bm.map_table("zz_custom", table, fields), "zz_custom", table, fields)
    check_table_results(bm.map_table("zz_custom", None, fields), "zz_custom", None, fields)
