"""Đối chiếu trường nghiệp vụ trong plan với cột thực tế (Req 12.1–12.5; design component 15).

Mỗi Core_Tables có một danh sách trường nghiệp vụ (theo nhóm của Req 12.1–12.4). Mỗi trường có:

- ``name_hints``: tên cột ứng viên, so khớp **bằng nhau** sau khi lower-case và bỏ ``_``
  (``member_code`` khớp hint ``membercode``), xét theo thứ tự ưu tiên của danh sách;
- ``comment_keywords``: từ khóa tìm trong comment cột (không phân biệt hoa thường, bỏ dấu
  tiếng Việt, khớp theo ranh giới từ), chỉ dùng khi không hint tên nào khớp.

Danh sách gợi ý chỉ chứa từ khóa đặt tên thông dụng, không chứa giá trị dữ liệu hay số liệu
khảo sát. Kết quả ``map_business_fields``:

- luôn trỏ tới cột **có thật** trong ``TableInfo`` (giữ đúng chữ hoa/thường của catalog);
- ``MAPPED`` luôn có ``source_tag = INFERRED`` và ``needs_confirmation = True``, kèm
  ``match_method`` ``NAME`` hoặc ``COMMENT``;
- không khớp (hoặc bảng vắng mặt) → ``NOT_FOUND``, không tạo tên cột giả định (Req 12.5).

Mỗi cặp (bảng, trường nghiệp vụ) có đúng một kết quả, thứ tự xác định theo
``BUSINESS_FIELDS``. Module là phân tích thuần, không kết nối DB.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from .models import BusinessFieldMapping, ColumnInfo, TableInfo

__all__ = [
    "ACCOUNT_NO_FIELDS",
    "BUSINESS_FIELDS",
    "BUSINESS_FIELD_LABELS",
    "BUSINESS_KEY_FIELDS",
    "BusinessField",
    "columns_for_fields",
    "field_label",
    "hint_for",
    "map_business_fields",
    "map_table",
    "normalize_name",
    "normalize_text",
]


@dataclass(frozen=True)
class BusinessField:
    key: str
    name_hints: tuple[str, ...]  # đã chuẩn hóa: lower-case, không có "_"
    comment_keywords: tuple[str, ...]  # đã chuẩn hóa: lower-case, không dấu


# ---------------------------------------------------------------------------
# Danh sách gợi ý (chỉ từ khóa đặt tên)
# ---------------------------------------------------------------------------

BUSINESS_FIELD_LABELS: dict[str, str] = {
    # Req 12.1: commodity, instruments
    "commodity_code": "Mã hàng hóa (commodity code)",
    "contract_symbol": "Mã hợp đồng / symbol",
    "tick_size": "Bước giá (tick size)",
    "multiplier": "Hệ số nhân / độ lớn hợp đồng (multiplier, contract size)",
    "trading_unit": "Đơn vị giao dịch (trading unit)",
    # Req 12.2: orders, ordershist
    "order_id": "Số hiệu lệnh (order id)",
    "order_no": "Số lệnh (order no)",
    "side": "Chiều mua/bán (side)",
    "order_type": "Loại lệnh (order type)",
    "quantity": "Khối lượng đặt (quantity)",
    "price": "Giá đặt (price)",
    "status": "Trạng thái (status)",
    "order_time": "Thời gian đặt lệnh / txdate",
    # Req 12.3: matchorders
    "match_id": "Mã khớp / deal id",
    "buy_order_id": "Số hiệu lệnh mua (buy order id)",
    "sell_order_id": "Số hiệu lệnh bán (sell order id)",
    "match_price": "Giá khớp (match price)",
    "match_quantity": "Khối lượng khớp (match quantity)",
    "match_time": "Thời gian khớp / txdate",
    # Req 12.4: members, fcm_members, accounts
    "member_id": "Mã thành viên (member id)",
    "name": "Tên (name)",
    "member_type": "Loại thành viên: giao dịch / môi giới / bù trừ (member type)",
    "account_no": "Số tài khoản (account no)",
}

_FIELDS: dict[str, BusinessField] = {
    f.key: f
    for f in (
        BusinessField(
            "commodity_code",
            ("commoditycode", "commodityid", "uacode", "underlyingcode", "productcode", "commodity"),
            ("ma hang hoa", "commodity code"),
        ),
        BusinessField(
            "contract_symbol",
            ("symbol", "contractcode", "contractsymbol", "instrumentcode", "instrumentid"),
            ("ma hop dong", "contract code", "symbol"),
        ),
        BusinessField(
            "tick_size",
            ("ticksize", "pricestep", "pricetick", "minpricestep", "tick"),
            ("buoc gia", "tick size"),
        ),
        BusinessField(
            "multiplier",
            ("multiplier", "contractmultiplier", "contractsize", "lotsize", "nvalue", "tradelot"),
            ("he so nhan", "do lon hop dong", "quy mo hop dong", "multiplier", "contract size"),
        ),
        BusinessField(
            "trading_unit",
            ("tradingunit", "tradeunit", "physicalunit", "unit", "uom"),
            ("don vi giao dich", "trading unit"),
        ),
        BusinessField(
            "order_id",
            ("orderid",),
            ("so hieu lenh", "ma lenh", "order id"),
        ),
        BusinessField(
            "order_no",
            ("orderno", "ordernumber", "exchangeorderid", "exorderid", "clordid"),
            ("so lenh", "order no", "order number"),
        ),
        BusinessField(
            "side",
            ("side", "orderside", "buysell", "bors"),
            ("chieu mua ban", "mua/ban", "side"),
        ),
        BusinessField(
            "order_type",
            ("ordertype", "ordtype", "typecd", "pricetype"),
            ("loai lenh", "order type"),
        ),
        BusinessField(
            "quantity",
            ("quantity", "orderqtty", "orderqty", "qtty", "quoteqtty", "qty"),
            ("khoi luong dat", "khoi luong", "quantity"),
        ),
        BusinessField(
            "price",
            ("price", "orderprice", "quoteprice"),
            ("gia dat", "order price"),
        ),
        BusinessField(
            "status",
            ("status", "orderstatus", "memberstatus", "accountstatus", "sts"),
            ("trang thai", "status"),
        ),
        BusinessField(
            "order_time",
            ("txdate", "tradedate", "timecreated", "createdtime", "ordertime",
             "transacttime", "tradingtime", "updatedtime"),
            ("thoi gian dat lenh", "ngay giao dich", "trading date", "order time"),
        ),
        BusinessField(
            "match_id",
            ("tradeid", "matchid", "dealid", "matchorderid", "execid"),
            ("ma khop", "so hieu khop", "trade id", "match id", "deal id"),
        ),
        BusinessField(
            "buy_order_id",
            ("buyorderid", "borderid", "bororderid"),
            ("lenh mua", "buy order"),
        ),
        BusinessField(
            "sell_order_id",
            ("sellorderid", "sorderid"),
            ("lenh ban", "sell order"),
        ),
        BusinessField(
            "match_price",
            ("matchprice", "matchpx", "execprice", "executedprice", "price"),
            ("gia khop", "match price", "executed price"),
        ),
        BusinessField(
            "match_quantity",
            ("matchqtty", "matchqty", "matchquantity", "execqtty", "executedquantity", "qtty", "quantity"),
            ("khoi luong khop", "match quantity", "matched quantity"),
        ),
        BusinessField(
            "match_time",
            ("txdate", "tradedate", "timeexec", "matchtime", "transacttime", "tradingtime"),
            ("thoi gian khop", "match time", "ngay giao dich"),
        ),
        BusinessField(
            "member_id",
            ("membercode", "memberid", "mbcode"),
            ("ma thanh vien", "member code", "member id"),
        ),
        BusinessField(
            "name",
            ("membername", "companyname", "fullname", "accountname", "name"),
            ("ten thanh vien", "ten cong ty", "member name"),
        ),
        BusinessField(
            "member_type",
            ("membertype", "mbtype", "membercategory", "memberrole"),
            ("loai thanh vien", "member type"),
        ),
        BusinessField(
            "account_no",
            ("acctno", "accountno", "account", "custodycd"),
            ("so tai khoan", "account no", "account number"),
        ),
    )
}

_INSTRUMENT_GROUP = ("commodity_code", "contract_symbol", "tick_size", "multiplier", "trading_unit")
_ORDER_GROUP = ("order_id", "order_no", "side", "order_type", "quantity", "price", "status", "order_time")
_MATCH_GROUP = ("match_id", "buy_order_id", "sell_order_id", "match_price", "match_quantity", "match_time")
_PARTY_GROUP = ("member_id", "name", "member_type", "account_no", "status")

# Bảng (Core_Tables) → trường nghiệp vụ cần đối chiếu, theo nhóm Req 12.1–12.4.
BUSINESS_FIELDS: dict[str, tuple[BusinessField, ...]] = {
    table: tuple(_FIELDS[k] for k in keys)
    for table, keys in (
        ("commodity", _INSTRUMENT_GROUP),
        ("instruments", _INSTRUMENT_GROUP),
        ("orders", _ORDER_GROUP),
        ("ordershist", _ORDER_GROUP),
        ("matchorders", _MATCH_GROUP),
        ("members", _PARTY_GROUP),
        ("fcm_members", _PARTY_GROUP),
        ("accounts", _PARTY_GROUP),
    )
}

# Trường có cột là khóa/mã định danh nghiệp vụ (dùng cho meanings.business_key_columns, Req 8.9).
BUSINESS_KEY_FIELDS: frozenset[str] = frozenset(
    {"order_id", "member_id", "contract_symbol", "commodity_code", "account_no"}
)
# Trường có cột là số tài khoản (dùng cho meanings.value_class, lớp ACCOUNT_NO).
ACCOUNT_NO_FIELDS: frozenset[str] = frozenset({"account_no"})


# ---------------------------------------------------------------------------
# Chuẩn hóa
# ---------------------------------------------------------------------------


def normalize_name(name: str) -> str:
    """Tên cột để so khớp hint: lower-case, bỏ ``_``."""
    return name.lower().replace("_", "")


def normalize_text(text: str) -> str:
    """Comment để tìm từ khóa: lower-case, bỏ dấu tiếng Việt (``đ`` → ``d``), gộp khoảng trắng."""
    t = text.lower().replace("đ", "d")
    t = unicodedata.normalize("NFD", t)
    t = "".join(ch for ch in t if not unicodedata.combining(ch))
    return " ".join(t.split())


def _keyword_found(keyword: str, normalized_comment: str) -> bool:
    pattern = r"(?<![a-z0-9])" + re.escape(keyword) + r"(?![a-z0-9])"
    return re.search(pattern, normalized_comment) is not None


# ---------------------------------------------------------------------------
# Đối chiếu
# ---------------------------------------------------------------------------


def _match_by_name(field: BusinessField, cols: Sequence[ColumnInfo]) -> ColumnInfo | None:
    by_norm: dict[str, ColumnInfo] = {}
    for c in cols:  # cols đã sắp theo ordinal: giữ cột đầu tiên cho mỗi tên chuẩn hóa
        by_norm.setdefault(normalize_name(c.name), c)
    for hint in field.name_hints:
        col = by_norm.get(hint)
        if col is not None:
            return col
    return None


def _match_by_comment(field: BusinessField, cols: Sequence[ColumnInfo]) -> ColumnInfo | None:
    comments = [(c, normalize_text(c.comment)) for c in cols if c.comment]
    for kw in field.comment_keywords:
        for col, text in comments:
            if _keyword_found(kw, text):
                return col
    return None


def _not_found(entity: str, key: str, table: str | None) -> BusinessFieldMapping:
    return BusinessFieldMapping(
        entity=entity, business_field=key, status="NOT_FOUND", table=table, column=None,
        match_method=None, source_tag="INFERRED", needs_confirmation=True,
    )


def map_table(entity: str, table: TableInfo | None,
              fields: Sequence[BusinessField] | None = None) -> list[BusinessFieldMapping]:
    """Đối chiếu các trường nghiệp vụ của một bảng; ``table = None`` → mọi trường ``NOT_FOUND``."""
    fields = BUSINESS_FIELDS.get(entity, ()) if fields is None else fields
    out: list[BusinessFieldMapping] = []
    if table is None:
        return [_not_found(entity, f.key, None) for f in fields]
    cols = sorted(table.columns, key=lambda c: c.ordinal)
    for f in fields:
        col, method = _match_by_name(f, cols), "NAME"
        if col is None:
            col, method = _match_by_comment(f, cols), "COMMENT"
        if col is None:
            out.append(_not_found(entity, f.key, table.name))
            continue
        out.append(BusinessFieldMapping(
            entity=entity, business_field=f.key, status="MAPPED", table=table.name,
            column=col.name, match_method=method, source_tag="INFERRED", needs_confirmation=True,
        ))
    return out


def map_business_fields(
    tables: Mapping[str, TableInfo] | Iterable[TableInfo],
) -> list[BusinessFieldMapping]:
    """Đối chiếu mọi trường nghiệp vụ của Req 12.1–12.4 với cột thực tế (Req 12.5).

    Bảng được tìm theo tên không phân biệt hoa thường. Thứ tự kết quả theo ``BUSINESS_FIELDS``.
    """
    table_list = list(tables.values()) if isinstance(tables, Mapping) else list(tables)
    by_name: dict[str, TableInfo] = {}
    for t in table_list:
        by_name.setdefault(t.name.lower(), t)
    out: list[BusinessFieldMapping] = []
    for entity in BUSINESS_FIELDS:
        out.extend(map_table(entity, by_name.get(entity)))
    return out


# ---------------------------------------------------------------------------
# Tiện ích cho meanings/docgen
# ---------------------------------------------------------------------------


def field_label(key: str) -> str:
    """Nhãn hiển thị của trường nghiệp vụ; khóa lạ trả về chính nó."""
    return BUSINESS_FIELD_LABELS.get(key, key)


def columns_for_fields(
    bmap: Iterable[BusinessFieldMapping], table: str, fields: Iterable[str],
) -> set[str]:
    """Tên cột của ``table`` được ánh xạ ``MAPPED`` tới một trong ``fields``."""
    wanted = set(fields)
    return {
        m.column for m in bmap
        if m.status == "MAPPED" and m.column is not None and m.table is not None
        and m.table.lower() == table.lower() and m.business_field in wanted
    }


def hint_for(bmap: Iterable[BusinessFieldMapping], table: str, column: str) -> str | None:
    """Gợi ý ý nghĩa (INFERRED) cho cột: nhãn của mọi trường ``MAPPED`` trỏ tới cột, nối bằng ``; ``."""
    labels = [
        field_label(m.business_field) for m in bmap
        if m.status == "MAPPED" and m.table is not None and m.column is not None
        and m.table.lower() == table.lower() and m.column.lower() == column.lower()
    ]
    if not labels:
        return None
    return "; ".join(dict.fromkeys(labels))
