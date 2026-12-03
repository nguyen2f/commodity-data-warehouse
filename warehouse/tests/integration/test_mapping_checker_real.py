"""Mapping_Checker trên dữ liệu thật: Source_Mapping_File + Phase1_Snapshot + catalog Embedded_PG.

Requirements: 2.1, 2.2, 2.3, 2.4, 2.5, 2.6, 2.7, 2.8, 2.9.

Đầu vào thật (chỉ đọc): ``warehouse/local/source_mapping.json``, ``discovery/output/ccp_snapshot.json``,
``discovery/output/confirmed_meanings.json``. Embedded_PG mới nằm dưới thư mục tạm của pytest (không
phải ``warehouse/local/``); áp dụng Migration_Set ``001``–``009`` rồi đọc catalog. Mapping_Checker
(``validate_offline`` + ``check_against_catalog``) phải không có finding; cột ``character varying`` được
nới rộng hơn nguồn (``009``, PA-UC-14) không là ``TYPE_MISMATCH``.

File đầu vào thiếu hoặc đọc không được thì test fail với thông báo nêu đường dẫn (không skip).
Thông báo lỗi chỉ gồm mã finding và ``<bảng dwh>.<cột dwh>``; không in giá trị, tên cột nguồn hay
nội dung file đầu vào (``detail`` của finding có thể nêu cột nguồn nên không được in).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from dwh_warehouse.catalog import read_catalog
from dwh_warehouse.mapping import (
    MappingFinding,
    MappingFormatError,
    SnapshotFormatError,
    SourceMapping,
    SourceSnapshot,
    load_mapping,
    load_snapshot,
    run_mapping_checker,
)
from dwh_warehouse.migrations import load_migration_set
from dwh_warehouse.models import CatalogSnapshot
from dwh_warehouse.paths import (
    CONFIRMED_MEANINGS_PATH,
    MIGRATIONS_DIR,
    REPO_ROOT,
    SNAPSHOT_PATH,
    SOURCE_MAPPING_PATH,
)
from tests.integration._embedded_support import embedded_session

INPUTS = (SOURCE_MAPPING_PATH, SNAPSHOT_PATH, CONFIRMED_MEANINGS_PATH)


def _rel(path: Path) -> str:
    try:
        return Path(path).resolve().relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return Path(path).as_posix()


def require_inputs(paths: tuple[Path, ...]) -> None:
    """Fail (không skip) và nêu đường dẫn của mọi file đầu vào không tồn tại."""
    missing = [_rel(p) for p in paths if not Path(p).is_file()]
    if missing:
        pytest.fail(f"thiếu file đầu vào của Mapping_Checker: {', '.join(missing)}", pytrace=False)


def _load_meanings(path: Path) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        pytest.fail(f"không đọc được {_rel(path)} ({type(exc).__name__})", pytrace=False)


def _load_inputs() -> tuple[SourceMapping, SourceSnapshot, Any]:
    require_inputs(INPUTS)
    try:
        mapping = load_mapping(SOURCE_MAPPING_PATH)
    except MappingFormatError as exc:
        # json_path chỉ gồm khóa và chỉ số (vd. $.columns[3].source), không chứa giá trị.
        pytest.fail(f"{_rel(SOURCE_MAPPING_PATH)} sai định dạng tại {exc.json_path}", pytrace=False)
    try:
        snapshot = load_snapshot(SNAPSHOT_PATH)
    except SnapshotFormatError:
        # json_path của snapshot có thể chứa tên bảng nguồn nên không in.
        pytest.fail(f"{_rel(SNAPSHOT_PATH)} thiếu phần Mapping_Checker cần", pytrace=False)
    return mapping, snapshot, _load_meanings(CONFIRMED_MEANINGS_PATH)


def _keys(findings: list[MappingFinding]) -> list[str]:
    """Chỉ mã và ``<bảng dwh>.<cột dwh>`` (bỏ ``detail``)."""
    return [f"{f.code} {f.dwh_table}.{f.dwh_column if f.dwh_column is not None else '*'}" for f in findings]


@pytest.fixture(scope="module")
def real_catalog(tmp_path_factory: pytest.TempPathFactory) -> CatalogSnapshot:
    mset = load_migration_set(MIGRATIONS_DIR)
    assert mset.ok, "Migration_Set không hợp lệ"
    with embedded_session(tmp_path_factory.mktemp("pg_mapping_real")) as s:
        result = s.runner.apply(mset)
        assert result.ok, [(f.name, f.status, f.pgcode) for f in result.files]
        assert [f.status for f in result.files] == ["APPLIED"] * 9, [(f.name, f.status) for f in result.files]
        catalog = read_catalog(s.conn)
        s.conn.rollback()
    return catalog


def test_require_inputs_fails_naming_missing_path(tmp_path: Path) -> None:
    missing = tmp_path / "khong_co" / "source_mapping.json"
    with pytest.raises(pytest.fail.Exception) as info:
        require_inputs((missing,))
    assert missing.as_posix() in str(info.value)


@pytest.mark.embedded_pg
def test_mapping_checker_real_inputs_have_no_findings(real_catalog: CatalogSnapshot) -> None:
    mapping, snapshot, meanings = _load_inputs()

    dwh_columns = {(t.name, c.name) for t in real_catalog.tables.values() if t.schema == "dwh"
                   for c in t.columns}
    assert dwh_columns, "catalog Embedded_PG không có cột nào trong schema dwh"

    findings = run_mapping_checker(mapping, real_catalog, snapshot, meanings)
    assert _keys(findings) == []
