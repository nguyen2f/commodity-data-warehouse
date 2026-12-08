"""Ghi file có kiểm soát trong Git_Repo (D13; Req 1.3, 1.4, 14.1, 14.2, 14.4, 14.6, 20.1, 21.2–21.4).

Whitelist ghi (đường dẫn tương đối Git_Repo):

- ``docs/<DOC_NAMES>``: 4 Discovery_Docs (Local_Only_Artifact), tạo mới hoặc ghi đè.
- ``discovery/output/**``: kết quả thô (Local_Only_Artifact), **trừ** Confirmed_Meanings_File
  ``discovery/output/confirmed_meanings.json`` (Data_Engineer tạo, tool chỉ đọc).
- Append vào 3 file đã chấp nhận ``README.md``, ``.gitignore``, ``.env.example`` (mở chế độ
  append, không bao giờ ghi đè).
- Tạo 2 thư mục ``discovery/sql`` và ``discovery/output``.

Whitelist theo Active_Environment (dwh-env-config): ``ArtifactWriter(root, env=...)`` dùng
``docs[.<env>]`` và ``discovery/output[.<env>]`` lấy từ ``environment.roots_for`` (``dev`` giữ
Legacy_Layout). Đường dẫn logic ``docs/...`` và ``discovery/output/...`` (các hằng ``*_RELPATH``)
được ánh xạ sang thư mục của Active_Environment; thư mục của môi trường khác bị từ chối.

Mọi đường dẫn khác raise ``WriteNotAllowed`` trước khi chạm filesystem: ``docs/.gitkeep``,
``discovery/sql/*.sql``, đường dẫn có ``..``, ngoài Git_Repo, hoặc đi qua symlink/junction
(đường dẫn sau ``resolve()`` phải trùng đường dẫn lexical bên dưới root đã resolve).

Các hàm ``plan_*`` là hàm thuần: nhận nội dung hiện có, trả danh sách dòng cần append
(rỗng khi không cần đổi). Áp dụng lại lần hai luôn trả danh sách rỗng (idempotent).
"""

from __future__ import annotations

import os
import re
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Iterable, Mapping

from .config import OPTIONAL_VARS, PASSWORD_VARS, RESERVED_VARS, is_unset, parse_env_file
from .environment import EnvError, label_of, roots_for

__all__ = [
    "env_dirs",
    "DOC_NAMES",
    "APPEND_ONLY",
    "DOCS_DIR",
    "SQL_DIR",
    "OUTPUT_DIR",
    "CONFIRMED_MEANINGS_RELPATH",
    "REQUIRED_GITIGNORE_PATTERNS",
    "GITIGNORE_COMMENT",
    "README_HEADING",
    "PSYCOPG2_BINARY_VERSION",
    "PYTEST_VERSION",
    "HYPOTHESIS_VERSION",
    "DISCOVER_COMMAND",
    "DOCS_ONLY_COMMAND",
    "TEST_COMMAND",
    "plan_gitignore",
    "plan_env_example",
    "plan_readme",
    "normalize_relpath",
    "ArtifactWriter",
    "WriteNotAllowed",
]

DOC_NAMES: tuple[str, ...] = (
    "DATABASE_DISCOVERY.md",
    "SOURCE_SCHEMA.md",
    "DATA_DICTIONARY.md",
    "PROJECT_PLAN.md",
)

APPEND_ONLY: dict[str, str] = {
    "README": "README.md",
    "GITIGNORE": ".gitignore",
    "ENV_EXAMPLE": ".env.example",
}

DOCS_DIR = "docs"
SQL_DIR = "discovery/sql"
OUTPUT_DIR = "discovery/output"
CONFIRMED_MEANINGS_RELPATH = "discovery/output/confirmed_meanings.json"

# Mẫu bắt buộc của cả ba môi trường, không phụ thuộc nhánh (dwh-env-config Req 11.1, 11.2): ``dev`` =
# Legacy_Layout (``docs/*.md``, ``discovery/output/``); ``stg``/``uat`` = ``discovery/output.<env>/``,
# ``docs.<env>/`` (mẫu ``discovery/output.*/``, ``/docs.*/``).
REQUIRED_GITIGNORE_PATTERNS: tuple[str, ...] = (
    ".env",
    ".env.*",
    "!.env.example",
    "docs/*.md",
    "discovery/output/",
    "discovery/output.*/",
    "/docs.*/",
)
GITIGNORE_COMMENT = "# Added by dwh_discovery (Phase 1)"

README_HEADING = "## Chạy Discovery_Tool (Phase 1)"

# Phiên bản thư viện được pin (Req 14.5, 14.6); đã kiểm chứng bằng uv trên máy phát triển.
PSYCOPG2_BINARY_VERSION = "2.9.13"
PYTEST_VERSION = "9.2.0"
HYPOTHESIS_VERSION = "6.170.17"

_UV_RUN = f"uv run --no-project --with psycopg2-binary=={PSYCOPG2_BINARY_VERSION}"

DISCOVER_COMMAND = f"{_UV_RUN} python -m dwh_discovery --env ..\\.env"
DOCS_ONLY_COMMAND = (
    f"{_UV_RUN} python -m dwh_discovery --env ..\\.env "
    "--docs-only --meanings output\\confirmed_meanings.json"
)
TEST_COMMAND = (
    f"{_UV_RUN} --with pytest=={PYTEST_VERSION} --with hypothesis=={HYPOTHESIS_VERSION} "
    "python -m pytest tests -q"
)

_ENV_KEY_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
# Ký tự không hợp lệ trong tên file Windows (áp dụng trên mọi nền tảng cho nhất quán).
_INVALID_PART_CHARS = frozenset('<>:"|?*')
_WINDOWS_DEVICE_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)


class WriteNotAllowed(Exception):
    """Đường dẫn hoặc thao tác ghi nằm ngoài whitelist của ``ArtifactWriter``."""


def env_dirs(env: str = "dev") -> tuple[str, str]:
    """``(docs_dir, output_dir)`` tương đối Git_Repo (phân cách ``/``) của Active_Environment.

    Lấy từ ``environment.roots_for``: ``dev`` → ``docs``, ``discovery/output``; ``stg``/``uat`` →
    ``docs.<env>``, ``discovery/output.<env>``. Env lạ → ``EnvError``.
    """
    roots = roots_for(env, Path())
    return roots.docs.as_posix(), roots.discovery_output.as_posix()


# ---------------------------------------------------------------------------
# Hàm thuần: kế hoạch append
# ---------------------------------------------------------------------------


def _gitignore_patterns(existing: str) -> list[str]:
    """Các dòng mẫu của ``.gitignore`` (đã ``strip()``), bỏ dòng trống và comment."""
    if existing.startswith("\ufeff"):
        existing = existing[1:]
    patterns: list[str] = []
    for raw in existing.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        patterns.append(line)
    return patterns


def _last_index(items: list[str], value: str) -> int:
    for i in range(len(items) - 1, -1, -1):
        if items[i] == value:
            return i
    return -1


def plan_gitignore(existing: str) -> list[str]:
    """Dòng cần append vào ``.gitignore`` để có đủ mẫu bắt buộc (Req 21.3, 21.4; dwh-env-config Req 11.2).

    - So khớp theo dòng đã ``strip()``, bỏ dòng trống và comment.
    - Nếu phải append ``.env`` hoặc ``.env.*``, hoặc ``!.env.example`` cuối cùng đứng trước
      ``.env.*`` cuối cùng, thì append thêm ``!.env.example`` sau chúng.
    - Khối append mở đầu bằng ``GITIGNORE_COMMENT``. Không cần đổi thì trả ``[]``.
    """
    patterns = _gitignore_patterns(existing)
    present = set(patterns)
    missing = {p for p in REQUIRED_GITIGNORE_PATTERNS if p not in present}

    renegate = (
        ".env" in missing
        or ".env.*" in missing
        or _last_index(patterns, "!.env.example") < _last_index(patterns, ".env.*")
    )

    # Thứ tự REQUIRED_GITIGNORE_PATTERNS đặt "!.env.example" sau ".env" và ".env.*".
    to_append = [
        p
        for p in REQUIRED_GITIGNORE_PATTERNS
        if p in missing or (p == "!.env.example" and renegate)
    ]
    if not to_append:
        return []
    return [GITIGNORE_COMMENT, *to_append]


def plan_env_example(
    existing: str, needed: Mapping[str, str] | None = None
) -> list[str]:
    """Dòng ``KEY=<placeholder>`` cần append vào ``.env.example`` (Req 1.3, 1.4).

    - ``needed`` mặc định là ``OPTIONAL_VARS``. Chỉ biến chưa có trong ``existing`` được append,
      theo thứ tự của ``needed``.
    - Không bao giờ append Reserved_Variables (``EXCHANGE_DB_*``); các dòng hiện có không bị đụng.
    - Raise ``ValueError`` khi tên biến sai định dạng, placeholder chứa xuống dòng, hoặc biến
      password có giá trị không phải placeholder ``<...>`` (placeholder không được là Secret).
    """
    if needed is None:
        needed = OPTIONAL_VARS
    present = set(parse_env_file(existing))
    lines: list[str] = []
    for key, placeholder in needed.items():
        if not _ENV_KEY_RE.match(key):
            raise ValueError("tên biến không hợp lệ cho .env.example")
        if "\n" in placeholder or "\r" in placeholder:
            raise ValueError(f"placeholder của {key} chứa xuống dòng")
        if key in PASSWORD_VARS and not is_unset(placeholder):
            raise ValueError(f"placeholder của {key} phải có dạng <...>")
        if key in RESERVED_VARS or key.startswith("EXCHANGE_DB_"):
            continue
        if key in present:
            continue
        lines.append(f"{key}={placeholder}")
    return lines


_README_SECTION = f"""
{README_HEADING}

Discovery_Tool khảo sát **chỉ đọc** database nguồn CCP (schema theo biến `SOURCE_SCHEMA`) rồi sinh 4 tài liệu trong `docs/`.
Phiên kết nối bị khóa read-only phía client; tool chỉ gửi `SELECT`, `SHOW` và lệnh `SET` cho một số tham số session.

### Chuẩn bị

1. Cài `uv`. Không cần cài `psycopg2` global hay `psql`.
2. Sao chép `.env.example` thành `.env` ở thư mục gốc repo, rồi điền:
   - Biến bắt buộc: `CCP_DB_HOST`, `CCP_DB_PORT`, `CCP_DB_NAME`, `CCP_DB_USER`, `CCP_DB_PASSWORD`, `SOURCE_SCHEMA`.
   - Biến tùy chọn: `ENV_LABEL` (nhãn môi trường) và các mốc so sánh môi trường `CCP_BASELINE_TABLE_COUNT`, `BASELINE_PG_VERSION`, `PK_BASELINE`.
     `PK_BASELINE` có dạng `bang:cot1,cot2;bang2:` (bảng không có PK để trống danh sách cột).
     Giá trị mốc chỉ ghi trong `.env`, không ghi vào repo.
3. `EXCHANGE_DB_*` là Reserved_Variables cho phase sau. Phase 1 không dùng các biến này để kết nối, có thể để trống.

Giá trị dạng `<...>` được coi là chưa điền. Thiếu biến bắt buộc thì tool dừng và chỉ in tên biến.

### Lệnh chạy

Chạy trong thư mục `discovery`:

```powershell
# Khám phá + sinh tài liệu + quét Secret + Publication_Check + Checkpoint_Report
{DISCOVER_COMMAND}

# Sinh lại tài liệu từ kết quả đã lưu và Confirmed_Meanings_File, không kết nối database
{DOCS_ONLY_COMMAND}

# Chạy test
{TEST_COMMAND}
```

Sau khi in Checkpoint_Report, tool dừng để Data_Engineer nghiệm thu. Tool không tự bắt đầu Phase 2.

### Giải nghĩa cột (Confirmed_Meanings_File)

Mỗi lần sinh tài liệu, tool ghi `discovery/output/confirmed_meanings.template.json`, liệt kê các cột gắn nhãn `CẦN XÁC NHẬN`.
Sao chép file này thành `discovery/output/confirmed_meanings.json`, điền diễn giải, rồi chạy lệnh `--docs-only` ở trên.
Bỏ `--meanings` thì tool dùng đường dẫn mặc định `output\\confirmed_meanings.json`.

```json
{{
  "format": "dwh-phase1-confirmed-meanings",
  "version": 1,
  "confirmed_by": "<tên hoặc mã Data_Engineer>",
  "confirmed_at": "<YYYY-MM-DD>",
  "columns": {{
    "<table>.<column>": {{
      "meaning": "<diễn giải nghiệp vụ>",
      "is_pii": false,
      "note": "<tùy chọn>"
    }}
  }}
}}
```

- Khóa `<table>.<column>` không phân biệt hoa thường. `is_pii` là bắt buộc.
- `meaning` rỗng: cột giữ nhãn `CẦN XÁC NHẬN`.
- `is_pii` bằng `true`: cột được đánh dấu PII; giá trị mẫu, `min`/`max` và `most_common_vals` của cột bị xóa khỏi kết quả đã lưu.
- `is_pii` bằng `false` không gỡ cờ PII mà tool đã gán. Giá trị của cột đó chưa từng được thu thập; cần chạy lại lệnh khám phá.
- Khóa trỏ tới bảng hoặc cột không có trong kết quả khám phá được liệt kê trong `discovery/output/regeneration_result.json`.

### Exit code

| Code | Ý nghĩa |
|---|---|
| 0 | Thành công, Checkpoint_Report đã sinh |
| 1 | Lỗi khác (kể cả không append được file đã chấp nhận) |
| 2 | Lỗi cấu hình hoặc đầu vào (thiếu biến, Confirmed_Meanings_File sai định dạng, `--docs-only` không có kết quả đã lưu hợp lệ) |
| 3 | SQL guard hoặc Git guard từ chối câu lệnh |
| 4 | Quét Secret không đạt |
| 5 | Publication_Check không đạt |
| 6 | Không kết nối được CCP DB hoặc không xác nhận được read-only; không sinh tài liệu |

### File chỉ lưu cục bộ

Repo này là public. `.env`, `docs/*.md` và toàn bộ `discovery/output/` là Local_Only_Artifact, bị `.gitignore` bỏ qua vì chứa chi tiết schema nội bộ, giá trị mã và host nội bộ.
Sau mỗi lần sinh tài liệu, tool quét Secret và chạy Publication_Check bằng các lệnh git chỉ đọc (`git status`, `git check-ignore`, `git ls-files`).

Discovery_Tool không chạy `git add`, `git commit` hay `git push`. Data_Engineer tự quyết định commit và push các file được phép commit.
"""


def _readme_has_heading(existing: str) -> bool:
    return any(line.strip() == README_HEADING for line in existing.splitlines())


def plan_readme(existing: str) -> list[str]:
    """Dòng cần append vào ``README.md``: mục ``README_HEADING`` (Req 14.4, 14.6).

    Heading đã có thì trả ``[]``. Mục mở đầu bằng một dòng trống để tách khỏi nội dung cũ.
    Nội dung không chứa host, IP, user, password hay giá trị mốc baseline.
    """
    if _readme_has_heading(existing):
        return []
    lines = _README_SECTION.split("\n")
    # Bỏ dòng trống cuối do chuỗi kết thúc bằng xuống dòng; giữ dòng trống đầu làm phân cách.
    while lines and lines[-1] == "":
        lines.pop()
    return lines


# ---------------------------------------------------------------------------
# Chuẩn hóa đường dẫn
# ---------------------------------------------------------------------------


def _check_part(part: str) -> None:
    if part == "..":
        raise WriteNotAllowed("đường dẫn chứa '..'")
    if any(ch in _INVALID_PART_CHARS or ord(ch) < 32 for ch in part):
        raise WriteNotAllowed("đường dẫn chứa ký tự không hợp lệ")
    if part.endswith((".", " ")) or part.startswith(" "):
        # Windows bỏ dấu chấm/khoảng trắng cuối, có thể trỏ tới file khác với tên lexical.
        raise WriteNotAllowed("thành phần đường dẫn kết thúc bằng dấu chấm hoặc khoảng trắng")
    if part.split(".", 1)[0].upper() in _WINDOWS_DEVICE_NAMES:
        raise WriteNotAllowed("thành phần đường dẫn là tên thiết bị")


def _is_absolute(text: str) -> bool:
    win = PureWindowsPath(text)
    return bool(win.drive or win.root) or PurePosixPath(text).is_absolute()


def _relative_to_any(text: str, roots: tuple[Path, ...]) -> Path:
    """Phần tương đối của đường dẫn tuyệt đối ``text`` so với một trong ``roots``.

    Thử so sánh lexical với từng root, sau đó thử bản ``resolve()`` của ``text`` (xử lý tên
    ngắn 8.3 trên Windows) so với root đầu tiên (đã resolve). Không khớp thì raise.
    """
    candidate = Path(text)
    for base in roots:
        try:
            return candidate.relative_to(base)
        except ValueError:
            continue
    try:
        return candidate.resolve(strict=False).relative_to(roots[0])
    except (ValueError, OSError) as exc:
        raise WriteNotAllowed("đường dẫn nằm ngoài Git_Repo") from exc


def normalize_relpath(
    path: str | os.PathLike[str], root: Path | Iterable[Path] | None = None
) -> tuple[str, ...]:
    """Chuẩn hóa ``path`` thành các thành phần tương đối Git_Repo (phân cách ``/``).

    - ``\\`` và ``/`` đều là dấu phân cách; bỏ thành phần rỗng và ``.``.
    - Bất kỳ thành phần ``..`` nào (trước khi chuẩn hóa) đều bị từ chối.
    - Đường dẫn tuyệt đối chỉ được chấp nhận khi ``root`` được truyền (một hoặc nhiều dạng của
      cùng Git_Repo, dạng đã resolve đứng đầu) và đường dẫn nằm dưới root; ngược lại raise
      ``WriteNotAllowed``. Đích ghi cuối cùng luôn được dựng lại từ các thành phần tương đối
      dưới root đã resolve và được ``ArtifactWriter`` kiểm tra symlink.
    - Từ chối ký tự NUL/điều khiển, ký tự không hợp lệ trên Windows, thành phần kết thúc bằng
      dấu chấm/khoảng trắng và tên thiết bị Windows.
    """
    try:
        text = os.fspath(path)
    except TypeError as exc:
        raise WriteNotAllowed("đường dẫn không hợp lệ") from exc
    if not isinstance(text, str) or not text or "\x00" in text:
        raise WriteNotAllowed("đường dẫn rỗng hoặc không hợp lệ")

    raw_parts = text.replace("\\", "/").split("/")
    if ".." in raw_parts:
        raise WriteNotAllowed("đường dẫn chứa '..'")

    if _is_absolute(text):
        if root is None:
            raise WriteNotAllowed("không chấp nhận đường dẫn tuyệt đối")
        roots = (Path(root),) if isinstance(root, (str, os.PathLike)) else tuple(Path(r) for r in root)
        if not roots:
            raise WriteNotAllowed("không chấp nhận đường dẫn tuyệt đối")
        rel = _relative_to_any(text, roots)
        raw_parts = str(rel).replace("\\", "/").split("/")

    parts = tuple(p for p in raw_parts if p not in ("", "."))
    if not parts:
        raise WriteNotAllowed("đường dẫn rỗng")
    for part in parts:
        _check_part(part)
    return parts


# ---------------------------------------------------------------------------
# ArtifactWriter
# ---------------------------------------------------------------------------


def _detect_newline(data: bytes) -> bytes:
    """Kiểu xuống dòng của file: ``\\r\\n`` nếu dòng đầu tiên kết thúc bằng ``\\r\\n``."""
    idx = data.find(b"\n")
    if idx > 0 and data[idx - 1:idx] == b"\r":
        return b"\r\n"
    return b"\n"


class ArtifactWriter:
    """Điểm ghi file duy nhất của Discovery_Tool trong Git_Repo (D13)."""

    def __init__(self, root: str | os.PathLike[str], *, env: str = "dev") -> None:
        try:
            label = label_of(env)
            docs_dir, output_dir = env_dirs(env)
        except EnvError:
            raise WriteNotAllowed("Environment_Name không hợp lệ cho ArtifactWriter") from None
        given = Path(root).absolute()
        resolved = given.resolve(strict=True)
        if not resolved.is_dir():
            raise WriteNotAllowed("root của ArtifactWriter không phải thư mục")
        self.root = resolved
        # Các dạng của root dùng khi nhận đường dẫn tuyệt đối (dạng đã resolve đứng đầu).
        self._roots: tuple[Path, ...] = (resolved, given) if given != resolved else (resolved,)
        # Whitelist theo Active_Environment (Docs_Root và Discovery_Output_Root).
        self.env = env
        self.env_label = label
        self.docs_dir = docs_dir
        self.output_dir = output_dir
        self.confirmed_meanings_relpath = f"{output_dir}/confirmed_meanings.json"
        self._docs_parts: tuple[str, ...] = tuple(docs_dir.split("/"))
        self._output_parts: tuple[str, ...] = tuple(output_dir.split("/"))

    # -- thư mục của Active_Environment -----------------------------------------

    @property
    def docs_root(self) -> Path:
        return self.root.joinpath(*self._docs_parts)

    @property
    def output_root(self) -> Path:
        return self.root.joinpath(*self._output_parts)

    @property
    def confirmed_meanings_path(self) -> Path:
        return self.root.joinpath(*self.confirmed_meanings_relpath.split("/"))

    def _map_env(self, parts: tuple[str, ...]) -> tuple[str, ...]:
        """Ánh xạ tiền tố logic ``docs``/``discovery/output`` sang thư mục của Active_Environment."""
        if parts[:2] == ("discovery", "output"):
            return self._output_parts + parts[2:]
        if parts[:1] == (DOCS_DIR,):
            return self._docs_parts + parts[1:]
        return parts

    def env_relpath(self, relpath: str) -> str:
        """Đường dẫn tương đối Git_Repo (``/``) sau khi ánh xạ theo Active_Environment."""
        return "/".join(self._map_env(normalize_relpath(relpath, self._roots)))

    def read_path(self, relpath: str | os.PathLike[str]) -> Path:
        """Đường dẫn đọc dưới Docs_Root hoặc Discovery_Output_Root của Active_Environment."""
        parts = self._map_env(normalize_relpath(relpath, self._roots))
        for prefix in (self._output_parts, self._docs_parts):
            if len(parts) > len(prefix) and parts[: len(prefix)] == prefix:
                return self.root.joinpath(*parts)
        raise WriteNotAllowed("chỉ được đọc dưới thư mục output/docs của môi trường")

    # -- kiểm tra đường dẫn ---------------------------------------------------

    def _safe_target(self, parts: Iterable[str]) -> Path:
        """Đường dẫn tuyệt đối dưới root, không đi qua symlink/junction."""
        target = self.root.joinpath(*parts)
        if target.resolve(strict=False) != target:
            raise WriteNotAllowed("đường dẫn đi qua symlink hoặc trỏ ra ngoài Git_Repo")
        cur = target
        while cur != self.root:
            if cur.is_symlink():
                raise WriteNotAllowed("đường dẫn đi qua symlink")
            cur = cur.parent
        return target

    def doc_target(self, name: str | os.PathLike[str]) -> Path:
        """Đường dẫn của một Discovery_Doc; nhận ``<tên>`` hoặc ``docs/<tên>``."""
        parts = normalize_relpath(name, self._roots)
        if len(parts) == 1:
            parts = (*self._docs_parts, parts[0])
        parts = self._map_env(parts)
        n = len(self._docs_parts)
        if len(parts) != n + 1 or parts[:n] != self._docs_parts or parts[n] not in DOC_NAMES:
            raise WriteNotAllowed(f"chỉ được ghi 4 Discovery_Docs trong {self.docs_dir}/")
        return self._safe_target(parts)

    def output_target(self, relpath: str | os.PathLike[str]) -> Path:
        """Đường dẫn file dưới Discovery_Output_Root của Active_Environment, trừ Confirmed_Meanings_File.

        ``relpath`` tương đối Git_Repo; tiền tố logic ``discovery/output/`` được ánh xạ sang
        ``discovery/output[.<env>]/``.
        """
        parts = self._map_env(normalize_relpath(relpath, self._roots))
        n = len(self._output_parts)
        if len(parts) <= n or parts[:n] != self._output_parts:
            raise WriteNotAllowed(f"chỉ được ghi kết quả thô dưới {self.output_dir}/")
        if "/".join(parts).lower() == self.confirmed_meanings_relpath.lower():
            raise WriteNotAllowed("Confirmed_Meanings_File chỉ được đọc")
        target = self._safe_target(parts)
        confirmed = self.confirmed_meanings_path
        if target == confirmed or (
            target.exists() and confirmed.exists() and os.path.samefile(target, confirmed)
        ):
            raise WriteNotAllowed("Confirmed_Meanings_File chỉ được đọc")
        return target

    def append_target(self, key: str) -> Path:
        if key not in APPEND_ONLY:
            raise WriteNotAllowed("chỉ được append vào README.md, .gitignore, .env.example")
        target = self._safe_target((APPEND_ONLY[key],))
        if target.exists() and not target.is_file():
            raise WriteNotAllowed("đích append không phải file thường")
        return target

    # -- thao tác ghi -----------------------------------------------------------

    def ensure_dirs(self) -> None:
        """Tạo ``discovery/sql`` và ``discovery/output[.<env>]`` nếu chưa có (Req 14.1)."""
        for rel in (SQL_DIR, self.output_dir):
            target = self._safe_target(rel.split("/"))
            if target.exists() and not target.is_dir():
                raise WriteNotAllowed(f"{rel} tồn tại nhưng không phải thư mục")
            target.mkdir(parents=True, exist_ok=True)
            self._safe_target(rel.split("/"))

    @staticmethod
    def _write_text(target: Path, text: str) -> None:
        # newline="" giữ nguyên xuống dòng của nội dung, output xác định giữa các lần chạy (D8).
        with open(target, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)

    def write_doc(self, name: str, text: str) -> Path:
        """Ghi (tạo mới hoặc ghi đè) một trong ``DOC_NAMES`` dưới ``docs/`` (Req 14.2, 21.1)."""
        target = self.doc_target(name)
        target.parent.mkdir(parents=True, exist_ok=True)
        self._safe_target((*self._docs_parts, target.name))
        self._write_text(target, text)
        return target

    def write_output(self, relpath: str, text: str) -> Path:
        """Ghi file dưới ``discovery/output/`` (Req 14.3, 21.2); ``relpath`` tương đối Git_Repo."""
        target = self.output_target(relpath)
        target.parent.mkdir(parents=True, exist_ok=True)
        # Kiểm tra lại sau khi tạo thư mục cha.
        self.output_target(relpath)
        self._write_text(target, text)
        return target

    def append(self, key: str, lines: list[str]) -> None:
        """Append ``lines`` vào file đã chấp nhận ``APPEND_ONLY[key]`` (Req 1.3, 14.4, 21.4).

        - Danh sách rỗng: không mở file.
        - Mở chế độ append (``"ab"``), không bao giờ ghi đè.
        - Dùng kiểu xuống dòng hiện có của file (``\\r\\n`` hoặc ``\\n``); file không kết thúc
          bằng xuống dòng thì thêm một xuống dòng nối trước.
        """
        target = self.append_target(key)
        if not lines:
            return
        for line in lines:
            if not isinstance(line, str) or "\n" in line or "\r" in line:
                raise ValueError("mỗi phần tử của lines phải là một dòng không chứa xuống dòng")

        existing = target.read_bytes() if target.exists() else b""
        newline = _detect_newline(existing)
        prefix = b""
        if existing and not existing.endswith((b"\n", b"\r")):
            prefix = newline
        payload = prefix + newline.join(line.encode("utf-8") for line in lines) + newline
        with open(target, "ab") as fh:
            fh.write(payload)
