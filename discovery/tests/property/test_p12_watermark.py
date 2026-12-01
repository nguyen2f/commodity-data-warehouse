"""Property test cho ``watermark`` (ứng viên và đề xuất Watermark_Column).

Bảng ``TableInfo`` được sinh ngẫu nhiên (kiểu cột, cờ PII, sequence/identity/``nextval``,
index, ``null_count``, ``size_class``, ``ordinal_position`` xáo trộn). Kết quả của
``find_candidates`` / ``recommend`` / ``no_watermark_risk`` được so với mô hình tham chiếu viết
lại độc lập từ design (component 12), không dùng lại hằng số của module.
"""

from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_discovery.models import (
    ColumnInfo,
    ColumnProfile,
    IndexInfo,
    SequenceLink,
    TableInfo,
)
from dwh_discovery.watermark import find_candidates, no_watermark_risk, recommend

# ---------------------------------------------------------------------------
# Mô hình tham chiếu (design component 12)
# ---------------------------------------------------------------------------

REF_DATE_TS = {
    "date": "DATE",
    "timestamp without time zone": "TIMESTAMP",
    "timestamp with time zone": "TIMESTAMP",
}
REF_INT = {"smallint", "integer", "bigint"}
REF_UPDATE = ("lastchange", "last_change", "updated", "modified", "upd")
REF_CREATE = ("txdate", "created", "logtime", "time_exec", "tradingtime")


def ref_has_sequence(table: TableInfo, col: ColumnInfo) -> bool:
    if col.is_identity:
        return True
    if col.default is not None and col.default.strip().lower().startswith("nextval("):
        return True
    return any(s.column == col.name for s in table.sequences)


def ref_kind(table: TableInfo, col: ColumnInfo) -> str | None:
    if col.is_pii:
        return None
    if col.data_type in REF_DATE_TS:
        return REF_DATE_TS[col.data_type]
    int_like = col.data_type in REF_INT or (col.data_type == "numeric" and col.num_scale == 0)
    if int_like and ref_has_sequence(table, col):
        return "SEQUENCE"
    return None


def ref_leading(table: TableInfo, name: str) -> bool:
    return any(len(ix.columns) > 0 and ix.columns[0] == name for ix in table.indexes)


def ref_score(table: TableInfo, col: ColumnInfo) -> int:
    name = col.name.lower()
    score = 0
    # +30 (cập nhật) và +20 (phát sinh) loại trừ nhau
    if any(t in name for t in REF_UPDATE):
        score += 30
    elif any(t in name for t in REF_CREATE) or name.endswith("date") or name.endswith("time"):
        score += 20
    if ref_has_sequence(table, col):
        score += 15
    if ref_leading(table, col.name):
        score += 20
    nc = col.profile.null_count
    if nc is not None:
        score += 10 if nc == 0 else -20
    if col.is_pk:
        score += 5
    return score


# ---------------------------------------------------------------------------
# Generators
# ---------------------------------------------------------------------------

NAME_POOL = [
    "lastchange", "last_change", "updated_at", "modified", "upd_time", "txdate", "created",
    "created_date", "logtime", "time_exec", "tradingtime", "orderdate", "exectime", "autoid",
    "seqno", "id", "amount", "price", "qty", "status", "note", "symbol", "acctno", "birthdate",
]
name_st = st.one_of(
    st.sampled_from(NAME_POOL),
    st.text(alphabet="abcdeimprstu_", min_size=1, max_size=12),
)

DATA_TYPES = [
    "date", "timestamp without time zone", "timestamp with time zone",
    "smallint", "integer", "bigint", "numeric",
    "text", "character varying", "boolean", "time without time zone", "ARRAY", "jsonb",
]
DEFAULTS = [None, None, "nextval('seq_x'::regclass)", "  NEXTVAL('s')", "0", "now()", "'nextval('"]


@st.composite
def tables(draw) -> TableInfo:
    names = draw(st.lists(name_st, min_size=0, max_size=10, unique_by=str.lower))
    ordinals = draw(st.permutations(list(range(1, len(names) + 1))))
    columns: list[ColumnInfo] = []
    for name, ordinal in zip(names, ordinals):
        null_count = draw(st.one_of(st.none(), st.just(0), st.integers(1, 1000)))
        total = draw(st.integers(max(null_count or 0, 1), 5000))
        method = "TIMEOUT" if null_count is None else draw(st.sampled_from(["FULL", "SAMPLED"]))
        min_v = draw(st.one_of(st.none(), st.text(max_size=8)))
        max_v = draw(st.one_of(st.none(), st.text(max_size=8)))
        profile = ColumnProfile(
            total_rows=None if null_count is None else total,
            null_count=null_count,
            null_ratio=None if null_count is None else null_count / total,
            distinct_count=None, distinct_na=False,
            min_value=min_v, max_value=max_v,
            minmax_status="TIMEOUT" if null_count is None else "VALUE",
            method=method, pg_stats=None, observed_values=None, observed_truncated=False,
        )
        is_pii = draw(st.booleans())
        columns.append(ColumnInfo(
            name=name, ordinal=ordinal, data_type=draw(st.sampled_from(DATA_TYPES)),
            udt_name=None, char_max_len=None, num_precision=None,
            num_scale=draw(st.sampled_from([None, 0, 2])),
            is_nullable=draw(st.booleans()), default=draw(st.sampled_from(DEFAULTS)),
            is_identity=draw(st.booleans()), comment=None,
            is_pk=draw(st.booleans()), is_fk=False,
            is_pii=is_pii, pii_reason="test" if is_pii else None, value_class=None,
            source_tag="LIVE", profile=profile, meaning=None,
        ))

    col_or_expr = st.one_of(st.none(), st.sampled_from(names)) if names else st.none()
    indexes = [
        IndexInfo(name=f"ix_{i}", columns=cols, n_key_columns=len(cols), is_unique=False,
                  is_primary=False, method="btree", definition="-", constraint_name=None)
        for i, cols in enumerate(draw(st.lists(st.lists(col_or_expr, max_size=3), max_size=4)))
    ]
    seq_target = st.one_of(st.sampled_from(names), st.just("not_a_column")) if names else st.just("not_a_column")
    sequences = [
        SequenceLink(column=c, sequence_name=f"seq_{i}", kind=draw(st.sampled_from(["OWNED", "IDENTITY", "DEFAULT_NEXTVAL"])))
        for i, c in enumerate(draw(st.lists(seq_target, max_size=3)))
    ]
    return TableInfo(
        schema="fcom", name="t", comment=None, source_tag="LIVE",
        size_class=draw(st.sampled_from(["SMALL", "REGULAR", "LARGE", "UNKNOWN"])),
        row_count=None, row_count_method="EXACT", columns=columns, attributes=[],
        constraints=[], indexes=indexes, sequences=sequences,
    )


# ---------------------------------------------------------------------------
# Property
# ---------------------------------------------------------------------------


# Feature: dwh-phase1-database-discovery, Property 12: Ứng viên và đề xuất watermark chỉ dựa trên cột thực tế
@settings(max_examples=100, deadline=None)
@given(table=tables())
def test_p12_watermark_candidates_and_recommendation(table: TableInfo) -> None:
    """**Validates: Requirements 6.3, 9.1, 9.2, 9.3, 9.4, 9.5**"""
    by_name = {c.name: c for c in table.columns}
    cands = find_candidates(table)

    # (a) ứng viên là cột có thật, đúng loại, không PII; tập ứng viên bằng mô hình tham chiếu
    expected = {c.name: ref_kind(table, c) for c in table.columns if ref_kind(table, c) is not None}
    assert [c.column for c in cands] == sorted(expected, key=lambda n: by_name[n].ordinal)
    for cand in cands:
        col = by_name[cand.column]
        assert not col.is_pii
        assert cand.kind == expected[cand.column]
        # (b) leading_index khi và chỉ khi có index với columns[0] là cột đó
        assert cand.leading_index == ref_leading(table, col.name)
        # Req 9.3: số đo lấy nguyên từ profiler
        assert cand.null_ratio == col.profile.null_ratio
        assert cand.min_value == col.profile.min_value
        assert cand.max_value == col.profile.max_value
        assert cand.method == col.profile.method
        assert cand.score == ref_score(table, col)

    rec = recommend(table)
    risk = no_watermark_risk(rec)
    assert rec.table == table.name
    assert rec.source_tag == "INFERRED"
    assert rec.rationale.endswith("CẦN XÁC NHẬN")

    if expected:
        # (c) primary/fallback theo (-score, ordinal)
        ranked = sorted(expected, key=lambda n: (-ref_score(table, by_name[n]), by_name[n].ordinal))
        assert rec.strategy == "INCREMENTAL"
        assert rec.primary == ranked[0]
        assert rec.fallback == (ranked[1] if len(ranked) > 1 else None)
        assert rec.fallback != rec.primary
        assert risk is None
    else:
        # (d) không có ứng viên → FULL_LOAD (SMALL) / SNAPSHOT_DIFF + NO_WATERMARK
        assert rec.strategy == ("FULL_LOAD" if table.size_class == "SMALL" else "SNAPSHOT_DIFF")
        assert rec.primary is None and rec.fallback is None
        assert risk is not None
        assert risk.code == "NO_WATERMARK" and risk.table == table.name
