"""``verify`` không thay đổi ``discovery/`` và Phase1_Docs (task 16.5, Requirement 1.3).

Chạy ``pipeline.verify`` thật (Embedded_PG ``pgserver`` thật) trên một bản sao repo tạm trong
``tmp_path``: Migration_Set, Schema_Manifest, Compose_File, ``.gitignore``, ``.env.example``,
``README.md``, Phase1_Snapshot, Confirmed_Meanings_File và Source_Mapping_File được chép vào repo tạm,
nên báo cáo, Design_Doc, append và data dir Embedded_PG đều nằm trong ``tmp_path``. Repo tạm không có
``.env`` (không đọc ``.env`` thật); môi trường hygiene là dict rỗng; ``git`` là ``FakeGitRunner``
đi qua ``GitRunner`` (guard allow-list) của Phase 1.

Module Phase 1 vẫn được import từ ``discovery/`` thật qua ``load_phase1_modules`` (đây chính là thư
mục phải giữ nguyên). Trước khi gọi loader, test bỏ module ``dwh_discovery`` khỏi ``sys.modules`` và
đặt ``sys.dont_write_bytecode = False`` để import thật sự diễn ra và loader phải tự bật lại cờ; nếu
không, Python sẽ ghi ``__pycache__`` vào ``discovery/`` và test fail.

Ảnh chụp trước/sau gồm mọi file (đường dẫn, kích thước, ``mtime_ns``, sha256) và mọi thư mục
(đường dẫn, ``mtime_ns``) dưới ``discovery/`` (không loại trừ gì), cùng 4 file Phase1_Docs.
Teardown luôn dừng/xóa Embedded_PG còn sót và xác nhận không còn tiến trình ``postgres`` của lần chạy.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest

from dwh_warehouse import paths, pipeline
from dwh_warehouse.embedded_pg import EmbeddedPgManager
from dwh_warehouse.hygiene import CMD_COMMITTABLE, CMD_STATUS, CMD_TRACKED, REQUIRED_IGNORED
from dwh_warehouse.phase1 import PHASE1_PACKAGE, load_phase1_modules
from tests.conftest import FakeGitRunner
from tests.integration._embedded_run import (
    clear_libpq_env,
    data_dir_forms,
    track_postgres,
    wait_no_leftover,
)

pytestmark = pytest.mark.embedded_pg

PHASE1_DOC_NAMES = ("DATABASE_DISCOVERY.md", "SOURCE_SCHEMA.md", "DATA_DICTIONARY.md", "PROJECT_PLAN.md")
PHASE1_DOCS = tuple(paths.DOCS_DIR / name for name in PHASE1_DOC_NAMES)

# File đầu vào chép sang repo tạm (đường dẫn tương đối gốc Git_Repo).
_ROOT_FILES = (".gitignore", ".env.example", "README.md")
_INPUT_FILES = (paths.MANIFEST_PATH, paths.COMPOSE_PATH, paths.SNAPSHOT_PATH,
                paths.CONFIRMED_MEANINGS_PATH, paths.SOURCE_MAPPING_PATH)
CHECK_IGNORE_ARGS = ("check-ignore", "-z", "--stdin")


# ---------------------------------------------------------------------------
# Ảnh chụp cây thư mục
# ---------------------------------------------------------------------------


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _file_entry(path: Path) -> tuple[Any, ...]:
    st = path.lstat()
    return ("file", st.st_size, st.st_mtime_ns, _sha256(path))


def snapshot_tree(root: Path) -> dict[str, tuple[Any, ...]]:
    """``rel_path -> entry`` cho ``root``, mọi thư mục con và mọi file (không theo symlink)."""
    out: dict[str, tuple[Any, ...]] = {".": ("dir", root.lstat().st_mtime_ns)}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(dirpath)
        for name in dirnames:
            p = base / name
            out[p.relative_to(root).as_posix()] = ("dir", p.lstat().st_mtime_ns)
        for name in filenames:
            p = base / name
            out[p.relative_to(root).as_posix()] = _file_entry(p)
    return out


def snapshot_files(files: tuple[Path, ...]) -> dict[str, tuple[Any, ...]]:
    return {p.name: (_file_entry(p) if p.is_file() else ("missing",)) for p in files}


def describe_changes(before: dict[str, tuple], after: dict[str, tuple]) -> list[str]:
    changes = [f"added {k}" for k in sorted(after.keys() - before.keys())]
    changes += [f"removed {k}" for k in sorted(before.keys() - after.keys())]
    changes += [f"changed {k}" for k in sorted(before.keys() & after.keys()) if before[k] != after[k]]
    return changes


def pycache_dirs(snap: dict[str, tuple]) -> set[str]:
    return {k for k, v in snap.items() if v[0] == "dir" and Path(k).name == "__pycache__"}


# ---------------------------------------------------------------------------
# Repo tạm
# ---------------------------------------------------------------------------


def _rel(path: Path) -> Path:
    return path.relative_to(paths.REPO_ROOT)


def build_tmp_repo(root: Path) -> list[str]:
    """Chép đầu vào tối thiểu của ``verify`` sang ``root``. Trả danh sách file committable."""
    missing = [p.relative_to(paths.REPO_ROOT).as_posix()
               for p in (*_INPUT_FILES, *(paths.REPO_ROOT / n for n in _ROOT_FILES))
               if not p.is_file()]
    if not paths.MIGRATIONS_DIR.is_dir():
        missing.append(_rel(paths.MIGRATIONS_DIR).as_posix())
    if missing:
        pytest.fail(f"thiếu file đầu vào để dựng repo tạm: {', '.join(missing)}", pytrace=False)

    for name in _ROOT_FILES:
        shutil.copyfile(paths.REPO_ROOT / name, root / name)
    for src in _INPUT_FILES:
        dst = root / _rel(src)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
    mig_dst = root / _rel(paths.MIGRATIONS_DIR)
    mig_dst.mkdir(parents=True, exist_ok=True)
    for src in sorted(paths.MIGRATIONS_DIR.iterdir()):
        if src.is_file():
            shutil.copyfile(src, mig_dst / src.name)

    committable = [*_ROOT_FILES, _rel(paths.COMPOSE_PATH).as_posix(), _rel(paths.MANIFEST_PATH).as_posix()]
    committable += [f"{_rel(paths.MIGRATIONS_DIR).as_posix()}/{p.name}" for p in sorted(mig_dst.iterdir())]
    assert not (root / ".env").exists()
    return sorted(committable)


def _nul(items: list[str] | tuple[str, ...]) -> bytes:
    return b"".join(i.encode("utf-8") + b"\x00" for i in items)


# ---------------------------------------------------------------------------
# Embedded_PG có theo dõi tiến trình (để teardown kiểm tra)
# ---------------------------------------------------------------------------


class TrackingManager(EmbeddedPgManager):
    """``EmbeddedPgManager`` thật; ghi lại tiến trình postgres ngay sau ``start``."""

    tracked: frozenset[tuple[int, float]] = frozenset()

    def start(self):  # type: ignore[override]
        target = super().start()
        self.tracked = track_postgres(self.data_dir)
        return target


def teardown_manager(manager: TrackingManager) -> list[str]:
    """Dừng/xóa nếu pipeline để sót, rồi xác nhận không còn tiến trình postgres của lần chạy."""
    problems: list[str] = []
    if manager.is_running:
        problems.append("Embedded_PG vẫn chạy sau verify")
        stop = manager.stop()
        if not stop.stopped:
            problems.append(f"stop không xác nhận được: method={stop.method} error={stop.error}")
    if manager.run_dir.exists():
        problems.append("run dir còn tồn tại sau verify")
        manager.delete()
        if manager.run_dir.exists() and not manager.is_running:
            shutil.rmtree(manager.run_dir, ignore_errors=True)
    left = wait_no_leftover(manager.tracked, data_dir_forms(manager.data_dir))
    if left:
        problems.append(f"còn tiến trình postgres của lần chạy: {left}")
    return problems


# ---------------------------------------------------------------------------
# Test
# ---------------------------------------------------------------------------


def test_verify_leaves_discovery_and_phase1_docs_untouched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    discovery = paths.DISCOVERY_DIR
    assert discovery.is_dir(), "không có thư mục discovery/"
    missing_docs = [p.name for p in PHASE1_DOCS if not p.is_file()]
    assert not missing_docs, f"thiếu Phase1_Docs: {missing_docs}"

    clear_libpq_env(monkeypatch)
    # Loader chèn discovery/ vào sys.path và bật cờ dont_write_bytecode; khôi phục cả hai sau test.
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(sys, "dont_write_bytecode", sys.dont_write_bytecode)

    repo = tmp_path / "repo"
    repo.mkdir()
    committable = build_tmp_repo(repo)

    git = FakeGitRunner({
        CMD_COMMITTABLE: _nul(committable),
        CHECK_IGNORE_ARGS: _nul(REQUIRED_IGNORED),
        CMD_TRACKED: _nul(committable),
        CMD_STATUS: b"",
    })
    loaded: list[Any] = []
    managers: list[TrackingManager] = []

    def phase1_loader() -> Any:
        # Ép import thật từ discovery/ với cờ ghi bytecode đang bật: loader phải tự tắt nó.
        for name in [m for m in sys.modules if m == PHASE1_PACKAGE or m.startswith(PHASE1_PACKAGE + ".")]:
            monkeypatch.delitem(sys.modules, name)
        sys.dont_write_bytecode = False
        mods = load_phase1_modules()
        loaded.append(mods)
        return mods

    def git_runner_factory(root: Path) -> Any:
        assert loaded, "GitRunner được tạo trước khi nạp module Phase 1"
        return loaded[-1].GitRunner(root, runner=git, base_env={})

    def manager_factory(pg_root: Path, run_id: str) -> TrackingManager:
        manager = TrackingManager(pg_root, run_id)
        managers.append(manager)
        return manager

    deps = pipeline.Deps(
        repo_root=repo,
        pg_root=tmp_path / "pg",
        environ={},
        manager_factory=manager_factory,
        phase1_loader=phase1_loader,
        git_runner_factory=git_runner_factory,
    )

    before_discovery = snapshot_tree(discovery)
    before_docs = snapshot_files(PHASE1_DOCS)

    outcome = None
    teardown_problems: list[str] = []
    try:
        outcome = pipeline.verify(keep_data_dir=False, deps=deps)
    finally:
        for manager in managers:
            teardown_problems += teardown_manager(manager)

    after_discovery = snapshot_tree(discovery)
    after_docs = snapshot_files(PHASE1_DOCS)

    # Req 1.3: discovery/ và Phase1_Docs giữ nguyên, không có __pycache__ mới.
    assert describe_changes(before_discovery, after_discovery) == []
    assert pycache_dirs(after_discovery) == pycache_dirs(before_discovery)
    assert describe_changes(before_docs, after_docs) == []
    assert teardown_problems == []

    # Lần chạy thật sự đi qua Embedded_PG, hygiene và Phase 1 nạp từ discovery/ thật.
    assert outcome is not None
    report = outcome.report
    statuses = {c.check_id: c.status for c in report.checks}
    for check_id in ("V01_EMBEDDED_PG_START", "V04_APPLY_FIRST", "V14_STOP", "V15_DELETE"):
        assert statuses.get(check_id) == "PASSED", (check_id, statuses.get(check_id))
    assert "X01_UNEXPECTED_ERROR" not in statuses and "G01_GUARD" not in statuses, statuses
    assert statuses.get("H01_SECRET_IP_HOST") not in (None, "SKIPPED")
    assert len(managers) == 1 and len(loaded) == 1
    assert Path(managers[0].pg_root).is_relative_to(tmp_path)
    git_guard = sys.modules[f"{PHASE1_PACKAGE}.git_guard"]
    assert Path(git_guard.__file__).resolve().is_relative_to(discovery.resolve())
    assert sys.dont_write_bytecode is True
    assert git.call_count > 0

    # Mọi file do verify ghi nằm trong repo tạm.
    assert outcome.reports_written
    assert outcome.report_paths and all(Path(p).resolve().is_relative_to(repo.resolve())
                                        for p in outcome.report_paths)
    assert not (repo / ".env").exists()
