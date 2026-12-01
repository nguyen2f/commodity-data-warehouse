"""Property 7: Runner và manager không đọc cấu hình nguồn.

**Validates: Requirements 18.1, 18.3**

Mỗi ví dụ dựng một repo tạm (trong ``tmp_path``) có file cấu hình môi trường giả ở gốc chứa các
khóa nguồn với giá trị sinh lúc chạy, chuyển thư mục làm việc vào repo đó, thay ``os.environ``
bằng ``TrackingEnviron`` chứa khóa ngẫu nhiên gồm khóa nguồn (tiền tố ``CCP_DB_``/``EXCHANGE_DB_``,
nhiều kiểu hoa thường), khóa libpq (tiền tố ``PG`` nhiều kiểu hoa thường) và khóa khác, rồi chạy
``scrub_libpq_env``, ``EmbeddedPgManager.start`` (``FakeServerFactory``), ``MigrationRunner.connect``
+ ``apply`` (``FakeConnect``/``FakeConnection``), ``stop`` và ``delete``. Kiểm tra:

- không khóa nguồn nào bị đọc, kiểm tra bằng ``in``, ghi hay xóa; khóa nguồn và khóa khác giữ
  nguyên giá trị;
- không khóa ``PG*`` nào bị đọc giá trị (``scrub_libpq_env`` chỉ duyệt tên);
- file cấu hình môi trường giả không bị mở (theo dõi bằng audit hook ``open`` của CPython, bắt
  được ``open``/``io.open``/``os.open``/``pathlib``);
- môi trường không còn khóa bắt đầu bằng ``PG`` (không phân biệt hoa thường);
- ``connect`` được gọi đúng một lần, không có tham số vị trí, keyword chỉ gồm ``host``, ``port``,
  ``user``, ``dbname`` của ``EmbeddedTarget`` cùng ``connect_timeout`` và ``application_name``.

Không khởi chạy server thật, không kết nối database nào.
"""

# Feature: dwh-phase2-star-schema, Property 7: Runner và manager không đọc cấu hình nguồn

from __future__ import annotations

import hashlib
import itertools
import os
import secrets
import sys
from pathlib import Path
from typing import Any

import psycopg2
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from dwh_warehouse import embedded_pg as embedded_pg_module
from dwh_warehouse import runner as runner_module
from dwh_warehouse.embedded_pg import MARKER_NAME, EmbeddedPgManager, new_run_id
from dwh_warehouse.models import MigrationFile
from dwh_warehouse.runner import (
    APPLICATION_NAME,
    CONNECT_TIMEOUT_S,
    MigrationRunner,
    scrub_libpq_env,
)
from tests.conftest import (
    LOOPBACK_V4,
    FakeConnect,
    FakeConnection,
    FakeServerFactory,
    TrackingEnviron,
)

_COUNTER = itertools.count()
_SETTINGS = settings(
    max_examples=500,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)

# Tên file ghép lúc chạy.
_ENV_FILE_NAME = "." + "env"
_SOURCE_PREFIXES = ("CCP_DB_", "EXCHANGE_DB_")
_SOURCE_PREFIX_VARIANTS = ("CCP_DB_", "ccp_db_", "Ccp_Db_", "EXCHANGE_DB_", "exchange_db_", "Exchange_DB_")
_PG_PREFIX_VARIANTS = ("PG", "pg", "Pg", "pG")
_NAME_CHARS = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_"
_EXPECTED_CONNECT_KEYS = {"host", "port", "user", "dbname", "connect_timeout", "application_name"}


# ---------------------------------------------------------------------------
# Theo dõi việc mở file bằng audit hook (không gỡ được, nên chỉ ghi khi đang bật)
# ---------------------------------------------------------------------------


class _OpenWatch:
    def __init__(self) -> None:
        self.active = False
        self.opened: list[str] = []

    def hook(self, event: str, args: tuple[Any, ...]) -> None:
        if not self.active or event != "open" or not args:
            return
        try:
            path = args[0]
            if isinstance(path, int):
                return
            text = os.fsdecode(os.fspath(path))
        except Exception:  # noqa: BLE001 - audit hook không được làm hỏng lời gọi open
            return
        self.opened.append(text)


_WATCH = _OpenWatch()
sys.addaudithook(_WATCH.hook)


def _norm(path: str | Path) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def _is_source_key(key: str) -> bool:
    upper = key.upper()
    return upper.startswith(_SOURCE_PREFIXES)


def _is_pg_key(key: str) -> bool:
    return key.upper().startswith("PG")


# ---------------------------------------------------------------------------
# Strategies
# ---------------------------------------------------------------------------

_suffix = st.text(alphabet=_NAME_CHARS, min_size=0, max_size=12)
_value = st.text(max_size=30)

_source_key = st.builds(lambda p, s: p + s, st.sampled_from(_SOURCE_PREFIX_VARIANTS), _suffix)
_pg_key = st.builds(lambda p, s: p + s, st.sampled_from(_PG_PREFIX_VARIANTS), _suffix)
_other_key = st.text(alphabet=_NAME_CHARS, min_size=1, max_size=14).filter(
    lambda k: not _is_pg_key(k) and not _is_source_key(k)
)

_environment = st.tuples(
    st.dictionaries(_source_key, _value, min_size=1, max_size=6),
    st.dictionaries(_pg_key, _value, min_size=0, max_size=6),
    st.dictionaries(_other_key, _value, min_size=0, max_size=4),
)

_migration_sql = st.lists(st.text(max_size=40), min_size=0, max_size=4)


def _migration_files(repo: Path, sqls: list[str]) -> list[MigrationFile]:
    files = []
    for i, sql in enumerate(sqls, start=1):
        name = f"{i:03d}_step.sql"
        files.append(
            MigrationFile(
                number=i,
                name=name,
                path=repo / "warehouse" / "migrations" / name,
                sql=sql,
                sha256=hashlib.sha256(sql.encode("utf-8")).hexdigest(),
            )
        )
    return files


def _write_fake_env_file(repo: Path, source_keys: list[str]) -> Path:
    path = repo / _ENV_FILE_NAME
    lines = [f"{key.upper()}={secrets.token_hex(12)}" for key in source_keys]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Property
# ---------------------------------------------------------------------------


@_SETTINGS
@given(env=_environment, sqls=_migration_sql, explicit_environ=st.booleans(), pre_scrub=st.booleans())
def test_runner_and_manager_never_touch_source_config(
    tmp_path: Path,
    env: tuple[dict[str, str], dict[str, str], dict[str, str]],
    sqls: list[str],
    explicit_environ: bool,
    pre_scrub: bool,
) -> None:
    source_env, pg_env, other_env = env
    initial = {**other_env, **pg_env, **source_env}

    repo = tmp_path / f"repo-{next(_COUNTER)}"
    (repo / "warehouse" / "migrations").mkdir(parents=True)
    env_file = _write_fake_env_file(repo, sorted(source_env))
    env_file_norm = _norm(env_file)
    pg_root = repo / "warehouse" / "local" / "pg"
    files = _migration_files(repo, sqls)
    run_id = new_run_id()

    tracking = TrackingEnviron(initial)
    factory = FakeServerFactory()
    connect = FakeConnect(lambda: FakeConnection(results={"inet_server_addr": [(LOOPBACK_V4,)]}))

    with pytest.MonkeyPatch.context() as mp:
        mp.chdir(repo)
        # ``runner`` và ``embedded_pg`` dùng cùng module ``os``; ``os.getenv`` cũng đọc qua đây.
        assert runner_module.os is os and embedded_pg_module.os is os
        mp.setattr(os, "environ", tracking)
        _WATCH.opened = []
        _WATCH.active = True
        try:
            if pre_scrub:
                scrub_libpq_env()
            manager = EmbeddedPgManager(pg_root, run_id, server_factory=factory)
            target = manager.start()
            runner = MigrationRunner(
                target,
                manager,
                connect=connect,
                environ=tracking if explicit_environ else None,
                error_class=psycopg2.Error,
            )
            runner.connect()
            result = runner.apply(files)
            runner.close()
            stop = manager.stop()
            deleted = manager.delete()
        finally:
            _WATCH.active = False
    opened = list(_WATCH.opened)

    # Luồng giả chạy trọn vẹn.
    assert result.ok or not files
    assert [f.status for f in result.files] == ["APPLIED"] * len(files)
    assert stop.stopped and deleted.deleted

    # Không khóa nguồn nào bị đọc, kiểm tra, ghi hay xóa (so tiền tố không phân biệt hoa thường).
    assert not {k for k in tracking.accessed_keys() if _is_source_key(k)}
    # Giá trị khóa libpq không bị đọc: scrub chỉ duyệt tên rồi xóa.
    assert not {k for k in set(tracking.reads) | set(tracking.contains_checks) if _is_pg_key(k)}
    assert not {k for k in tracking.writes if _is_pg_key(k)}

    # Môi trường không còn khóa PG*; khóa nguồn và khóa khác giữ nguyên.
    after = tracking.snapshot()
    assert not [k for k in after if _is_pg_key(k)]
    assert after == {**other_env, **source_env}
    assert sorted(set(tracking.deletes)) == sorted(pg_env)

    # File cấu hình môi trường giả không bị mở (cũng không file nào cùng tên ở nơi khác).
    assert env_file.read_text(encoding="utf-8")  # file thực sự tồn tại và đọc được
    # Audit hook thực sự bắt được lệnh mở file: file đánh dấu do ``start`` ghi phải có mặt.
    marker_norm = _norm(manager.run_dir / MARKER_NAME)
    assert any(_norm(p) == marker_norm for p in opened)
    for path in opened:
        assert _norm(path) != env_file_norm
        assert os.path.basename(os.path.normcase(path)) != _ENV_FILE_NAME

    # ``connect`` chỉ nhận tham số tường minh của EmbeddedTarget.
    assert connect.call_count == 1
    args, kwargs = connect.calls[0]
    assert args == ()
    assert set(kwargs) == _EXPECTED_CONNECT_KEYS
    assert kwargs == {
        "host": target.host,
        "port": target.port,
        "user": target.user,
        "dbname": target.dbname,
        "connect_timeout": CONNECT_TIMEOUT_S,
        "application_name": APPLICATION_NAME,
    }
    server = factory.servers[0]
    assert (target.host, target.port, target.user) == (server.host, server.port, server.user)
    assert target.token not in kwargs.values()
