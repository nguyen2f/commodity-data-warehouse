"""CLI của Discovery_Tool: ``python -m dwh_discovery`` (design: "Lệnh chạy", bảng exit code).

Req 1.4, 1.5, 1.8, 2.6, 3.2, 14.5, 19.2, 20.4, 21.3, 21.4, 21.8.

Thứ tự xử lý (flowchart chế độ khám phá, bước P0):

0. Env_Guard (dwh-env-config, Req 3.5, 7.1–7.3): ``resolve_layout`` theo ``.git/HEAD``;
   ``--env`` khác Env_Secret_File đã chọn → ``ENV_FILE_OVERRIDE_MISMATCH``; ``run_guard`` trên
   Discovery_Output_Root và Docs_Root của Active_Environment. Từ chối → một dòng
   ``ENV_REFUSED <code> ...`` và exit 3 trước khi đọc ``.env``, ghi file hay kết nối CCP_DB.
   Đạt → dòng đầu tiên ``ENVIRONMENT <Env_Label> (branch <nhánh>)``; mọi output ghi vào
   ``discovery/output[.<env>]`` và ``docs[.<env>]``.
1. P0 qua ``ArtifactWriter`` trên Git_Repo (thư mục cha của ``discovery/``, xác định từ vị trí
   package, không phụ thuộc thư mục hiện hành): append mẫu ``.gitignore`` còn thiếu, append biến
   mới vào ``.env.example``, append mục chạy vào ``README.md`` nếu chưa có, rồi ``ensure_dirs``.
   ``.gitignore`` được append trước mọi thao tác khác để ``docs/*.md`` và ``discovery/output/``
   đã bị ignore khi được ghi. Lỗi ở bước này → exit 1, chưa tạo Local_Only_Artifact nào.
2. ``load_config`` (``ConfigError`` → exit 2, chỉ in tên biến).
3. ``schema_warning``.
4. Logger console + ``discovery/output/run.log``, mỗi handler gắn ``MaskingFilter(cfg.secrets)``.
5. ``pipeline.run_discover`` hoặc ``pipeline.run_docs_only``.

Exit code: 0 thành công; 1 lỗi khác; 2 cấu hình/đầu vào; 3 SQL guard/Git guard; 4 quét Secret
(ưu tiên khi cả hai kiểm tra cùng không đạt, pipeline báo cả hai); 5 Publication_Check; 6 CCP_DB
``UNREACHABLE``/``CONNECT_FAILED``/``READONLY_NOT_CONFIRMED``.

Không có tùy chọn chọn Exchange_DB (CD-1). Module không import ``connection``/``psycopg2``:
chế độ ``--docs-only`` không bao giờ nạp driver; chế độ khám phá nạp driver muộn trong
``pipeline.run_discover``.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .artifact_writer import (
    GITIGNORE_COMMENT,
    OUTPUT_DIR,
    ArtifactWriter,
    WriteNotAllowed,
    plan_env_example,
    plan_gitignore,
    plan_readme,
)
from .config import AppConfig, ConfigError, load_config, schema_warning
from .confirmed_meanings import ConfirmedMeaningsError
from .environment import (
    ENV_FILE_OVERRIDE_MISMATCH,
    GUARD_EXIT_CODE,
    LEGACY_ENV_FILE,
    EnvResolution,
    emit_guard,
    refused_line,
    resolve_layout,
    run_guard,
)
from .git_guard import GitGuardViolation, GitRunner
from .masking import MaskingFilter, mask
from .pipeline import (
    EXIT_GUARD,
    EXIT_INPUT,
    EXIT_OTHER,
    EXIT_SOURCE_UNAVAILABLE,
    SnapshotError,
    run_discover,
    run_docs_only,
)
from .sql_guard import GuardViolation

__all__ = ["DEFAULT_MEANINGS_HELP", "RUN_LOG_RELPATH", "build_parser", "default_root", "main"]

RUN_LOG_RELPATH = f"{OUTPUT_DIR}/run.log"
DEFAULT_MEANINGS_HELP = "output\\confirmed_meanings.json"
LOGGER_NAME = "dwh_discovery"
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

Out = Callable[[str], object]


def default_root() -> Path:
    """Git_Repo = thư mục cha của ``discovery/`` (package nằm ở ``discovery/dwh_discovery``)."""
    return Path(__file__).resolve().parent.parent.parent


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m dwh_discovery",
        description=(
            "Discovery_Tool Phase 1: khảo sát chỉ đọc CCP_DB và sinh Discovery_Docs, "
            "hoặc sinh lại tài liệu từ kết quả đã lưu (--docs-only)."
        ),
    )
    parser.add_argument(
        "--env",
        metavar="PATH",
        default=None,
        help="Env_File chứa CCP_DB_* và SOURCE_SCHEMA (mặc định: Env_Secret_File của môi trường "
        "theo nhánh, .env.<env> hoặc .env cho dev; nếu truyền, phải trỏ đúng file đó, ngược lại "
        "exit 3; đường dẫn tương đối tính từ thư mục hiện hành)",
    )
    parser.add_argument(
        "--docs-only",
        action="store_true",
        help="Sinh lại 4 Discovery_Docs từ snapshot đã lưu và Confirmed_Meanings_File, "
        "không kết nối database",
    )
    parser.add_argument(
        "--meanings",
        metavar="PATH",
        default=None,
        help=f"Confirmed_Meanings_File dùng với --docs-only (mặc định: {DEFAULT_MEANINGS_HELP} "
        "trong thư mục discovery; đường dẫn tương đối tính từ thư mục hiện hành)",
    )
    return parser


# ---------------------------------------------------------------------------
# Tiện ích
# ---------------------------------------------------------------------------


def _from_cwd(path: str) -> Path:
    p = Path(path)
    return p if p.is_absolute() else Path.cwd() / p


def _selected_env_file(resolution: EnvResolution, repo_root: Path) -> Path:
    """Env_Secret_File đã chọn; ``dev`` không có file nào → ``<repo>/.env`` (hành vi cũ)."""
    return resolution.secret_file or (repo_root / LEGACY_ENV_FILE)


def _same_file(a: Path, b: Path) -> bool:
    try:
        if a.exists() and b.exists():
            return os.path.samefile(a, b)
        return os.path.normcase(str(a.resolve(strict=False))) == os.path.normcase(
            str(b.resolve(strict=False))
        )
    except OSError:
        return False


def _env_guard(
    args: argparse.Namespace,
    repo_root: Path,
    environ: Mapping[str, str] | None,
    out: Out,
) -> tuple[int, EnvResolution]:
    """Env_Guard trước mọi thao tác đọc input, kết nối hay ghi file (Req 3.5, 7.1–7.3).

    Thứ tự: ``resolve_layout`` → ``--env`` phải trỏ đúng Env_Secret_File đã chọn
    (``ENV_FILE_OVERRIDE_MISMATCH``) → ``run_guard`` trên Discovery_Output_Root và Docs_Root →
    ``emit_guard``. Trả ``(0, resolution)`` khi đạt (dòng ``ENVIRONMENT`` đã in đầu tiên) hoặc
    ``(GUARD_EXIT_CODE, resolution)`` khi từ chối (một dòng ``ENV_REFUSED``, không ghi file).
    """
    resolution = resolve_layout(repo_root, environ, use_cache=False)
    if resolution.error is not None or resolution.environment is None:
        return emit_guard(resolution, None, out), resolution
    if args.env:
        given = _from_cwd(args.env)
        selected = _selected_env_file(resolution, repo_root)
        if not _same_file(given, selected):
            out(refused_line(
                ENV_FILE_OVERRIDE_MISMATCH, f"--env={given.name} expected={selected.name}",
            ))
            return GUARD_EXIT_CODE, resolution
    roots = resolution.roots
    guard = run_guard(resolution, (roots.discovery_output, roots.docs), ())
    return emit_guard(resolution, guard, out), resolution


def _read_existing(target: Path) -> str:
    if not target.is_file():
        return ""
    return target.read_bytes().decode("utf-8", errors="replace")


def _prepare_repo(writer: ArtifactWriter, out: Out) -> list[str]:
    """Bước P0: chỉ append vào file đã chấp nhận, rồi tạo ``discovery/sql``, ``discovery/output``.

    Trả các mẫu ``.gitignore`` đã append (không gồm dòng comment). Raise ``OSError``,
    ``WriteNotAllowed`` hoặc ``ValueError`` khi không append được.
    """
    gitignore_lines = plan_gitignore(_read_existing(writer.append_target("GITIGNORE")))
    writer.append("GITIGNORE", gitignore_lines)
    added = [line for line in gitignore_lines if line != GITIGNORE_COMMENT]
    if added:
        out(f"P0: đã bổ sung mẫu vào .gitignore: {', '.join(added)}")

    env_lines = plan_env_example(_read_existing(writer.append_target("ENV_EXAMPLE")))
    writer.append("ENV_EXAMPLE", env_lines)
    if env_lines:
        keys = [line.split("=", 1)[0] for line in env_lines]
        out(f"P0: đã bổ sung biến vào .env.example: {', '.join(keys)}")

    readme_lines = plan_readme(_read_existing(writer.append_target("README")))
    writer.append("README", readme_lines)
    if readme_lines:
        out("P0: đã bổ sung mục chạy Discovery_Tool vào README.md")

    writer.ensure_dirs()
    return added


class _LoggingSetup:
    """Gắn handler console + ``run.log`` (đều có ``MaskingFilter``); ``close`` gỡ và khôi phục."""

    def __init__(self, writer: ArtifactWriter, secrets: Sequence[str]) -> None:
        self.logger = logging.getLogger(LOGGER_NAME)
        self._old_level = self.logger.level
        self._old_propagate = self.logger.propagate
        self.handlers: list[logging.Handler] = []
        formatter = logging.Formatter(LOG_FORMAT)

        console = logging.StreamHandler(sys.stderr)
        log_path = writer.output_target(RUN_LOG_RELPATH)  # whitelist discovery/output/
        log_path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(log_path, mode="w", encoding="utf-8")
        for handler in (console, file_handler):
            handler.setLevel(logging.INFO)
            handler.setFormatter(formatter)
            handler.addFilter(MaskingFilter(secrets))
            self.logger.addHandler(handler)
            self.handlers.append(handler)
        self.logger.setLevel(logging.INFO)
        self.logger.propagate = False

    def close(self) -> None:
        for handler in self.handlers:
            self.logger.removeHandler(handler)
            try:
                handler.close()
            except Exception:  # pragma: no cover - đóng handler không được đổi exit code
                pass
        self.handlers = []
        self.logger.setLevel(self._old_level)
        self.logger.propagate = self._old_propagate


def _is_source_unavailable(exc: BaseException) -> bool:
    """``SourceUnavailable`` chỉ có khi ``connection`` đã được nạp (chế độ khám phá)."""
    module = sys.modules.get("dwh_discovery.connection")
    cls = getattr(module, "SourceUnavailable", None) if module is not None else None
    return isinstance(cls, type) and isinstance(exc, cls)


def _run_pipeline(
    args: argparse.Namespace,
    cfg: AppConfig,
    writer: ArtifactWriter,
    git: GitRunner,
    connect_factory: Callable[..., Any] | None,
    meanings_path: Path,
    gitignore_added: list[str],
    out: Out,
) -> int:
    if args.docs_only:
        return run_docs_only(
            cfg, writer, git, meanings_path, gitignore_added=gitignore_added, out=out,
        )
    return run_discover(
        cfg, writer, connect_factory, git, gitignore_added=gitignore_added, out=out,
    )


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------


def main(
    argv: Sequence[str] | None = None,
    *,
    root: str | os.PathLike[str] | None = None,
    connect_factory: Callable[..., Any] | None = None,
    git_runner: GitRunner | None = None,
    environ: Mapping[str, str] | None = None,
    out: Out | None = None,
) -> int:
    """Điểm vào CLI; trả exit code.

    Tham số keyword chỉ dùng cho test: ``root`` (Git_Repo, mặc định ``default_root()``),
    ``connect_factory`` (mặc định ``connection.open_readonly``), ``git_runner`` (mặc định
    ``GitRunner(root)``), ``environ`` (mặc định ``os.environ``), ``out`` (mặc định ``print``).
    """
    parser = build_parser()
    try:
        args = parser.parse_args(None if argv is None else list(argv))
    except SystemExit as exc:  # --help (0) hoặc tham số sai (2)
        code = exc.code
        return code if isinstance(code, int) else EXIT_INPUT

    raw_out: Out = out or print
    repo_root = Path(root) if root is not None else default_root()

    # --- Env_Guard: trước mọi đọc input, kết nối CCP_DB hay ghi file (Req 7.1–7.3).
    guard_code, resolution = _env_guard(args, repo_root, environ, raw_out)
    if guard_code != 0:
        return guard_code
    env = resolution.environment or "dev"

    # --- P0: trước mọi Local_Only_Artifact; chưa có Secret nên chỉ in tên file/mẫu/biến.
    try:
        writer = ArtifactWriter(repo_root, env=env)
        gitignore_added = _prepare_repo(writer, raw_out)
    except (OSError, WriteNotAllowed, ValueError) as exc:
        raw_out(f"P0: không chuẩn bị được Git_Repo ({type(exc).__name__}); dừng, exit {EXIT_OTHER}")
        return EXIT_OTHER

    # --- Cấu hình (Req 1.5: thông báo chỉ có tên biến; Req 3.4: chỉ Env_Secret_File đã chọn).
    env_path = _selected_env_file(resolution, repo_root)
    try:
        cfg = load_config(env_path, os.environ if environ is None else environ)
    except ConfigError as exc:
        raw_out(f"Lỗi cấu hình: {exc}")
        return EXIT_INPUT
    except (OSError, UnicodeDecodeError) as exc:
        raw_out(f"Không đọc được Env_File ({type(exc).__name__})")
        return EXIT_INPUT

    secrets = list(cfg.secrets)

    def safe_out(text: str) -> object:
        return raw_out(mask(str(text), secrets))

    warning = schema_warning(cfg)

    try:
        logs = _LoggingSetup(writer, secrets)
    except (OSError, WriteNotAllowed) as exc:
        safe_out(f"Không mở được {RUN_LOG_RELPATH} ({type(exc).__name__})")
        return EXIT_OTHER

    log = logs.logger
    try:
        # Req 1.8: cảnh báo trước truy vấn khám phá đầu tiên.
        if warning:
            log.warning(warning)
        if args.meanings and not args.docs_only:
            log.warning("--meanings chỉ dùng với --docs-only; bỏ qua")
        meanings_path = (
            _from_cwd(args.meanings) if args.meanings else writer.confirmed_meanings_path
        )
        log.info("Bắt đầu chế độ %s; SOURCE_SCHEMA=%s",
                 "docs-only" if args.docs_only else "discover", cfg.source_schema)

        git = git_runner if git_runner is not None else GitRunner(writer.root)
        try:
            code = _run_pipeline(
                args, cfg, writer, git, connect_factory, meanings_path, gitignore_added, safe_out,
            )
        except (GuardViolation, GitGuardViolation) as exc:
            log.error("Guard từ chối câu lệnh: %s", exc)
            safe_out(f"Guard từ chối câu lệnh; dừng: {exc}")
            code = EXIT_GUARD
        except (ConfigError, ConfirmedMeaningsError, SnapshotError) as exc:
            log.error("Lỗi đầu vào: %s", exc)
            safe_out(f"Lỗi đầu vào: {exc}")
            code = EXIT_INPUT
        except Exception as exc:
            if _is_source_unavailable(exc):
                log.error("CCP_DB %s", getattr(exc, "status", "UNAVAILABLE"))
                safe_out(f"CCP_DB {getattr(exc, 'status', 'UNAVAILABLE')}; không sinh Discovery_Docs")
                code = EXIT_SOURCE_UNAVAILABLE
            else:
                log.exception("Lỗi không mong đợi (%s)", type(exc).__name__)
                safe_out(f"Lỗi không mong đợi ({type(exc).__name__}); chi tiết trong {RUN_LOG_RELPATH}")
                code = EXIT_OTHER
        log.info("Kết thúc với exit code %d", code)
        return code
    finally:
        logs.close()


if __name__ == "__main__":
    sys.exit(main())
