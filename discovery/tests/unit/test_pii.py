"""Unit test cho PII classifier (Req 13.1)."""

from __future__ import annotations

import pytest

from dwh_discovery.models import ColumnInfo, ColumnProfile, TableInfo
from dwh_discovery.pii import apply_pii, classify


@pytest.mark.parametrize(
    "name",
    ["idcode", "IDCODE", "cust_phone", "Mobile_No", "email", "home_address", "addr1",
     "birth_date", "birthday", "dob", "ngay_sinh", "dia_chi", "so_cccd", "passport_no", "tel", "fax", "FAX_NO"],
)
def test_name_token_is_pii(name: str) -> None:
    result = classify(name, None)
    assert result.is_pii
    assert result.reason and "tên cột" in result.reason


@pytest.mark.parametrize(
    "comment",
    ["Số CMND", "Số điện thoại liên hệ", "So dien thoai", "Địa chỉ thường trú", "DIA CHI",
     "Ngày sinh", "ngay  sinh", "Số hộ chiếu", "ho chieu", "Email cá nhân", "Số di động"],
)
def test_comment_keyword_is_pii(comment: str) -> None:
    result = classify("c1", comment)
    assert result.is_pii
    assert result.reason and "comment" in result.reason


@pytest.mark.parametrize("name", ["acctno", "ACCOUNT", "accountno", "custodycd", "acct_no"])
def test_account_columns_excluded(name: str) -> None:
    result = classify(name, "Số tài khoản")
    assert not result.is_pii
    assert result.reason is None
    assert result.excluded_by is not None


@pytest.mark.parametrize("name", ["orderid", "membercode", "member_code", "symbol", "txdate", "status"])
def test_business_columns_not_pii(name: str) -> None:
    assert classify(name, None) == classify(name, "")
    assert not classify(name, None).is_pii


def test_comment_keyword_wins_over_account_exclusion() -> None:
    assert classify("acctno", "Email nhận thông báo").is_pii


@pytest.mark.parametrize("name", ["datelog", "DATE_LOG", "DateLog", "_datelog_"])
def test_name_exclusion_datelog_not_pii(name: str) -> None:
    result = classify(name, "Thời gian ghi log")
    assert not result.is_pii
    assert result.reason is None
    assert result.excluded_by == "datelog"


def test_comment_keyword_wins_over_name_exclusion() -> None:
    result = classify("datelog", "Số điện thoại")
    assert result.is_pii
    assert result.reason and "comment" in result.reason


@pytest.mark.parametrize("name", ["telephone", "tel_no", "datelog_tel", "update_datelog_phone", "datelogs"])
def test_name_exclusion_is_exact_match_only(name: str) -> None:
    result = classify(name, None)
    assert result.is_pii
    assert result.reason and "tên cột" in result.reason


def _col(name: str, comment: str | None = None, is_pii: bool = False, reason: str | None = None) -> ColumnInfo:
    profile = ColumnProfile(
        total_rows=None, null_count=None, null_ratio=None, distinct_count=None, distinct_na=False,
        min_value=None, max_value=None, minmax_status="VALUE", method="FULL", pg_stats=None,
        observed_values=None, observed_truncated=False,
    )
    return ColumnInfo(
        name=name, ordinal=1, data_type="character varying", udt_name="varchar", char_max_len=50,
        num_precision=None, num_scale=None, is_nullable=True, default=None, is_identity=False,
        comment=comment, is_pk=False, is_fk=False, is_pii=is_pii, pii_reason=reason,
        value_class=None, source_tag="LIVE", profile=profile, meaning=None,
    )


def test_apply_pii_sets_flags_and_keeps_existing() -> None:
    table = TableInfo(
        schema="s", name="t", comment=None, source_tag="LIVE", size_class="SMALL",
        row_count=None, row_count_method="EXACT",
        columns=[
            _col("acctno"),
            _col("mobile"),
            _col("note", comment="Địa chỉ"),
            _col("x", is_pii=True, reason="Data_Engineer xác nhận"),
        ],
        attributes=[], constraints=[], indexes=[], sequences=[],
    )
    assert apply_pii(table) == ["mobile", "note", "x"]
    by_name = {c.name: c for c in table.columns}
    assert not by_name["acctno"].is_pii and by_name["acctno"].pii_reason is None
    assert by_name["mobile"].is_pii and by_name["mobile"].pii_reason
    assert by_name["note"].is_pii
    assert by_name["x"].pii_reason == "Data_Engineer xác nhận"
