"""CLI của Warehouse_Tool: ``python -B -m dwh_warehouse verify | cleanup`` (design mục 16).

Lệnh:

- ``verify [--keep-data-dir]``: chạy toàn bộ luồng kiểm chứng Phase 2 trên Embedded_PG
  (``pipeline.verify``), trả exit code theo bảng exit code của design (0–6).
- ``cleanup``: dừng (nếu còn chạy) và xóa mọi ``warehouse/local/pg/run-*`` có file đánh dấu.

CLI không có tham số kết nối, không có ``--env``, không có lệnh chạy migration lên database khác
Embedded_PG, không có lệnh git ghi (Req 18.1). Mọi đường dẫn lấy từ ``paths.py`` / ``Deps.repo_root``.

Log:

- Console (``out``, mặc định ``sys.stdout``): mức INFO, không in traceback.
- ``warehouse/local/run.log``: mức DEBUG, có traceback, kèm log postgres (logger
  ``dwh_warehouse.postgres_log`` chỉ ghi vào file này, không ra console). ``verify`` ghi đè file,
  ``cleanup`` ghi nối tiếp để không xóa log của lần ``verify`` trước.
- File chỉ được mở khi ``.gitignore`` đã có ``warehouse/local/`` (sẵn có, hoặc sau bước append của
  pipeline). Trước thời điểm đó bản ghi được giữ trong bộ nhớ rồi ghi ra khi điều kiện đạt; nếu cả
  lần chạy điều kiện không đạt thì không tạo file nào trong ``warehouse/local/``.
- Mọi dòng (console và file) đi qua bộ che: URI ``<scheme>://...`` → ``<uri>``; các giá trị nhận qua
  ``Deps.mask_sink`` (mật khẩu/host đọc ở bước hygiene), cả dạng URL-encoded → ``***``. Bộ che chạy
  lúc định dạng, nên giá trị cần che không bao giờ được ghi ra.

Module không đọc ``.env``, không đọc biến ``CCP_DB_*``/``EXCHANGE_DB_*``.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import logging
import re
import sys
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import quote, quote_plus

__all__ = ["PACKAGE_LOGGER_NAME", "RUN_LOG_NAME", "build_parser", "main"]

PACKAGE_LOGGER_NAME = "dwh_warehouse"
CLI_LOGGER_NAME = "dwh_warehouse.cli"
POSTGRES_LOG_LOGGER_NAME = "dwh_warehouse.postgres_log"  # = pipeline.POSTGRES_LOG_LOGGER_NAME
RUN_LOG_NAME = "run.log"
MAX_BUFFERED_RECORDS = 10_000

_MASK = "***"
_URI_RE = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^\s\"'<>|`]+")
_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
_CONSOLE_FORMAT = "%(levelname)s %(message)s"

_cli_log = logging.getLogger(CLI_LOGGER_NAME)


# ---------------------------------------------------------------------------
# Che giá trị nhạy cảm
# ---------------------------------------------------------------------------


class _Masker:
    """Giữ giá trị cần che (chỉ trong bộ nhớ, không có ``repr`` lộ giá trị)."""

    def __init__(self) -> None:
        self._values: tuple[str, ...] = ()

    def __repr__(self) -> str:
        return f"<_Masker values={len(self._values)}>"

    def add(self, values: Iterable[str]) -> None:
        current = set(self._values)
        for v in values:
            if not isinstance(v, str) or not v:
                continue
            current.update(x for x in (v, quote(v, safe=""), quote_plus(v, safe="")) if x)
        # dài trước ngắn sau, để giá trị chứa giá trị khác bị che trọn
        self._values = tuple(sorted(current, key=lambda s: (-len(s), s)))

    def scrub(self, text: str) -> str:
        out = _URI_RE.sub("<uri>", text)
        for v in self._values:
            out = out.replace(v, _MASK)
        return out


class _MaskingFormatter(logging.Formatter):
    """Định dạng rồi che toàn bộ chuỗi kết quả (gồm traceback)."""

    def __init__(self, fmt: str, masker: _Masker, *, with_traceback: bool) -> None:
        super().__init__(fmt)
        self._masker = masker
        self._with_traceback = with_traceback

    def format(self, record: logging.LogRecord) -> str:
        if not self._with_traceback and (record.exc_info or record.exc_text or record.stack_info):
            record = logging.makeLogRecord(record.__dict__)
            record.exc_info = None
            record.exc_text = None
            record.stack_info = None
        else:
            # không dùng exc_text do handler khác đã cache (định dạng lại từ exc_info)
            record = logging.makeLogRecord(record.__dict__)
            if record.exc_info:
                record.exc_text = None
        return self._masker.scrub(super().format(record))


# ---------------------------------------------------------------------------
# run.log: chỉ mở khi warehouse/local/ đã được .gitignore bỏ qua
# ---------------------------------------------------------------------------


def _gitignore_has_local(repo_root: Path) -> bool:
    from .appenders import plan_gitignore  # noqa: PLC0415

    try:
        with open(Path(repo_root) / ".gitignore", "r", encoding="utf-8", newline="") as fh:
            text = fh.read()
    except (OSError, UnicodeDecodeError):
        return False
    return plan_gitignore(text) is None


class _DeferredFileHandler(logging.Handler):
    """Giữ bản ghi trong bộ nhớ tới khi ``ready()`` đúng, rồi mở file và ghi.

    ``ready`` được kiểm lại ở mỗi bản ghi cho tới khi đúng lần đầu. Nếu tới lúc ``close`` mà vẫn chưa
    đúng, bản ghi bị bỏ và không file nào được tạo.
    """

    def __init__(self, path: Path, ready: Callable[[], bool], mode: str = "w") -> None:
        super().__init__(logging.DEBUG)
        self.path = Path(path)
        self._ready = ready
        self._mode = mode
        self._stream: TextIO | None = None
        self._buffer: list[logging.LogRecord] = []
        self._dropped = 0
        self.failed = False

    @property
    def opened(self) -> bool:
        return self._stream is not None

    def _try_open(self) -> bool:
        if self._stream is not None:
            return True
        if self.failed or not self._ready():
            return False
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._stream = open(self.path, self._mode, encoding="utf-8", newline="\n")  # noqa: SIM115
        except OSError:
            self.failed = True
            self._buffer.clear()
            return False
        pending, self._buffer = self._buffer, []
        if self._dropped:
            self._write_line(f"... {self._dropped} bản ghi đầu bị bỏ (vượt giới hạn bộ đệm)")
        for rec in pending:
            self._write_record(rec)
        return True

    def _write_line(self, line: str) -> None:
        assert self._stream is not None
        self._stream.write(line + "\n")

    def _write_record(self, record: logging.LogRecord) -> None:
        try:
            self._write_line(self.format(record))
            self._stream.flush()  # type: ignore[union-attr]
        except Exception:  # noqa: BLE001
            self.handleError(record)

    def emit(self, record: logging.LogRecord) -> None:
        self.acquire()
        try:
            if self._try_open():
                self._write_record(record)
            elif not self.failed:
                # Định dạng muộn (lúc ghi) để giá trị cần che nhận sau vẫn được che.
                if len(self._buffer) >= MAX_BUFFERED_RECORDS:
                    self._buffer.pop(0)
                    self._dropped += 1
                # Bản sao (không sửa bản ghi dùng chung với handler khác); nội dung được chụp ngay,
                # còn bước che chạy lúc ghi ra file.
                rec = logging.makeLogRecord(record.__dict__)
                rec.msg, rec.args = record.getMessage(), None
                if record.exc_info:
                    rec.exc_text = logging.Formatter().formatException(record.exc_info)
                    rec.exc_info = None
                self._buffer.append(rec)
        finally:
            self.release()

    def close(self) -> None:
        self.acquire()
        try:
            self._buffer.clear()
            if self._stream is not None:
                try:
                    self._stream.flush()
                    self._stream.close()
                finally:
                    self._stream = None
        finally:
            self.release()
        super().close()


class _LoggingSession:
    """Gắn handler console + run.log vào logger ``dwh_warehouse`` và gỡ ra khi xong."""

    def __init__(self, out: TextIO, run_log: Path, ready: Callable[[], bool], mode: str) -> None:
        self.masker = _Masker()
        self.console = logging.StreamHandler(out)
        self.console.setLevel(logging.INFO)
        self.console.setFormatter(_MaskingFormatter(_CONSOLE_FORMAT, self.masker, with_traceback=False))
        self.file = _DeferredFileHandler(run_log, ready, mode)
        self.file.setFormatter(_FileFormatter(_FORMAT, self.masker))
        self._pkg = logging.getLogger(PACKAGE_LOGGER_NAME)
        self._pg = logging.getLogger(POSTGRES_LOG_LOGGER_NAME)
        self._saved: tuple[int, bool, int, bool] | None = None

    def __enter__(self) -> "_LoggingSession":
        self._saved = (self._pkg.level, self._pkg.propagate, self._pg.level, self._pg.propagate)
        self._pkg.setLevel(logging.DEBUG)
        self._pkg.addHandler(self.console)
        self._pkg.addHandler(self.file)
        # Log postgres chỉ vào run.log: không lan lên logger cha (console), gắn thẳng file handler.
        self._pg.setLevel(logging.DEBUG)
        self._pg.propagate = False
        self._pg.addHandler(self.file)
        return self

    def __exit__(self, *exc: object) -> None:
        for logger, handlers in ((self._pg, (self.file,)), (self._pkg, (self.console, self.file))):
            for h in handlers:
                logger.removeHandler(h)
        assert self._saved is not None
        self._pkg.setLevel(self._saved[0])
        self._pkg.propagate = self._saved[1]
        self._pg.setLevel(self._saved[2])
        self._pg.propagate = self._saved[3]
        self.file.close()
        with contextlib.suppress(Exception):
            self.console.flush()


class _FileFormatter(_MaskingFormatter):
    """Formatter cho run.log: dùng ``exc_text`` đã chụp sẵn khi bản ghi được giữ trong bộ đệm."""

    def __init__(self, fmt: str, masker: _Masker) -> None:
        super().__init__(fmt, masker, with_traceback=True)

    def format(self, record: logging.LogRecord) -> str:
        if record.exc_info is None and record.exc_text:
            return self._masker.scrub(logging.Formatter.format(self, record))
        return super().format(record)


# ---------------------------------------------------------------------------
# argparse
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -B -m dwh_warehouse",
        description=(
            "Warehouse_Tool Phase 2: kiểm chứng Migration_Set của DWH trên Embedded_PG tạm thời "
            "(pgserver, chỉ loopback). Không kết nối CCP_DB/Exchange_DB, không chạy Docker, "
            "không chạy lệnh git ghi."
        ),
    )
    sub = parser.add_subparsers(dest="command", metavar="{verify,cleanup}")
    p_verify = sub.add_parser(
        "verify",
        help="Kiểm chứng đầy đủ Phase 2 và sinh Verification_Report + Checkpoint_Report_P2",
        description=(
            "Append file đã chấp nhận, lint Migration_File, áp dụng và kiểm chứng trên Embedded_PG, "
            "áp dụng lại để xác nhận idempotent, dừng và xóa Embedded_PG, cập nhật Design_Doc, "
            "kiểm tra Compose_File, quét vệ sinh công bố, ghi báo cáo vào warehouse/local/."
        ),
    )
    p_verify.add_argument(
        "--keep-data-dir",
        action="store_true",
        help="Giữ lại data dir của Embedded_PG sau khi dừng (để xem log postgres)",
    )
    sub.add_parser(
        "cleanup",
        help="Dừng (nếu còn chạy) và xóa mọi thư mục Embedded_PG có file đánh dấu",
        description="Dừng (nếu còn chạy) và xóa mọi warehouse/local/pg/run-* có file đánh dấu hợp lệ.",
    )
    return parser


def _parse(argv: Sequence[str] | None, out: TextIO | None) -> tuple[argparse.Namespace | None, int]:
    parser = build_parser()
    redirect = contextlib.ExitStack()
    if out is not None:
        redirect.enter_context(contextlib.redirect_stdout(out))
        redirect.enter_context(contextlib.redirect_stderr(out))
    with redirect:
        try:
            ns = parser.parse_args(list(argv) if argv is not None else None)
        except SystemExit as exc:
            code = exc.code
            return None, code if isinstance(code, int) else (0 if code is None else 2)
        if ns.command is None:
            parser.print_help()
            return None, 2
    return ns, 0


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------


def _with_mask_sink(deps: Any, masker: _Masker) -> Any:
    previous = getattr(deps, "mask_sink", None)

    def sink(values: tuple[str, ...]) -> None:
        masker.add(values)
        if previous is not None:
            previous(values)

    return dataclasses.replace(deps, mask_sink=sink)


def _run(command: str, keep_data_dir: bool, deps: Any) -> int:
    from . import pipeline  # noqa: PLC0415 - import trễ: --help không cần nạp pipeline

    if command == "cleanup":
        return pipeline.run_cleanup(deps)
    outcome = pipeline.verify(keep_data_dir, deps)
    rp = pipeline.RepoPaths.for_root(deps.repo_root)
    if outcome.reports_written:
        for p in outcome.report_paths:
            _cli_log.info("Báo cáo: %s", rp.rel(Path(p)))
    else:
        _cli_log.warning("Không ghi được Verification_Report/Checkpoint_Report_P2")
    _cli_log.info("Phase 2 dừng tại đây. Chờ Data_Engineer nghiệm thu trước khi bắt đầu Phase 3.")
    return outcome.exit_code


def main(argv: Sequence[str] | None = None, *, deps: Any = None, out: TextIO | None = None) -> int:
    """Điểm vào CLI. Trả exit code (0 đạt; 1–6 theo bảng exit code của design)."""
    ns, code = _parse(argv, out)
    if ns is None:
        return code

    from . import pipeline  # noqa: PLC0415

    base = deps if deps is not None else pipeline.default_deps()
    rp = pipeline.RepoPaths.for_root(base.repo_root)
    run_log = rp.local_dir / RUN_LOG_NAME
    mode = "a" if ns.command == "cleanup" else "w"
    stream = out if out is not None else sys.stdout

    with _LoggingSession(stream, run_log, lambda: _gitignore_has_local(rp.root), mode) as session:
        run_deps = _with_mask_sink(base, session.masker)
        try:
            return _run(ns.command, bool(getattr(ns, "keep_data_dir", False)), run_deps)
        except KeyboardInterrupt:
            _cli_log.error("Bị dừng bởi người dùng")
            return 1
        except Exception as exc:  # noqa: BLE001 - lỗi không lường trước → exit 1, traceback vào run.log
            _cli_log.error("Lỗi không lường trước (%s); xem warehouse/local/run.log", type(exc).__name__,
                           exc_info=True)
            return 1


if __name__ == "__main__":
    sys.exit(main())
