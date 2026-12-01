"""Vòng đời Embedded_PG thật: start → kiểm tra phiên bản/loopback → stop → xóa run dir (task 6.8).

Khởi chạy pgserver trong thư mục tạm của pytest; kiểm tra ``server_version_num // 10000 == 16``,
``listen_addresses`` và hba chỉ loopback, ``stop`` xác nhận dừng, run dir bị xóa và không còn tiến
trình ``postgres`` nào của run. Embedded_PG không khởi chạy được thì test fail kèm nguyên nhân.

**Validates: Requirements 17.1, 17.2, 17.3, 17.4, 17.8, 17.9**
"""

from __future__ import annotations

import pytest

from dwh_warehouse.embedded_pg import (
    MARKER_NAME,
    EmbeddedPgManager,
    check_server_info,
    is_loopback_address,
    new_run_id,
)
from dwh_warehouse.runner import MigrationRunner, TargetRejected, is_loopback_literal
from tests.integration._embedded_run import clear_libpq_env, embedded_run, start_or_fail

pytestmark = pytest.mark.embedded_pg


def test_embedded_pg_lifecycle(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    clear_libpq_env(monkeypatch)
    pg_root = tmp_path_factory.mktemp("t68_lifecycle") / "pg"

    with embedded_run(pg_root) as run:
        mgr, target = run.manager, run.target

        # Run dir mới, trực tiếp dưới pg_root, có file đánh dấu và data dir đã initdb.
        assert mgr.run_dir.parent == pg_root
        assert (mgr.run_dir / MARKER_NAME).is_file()
        assert (mgr.data_dir / "PG_VERSION").is_file()
        assert is_loopback_literal(target.host)
        assert run.tracked, "không theo dõi được tiến trình postmaster của run"

        runner = MigrationRunner(target, mgr)
        try:
            conn = runner.connect()
            info = mgr.server_info(conn)
        finally:
            runner.close()

        assert info.server_version_num // 10000 == 16, info.server_version
        assert info.server_version.split(".")[0] == "16"
        assert info.listen_addresses, "listen_addresses rỗng"
        assert all(is_loopback_address(a) for a in info.listen_addresses), info.listen_addresses
        assert info.hba_addresses, "không có dòng hba loại host*"
        assert all(is_loopback_address(a) for a in info.hba_addresses), info.hba_addresses
        check = check_server_info(info)
        assert check.ok, check.problems

        stop = mgr.stop()
        assert stop.stopped and stop.method == "PG_CTL", stop
        assert not (mgr.data_dir / "postmaster.pid").exists()
        assert mgr.stop().method == "NOT_RUNNING"
        assert mgr.token is None
        with pytest.raises(TargetRejected):
            MigrationRunner(target, mgr).connect()

        assert run.leftover() == []

        deleted = mgr.delete()
        assert deleted.deleted, deleted
        assert not mgr.run_dir.exists()

    assert not mgr.run_dir.exists()


def test_start_failure_fails_with_cause_not_skip(tmp_path_factory: pytest.TempPathFactory) -> None:
    def broken_factory(pgdata, cleanup_mode="stop"):
        raise RuntimeError("boom")

    pg_root = tmp_path_factory.mktemp("t68_startfail") / "pg"
    mgr = EmbeddedPgManager(pg_root, new_run_id(), server_factory=broken_factory)
    try:
        with pytest.raises(pytest.fail.Exception, match=r"cause=START_FAILED detail=RuntimeError"):
            start_or_fail(mgr)
    finally:
        assert mgr.stop().stopped
        if mgr.run_dir.exists():
            assert mgr.delete().deleted
    assert not mgr.run_dir.exists()
