"""Unit test tài liệu của tính năng dashboard HTML cục bộ (task 7.2).

Kiểm ``analytics/DASHBOARD.md`` có các mục của Requirement 14.1, ``analytics/powerbi/README.md`` có mục
trỏ tới ``analytics/DASHBOARD.md`` mà không mất các mục Phase 4, ``ops/README.md`` nêu Dashboard_HTML ở
mục 2 và mục 8, và ba file không chứa IP literal, ``localhost`` hay đường dẫn ổ đĩa (Requirement 13.1).
Mẫu nhạy cảm được ghép lúc chạy (Requirement 15.6). Test chỉ đọc file trong Git_Repo.

**Validates: Requirements 13.1, 14.1, 14.2, 14.3**
"""

from __future__ import annotations

import ipaddress
import re

import pytest

from dwh_analytics.paths import ANALYTICS_DIR, POWERBI_DIR, REPO_ROOT

DASHBOARD_DOC = ANALYTICS_DIR / "DASHBOARD.md"
POWERBI_README = POWERBI_DIR / "README.md"
OPS_README = REPO_ROOT / "ops" / "README.md"
DASHBOARD_REL = "analytics/local/dashboard/index.html"
DOC_REL = "analytics/DASHBOARD.md"


def _read(path) -> str:
    return path.read_text(encoding="utf-8")


def _sections(text: str) -> dict[str, str]:
    """Tách văn bản theo heading ``## `` (cấp 2): tiêu đề -> nội dung tới heading cấp 2 kế tiếp."""
    out: dict[str, str] = {}
    current: str | None = None
    buf: list[str] = []
    for line in text.splitlines():
        if line.startswith("## "):
            if current is not None:
                out[current] = "\n".join(buf)
            current = line[3:].strip()
            buf = []
        elif current is not None:
            buf.append(line)
    if current is not None:
        out[current] = "\n".join(buf)
    return out


def _section_starting(sections: dict[str, str], prefix: str) -> str:
    matches = [body for title, body in sections.items() if title.startswith(prefix)]
    assert len(matches) == 1, f"cần đúng một mục bắt đầu bằng {prefix!r}"
    return matches[0]


# --- analytics/DASHBOARD.md (Requirement 14.1) -------------------------------------------------


def test_dashboard_doc_has_required_topics() -> None:
    text = _read(DASHBOARD_DOC)
    assert text.startswith("# ")
    sections = _sections(text)
    assert len(sections) >= 10

    location = _section_starting(sections, "1. Vị trí")
    assert DASHBOARD_REL in location

    opening = _section_starting(sections, "2. Mở")
    assert "double-click" in opening.lower()
    assert "dashboard --open" in opening

    refresh = _section_starting(sections, "3. Làm mới")
    assert "dwh_ops run --job daily_chain" in refresh
    assert "dwh_analytics dashboard" in refresh

    tabs = _section_starting(sections, "5. Ba tab")
    for tab in ("Tổng quan thị trường", "Phân tích thành viên", "Chi tiết hợp đồng"):
        assert tab in tabs

    filters = _section_starting(sections, "6. Bộ lọc")
    for item in ("7, 30, 90", "Tất cả", "Nhóm hàng hóa", "Tìm thành viên", "Hợp đồng"):
        assert item in filters

    csv = _section_starting(sections, "7. ")
    assert "Xuất CSV" in csv
    assert "BOM" in csv
    assert "`'`" in csv
    assert "Excel" in csv

    banner = _section_starting(sections, "8. Banner")
    assert "MISMATCHED" in banner
    assert "Chưa có kết quả đối soát nguồn" in banner
    assert "PA-HD-10" in banner

    members_title = [title for title in sections if title.startswith("9. ")]
    assert len(members_title) == 1 and "PA-HD-06" in members_title[0]
    privacy_body = sections[members_title[0]]
    assert "tên thành viên" in privacy_body.lower()
    assert "không chia sẻ" in privacy_body.lower() or "Không gửi file" in privacy_body

    limits = _section_starting(sections, "10. Giới hạn đã biết")
    assert "double" in limits
    assert "Data_Cap" in limits
    assert "trình duyệt" in limits
    # Giao diện có smoke test trên DOM giả lập (dwh-dashboard-ui), không còn "chỉ được kiểm tĩnh".
    assert "chỉ được kiểm tĩnh" not in limits
    assert "DOM giả lập" in limits


# --- analytics/DASHBOARD.md mục 11 (dwh-dashboard-ui, Requirement 18.1, 18.2) ------------------


def test_dashboard_doc_has_ui_section_last_and_keeps_sections_1_to_10() -> None:
    sections = _sections(_read(DASHBOARD_DOC))
    titles = list(sections)
    for number in range(1, 11):
        assert sum(title.startswith(f"{number}. ") for title in titles) == 1, number
    assert titles[-1] == "11. Giao diện và phím tắt"
    ui = sections[titles[-1]]
    for item in ("Đặt lại", "so với kỳ trước", "tooltip", "chế độ tối", "in"):
        assert item in ui.lower() or item in ui, item
    assert "Ctrl+P" in ui
    for key in ("Home", "End", "Mũi tên"):
        assert key in ui, key


# --- analytics/powerbi/README.md (Requirement 14.2) --------------------------------------------


def test_powerbi_readme_points_to_dashboard_doc_and_keeps_phase4_sections() -> None:
    sections = _sections(_read(POWERBI_README))
    titles = list(sections)
    pointer = [body for body in sections.values() if DOC_REL in body]
    assert pointer, "cần một mục trỏ tới analytics/DASHBOARD.md"
    assert titles[-1].startswith("9. ")
    assert DOC_REL in sections[titles[-1]]
    for heading in ("3 trang", "Cơ sở tính KPI", "Dropped_KPI"):
        assert any(heading in title for title in titles), heading


# --- ops/README.md (Requirement 14.3) ----------------------------------------------------------


def test_ops_readme_mentions_dashboard_in_daily_and_local_files() -> None:
    sections = _sections(_read(OPS_README))
    daily = _section_starting(sections, "2. Vận hành hằng ngày")
    assert DASHBOARD_REL in daily
    local_files = _section_starting(sections, "8. Vị trí log và file cục bộ")
    rows = [line for line in local_files.splitlines() if line.startswith("|")]
    assert any(f"`{DASHBOARD_REL}`" in row for row in rows)


# --- Vệ sinh công bố (Requirement 13.1) --------------------------------------------------------

_LOCAL_WORD = "local" + "host"
_DRIVE_RE = re.compile(r"(?<![A-Za-z])[A-Za-z]" + ":" + r"[\\/]")
_IPV4_CANDIDATE = re.compile(r"(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?![\d.])")


@pytest.mark.parametrize("path", [DASHBOARD_DOC, POWERBI_README, OPS_README], ids=lambda p: p.name)
def test_docs_have_no_ip_localhost_or_drive_path(path) -> None:
    text = _read(path)
    assert _LOCAL_WORD not in text.lower()
    assert not _DRIVE_RE.search(text)
    for candidate in _IPV4_CANDIDATE.findall(text):
        with pytest.raises(ValueError):
            ipaddress.ip_address(candidate)


def test_hygiene_patterns_detect_runtime_samples() -> None:
    """Mẫu kiểm có tác dụng: chuỗi giả ghép lúc chạy bị bắt."""
    ip_sample = ".".join(["10", "0", "0", "7"])
    assert _IPV4_CANDIDATE.search(f"host {ip_sample} x")
    assert _DRIVE_RE.search("mở " + "F" + ":" + "\\" + "repo")
    assert _LOCAL_WORD in ("http://" + "Local" + "Host").lower()
