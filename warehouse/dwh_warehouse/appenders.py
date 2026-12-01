"""Append phần còn thiếu vào 3 file đã chấp nhận: ``.gitignore``, ``.env.example``, ``README.md``.

(Req 18.8, 20.4, 22.1, 23.2, 23.3; design mục 14.)

- ``plan_gitignore``, ``plan_env_example``, ``plan_readme`` là hàm thuần: nhận nội dung hiện có,
  trả đúng chuỗi cần append vào cuối file, hoặc ``None`` khi không cần đổi. Chuỗi trả về dùng
  kiểu xuống dòng hiện có của file (``\\r\\n`` hoặc ``\\n``), bắt đầu bằng một xuống dòng khi file
  chưa kết thúc bằng xuống dòng, và luôn kết thúc bằng xuống dòng. Áp dụng lần hai trả ``None``.
- ``apply_appends(repo_root)`` chỉ ghi vào đúng 3 file trên, chỉ mở chúng ở chế độ ``"a"``;
  không bao giờ ghi đè hay xóa dòng hiện có.

Nội dung append không chứa ánh xạ nguồn, tên schema nguồn, giá trị mã, Secret, host hay IP
(PA-09). Bước hygiene (H1, H2) quét lại các file này lúc chạy.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

__all__ = [
    "APPEND_TARGETS",
    "AppendError",
    "AppendResult",
    "CLEANUP_COMMAND",
    "ENV_EXAMPLE_COMMENT",
    "ENV_EXAMPLE_VARS",
    "GITIGNORE_LINES",
    "GITIGNORE_PATTERN",
    "HYPOTHESIS_VERSION",
    "PGSERVER_VERSION",
    "PSYCOPG2_BINARY_VERSION",
    "PYTEST_VERSION",
    "PYTHON_VERSION",
    "PYYAML_VERSION",
    "README_HEADING",
    "TEST_COMMAND",
    "TEST_QUICK_COMMAND",
    "VERIFY_COMMAND",
    "VERIFY_KEEP_COMMAND",
    "apply_appends",
    "plan_env_example",
    "plan_gitignore",
    "plan_readme",
]

# ---------------------------------------------------------------------------
# Hằng số
# ---------------------------------------------------------------------------

GITIGNORE_PATTERN = "warehouse/local/"
GITIGNORE_LINES: tuple[str, ...] = (
    "# Phase 2 local-only (Embedded_PG, mapping, reports)",
    GITIGNORE_PATTERN,
)
# Dạng tương đương đã có trong .gitignore thì không append (so theo dòng đã strip()).
_GITIGNORE_EQUIVALENTS = frozenset({"warehouse/local/", "warehouse/local"})

ENV_EXAMPLE_COMMENT = "# DWH target (Phase 2, docker-compose)"
ENV_EXAMPLE_VARS: dict[str, str] = {
    "DWH_DB_NAME": "<ten_database_dwh>",
    "DWH_DB_USER": "<user_dwh>",
    "DWH_DB_PASSWORD": "<mat_khau_dwh>",
    "PGADMIN_DEFAULT_EMAIL": "<email_pgadmin>",
    "PGADMIN_DEFAULT_PASSWORD": "<mat_khau_pgadmin>",
}

README_HEADING = "## Kiểm chứng DWH schema (Phase 2)"

# Phiên bản ghim (Req 18.8), đã resolve và import thử trên máy phát triển (design D1).
PYTHON_VERSION = "3.12"
PGSERVER_VERSION = "0.1.4"
PSYCOPG2_BINARY_VERSION = "2.9.10"
PYYAML_VERSION = "6.0.2"
PYTEST_VERSION = "8.3.4"
HYPOTHESIS_VERSION = "6.122.3"

_UV_RUN = (
    f"uv run --no-project --python {PYTHON_VERSION}"
    f" --with pgserver=={PGSERVER_VERSION}"
    f" --with psycopg2-binary=={PSYCOPG2_BINARY_VERSION}"
    f" --with pyyaml=={PYYAML_VERSION}"
)
VERIFY_COMMAND = f"{_UV_RUN} python -B -m dwh_warehouse verify"
VERIFY_KEEP_COMMAND = f"{VERIFY_COMMAND} --keep-data-dir"
CLEANUP_COMMAND = f"{_UV_RUN} python -B -m dwh_warehouse cleanup"
TEST_COMMAND = (
    f"{_UV_RUN} --with pytest=={PYTEST_VERSION} --with hypothesis=={HYPOTHESIS_VERSION}"
    " python -B -m pytest tests -q"
)
TEST_QUICK_COMMAND = f'{TEST_COMMAND} -m "not embedded_pg and not git"'

# Khóa APPEND_TARGETS -> đường dẫn tương đối Git_Repo. Chỉ 3 file này được ghi.
APPEND_TARGETS: dict[str, str] = {
    "GITIGNORE": ".gitignore",
    "ENV_EXAMPLE": ".env.example",
    "README": "README.md",
}

_BOM = "\ufeff"


# ---------------------------------------------------------------------------
# Hàm thuần dùng chung
# ---------------------------------------------------------------------------


def _strip_bom(text: str) -> str:
    return text[1:] if text.startswith(_BOM) else text


def _detect_newline(text: str) -> str:
    """``\\r\\n`` nếu dòng đầu tiên của ``text`` kết thúc bằng ``\\r\\n``, ngược lại ``\\n``."""
    idx = text.find("\n")
    if idx > 0 and text[idx - 1] == "\r":
        return "\r\n"
    return "\n"


def _ends_with_newline(text: str) -> bool:
    return text.endswith(("\n", "\r"))


def _render_append(existing: str, lines: list[str], *, blank_line_before: bool = False) -> str:
    """Ghép ``lines`` thành chuỗi append theo kiểu xuống dòng của ``existing``.

    - File không rỗng và chưa kết thúc bằng xuống dòng: thêm một xuống dòng ở đầu.
    - ``blank_line_before``: thêm một dòng trống phân cách khi file không rỗng.
    - Kết quả luôn kết thúc bằng xuống dòng.
    """
    nl = _detect_newline(existing)
    prefix = ""
    body = _strip_bom(existing)
    if body and not _ends_with_newline(body):
        prefix += nl
    if blank_line_before and body:
        prefix += nl
    return prefix + nl.join(lines) + nl


# ---------------------------------------------------------------------------
# .gitignore (Req 22.1)
# ---------------------------------------------------------------------------


def _has_gitignore_pattern(existing: str) -> bool:
    return any(line.strip() in _GITIGNORE_EQUIVALENTS for line in _strip_bom(existing).splitlines())


def plan_gitignore(text: str) -> str | None:
    """Phần cần append vào ``.gitignore`` để có ``warehouse/local/``; ``None`` khi đã có.

    Dòng ``warehouse/local/`` hoặc ``warehouse/local`` (bỏ khoảng trắng hai đầu) được coi là đã có.
    """
    if _has_gitignore_pattern(text):
        return None
    return _render_append(text, list(GITIGNORE_LINES))


# ---------------------------------------------------------------------------
# .env.example (Req 20.4)
# ---------------------------------------------------------------------------


def _env_names(existing: str) -> set[str]:
    """Tên biến (phần trước ``=``, đã strip) của mọi dòng không phải comment trong ``existing``."""
    names: set[str] = set()
    for raw in _strip_bom(existing).splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key = line.split("=", 1)[0].strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        if key:
            names.add(key)
    return names


def plan_env_example(text: str) -> str | None:
    """Phần cần append vào ``.env.example``: các biến của ``ENV_EXAMPLE_VARS`` chưa có.

    So theo tên biến trước ``=``. Dòng hiện có (gồm ``EXCHANGE_DB_*``, ``CCP_DB_*``) không bị đụng;
    chỉ biến DWH còn thiếu được append dưới ``ENV_EXAMPLE_COMMENT`` với placeholder ``<...>``.
    """
    present = _env_names(text)
    missing = [f"{key}={value}" for key, value in ENV_EXAMPLE_VARS.items() if key not in present]
    if not missing:
        return None
    return _render_append(text, [ENV_EXAMPLE_COMMENT, *missing], blank_line_before=True)


# ---------------------------------------------------------------------------
# README.md (Req 18.8, 23.2, 23.3)
# ---------------------------------------------------------------------------

_README_LINES: tuple[str, ...] = (
    README_HEADING,
    "",
    "Warehouse_Tool (`warehouse/dwh_warehouse`) kiểm chứng Migration_Set trong `warehouse/migrations/`"
    " trên một PostgreSQL 16 tạm thời chạy từ gói Python `pgserver` (Embedded_PG), chỉ nghe địa chỉ loopback.",
    "Tool đối chiếu catalog với `warehouse/schema_manifest.json`, kiểm tra dữ liệu tự sinh"
    " (Unknown_Member, `dim_date`, `dim_time`), áp dụng lại để xác nhận idempotent, dừng và xóa Embedded_PG,"
    " quét vệ sinh công bố rồi ghi báo cáo.",
    "Tool không kết nối database nguồn, không chạy Docker, không cài đặt gì ở mức hệ thống"
    " và không chạy `git add`, `git commit` hay `git push`.",
    "",
    "### Chuẩn bị",
    "",
    f"1. Cài `uv`. Mọi lệnh ghim Python {PYTHON_VERSION} (gói `pgserver=={PGSERVER_VERSION}`"
    " chưa có wheel cho Python 3.13) và ghim phiên bản từng thư viện. Không cần cài PostgreSQL hay `psql`.",
    "2. Đặt Source_Mapping_File tại `warehouse/local/source_mapping.json` (chỉ lưu cục bộ).",
    "3. Bước quét vệ sinh đọc `.env` ở thư mục gốc repo để lấy giá trị mật khẩu và host vào bộ nhớ,"
    " chỉ dùng để so khớp; giá trị không được in, ghi log hay ghi ra file.",
    "",
    "### Lệnh chạy",
    "",
    "Chạy trong thư mục `warehouse`:",
    "",
    "```powershell",
    "# Kiểm chứng đầy đủ Phase 2 (Embedded_PG + Mapping_Checker + quét vệ sinh + Checkpoint_Report_P2)",
    VERIFY_COMMAND,
    "",
    "# Giữ lại data dir của Embedded_PG sau khi dừng (để xem log postgres)",
    VERIFY_KEEP_COMMAND,
    "",
    "# Dừng (nếu còn chạy) và xóa mọi thư mục Embedded_PG có file đánh dấu trong warehouse/local/pg/",
    CLEANUP_COMMAND,
    "",
    "# Chạy test",
    TEST_COMMAND,
    "",
    "# Chạy test nhanh, bỏ test cần Embedded_PG và git thật",
    TEST_QUICK_COMMAND,
    "```",
    "",
    "Sau khi ghi Checkpoint_Report_P2, tool dừng để Data_Engineer nghiệm thu. Tool không tự bắt đầu Phase 3.",
    "",
    "### Exit code",
    "",
    "| Code | Ý nghĩa |",
    "|---|---|",
    "| 0 | Đạt, Checkpoint_Report_P2 ở trạng thái đạt |",
    "| 1 | Lỗi không lường trước (traceback đã che giá trị nhạy cảm trong `warehouse/local/run.log`) |",
    "| 2 | Lỗi đầu vào: file đầu vào thiếu hoặc sai định dạng, tên Migration_File sai hoặc trùng số,"
    " lint Migration_File không đạt, không append được file đã chấp nhận |",
    "| 3 | Guard từ chối: đích kết nối không phải loopback hoặc Git guard từ chối lệnh |",
    "| 4 | Quét vệ sinh không đạt (Secret, IP, host, tên nguồn, literal mã, trạng thái git) |",
    "| 5 | Kiểm chứng không đạt (Migration_File, Schema_Manifest, dữ liệu sinh, ràng buộc, idempotent,"
    " Mapping_Checker, Design_Doc, Compose_File) |",
    "| 6 | Embedded_PG không khởi chạy được, major version khác 16, hoặc không xác nhận được chỉ nghe loopback |",
    "",
    "### Compose_File",
    "",
    "`docker-compose.yml` định nghĩa `postgres_dwh` (PostgreSQL 16, cổng 5433 trên địa chỉ loopback) và `pgadmin`"
    " cho phase sau.",
    "Phase 2 chưa chạy Compose_File và không chạy lệnh `docker`; Warehouse_Tool chỉ phân tích file này như YAML.",
    "Các biến `DWH_DB_*` và `PGADMIN_DEFAULT_*` có trong `.env.example` với placeholder `<...>`;"
    " giá trị thật chỉ điền trong `.env`.",
    "",
    "### File chỉ lưu cục bộ của Phase 2",
    "",
    "Các file sau chứa ánh xạ nguồn hoặc kết quả kiểm chứng và bị `.gitignore` bỏ qua:",
    "",
    "- `warehouse/local/source_mapping.json` (Source_Mapping_File)",
    "- `warehouse/local/pg/run-<run_id>/` (data dir tạm của Embedded_PG)",
    "- `warehouse/local/verification_report.json` (Verification_Report)",
    "- `warehouse/local/checkpoint_report_p2.md` (Checkpoint_Report_P2)",
    "- `warehouse/local/run.log`",
    "- `docs/DATA_WAREHOUSE_DESIGN.md` (Design_Doc, thuộc mẫu `docs/*.md`)",
    "",
    "Tool kiểm tra trạng thái này bằng các lệnh git chỉ đọc (`git status`, `git ls-files`, `git check-ignore`).",
    "Data_Engineer tự quyết định commit và push các file được phép commit.",
)


def _has_readme_heading(existing: str) -> bool:
    return any(line.strip() == README_HEADING for line in _strip_bom(existing).splitlines())


def plan_readme(text: str) -> str | None:
    """Mục Phase 2 cần append vào ``README.md``; ``None`` khi heading ``README_HEADING`` đã có."""
    if _has_readme_heading(text):
        return None
    return _render_append(text, list(_README_LINES), blank_line_before=True)


# ---------------------------------------------------------------------------
# Ghi file
# ---------------------------------------------------------------------------


class AppendError(OSError):
    """Không append được một file đã chấp nhận (pipeline xử lý như ``OSError``, exit 2)."""


@dataclass(frozen=True)
class AppendResult:
    """Kết quả ``apply_appends``: đường dẫn tương đối Git_Repo của file đã append / không đổi."""

    appended: tuple[str, ...]
    unchanged: tuple[str, ...]
    env_vars_added: tuple[str, ...]


_PLANS: dict[str, Callable[[str], str | None]] = {
    "GITIGNORE": plan_gitignore,
    "ENV_EXAMPLE": plan_env_example,
    "README": plan_readme,
}


def _read_existing(target: Path, relpath: str) -> str:
    if target.is_symlink():
        raise AppendError(f"{relpath} là symlink, không append")
    if not target.exists():
        return ""
    if not target.is_file():
        raise AppendError(f"{relpath} không phải file thường")
    try:
        # newline="" giữ nguyên \r\n để plan_* nhận đúng kiểu xuống dòng của file.
        with open(target, "r", encoding="utf-8", newline="") as fh:
            return fh.read()
    except UnicodeDecodeError as exc:
        raise AppendError(f"{relpath} không phải UTF-8") from exc


def apply_appends(repo_root: str | os.PathLike[str]) -> AppendResult:
    """Append phần còn thiếu vào ``.gitignore``, ``.env.example``, ``README.md`` dưới ``repo_root``.

    Mỗi file chỉ được mở ghi ở chế độ ``"a"`` (UTF-8, ``newline=""``); file không cần đổi thì
    không mở ghi. Lỗi I/O raise ``OSError`` (gồm ``AppendError``).
    """
    root = Path(repo_root)
    if not root.is_dir():
        raise AppendError("repo_root không phải thư mục")

    appended: list[str] = []
    unchanged: list[str] = []
    env_added: list[str] = []
    for key, relpath in APPEND_TARGETS.items():
        target = root / relpath
        existing = _read_existing(target, relpath)
        payload = _PLANS[key](existing)
        if payload is None:
            unchanged.append(relpath)
            continue
        with open(target, "a", encoding="utf-8", newline="") as fh:
            fh.write(payload)
        appended.append(relpath)
        if key == "ENV_EXAMPLE":
            present = _env_names(existing)
            env_added.extend(k for k in ENV_EXAMPLE_VARS if k not in present)

    return AppendResult(tuple(appended), tuple(unchanged), tuple(env_added))
