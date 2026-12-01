"""Property test cho ánh xạ cột mã với ``allcode`` (``code_values``; design component 13).

Hai test:

- ``match_columns`` + ``is_code_column`` trên bảng và danh sách ``(cdtype, cdname)`` ngẫu nhiên,
  so với mô hình tham chiếu viết lại độc lập từ design (không dùng lại hằng số của module).
- ``collect_code_values`` qua ``FakeSession`` với trạng thái ``allcode`` ngẫu nhiên (vắng mặt,
  chỉ có ở schema khác, thiếu ``cdname``/``cdval``, có mặt có/không có ``cdtype``): ánh xạ khớp
  mô hình tham chiếu, ``allcode`` không dùng được thì mọi cột mã là ``UNMAPPED_CODE`` và
  ``note`` nêu bằng chứng, mỗi cột mã có ``observed_values`` tối đa 50 phần tử.

Mọi giá trị ``allcode`` trong test là giá trị bịa ra, không lấy từ DB thật. Risk
``UNMAPPED_CODE`` thuộc ``risks.py`` (chưa có ở bước này) nên không kiểm ở đây.
"""

from __future__ import annotations

from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_discovery.code_values import collect_code_values, is_code_column, match_columns
from dwh_discovery.models import ColumnInfo, ColumnProfile, TableInfo
from tests.conftest import FakeSession

# ---------------------------------------------------------------------------
# Mô hình tham chiếu (design component 13)
# ---------------------------------------------------------------------------

REF_CODE_TYPES = {"character", "character varying", "smallint", "integer"}
REF_CHAR_TYPES = {"character", "character varying"}
REF_SUFFIXES = ("status", "sts", "type", "side", "flag", "kind", "cd")
REF_LIMIT = 50


def ref_is_code(col: ColumnInfo) -> bool:
    if col.data_type not in REF_CODE_TYPES or col.is_pii or col.is_pk:
        return False
    name = col.name.lower()
    if any(name.endswith(s) for s in REF_SUFFIXES):
        return True
    d = col.profile.distinct_count
    if d is None or not (0 < d <= REF_LIMIT):
        return False
    if col.data_type in REF_CHAR_TYPES:
        # varchar/char không khai báo độ dài không thỏa điều kiện "độ dài ≤ 20"
        return col.char_max_len is not None and col.char_max_len <= 20
    return True


def ref_mappings(
    tables: list[TableInfo], names: list[tuple[str | None, str | None]]
) -> list[tuple[str, str, str, str | None, list[str]]]:
    """``(table, column, status, upper(cdname) | None, cdtypes)`` theo thứ tự bảng rồi ordinal."""
    out: list[tuple[str, str, str, str | None, list[str]]] = []
    for t in tables:
        for col in sorted(t.columns, key=lambda c: c.ordinal):
            if col.is_pii:
                continue
            key = col.name.upper()
            cdtypes = sorted({"" if ct is None else ct for ct, cn in names if cn is not None and cn.upper() == key})
            if cdtypes:
                out.append((t.name, col.name, "MAPPED" if len(cdtypes) == 1 else "AMBIGUOUS", key, cdtypes))
            elif ref_is_code(col):
                out.append((t.name, col.name, "UNMAPPED_CODE", None, []))
    return out


def as_tuples(mappings: list[Any]) -> list[tuple[str, str, str, str | None, list[str]]]:
    return [
        (m.table, m.column, m.status, None if m.cdname is None else m.cdname.upper(), list(m.cdtypes))
        for m in mappings
    ]


# ---------------------------------------------------------------------------
# Generators (tên và giá trị bịa ra)
# ---------------------------------------------------------------------------

COL_NAMES = [
    "status", "orderstatus", "side", "exectype", "ordertype", "isflag", "kind", "prodcd",
    "membercode", "symbol", "acctno", "price", "qty", "note", "phone", "srcsts", "zzcode",
    "Status", "SIDE", "venue", "channel",
]
CDNAMES = [
    "STATUS", "status", "Side", "EXECTYPE", "ORDERTYPE", "VENUE", "Channel", "MEMBERCODE",
    "ZZCODE", "NOTUSED", "PRICE",
]
CDTYPES = ["XA", "XB", "XC"]
DATA_TYPES = [
    "character", "character varying", "smallint", "integer", "bigint", "numeric", "text",
    "date", "timestamp without time zone", "boolean",
]

col_name_st = st.one_of(st.sampled_from(COL_NAMES), st.text(alphabet="abcdstuy_", min_size=1, max_size=8))


def make_column(name: str, ordinal: int, dtype: str, char_len: int | None, distinct: int | None,
                is_pii: bool, is_pk: bool) -> ColumnInfo:
    profile = ColumnProfile(
        total_rows=100, null_count=0, null_ratio=0.0, distinct_count=distinct, distinct_na=False,
        min_value=None, max_value=None, minmax_status="N/A", method="FULL", pg_stats=None,
        observed_values=None, observed_truncated=False,
    )
    return ColumnInfo(
        name=name, ordinal=ordinal, data_type=dtype, udt_name=None,
        char_max_len=char_len if dtype in REF_CHAR_TYPES else None,
        num_precision=None, num_scale=None, is_nullable=True, default=None, is_identity=False,
        comment=None, is_pk=is_pk, is_fk=False, is_pii=is_pii, pii_reason="test" if is_pii else None,
        value_class=None, source_tag="LIVE", profile=profile, meaning=None,
    )


@st.composite
def tables_st(draw: st.DrawFn) -> list[TableInfo]:
    n_tables = draw(st.integers(1, 3))
    tables: list[TableInfo] = []
    for ti in range(n_tables):
        names = draw(st.lists(col_name_st, min_size=0, max_size=8, unique_by=str.lower))
        ordinals = draw(st.permutations(list(range(1, len(names) + 1))))
        cols = [
            make_column(
                name, ordinal,
                draw(st.sampled_from(DATA_TYPES)),
                draw(st.one_of(st.none(), st.integers(1, 40))),
                draw(st.one_of(st.none(), st.integers(0, 80))),
                draw(st.booleans()) if draw(st.integers(0, 4)) == 0 else False,
                draw(st.booleans()) if draw(st.integers(0, 4)) == 0 else False,
            )
            for name, ordinal in zip(names, ordinals)
        ]
        tables.append(TableInfo(
            schema="fcom", name=f"t{ti}", comment=None, source_tag="LIVE",
            size_class=draw(st.sampled_from(["SMALL", "REGULAR", "LARGE"])),
            row_count=100, row_count_method="EXACT", columns=cols, attributes=[],
            constraints=[], indexes=[], sequences=[],
        ))
    return tables


names_st = st.lists(
    st.tuples(st.one_of(st.none(), st.sampled_from(CDTYPES)), st.one_of(st.none(), st.sampled_from(CDNAMES))),
    max_size=12,
)


# ---------------------------------------------------------------------------
# Property 17 (a): match_columns khớp mô hình tham chiếu
# ---------------------------------------------------------------------------


# Feature: dwh-phase1-database-discovery, Property 17: Ánh xạ cột mã đầy đủ và đúng
@settings(max_examples=100, deadline=None)
@given(tables=tables_st(), names=names_st, as_mapping=st.booleans())
def test_p17_match_columns_matches_reference(
    tables: list[TableInfo], names: list[tuple[str | None, str | None]], as_mapping: bool
) -> None:
    """**Validates: Requirements 10.2, 10.4, 10.5**"""
    arg: Any = {t.name: t for t in tables} if as_mapping else tables
    result = match_columns(arg, names)

    assert as_tuples(result) == ref_mappings(tables, names)

    # Mỗi cột có đúng một kết quả.
    keys = [(m.table, m.column) for m in result]
    assert len(keys) == len(set(keys))

    by_key = {(t.name, c.name): c for t in tables for c in t.columns}
    for m in result:
        col = by_key[(m.table, m.column)]
        # Cột PII không bao giờ là cột mã.
        assert not col.is_pii
        if m.status == "UNMAPPED_CODE":
            assert m.cdname is None and m.cdtypes == []
        else:
            assert m.cdname is not None and m.cdname.upper() == col.name.upper()
            assert m.cdtypes == sorted(set(m.cdtypes))
            assert (m.status == "MAPPED") == (len(m.cdtypes) == 1)
        assert m.observed_values is None and m.observed_unmapped is None

    # is_code_column khớp tham chiếu; cột PII không bao giờ là cột mã.
    for t in tables:
        for c in t.columns:
            assert is_code_column(c) == ref_is_code(c)
            if c.is_pii:
                assert not is_code_column(c)

    # allcode không dùng được (names rỗng): mọi cột mã là UNMAPPED_CODE.
    empty = match_columns(tables, [])
    assert all(m.status == "UNMAPPED_CODE" for m in empty)
    assert as_tuples(empty) == ref_mappings(tables, [])


# ---------------------------------------------------------------------------
# Property 17 (b): collect_code_values theo trạng thái allcode
# ---------------------------------------------------------------------------

ALLCODE_STATES = ["ABSENT", "ELSEWHERE_ONLY", "MISSING_CDNAME", "MISSING_CDVAL", "MISSING_BOTH",
                  "PRESENT", "PRESENT_NO_CDTYPE"]


def _case_variant(draw: st.DrawFn, name: str) -> str:
    return draw(st.sampled_from([name, name.upper(), name.capitalize()]))


@st.composite
def scenario_st(draw: st.DrawFn) -> dict[str, Any]:
    tables = draw(tables_st())
    state = draw(st.sampled_from(ALLCODE_STATES))
    drop: set[str] = set()
    if state in ("MISSING_CDNAME", "MISSING_BOTH"):
        drop.add("cdname")
    if state in ("MISSING_CDVAL", "MISSING_BOTH"):
        drop.add("cdval")
    if state == "PRESENT_NO_CDTYPE":
        drop.add("cdtype")
    live = {e: _case_variant(draw, e) for e in ("cdtype", "cdname", "cdval", "cdcontent", "lstodr", "en_cdcontent")
            if e not in drop}
    rows = draw(st.lists(
        st.tuples(st.sampled_from(CDTYPES), st.sampled_from(CDNAMES), st.text(alphabet="ABC012", min_size=1, max_size=3)),
        max_size=15,
    ))
    # Giá trị quan sát giả cho Q14, có thể dài hơn 50 để kiểm giới hạn.
    pools = {
        (t.name, c.name): draw(st.lists(st.text(alphabet="ABC012", min_size=1, max_size=3), max_size=70, unique=True))
        for t in tables for c in t.columns
    }
    return {"tables": tables, "state": state, "live": live, "rows": rows, "pools": pools}


def build_session(sc: dict[str, Any]) -> FakeSession:
    schema = "fcom"
    state = sc["state"]
    live: dict[str, str] = sc["live"]
    rows: list[tuple[str, str, str]] = sc["rows"]
    pools: dict[tuple[str, str], list[str]] = sc["pools"]

    if state == "ABSENT":
        q15: list[dict[str, Any]] = []
    elif state == "ELSEWHERE_ONLY":
        q15 = [{"schema_name": "other_schema", "rel_name": "allcode", "relkind": "r"}]
    else:
        q15 = [{"schema_name": schema, "rel_name": "allcode", "relkind": "r"},
               {"schema_name": "other_schema", "rel_name": "allcode", "relkind": "r"}]

    q16 = [{"table_name": "allcode", "column_name": name, "ordinal_position": i + 1,
            "data_type": "character varying"} for i, name in enumerate(live.values())]
    q16.append({"table_name": "allcode", "column_name": "cduser", "ordinal_position": len(q16) + 1,
                "data_type": "character varying"})

    def q17(_qid: str, _p: dict, _i: dict, _f: dict) -> list[dict[str, Any]]:
        pairs = {(ct, cn) for ct, cn, _ in rows}
        return [{"cdtype": ct, "cdname": cn} for ct, cn in sorted(pairs)]

    def q18(_qid: str, params: dict, _i: dict, _f: dict) -> list[dict[str, Any]]:
        wanted = set(params["names"])
        out = []
        for ct, cn, cv in rows:
            if cn.upper() not in wanted:
                continue
            r = {live["cdname"]: cn, live["cdval"]: cv}
            if "cdtype" in live:
                r[live["cdtype"]] = ct
            out.append(r)
        return out

    def q14(_qid: str, params: dict, idents: dict, _f: dict) -> list[dict[str, Any]]:
        pool = pools[(idents["table"], idents["col"])]
        return [{"v": v} for v in pool[: params["limit"]]]

    return FakeSession({
        "Q15_find_allcode": q15,
        "Q16_allcode_columns": q16,
        "Q17_allcode_names": q17,
        "Q18_allcode_values": q18,
        "Q14_distinct_values": q14,
    })


# Feature: dwh-phase1-database-discovery, Property 17: Ánh xạ cột mã đầy đủ và đúng
@settings(max_examples=100, deadline=None)
@given(sc=scenario_st())
def test_p17_collect_code_values_by_allcode_state(sc: dict[str, Any]) -> None:
    """**Validates: Requirements 10.2, 10.4, 10.5**"""
    tables: list[TableInfo] = sc["tables"]
    state: str = sc["state"]
    s = build_session(sc)

    result = collect_code_values(s, "fcom", tables)
    snap = result.allcode
    usable = state in ("PRESENT", "PRESENT_NO_CDTYPE")

    if usable:
        has_cdtype = state == "PRESENT"
        names = sorted({(ct if has_cdtype else "", cn) for ct, cn, _ in sc["rows"]})
        expected = ref_mappings(tables, names)
        assert snap.location == ("fcom", "allcode")
    else:
        expected = ref_mappings(tables, [])
        # allcode không dùng được: mọi cột mã UNMAPPED_CODE, note nêu bằng chứng.
        assert all(status == "UNMAPPED_CODE" for _, _, status, _, _ in expected)
        assert snap.names == [] and snap.values == []
        assert snap.note is not None and "allcode" in snap.note
        assert "Q17_allcode_names" not in s.qids and "Q18_allcode_values" not in s.qids
        if state in ("ABSENT", "ELSEWHERE_ONLY"):
            assert snap.location is None
            assert "không tồn tại" in snap.note and "fcom" in snap.note
            assert "Q16_allcode_columns" not in s.qids
        else:
            assert snap.location == ("fcom", "allcode")
            if state in ("MISSING_CDNAME", "MISSING_BOTH"):
                assert "cdname" in snap.note
            if state in ("MISSING_CDVAL", "MISSING_BOTH"):
                assert "cdval" in snap.note

    assert as_tuples(result.mappings) == expected

    # Q14 luôn dùng LIMIT 50; mỗi cột mã có giá trị quan sát tối đa 50 phần tử.
    assert all(c.params.get("limit") == REF_LIMIT for c in s.calls_for("Q14_distinct_values"))
    cdvals: dict[str, set[str]] = {}
    for v in snap.values:
        cdvals.setdefault(v.cdname.upper(), set()).add(v.cdval)
    for m in result.mappings:
        pool = sc["pools"][(m.table, m.column)]
        assert m.observed_values == pool[:REF_LIMIT]
        assert len(m.observed_values) <= REF_LIMIT
        if m.status == "UNMAPPED_CODE":
            assert m.observed_unmapped is None
        else:
            known = cdvals.get(m.cdname.upper(), set())
            assert m.observed_unmapped == [v for v in pool[:REF_LIMIT] if v not in known]
