"""Integration test DWH_Target bền: Embedded_PG thật trên data dir tạm của pytest (task 11.2).

Data dir bền là thư mục do ``tmp_path_factory`` cấp (không bao giờ là ``warehouse/local/dwh_pg/``).
Fixture mức module khởi chạy server tối đa hai lần (lần đầu + lần khởi chạy lại sau ``stop``);
teardown luôn gọi ``stop()`` trong ``finally`` và xác nhận không còn tiến trình ``postgres`` nào của
data dir đó. Không xóa đệ quy gì: thư mục tạm do pytest quản lý.

Phủ: khởi chạy lần đầu + Migration_Set + ``verify_schema`` không khác biệt; ``status`` báo đang chạy +
major 16; ``start`` lần hai dùng lại server đang chạy; ``stop`` không xóa data dir; khởi chạy lại giữ
nguyên dữ liệu (số dòng không đổi); áp dụng Migration_Set lần hai idempotent; từ chối data dir lạ
(không rỗng, thiếu file đánh dấu, thiếu ``PG_VERSION``, major khác, symlink/junction); ``make_target``
raise ``SAME_AS_SOURCE`` khi host:port đích trùng CCP_DB giả dựng lúc chạy. Không kết nối CCP_DB.

**Validates: Requirements 3.2, 3.5, 3.6, 3.7, 17.3, 17.4**
"""

from __future__ import annotations

import contextlib
import ipaddress
import json
import os
import subprocess
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from etl_pipeline.dwh_target import (
    MARKER_NAME,
    MARKER_TOOL,
    PG_MAJOR,
    DwhTargetError,
    ExternalTarget,
    PersistentEmbeddedTarget,
    TargetRejected,
    apply_migrations,
    make_target,
    verify_schema,
)
from etl_pipeline.models import DwhDbConfig
from etl_pipeline.paths import MANIFEST_PATH, MIGRATIONS_DIR, PERSISTENT_DWH_DIR

pytestmark = pytest.mark.embedded_pg

POSTGRES_NAMES = frozenset({"postgres", "postgres.exe"})
LEFTOVER_WAIT_S = 15.0
POLL_S = 0.2
# Loopback dựng lúc chạy (không có IP literal trong mã nguồn).
LOOPBACK = str(ipaddress.ip_address(0x7F000001))


# ---------------------------------------------------------------------------
# Theo dõi tiến trình postgres của data dir tạm
# ---------------------------------------------------------------------------


def _norm(value: object) -> str:
    return os.path.normcase(os.path.normpath(str(value)))


def _dir_forms(data_dir: Path) -> frozenset[str]:
    forms = {_norm(data_dir), _norm(os.path.abspath(data_dir))}
    with contextlib.suppress(OSError):
        forms.add(_norm(data_dir.resolve()))
    return frozenset(forms)


def _postmaster_pid(data_dir: Path) -> int | None:
    try:
        first = (data_dir / "postmaster.pid").read_text(encoding="utf-8", errors="replace").splitlines()[0]
        return int(first.strip())
    except (OSError, IndexError, ValueError):
        return None


def _track(data_dir: Path) -> set[tuple[int, float]]:
    """``(pid, create_time)`` của postmaster trong ``postmaster.pid`` và mọi tiến trình con."""
    import psutil

    pid = _postmaster_pid(data_dir)
    out: set[tuple[int, float]] = set()
    if pid is None:
        return out
    with contextlib.suppress(psutil.Error):
        proc = psutil.Process(pid)
        out.add((proc.pid, proc.create_time()))
        for child in proc.children(recursive=True):
            with contextlib.suppress(psutil.Error):
                out.add((child.pid, child.create_time()))
    return out


def _leftover(tracked: set[tuple[int, float]], forms: frozenset[str]) -> list[str]:
    """Tiến trình ``postgres`` còn sống: PID đã theo dõi (cùng thời điểm tạo) hoặc có data dir trong
    dòng lệnh."""
    import psutil

    left: list[str] = []
    for pid, created in sorted(tracked):
        try:
            proc = psutil.Process(pid)
            if proc.create_time() != created or proc.status() == psutil.STATUS_ZOMBIE:
                continue
            if proc.name().lower() in POSTGRES_NAMES:
                left.append(f"pid={pid}")
        except psutil.NoSuchProcess:
            continue
        except psutil.Error as exc:
            left.append(f"pid={pid} ({type(exc).__name__})")
    for proc in psutil.process_iter(["name", "cmdline"]):
        try:
            name = (proc.info.get("name") or "").lower()
            if name not in POSTGRES_NAMES:
                continue
            args = proc.info.get("cmdline") or []
        except psutil.Error:
            continue
        if any(form in _norm(arg) for arg in args for form in forms):
            tag = f"pid={proc.pid}"
            if not any(item.startswith(tag) for item in left):
                left.append(f"{tag} (cmdline)")
    return left


def _wait_no_leftover(tracked: set[tuple[int, float]], forms: frozenset[str]) -> list[str]:
    deadline = time.monotonic() + LEFTOVER_WAIT_S
    while True:
        left = _leftover(tracked, forms)
        if not left or time.monotonic() >= deadline:
            return left
        time.sleep(POLL_S)


# ---------------------------------------------------------------------------
# Fixture mức module: một data dir bền, tối đa hai lần khởi chạy server
# ---------------------------------------------------------------------------


@dataclass
class PersistentLab:
    data_dir: Path
    targets: list[PersistentEmbeddedTarget] = field(default_factory=list)
    tracked: set[tuple[int, float]] = field(default_factory=set)
    starts: int = 0
    main: PersistentEmbeddedTarget | None = None
    counts_after_first_apply: dict[str, int] | None = None

    def new_target(self, **kwargs: Any) -> PersistentEmbeddedTarget:
        t = PersistentEmbeddedTarget(self.data_dir, **kwargs)
        self.targets.append(t)
        return t

    def track(self) -> None:
        self.tracked |= _track(self.data_dir)

    def ensure_running(self) -> PersistentEmbeddedTarget:
        """Target chính đang chạy (khởi chạy nếu cần, ví dụ khi test trước fail giữa chừng)."""
        if self.main is None:
            self.main = self.new_target()
        if not self.main.status().running or self.main.info is None:
            start_or_fail(self, self.main)
        return self.main


def start_or_fail(lab: PersistentLab, target: PersistentEmbeddedTarget) -> Any:
    """``target.start()``; lỗi khởi chạy thành ``pytest.fail`` kèm nguyên nhân (không skip)."""
    was_running = target.status().running
    try:
        status = target.start()
    except DwhTargetError as exc:
        tail = "\n".join(exc.log_tail[-20:])
        pytest.fail(
            f"Embedded_PG bền không khởi chạy được: cause={exc.cause} detail={exc.detail}"
            + (f"\n--- postgres log (cuối) ---\n{tail}" if tail else ""),
            pytrace=False,
        )
    if not was_running:
        lab.starts += 1
    lab.track()
    return status


def _clear_libpq_env(mp: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.upper().startswith("PG"):
            mp.delenv(name, raising=False)


@pytest.fixture(scope="module")
def lab(tmp_path_factory: pytest.TempPathFactory) -> Iterator[PersistentLab]:
    data_dir = tmp_path_factory.mktemp("p3_dwh_target") / "dwh_pg"
    assert _norm(data_dir) != _norm(PERSISTENT_DWH_DIR)
    lab = PersistentLab(data_dir=data_dir)
    with pytest.MonkeyPatch.context() as mp:
        _clear_libpq_env(mp)
        try:
            yield lab
        finally:
            problems: list[str] = []
            # Mọi đối tượng đã tạo, rồi một đối tượng mới (đọc postmaster.pid) để chắc chắn dừng.
            for t in [*lab.targets, PersistentEmbeddedTarget(data_dir)]:
                try:
                    res = t.stop()
                except Exception as exc:  # noqa: BLE001
                    problems.append(f"stop raise {type(exc).__name__}: {exc}")
                    continue
                if not res.stopped:
                    problems.append(f"stop không xác nhận: method={res.method} error={res.error}")
            left = _wait_no_leftover(lab.tracked, _dir_forms(data_dir))
            if left:
                problems.append(f"còn tiến trình postgres của data dir tạm: {left}")
            if (data_dir / "postmaster.pid").exists():
                problems.append("postmaster.pid còn tồn tại sau teardown")
            if lab.starts > 2:
                problems.append(f"khởi chạy server {lab.starts} lần (tối đa 2)")
            if problems:
                pytest.fail("Teardown DWH_Target bền: " + "; ".join(problems), pytrace=False)


# ---------------------------------------------------------------------------
# Tiện ích SQL (chỉ SELECT trên server tạm)
# ---------------------------------------------------------------------------


def _manifest_tables(conn: Any, reused: Any) -> list[str]:
    schemas = list(reused.load_manifest(MANIFEST_PATH).schemas)
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT table_schema || '.' || table_name FROM information_schema.tables "
            "WHERE table_type = 'BASE TABLE' AND table_schema = ANY(%s) ORDER BY 1",
            (schemas,),
        )
        tables = [r[0] for r in cur.fetchall()]
    finally:
        cur.close()
    conn.rollback()
    return tables


def _counts(conn: Any, reused: Any) -> dict[str, int]:
    tables = _manifest_tables(conn, reused)
    counts = reused.row_counts(conn, tables)
    conn.rollback()
    return counts


def _server_endpoint(conn: Any) -> tuple[str, int]:
    cur = conn.cursor()
    try:
        cur.execute("SELECT pg_catalog.host(pg_catalog.inet_server_addr()), pg_catalog.inet_server_port()")
        host, port = cur.fetchone()
    finally:
        cur.close()
    conn.rollback()
    return str(host), int(port)


# ---------------------------------------------------------------------------
# Vòng đời Embedded_PG bền (thứ tự trong file có chủ đích)
# ---------------------------------------------------------------------------


def test_first_start_applies_migrations_and_matches_manifest(lab: PersistentLab, reused: Any) -> None:
    assert not lab.data_dir.exists()
    lab.main = lab.new_target()
    assert lab.main.status().state == "STOPPED"

    status = start_or_fail(lab, lab.main)
    assert status.running and status.kind == "EMBEDDED"
    assert status.reused is False
    assert status.major == PG_MAJOR, status.server_version
    assert (lab.data_dir / "PG_VERSION").is_file()
    marker = json.loads((lab.data_dir / MARKER_NAME).read_text(encoding="utf-8"))
    assert marker["tool"] == MARKER_TOOL
    assert lab.tracked, "không theo dõi được tiến trình postmaster"

    # Chỉ loopback (Req 3.2): server info đã được start kiểm tra; xác nhận lại địa chỉ quan sát được.
    check = reused.check_server_info(lab.main.info, PG_MAJOR)
    assert check.ok, check.problems

    conn = lab.main.connect()
    try:
        host, _port = _server_endpoint(conn)
        assert ipaddress.ip_address(host).is_loopback
        result = apply_migrations(conn, MIGRATIONS_DIR)
        assert result.ok
        assert [f.name for f in result.files] == sorted(p.name for p in MIGRATIONS_DIR.glob("*.sql"))
        assert verify_schema(conn, MANIFEST_PATH) == []
        counts = _counts(conn, reused)
    finally:
        conn.close()
    assert counts, "không có bảng nào của Schema_Manifest"
    assert counts["dwh.dim_date"] > 1 and counts["dwh.dim_time"] > 1, counts
    lab.counts_after_first_apply = counts

    st = lab.main.status()
    assert st.state == "RUNNING"
    assert st.major == PG_MAJOR and str(st.server_version).split(".")[0] == str(PG_MAJOR)


def test_status_and_second_start_reuse_running_server(lab: PersistentLab) -> None:
    main = lab.ensure_running()
    pid_before = _postmaster_pid(lab.data_dir)
    starts_before = lab.starts

    # Đối tượng mới chưa start: status đọc postmaster.pid, không khởi chạy server (Req 17.4).
    observer = lab.new_target()
    st = observer.status()
    assert st.state == "RUNNING"
    assert st.major == PG_MAJOR, st.server_version

    # start lần hai trên data dir đang chạy: dùng lại server (Req 17.3).
    again = start_or_fail(lab, lab.new_target())
    assert again.running and again.reused is True
    assert again.major == PG_MAJOR
    assert _postmaster_pid(lab.data_dir) == pid_before
    assert lab.starts == starts_before

    # Gọi lại start trên đối tượng đã start: kiểm tra lại và báo reused.
    assert start_or_fail(lab, main).reused is True
    assert _postmaster_pid(lab.data_dir) == pid_before


def test_stop_keeps_data_and_restart_reuses_data(lab: PersistentLab, reused: Any) -> None:
    main = lab.ensure_running()
    expected = lab.counts_after_first_apply
    if expected is None:
        pytest.fail("thiếu số dòng sau lần áp dụng đầu (test khởi chạy lần đầu đã fail)", pytrace=False)

    res = main.stop()
    assert res.stopped and res.method == "PG_CTL", res
    assert not (lab.data_dir / "postmaster.pid").exists()
    assert _wait_no_leftover(lab.tracked, _dir_forms(lab.data_dir)) == []
    # stop không xóa data dir (Req 3.3)
    assert (lab.data_dir / "PG_VERSION").is_file()
    assert (lab.data_dir / MARKER_NAME).is_file()
    assert (lab.data_dir / "base").is_dir()
    assert main.status().state == "STOPPED"
    assert main.stop().method == "NOT_RUNNING"
    with pytest.raises(DwhTargetError) as not_started:
        main.connect()
    assert not_started.value.cause == "NOT_STARTED"

    # Khởi chạy lại: không initdb lại, dữ liệu còn nguyên.
    status = start_or_fail(lab, main)
    assert status.running and status.reused is False
    assert status.major == PG_MAJOR
    conn = main.connect()
    try:
        assert _counts(conn, reused) == expected
        assert verify_schema(conn, MANIFEST_PATH) == []
        # Áp dụng Migration_Set lần hai: idempotent (Req 3.5).
        second = apply_migrations(conn, MIGRATIONS_DIR)
        assert second.ok
        assert verify_schema(conn, MANIFEST_PATH) == []
        assert _counts(conn, reused) == expected
    finally:
        conn.close()
    assert lab.starts <= 2


def test_make_target_rejects_embedded_same_endpoint(lab: PersistentLab) -> None:
    main = lab.ensure_running()
    conn = main.connect()
    try:
        _host, port = _server_endpoint(conn)
    finally:
        conn.close()

    # CCP_DB giả trỏ đúng host:port của Embedded_PG (dạng tên "localhost" để kiểm tra chuẩn hóa).
    fake_ccp = SimpleNamespace(ccp=SimpleNamespace(host="localhost", port=port))
    target = make_target(fake_ccp, None, data_dir=lab.data_dir)
    lab.targets.append(target)  # teardown dừng server qua mọi đối tượng
    assert isinstance(target, PersistentEmbeddedTarget)
    with pytest.raises(TargetRejected) as exc:
        target.start()
    assert exc.value.reason == "SAME_AS_SOURCE"

    # Cổng khác: không bị từ chối, dùng lại server đang chạy.
    other = make_target((LOOPBACK, port + 1 if port < 65535 else port - 1), None, data_dir=lab.data_dir)
    lab.targets.append(other)
    st = start_or_fail(lab, other)
    assert st.reused is True and st.major == PG_MAJOR


# ---------------------------------------------------------------------------
# Không cần server
# ---------------------------------------------------------------------------


def _no_connect(**kwargs: Any) -> Any:
    raise AssertionError("không được mở kết nối khi đích trùng CCP_DB")


@pytest.mark.parametrize("ccp_form", ["tuple", "app_config", "db_target"])
def test_make_target_rejects_external_same_endpoint(ccp_form: str) -> None:
    port = 40000 + int.from_bytes(os.urandom(2), "big") % 20000
    if ccp_form == "tuple":
        ccp: Any = ("localhost", port)
    elif ccp_form == "app_config":
        ccp = SimpleNamespace(ccp=SimpleNamespace(host="localhost", port=port))
    else:
        ccp = SimpleNamespace(host="localhost", port=port)
    dwh = DwhDbConfig(host=LOOPBACK, port=port, dbname="dwh", user="etl", password="p" + os.urandom(4).hex())
    with pytest.raises(TargetRejected) as exc:
        make_target(ccp, dwh, connect=_no_connect)
    assert exc.value.reason == "SAME_AS_SOURCE"
    assert dwh.password not in str(exc.value)

    ok = make_target(ccp, DwhDbConfig(host=LOOPBACK, port=port + 1, dbname="dwh", user="etl", password="x"),
                     connect=_no_connect)
    assert isinstance(ok, ExternalTarget)


def _refusing_factory(calls: list[Any]) -> Any:
    def factory(pgdata: Any, cleanup_mode: Any = "stop") -> Any:
        calls.append(pgdata)
        raise AssertionError("không được khởi chạy postgres trên data dir bị từ chối")

    return factory


def _write_marker(d: Path, tool: str = MARKER_TOOL) -> None:
    (d / MARKER_NAME).write_text(json.dumps({"tool": tool}) + "\n", encoding="utf-8")


@pytest.mark.parametrize(
    ("case", "cause"),
    [
        ("foreign_files", "DATA_DIR_NOT_ETL"),
        ("foreign_marker_tool", "DATA_DIR_NOT_ETL"),
        ("marker_without_pg_version", "DATA_DIR_NOT_ETL"),
        ("pg_version_other_major", "MAJOR_VERSION"),
        ("not_a_directory", "DATA_DIR_NOT_DIRECTORY"),
    ],
)
def test_refuses_foreign_data_dir(tmp_path: Path, case: str, cause: str) -> None:
    d = tmp_path / "foreign_pg"
    if case == "not_a_directory":
        d.write_text("x", encoding="utf-8")
    else:
        d.mkdir()
        (d / "keep.txt").write_text("dữ liệu của người khác\n", encoding="utf-8")
        if case == "foreign_marker_tool":
            _write_marker(d, tool="other_tool")
            (d / "PG_VERSION").write_text(f"{PG_MAJOR}\n", encoding="ascii")
        elif case == "marker_without_pg_version":
            _write_marker(d)
        elif case == "pg_version_other_major":
            _write_marker(d)
            (d / "PG_VERSION").write_text(f"{PG_MAJOR - 1}\n", encoding="ascii")
    before = sorted(p.name for p in d.iterdir()) if d.is_dir() else None

    calls: list[Any] = []
    target = PersistentEmbeddedTarget(d, server_factory=_refusing_factory(calls))
    with pytest.raises(DwhTargetError) as exc:
        target.start()
    assert exc.value.cause == cause, exc.value
    assert calls == []
    if before is not None:
        assert sorted(p.name for p in d.iterdir()) == before
        assert not (d / "postmaster.pid").exists()
    assert target.stop().stopped


def _make_dir_link(link: Path, target: Path) -> bool:
    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        pass
    if os.name == "nt":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True, check=False, timeout=30,
        )
        return proc.returncode == 0 and link.exists()
    return False


def test_refuses_linked_data_dir(tmp_path: Path) -> None:
    real = tmp_path / "real_dir"
    real.mkdir()
    link = tmp_path / "linked_pg"
    if not _make_dir_link(link, real):
        pytest.skip("không tạo được symlink/junction trong môi trường này")
    calls: list[Any] = []
    target = PersistentEmbeddedTarget(link, server_factory=_refusing_factory(calls))
    with pytest.raises(DwhTargetError) as exc:
        target.start()
    assert exc.value.cause == "DATA_DIR_IS_LINK"
    assert calls == []
    assert list(real.iterdir()) == []
