"""Unit test cho ``dwh_discovery.docgen.markdown`` (Req 7.6, 7.7, 8.8, 11.4, 11.5, 13.3, 13.7)."""

from __future__ import annotations

import pytest

from dwh_discovery.docgen.markdown import (
    EMPTY_STRING_DISPLAY,
    InvalidMethod,
    InvalidSampleValue,
    MissingSourceTag,
    er_edges,
    er_mermaid,
    fenced,
    md_escape,
    md_table,
    md_unescape,
    mermaid_name,
    minmax_display,
    non_key_pairs_table,
    render_samples,
    require_source_tag,
    value_display,
    with_method,
)
from dwh_discovery.models import ColumnInfo, ColumnProfile, Relationship, SampleValue


def _profile(**kw) -> ColumnProfile:
    base = dict(
        total_rows=10, null_count=0, null_ratio=0.0, distinct_count=10, distinct_na=False,
        min_value="A1", max_value="Z9", minmax_status="VALUE", method="FULL", pg_stats=None,
        observed_values=None, observed_truncated=False,
    )
    base.update(kw)
    return ColumnProfile(**base)


def _col(name="c", data_type="integer", value_class="OTHER", is_pii=False, **pkw) -> ColumnInfo:
    return ColumnInfo(
        name=name, ordinal=1, data_type=data_type, udt_name=None, char_max_len=None,
        num_precision=None, num_scale=None, is_nullable=True, default=None, is_identity=False,
        comment=None, is_pk=False, is_fk=False, is_pii=is_pii, pii_reason=None,
        value_class=value_class, source_tag="LIVE", profile=_profile(**pkw), meaning=None,
    )


def _rel(ft, fc, tt, tc, *, kind="INFERRED", tag="INFERRED", key_side=True, rule="EXACT") -> Relationship:
    return Relationship(
        from_table=ft, from_columns=[fc], to_table=tt, to_columns=[tc], kind=kind,
        source_tag=tag, match_rule=rule, key_side=key_side,
        key_side_kind="PK" if key_side else None, composite_key=False, child_rows=None,
        non_null_rows=None, orphan_rows=None, orphan_ratio=None,
        orphan_method="NOT_APPLICABLE", note=None,
    )


# --- md_escape / md_table ---------------------------------------------------


def test_md_escape_roundtrip_and_no_raw_separators():
    s = "a|b\nc`d\\e&lt;<br>\r\u2028x"
    esc = md_escape(s)
    assert "|" not in esc and "\n" not in esc and "`" not in esc and "\\" not in esc
    assert len(esc.splitlines()) == 1
    assert md_unescape(esc) == s


def test_md_escape_keeps_greater_than_raw_but_escapes_less_than():
    assert md_escape("759414 byte > 100 KB") == "759414 byte > 100 KB"
    assert md_escape("a<b>") == "a&lt;b>"
    for s in ("x > y", "&gt;", "&amp;gt;", "<br>"):
        assert md_unescape(md_escape(s)) == s


def test_empty_string_values_are_visible():
    col = _col(name="via", data_type="character varying", value_class="CODE", min_value="", max_value="O")
    samples = [SampleValue("CODE_VALUE", "", "orders", "via"), SampleValue("CODE_VALUE", "O", "orders", "via")]
    assert render_samples(samples, col, table="orders") == f"{EMPTY_STRING_DISPLAY}, O"
    assert minmax_display(col) == (EMPTY_STRING_DISPLAY, "O")
    assert minmax_display(_col(min_value=None, max_value=None)) == ("—", "—")
    assert value_display("") == EMPTY_STRING_DISPLAY and value_display("A") == "A"


def test_md_table_shape_and_row_length_check():
    out = md_table(["h1", "h|2"], [["x", "y\nz"], [None, 3]])
    lines = out.splitlines()
    assert lines[0] == "| h1 | h&#124;2 |"
    assert lines[1] == "| --- | --- |"
    assert all(line.count("|") == 3 for line in lines)
    with pytest.raises(ValueError):
        md_table(["a", "b"], [["only one"]])
    with pytest.raises(ValueError):
        md_table([], [])


def test_fenced_uses_longer_fence_than_content():
    out = fenced("a ```` b", "mermaid")
    assert out.startswith("`````mermaid\n") and out.endswith("`````\n")


# --- source tag / method ---------------------------------------------------


def test_require_source_tag():
    assert require_source_tag("LIVE") == "LIVE"
    assert require_source_tag(_rel("a", "x", "b", "x")) == "INFERRED"
    for bad in (None, "", "REPO", object()):
        with pytest.raises(MissingSourceTag):
            require_source_tag(bad)


def test_with_method():
    assert with_method("12.00%", "FULL") == "12.00% (FULL)"
    assert with_method(None, "TIMEOUT") == "— (TIMEOUT)"
    assert with_method(3, "NOT_APPLICABLE", allowed={"NOT_APPLICABLE"}) == "3 (NOT_APPLICABLE)"
    with pytest.raises(InvalidMethod):
        with_method(1, None)
    with pytest.raises(InvalidMethod):
        with_method(1, "NOT_APPLICABLE")


# --- minmax_display ----------------------------------------------------------


def test_minmax_display_variants():
    assert minmax_display(_col(is_pii=True, value_class="PII", minmax_status="SKIPPED_PII")) == ("SKIPPED_PII", "SKIPPED_PII")
    assert minmax_display(_col(data_type="text", value_class="FREE_TEXT")) == ("LOCAL_ONLY", "LOCAL_ONLY")
    # Cột ký tự chưa phân loại: không lộ giá trị.
    assert minmax_display(_col(data_type="character varying", value_class=None)) == ("LOCAL_ONLY", "LOCAL_ONLY")
    assert minmax_display(_col(data_type="jsonb", minmax_status="N/A")) == ("N/A", "N/A")
    assert minmax_display(_col(method="TIMEOUT", minmax_status="VALUE")) == ("TIMEOUT", "TIMEOUT")
    assert minmax_display(_col()) == ("A1", "Z9")
    assert minmax_display(_col(data_type="character varying", value_class="CODE")) == ("A1", "Z9")


# --- render_samples ----------------------------------------------------------


def test_render_samples_accepts_only_valid_sample_values():
    col = _col(name="status", data_type="character varying", value_class="CODE")
    samples = [SampleValue("CODE_VALUE", "A", "orders", "status"), SampleValue("CODE_VALUE", "X", "orders", "status")]
    assert render_samples(samples, col, table="orders") == "A, X"
    assert render_samples([], col) == "—"
    with pytest.raises(InvalidSampleValue):
        render_samples(["raw"])
    with pytest.raises(InvalidSampleValue):
        render_samples([SampleValue("ACCOUNT_NO", "1", "orders", "status")], col)
    with pytest.raises(InvalidSampleValue):
        render_samples([SampleValue("CODE_VALUE", "A", "orders", "other")], col)
    with pytest.raises(InvalidSampleValue):
        render_samples(samples, col, table="accounts")
    pii = _col(name="phone", data_type="text", value_class="PII", is_pii=True)
    with pytest.raises(InvalidSampleValue):
        render_samples([SampleValue("BUSINESS_ID", "1", "t", "phone")], pii)
    free = _col(name="remark", data_type="text", value_class="FREE_TEXT")
    with pytest.raises(InvalidSampleValue):
        render_samples([SampleValue("BUSINESS_ID", "1", "t", "remark")], free)


# --- ER ------------------------------------------------------------------------


def test_er_mermaid_styles_merge_and_filter():
    rels = [
        _rel("orders", "acctno", "accounts", "acctno", kind="FK", tag="LIVE", rule="PHYSICAL_FK"),
        _rel("instruments", "symbol", "orders", "symbol"),          # cả hai phía là khóa
        _rel("orders", "symbol", "instruments", "symbol"),
        _rel("orders", "status", "members", "status", key_side=False),  # không vào ER
    ]
    edges = er_edges(rels)
    assert len(edges) == 2
    out = er_mermaid(rels)
    lines = out.splitlines()
    assert lines[0] == "erDiagram"
    assert any("accounts ||--o{ orders" in ln for ln in lines)
    merged = [ln for ln in lines if "||..||" in ln]
    assert len(merged) == 1
    assert "status" not in out
    assert "%% không có quan hệ" in er_mermaid([])


def test_er_mermaid_requires_tag():
    bad = _rel("a", "x", "b", "x", tag=None)  # type: ignore[arg-type]
    with pytest.raises(MissingSourceTag):
        er_mermaid([bad])


def test_mermaid_name_quotes_unsafe_names():
    assert mermaid_name("fcm_members") == "fcm_members"
    q = mermaid_name('we"ird {x}\nname')
    assert q.startswith('"') and q.endswith('"')
    inner = q[1:-1]
    assert '"' not in inner and "\n" not in inner and "{" not in inner and "}" not in inner


def test_non_key_pairs_table_lists_only_non_key_inferred():
    rels = [
        _rel("orders", "status", "members", "status", key_side=False),
        _rel("orders", "acctno", "accounts", "acctno"),
    ]
    out = non_key_pairs_table(rels)
    body = out.splitlines()[2:]
    assert len(body) == 1
    assert "status" in body[0] and "INFERRED" in body[0]
