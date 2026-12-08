"""Unit test ETL_Tool cho dwh-env-config (task 5.3).

* Persistent_DWH_Dir có Env_Marker của môi trường khác → ``DwhTargetError`` trước khi khởi chạy
  postgres (data dir giả trong ``tmp_path``, ``server_factory`` giả không bao giờ được gọi).
* Env_Marker ghi mode ``"x"`` sau lần khởi chạy đầu và không ghi đè marker đã có.
* ``run`` thiếu ``--lookback-days`` dùng ``lookback_days`` của Active_Environment trong
  Environment_Map_File (repo tạm); cờ vẫn thắng.
* Env_File chỉ định lệch Env_Secret_File đã chọn, hoặc ``DWH_ENV_EXPECTED`` lệch → Env_Guard exit 3.

Không khởi chạy postgres, không chạm ``warehouse/local/dwh_pg``, không đọc Env_File thật.

**Validates: dwh-env-config Requirements 5.6, 8.1, 8.2**
"""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from etl_pipeline import __main__ as cli
from etl_pipeline import dwh_target
from etl_pipeline.dwh_target import ENV_MARKER_NAME, MARKER_NAME, DwhTargetError, PersistentEmbeddedTarget
from etl_pipeline.paths import environment as env_mod
from tests.unit.test_pipeline import _capture_harness, _fact_call

PG_VERSION_FILE = dwh_target.PG_VERSION_FILE


class _NoUriServer:
    """Server giả: ``get_uri`` dừng ``start`` ngay sau bước ghi marker (không kết nối)."""

    def get_uri(self) -> str:
        raise RuntimeError("fake server: stop after marker step")


class _Factory:
    """``server_factory`` giả; ghi lại lần gọi, mô phỏng initdb bằng ``PG_VERSION``."""

    def __init__(self, before_return: Any = None) -> None:
        self.calls: list[Path] = []
        self._before_return = before_return

    def __call__(self, data_dir: Path, **kwargs: Any) -> _NoUriServer:
        self.calls.append(Path(data_dir))
        Path(data_dir).mkdir(parents=True, exist_ok=True)
        (Path(data_dir) / PG_VERSION_FILE).write_text(f"{dwh_target.PG_MAJOR}\n", encoding="utf-8")
        if self._before_return is not None:
            self._before_return(Path(data_dir))
        return _NoUriServer()


def _snapshot(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def _etl_data_dir(root: Path, owner: str) -> Path:
    """Data dir giả của ETL_Tool (không phải cluster thật) có Env_Marker của ``owner``."""
    d = root / "dwh_pg"
    d.mkdir(parents=True)
    (d / MARKER_NAME).write_text('{"tool": "etl_pipeline"}\n', encoding="utf-8")
    (d / PG_VERSION_FILE).write_text(f"{dwh_target.PG_MAJOR}\n", encoding="utf-8")
    env_mod.write_marker(d, owner, "2025-01-01T00:00:00Z")
    return d


# ---------------------------------------------------------------------------
# Env_Marker của Persistent_DWH_Dir (Req 5.6)
# ---------------------------------------------------------------------------


def test_env_marker_name_matches_environment_module() -> None:
    assert ENV_MARKER_NAME == env_mod.MARKER_NAME == ".dwh_env.json"


@pytest.mark.parametrize(("owner", "active"), [("stg", "dev"), ("dev", "uat"), ("uat", "stg")])
def test_marker_of_other_env_refuses_before_start(tmp_path: Path, owner: str, active: str) -> None:
    d = _etl_data_dir(tmp_path, owner)
    before = _snapshot(tmp_path)
    factory = _Factory()
    target = PersistentEmbeddedTarget(d, environment=active, server_factory=factory)
    with pytest.raises(DwhTargetError) as info:
        target.start()
    assert info.value.cause == env_mod.ENV_MARKER_MISMATCH
    assert factory.calls == []  # postgres không được khởi chạy
    assert _snapshot(tmp_path) == before  # không tạo/ghi/xóa file, .dwh_etl_persistent giữ nguyên


def test_check_env_marker_invalid_and_missing(tmp_path: Path) -> None:
    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / ENV_MARKER_NAME).write_text("{not json", encoding="utf-8")
    with pytest.raises(DwhTargetError) as info:
        PersistentEmbeddedTarget(bad, environment="dev")._check_env_marker()
    assert info.value.cause == env_mod.ENV_MARKER_INVALID

    # Data dir có dữ liệu, chưa có marker: stg từ chối, dev (Legacy_Layout) nhận nuôi.
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    (legacy / PG_VERSION_FILE).write_text("16\n", encoding="utf-8")
    with pytest.raises(DwhTargetError) as info:
        PersistentEmbeddedTarget(legacy, environment="stg")._check_env_marker()
    assert info.value.cause == env_mod.ENV_MARKER_MISSING
    adopt = PersistentEmbeddedTarget(legacy, environment="dev")
    adopt._check_env_marker()
    assert adopt._env_marker_pending is True
    assert not (legacy / ENV_MARKER_NAME).exists()  # kiểm tra chỉ đọc


def test_check_env_marker_unresolved_environment_refuses(tmp_path: Path) -> None:
    with pytest.raises(DwhTargetError) as info:
        PersistentEmbeddedTarget(tmp_path / "none", environment=None)._check_env_marker()
    assert str(info.value.cause).startswith("ENV_")
    assert not (tmp_path / "none").exists()


def test_same_env_marker_passes(tmp_path: Path) -> None:
    d = _etl_data_dir(tmp_path, "stg")
    target = PersistentEmbeddedTarget(d, environment="stg")
    target._check_env_marker()
    assert target._env_marker_pending is False


def test_first_start_writes_env_marker_next_to_etl_marker(tmp_path: Path) -> None:
    d = tmp_path / "dwh_pg"
    factory = _Factory()
    target = PersistentEmbeddedTarget(d, environment="stg", server_factory=factory)
    with pytest.raises(RuntimeError):
        target.start()
    assert factory.calls == [d]
    assert (d / MARKER_NAME).is_file()
    assert env_mod.parse_marker((d / ENV_MARKER_NAME).read_bytes()) == "stg"


def test_env_marker_write_does_not_overwrite(tmp_path: Path) -> None:
    # Một marker xuất hiện giữa lúc kiểm và lúc ghi (mode "x"): giữ nguyên, không lỗi.
    d = tmp_path / "dwh_pg"
    existing = env_mod.build_marker("uat", "2020-01-01T00:00:00Z").encode("utf-8")

    def race(data_dir: Path) -> None:
        (data_dir / ENV_MARKER_NAME).write_bytes(existing)

    target = PersistentEmbeddedTarget(d, environment="stg", server_factory=_Factory(race))
    with pytest.raises(RuntimeError):
        target.start()
    assert (d / ENV_MARKER_NAME).read_bytes() == existing

    # Gọi trực tiếp: pending nhưng marker đã có → không ghi đè.
    again = PersistentEmbeddedTarget(d, environment="stg")
    again._env_marker_pending = True
    again._write_env_marker()
    assert (d / ENV_MARKER_NAME).read_bytes() == existing
    assert again._env_marker_pending is False


# ---------------------------------------------------------------------------
# lookback_days từ Environment_Map_File (Req 8.1, 8.2)
# ---------------------------------------------------------------------------


def _set_map_lookback(repo: Path, env: str, days: Any) -> None:
    path = repo / "config" / "environments.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["environments"][env]["lookback_days"] = days
    path.write_text(json.dumps(doc), encoding="utf-8")
    env_mod.clear_cache()


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["run"], date(2025, 12, 30)),  # map dev = 2 (FakeClock 2026-01-01)
        (["run", "--lookback-days", "5"], date(2025, 12, 27)),  # cờ thắng map
    ],
)
def test_cli_run_uses_map_lookback_when_flag_missing(
    tmp_path: Path, argv: list[str], expected: date
) -> None:
    h = _capture_harness(tmp_path)
    _set_map_lookback(tmp_path, "dev", 2)
    out: list[str] = []
    code = cli.main(argv, deps=h.deps, out=out.append)
    assert code == cli.EXIT_OK, out
    assert _fact_call(h).lookback == expected


def test_cli_run_out_of_range_map_lookback_refused_before_connection(tmp_path: Path) -> None:
    # Giá trị ngoài [0, 90] làm Environment_Map_File không hợp lệ: Env_Guard từ chối trước (exit 3).
    h = _capture_harness(tmp_path)
    _set_map_lookback(tmp_path, "dev", 91)
    out: list[str] = []
    code = cli.main(["run"], deps=h.deps, out=out.append)
    assert code == cli.EXIT_GUARD, out
    assert len(out) == 1 and out[0].startswith(f"ENV_REFUSED {env_mod.ENV_MAP_INVALID}")
    assert h.factory_calls == 0 and h.target.connections == [] and h.reader_calls == 0


# ---------------------------------------------------------------------------
# Env_File / DWH_ENV_EXPECTED lệch → Env_Guard (exit 3)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("command", [["run"], ["dwh-start"], ["dwh-status"], ["hygiene"]])
def test_env_file_override_mismatch_refused(tmp_path: Path, command: list[str]) -> None:
    h = _capture_harness(tmp_path)
    h.deps.env_path = tmp_path / ".env.stg"  # nhánh dev chọn .env (Legacy), không phải .env.stg
    out: list[str] = []
    code = cli.main(command, deps=h.deps, out=out.append)
    assert code == cli.EXIT_GUARD == 3
    assert len(out) == 1 and out[0].startswith(f"ENV_REFUSED {env_mod.ENV_FILE_OVERRIDE_MISMATCH}")
    assert h.factory_calls == 0 and h.reader_calls == 0
    assert not h.local_dir.exists()


def test_expected_env_mismatch_refused(tmp_path: Path) -> None:
    h = _capture_harness(tmp_path)
    h.deps.environ = {env_mod.EXPECTED_ENV_VAR: "stg"}
    env_mod.clear_cache()
    out: list[str] = []
    code = cli.main(["run"], deps=h.deps, out=out.append)
    assert code == cli.EXIT_GUARD
    assert len(out) == 1 and out[0].startswith(f"ENV_REFUSED {env_mod.ENV_EXPECTED_MISMATCH}")
    assert h.factory_calls == 0 and h.reader_calls == 0
    assert not h.local_dir.exists()


def test_guard_passes_prints_environment_line_first(tmp_path: Path) -> None:
    h = _capture_harness(tmp_path)
    out: list[str] = []
    code = cli.main(["run"], deps=h.deps, out=out.append)
    assert code == cli.EXIT_OK, out
    assert str(out[0]).startswith("ENVIRONMENT ") and "(branch dev)" in str(out[0])
