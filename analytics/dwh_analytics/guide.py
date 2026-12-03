"""Local_Power_BI_Guide (``docs/POWER_BI_GUIDE.md``): giá trị kết nối cục bộ và KPI tóm tắt (Req 11.5).

Mọi hàm thuần, không làm I/O; CLI (lệnh ``guide``) ghi kết quả ra ``LOCAL_GUIDE_PATH``, một
Local_Only_Artifact bị ``.gitignore`` bỏ qua qua mẫu ``docs/*.md``.

- ``summarize_kpis(kpi_results)``: KPI tóm tắt từ nội dung KPI_Results_File (Anchor_Date, tổng khối
  lượng khớp, Số dòng khớp, Số lệnh, Số lệnh khớp, Order_To_Trade_Ratio, Top 10 thành viên, phân bổ
  nhóm hàng hóa).
- ``render_local_guide(endpoint, kpi_summary, vm)``: Markdown gồm ``DwhServer`` dạng
  ``<loopback>:<cổng>``, ``DwhDatabase``, user kết nối, bảng KPI và danh sách view của View_Manifest.

Hướng dẫn không bao giờ chứa mật khẩu: ``Endpoint`` không có trường mật khẩu và Persistent_DWH dùng
xác thực trust trên loopback. Host phải là IP literal loopback (Req 1.1); host khác bị từ chối
bằng ``ValueError`` mà không đưa host vào thông báo.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any

from .kpi_reference import anchor_date, date_of_key, ratio
from .models import Endpoint
from .view_manifest import ViewManifest

__all__ = [
    "DASHBOARD_HTML",
    "DASHBOARD_README",
    "POWER_BI_README",
    "dwh_server_value",
    "render_local_guide",
    "summarize_kpis",
]

#: Đường dẫn (tương đối Git_Repo) tới Power_BI_Guide Committable.
POWER_BI_README = "analytics/powerbi/README.md"
#: Đường dẫn (tương đối Git_Repo) tới Dashboard_HTML (Local_Only_Artifact) và hướng dẫn của nó.
DASHBOARD_HTML = "analytics/local/dashboard/index.html"
DASHBOARD_README = "analytics/DASHBOARD.md"

_OVERVIEW = "v_powerbi_trading_overview"
_MARKET_SHARE = "v_member_market_share"
_GROUPS = "v_commodity_group_activity"

_DASH = "—"
_NULL_GROUP_TEXT = "(chưa phân loại)"


# ---------------------------------------------------------------------------
# Tiện ích
# ---------------------------------------------------------------------------


def _loopback_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """IP loopback của ``host`` (chấp nhận hậu tố ``/32``, ``/128`` của kiểu ``inet``); khác thì ``ValueError``."""
    try:
        ip = ipaddress.ip_interface(str(host).strip().strip("[]")).ip
    except ValueError:
        raise ValueError("host của Persistent_DWH phải là IP literal loopback") from None
    if not ip.is_loopback:
        raise ValueError("host của Persistent_DWH phải là IP literal loopback")
    return ip


def dwh_server_value(endpoint: Endpoint) -> str:
    """Giá trị tham số ``DwhServer`` của Power BI: ``<loopback>:<cổng>`` (IPv6 trong ``[...]``)."""
    ip = _loopback_ip(endpoint.host)
    port = endpoint.port
    if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
        raise ValueError("cổng của Persistent_DWH không hợp lệ")
    text = str(ip)
    return f"[{text}]:{port}" if ip.version == 6 else f"{text}:{port}"


def _dec(value: Any) -> Decimal:
    """Số từ KPI_Results_File (``int``, ``Decimal`` hoặc chuỗi); NULL hay không đọc được là 0."""
    if value is None or isinstance(value, bool):
        return Decimal(0)
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return Decimal(0)


def _int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(Decimal(str(value)))
    except (InvalidOperation, ValueError):
        return None


def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("true", "t", "1")
    return bool(value)


def _rows(kpi_results: Mapping[str, Any], view: str) -> list[Mapping[str, Any]]:
    views = kpi_results.get("views") or {}
    rows = views.get(view) if isinstance(views, Mapping) else None
    return [r for r in (rows or ()) if isinstance(r, Mapping)]


def _fmt_number(value: Any) -> str:
    """Số dạng văn bản không mũ; ``None`` là ``—``."""
    if value is None:
        return _DASH
    d = _dec(value)
    text = format(d, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _fmt_ratio(value: Any) -> str:
    if value is None:
        return f"{_DASH} (không có lệnh khớp)"
    return format(_dec(value).quantize(Decimal("0.000001")), "f")


def _fmt_share(value: Any) -> str:
    if value is None:
        return _DASH
    return f"{format((_dec(value) * 100).quantize(Decimal('0.0001')), 'f')} %"


def _cell(value: Any) -> str:
    """Ô bảng Markdown: một dòng, ``|`` và ``\\`` được escape."""
    text = _DASH if value is None else str(value)
    text = " ".join(text.split())
    return text.replace("\\", "\\\\").replace("|", "\\|") or _DASH


def _table(headers: Sequence[str], rows: Iterable[Sequence[Any]]) -> list[str]:
    out = ["| " + " | ".join(_cell(h) for h in headers) + " |", "|" + "---|" * len(headers)]
    out.extend("| " + " | ".join(_cell(c) for c in row) + " |" for row in rows)
    return out


def _anchor_text(key: Any) -> str:
    k = _int(key)
    day = None if k is None else date_of_key(k)
    return _DASH if day is None else f"{day.isoformat()} (date_key {k})"


# ---------------------------------------------------------------------------
# KPI tóm tắt
# ---------------------------------------------------------------------------


def summarize_kpis(kpi_results: Mapping[str, Any]) -> dict[str, Any]:
    """KPI tóm tắt (thuần) từ nội dung KPI_Results_File.

    Khóa trả về: ``anchor_date_key``, ``match_qty``, ``trade_row_count``, ``order_count``,
    ``executed_order_count``, ``order_to_trade_ratio`` (``None`` khi không có lệnh khớp),
    ``top10`` (dict ``rank_no``, ``member_code``, ``member_name``, ``exec_qty``, ``share_ratio``
    theo ``rank_no``) và ``commodity_groups`` (dict ``commodity_group_code``, ``exec_qty`` theo mã,
    nhóm NULL cuối). Tổng toàn kỳ gồm cả dòng ``date_key = -1``.
    """
    overview = _rows(kpi_results, _OVERVIEW)
    anchor = _int(kpi_results.get("anchor_date_key"))
    if anchor is None:
        anchor = anchor_date(overview)
    order_count = sum((_dec(r.get("order_count")) for r in overview), Decimal(0))
    executed = sum((_dec(r.get("executed_order_count")) for r in overview), Decimal(0))

    top10 = []
    for r in _rows(kpi_results, _MARKET_SHARE):
        rank = _int(r.get("rank_no"))
        if rank is None or not _truthy(r.get("is_top10")):
            continue
        top10.append(
            {
                "rank_no": rank,
                "member_code": r.get("member_code"),
                "member_name": r.get("member_name"),
                "exec_qty": _dec(r.get("exec_qty")),
                "share_ratio": None if r.get("share_ratio") is None else _dec(r.get("share_ratio")),
            }
        )
    top10.sort(key=lambda x: (x["rank_no"], str(x["member_code"]).encode("utf-8")))

    groups: dict[Any, Decimal] = {}
    for r in _rows(kpi_results, _GROUPS):
        code = r.get("commodity_group_code")
        groups[code] = groups.get(code, Decimal(0)) + _dec(r.get("exec_qty"))
    ordered = sorted(groups, key=lambda c: (c is None, "" if c is None else str(c).encode("utf-8")))

    return {
        "anchor_date_key": anchor,
        "match_qty": sum((_dec(r.get("match_qty")) for r in overview), Decimal(0)),
        "trade_row_count": sum((_dec(r.get("trade_row_count")) for r in overview), Decimal(0)),
        "order_count": order_count,
        "executed_order_count": executed,
        "order_to_trade_ratio": ratio(order_count, executed),
        "top10": top10,
        "commodity_groups": [{"commodity_group_code": c, "exec_qty": groups[c]} for c in ordered],
    }


# ---------------------------------------------------------------------------
# Local_Power_BI_Guide
# ---------------------------------------------------------------------------


def render_local_guide(endpoint: Endpoint, kpi_summary: Mapping[str, Any], vm: ViewManifest) -> str:
    """Markdown của Local_Power_BI_Guide (thuần).

    ``kpi_summary`` theo dạng của ``summarize_kpis``; khóa thiếu hiển thị ``—``. Raise ``ValueError``
    khi host không phải loopback hoặc cổng không hợp lệ (thông báo không chứa host hay cổng).
    """
    server = dwh_server_value(endpoint)
    lines: list[str] = [
        "# Power BI – Giá trị kết nối cục bộ (Local_Power_BI_Guide)",
        "",
        "Tệp này do lệnh `python -B -m dwh_analytics guide` sinh ra và là Local_Only_Artifact: bị"
        " `.gitignore` bỏ qua, không commit. Hướng dẫn đầy đủ (tham số, template, quan hệ, 3 trang"
        f" dashboard, cơ sở tính KPI, Dropped_KPI) nằm ở `{POWER_BI_README}`.",
        "",
        "## 1. Tham số kết nối",
        "",
        *_table(
            ("Tham số / mục", "Giá trị"),
            (
                ("`DwhServer`", f"`{server}`"),
                ("`DwhDatabase`", f"`{endpoint.dbname}`"),
                ("User (credential loại Database)", f"`{endpoint.user}`"),
                ("Schema", f"`{vm.schema}`"),
            ),
        ),
        "",
        "- Cổng của Persistent_DWH có thể đổi sau mỗi lần khởi chạy lại; khi Power BI không kết nối"
        " được, chạy lại lệnh `guide` và cập nhật `DwhServer`.",
        "- Server chỉ nghe trên loopback: Power BI Desktop phải chạy trên cùng máy.",
        "- Xác thực trust trên loopback: không có mật khẩu riêng; không lưu mật khẩu thật nào vào báo cáo.",
        "- Server không bật SSL: bỏ chọn Encrypt connections cho nguồn này.",
        "",
        "## 2. Analytics_View cần import (chế độ Import)",
        "",
        *_table(
            ("Query", "View", "Grain"),
            ((v.name, f"{vm.schema}.{v.name}", ", ".join(v.grain)) for v in vm.views),
        ),
        "",
        "## 3. KPI tóm tắt",
        "",
        "Giá trị đọc từ Analytics_View trên Persistent_DWH lúc chạy `reconcile`; dùng để đối chiếu"
        " với thẻ KPI trên dashboard sau khi Refresh.",
        "",
        *_table(
            ("KPI", "Cơ sở", "Giá trị"),
            (
                ("Anchor_Date", "ORDER+TRADE", _anchor_text(kpi_summary.get("anchor_date_key"))),
                ("Tổng khối lượng khớp", "Trade_Basis", _fmt_number(kpi_summary.get("match_qty"))),
                ("Số dòng khớp", "Trade_Basis", _fmt_number(kpi_summary.get("trade_row_count"))),
                ("Số lệnh", "Order_Basis", _fmt_number(kpi_summary.get("order_count"))),
                ("Số lệnh khớp", "Order_Basis", _fmt_number(kpi_summary.get("executed_order_count"))),
                ("Order-to-Trade Ratio", "Order_Basis", _fmt_ratio(kpi_summary.get("order_to_trade_ratio"))),
            ),
        ),
        "",
        "### Top 10 thành viên (toàn kỳ, theo khối lượng khớp của lệnh)",
        "",
    ]
    top10 = [r for r in (kpi_summary.get("top10") or ()) if isinstance(r, Mapping)]
    if top10:
        lines += _table(
            ("Hạng", "Mã thành viên", "Tên thành viên", "KL khớp của lệnh", "Thị phần"),
            (
                (
                    r.get("rank_no"),
                    r.get("member_code"),
                    r.get("member_name"),
                    _fmt_number(r.get("exec_qty")),
                    _fmt_share(r.get("share_ratio")),
                )
                for r in top10
            ),
        )
    else:
        lines.append("Không có dữ liệu.")
    lines += ["", "### Phân bổ nhóm hàng hóa (toàn kỳ, khối lượng khớp của lệnh)", ""]
    groups = [r for r in (kpi_summary.get("commodity_groups") or ()) if isinstance(r, Mapping)]
    if groups:
        lines += _table(
            ("Mã nhóm hàng hóa", "KL khớp của lệnh"),
            (
                (
                    _NULL_GROUP_TEXT if r.get("commodity_group_code") is None else r.get("commodity_group_code"),
                    _fmt_number(r.get("exec_qty")),
                )
                for r in groups
            ),
        )
    else:
        lines.append("Không có dữ liệu.")
    lines += [
        "",
        "Khối lượng khớp của lệnh (Order_Basis) và Tổng khối lượng khớp (Trade_Basis) đến từ hai bảng"
        " khác nhau nên không bằng nhau và không đối soát chéo (PA4-08).",
        "",
        "## 4. Dashboard HTML cục bộ",
        "",
        f"- Dashboard tương tác không cần Power BI: `{DASHBOARD_HTML}` (Local_Only_Artifact, không commit).",
        "- Mở bằng double-click trong trình duyệt, hoặc chạy `python -B -m dwh_analytics dashboard --open`.",
        "- File được sinh lại ở mỗi lần chạy `dwh_analytics run` (bước `analytics` của `daily_chain`).",
        f"- Hướng dẫn đầy đủ (tab, bộ lọc, xuất CSV, banner, giới hạn) nằm ở `{DASHBOARD_README}`.",
        "",
    ]
    return "\n".join(lines)
