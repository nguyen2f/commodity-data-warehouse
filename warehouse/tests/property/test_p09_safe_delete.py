"""Property 9: Chỉ xóa thư mục có file đánh dấu hợp lệ.

**Validates: Requirements 17.10**

Sinh cây thư mục tạm trong ``tmp_path`` với đường dẫn ứng viên ngẫu nhiên: nằm trực tiếp dưới
``pg_root``, lồng sâu hơn, ngoài ``pg_root``, có ``..`` (resolve vào trong hoặc ra ngoài),
chính ``pg_root``; tên khớp và không khớp ``run-*``; ứng viên là thư mục, file thường, không tồn
tại, symlink hoặc junction (trỏ tới một run dir hợp lệ, trong hoặc ngoài ``pg_root``); file đánh
dấu thiếu, là thư mục, là symlink, JSON hỏng, không phải UTF-8, không phải object, ``tool`` sai
hoặc thiếu, ``run_id`` khác/thiếu/không phải chuỗi; ``data/`` thiếu, là thư mục, file, symlink
hoặc junction. Kiểm tra:

- ``safe_to_delete`` cho phép khi và chỉ khi mô hình tham chiếu (viết độc lập ở dưới) không thấy
  khiếm khuyết nào; khi từ chối, mã lý do là một trong các khiếm khuyết thực sự có;
- ``safe_to_delete`` không thay đổi gì trên đĩa;
- ``cleanup_all`` chỉ xóa đúng các ``pg_root/run-*`` hợp lệ, phần còn lại của cây không đổi;
- ``EmbeddedPgManager.delete`` (sau ``start`` bằng server giả, ``stop``, rồi làm hỏng run dir)
  chỉ xóa run dir khi hợp lệ và ``stop`` đã xác nhận; khi từ chối, cây thư mục không đổi.

Symlink/junction chỉ được sinh khi tạo được trên máy (symlink trên Windows cần Developer Mode hoặc
quyền admin); không tạo được thì các trường hợp đó bị bỏ qua. Không khởi chạy server thật.
"""

# Feature: dwh-phase2-star-schema, Property 9: Chỉ xóa thư mục có file đánh dấu hợp lệ

from __future__ import annotations

import itertools
import json
import os
import shutil
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from dwh_warehouse.embedded_pg import (
    MARKER_NAME,
    MARKER_TOOL,
    EmbeddedPgManager,
    new_run_id,
    safe_to_delete,
)
from tests.conftest import FakeServerFactory

_COUNTER = itertools.count()
_SETTINGS = settings(
    max_examples=500,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)

_LINK_KINDS = ("symlink", "junction")
_STAMP_CHARS = "0123456789TZ"
_HEX_CHARS = "0123456789abcdef"

_KNOWN_REASONS = {
    "IS_LINK",
    "NOT_DIRECT_CHILD",
    "BAD_NAME",
    "NOT_DIRECTORY",
    "DATA_IS_LINK",
    "MARKER_MISSING",
    "MARKER_NOT_REGULAR_FILE",
    "MARKER_TOO_LARGE",
    "MARKER_INVALID_JSON",
    "MARKER_WRONG_TOOL",
    "RUN_ID_MISMATCH",
}
_MARKER_REASON = {
    "missing": "MARKER_MISSING",
    "dir": "MARKER_NOT_REGULAR_FILE",
    "file_symlink": "MARKER_NOT_REGULAR_FILE",
    "invalid_json": "MARKER_INVALID_JSON",
    "invalid_utf8": "MARKER_INVALID_JSON",
    "non_object": "MARKER_INVALID_JSON",
    "wrong_tool": "MARKER_WRONG_TOOL",
    "no_tool": "MARKER_WRONG_TOOL",
}


# ---------------------------------------------------------------------------
# Khả năng tạo link trên máy (thăm dò một lần, trong thư mục tạm của pytest)
# ---------------------------------------------------------------------------


def _make_junction(target: Path, link: Path) -> None:
    if os.name != "nt":
        raise OSError("junction chỉ có trên Windows")
    import _winapi  # noqa: PLC0415 - chỉ có trên Windows

    _winapi.CreateJunction(str(target), str(link))


def _make_dir_link(kind: str, target: Path, link: Path) -> None:
    if kind == "symlink":
        os.symlink(target, link, target_is_directory=True)
    elif kind == "junction":
        _make_junction(target, link)
    else:  # pragma: no cover - lỗi của test
        raise ValueError(kind)


@dataclass(frozen=True)
class LinkSupport:
    dir_kinds: tuple[str, ...]  # "symlink" và/hoặc "junction" tới thư mục
    file_symlink: bool


@pytest.fixture(scope="module")
def link_support(tmp_path_factory: pytest.TempPathFactory) -> LinkSupport:
    probe = tmp_path_factory.mktemp("p09-link-probe")
    target = probe / "target"
    target.mkdir()
    target_file = probe / "target.txt"
    target_file.write_text("x", encoding="utf-8")
    kinds: list[str] = []
    for kind in _LINK_KINDS:
        try:
            _make_dir_link(kind, target, probe / f"link-{kind}")
        except (OSError, NotImplementedError, AttributeError, ImportError):
            continue
        kinds.append(kind)
    try:
        os.symlink(target_file, probe / "link-file.txt")
        file_symlink = True
    except (OSError, NotImplementedError, AttributeError):
        file_symlink = False
    return LinkSupport(dir_kinds=tuple(kinds), file_symlink=file_symlink)


# ---------------------------------------------------------------------------
# Strategy
# ---------------------------------------------------------------------------

_RUN_ID_FROM_CLOCK = st.builds(
    lambda seconds, token: new_run_id(
        datetime(2020, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=seconds), lambda _n: token
    ),
    st.integers(min_value=0, max_value=20 * 365 * 86400),
    st.text(alphabet=_HEX_CHARS, min_size=8, max_size=8),
)
_RUN_ID_FREE = st.builds(
    lambda stamp, token: f"{stamp}-{token}",
    st.text(alphabet=_STAMP_CHARS, min_size=1, max_size=16),
    st.text(alphabet=_HEX_CHARS, min_size=8, max_size=8),
)
RUN_IDS = st.one_of(_RUN_ID_FROM_CLOCK, _RUN_ID_FREE)

# Tên ngẫu nhiên an toàn trên Windows: không có '.', khoảng trắng cuối hay tên thiết bị (CON, NUL...).
_RANDOM_NAME = st.text(alphabet="abcxyz019-_", min_size=1, max_size=12).map(lambda s: "d-" + s)

_NAME_MUTATIONS = (
    lambda rid: "RUN-" + rid,
    lambda rid: "Run-" + rid,
    lambda rid: rid,
    lambda rid: "run_" + rid,
    lambda rid: "xrun-" + rid,
    lambda rid: "run-" + rid + "-x",
    lambda rid: "run-" + rid + "0",
    lambda rid: "run-" + rid[:-1],
    lambda rid: "run-" + rid.rsplit("-", 1)[0] + "-" + rid.rsplit("-", 1)[1].upper(),
    lambda rid: "run-" + rid.rsplit("-", 1)[0].lower() + "-" + rid.rsplit("-", 1)[1],
    lambda rid: "run--" + rid.rsplit("-", 1)[1],
    lambda rid: "run-" + rid[:-1] + "g",
    lambda rid: "run-" + rid.rsplit("-", 1)[0] + "x-" + rid.rsplit("-", 1)[1],
    lambda rid: "run-" + rid.replace("-", ""),
)

_WRONG_TOOLS = st.sampled_from(
    ["DWH_WAREHOUSE", "dwh_warehouse ", " dwh_warehouse", "dwh-warehouse", "pgserver", "", None, 1, ["dwh_warehouse"]]
)
_INVALID_JSON = st.sampled_from(
    ["", "{", '{"tool": "dwh_warehouse"', "tool=dwh_warehouse", "{'tool': 'dwh_warehouse'}", '{"tool": dwh_warehouse}']
)
_NON_OBJECT = st.sampled_from(['["dwh_warehouse"]', '"dwh_warehouse"', "42", "null", "true"])

_LOCATIONS = ("direct", "dotdot_in", "nested", "outside", "dotdot_out", "root_itself")
_IN_ROOT = ("direct", "dotdot_in")


@dataclass(frozen=True)
class MarkerSpec:
    kind: str  # ok | missing | dir | file_symlink | invalid_json | invalid_utf8 | non_object | wrong_tool | no_tool
    payload: Any = None  # giá trị tool sai hoặc văn bản JSON hỏng / không phải object
    run_id_choice: str = "own"  # own | other | absent | non_string
    indent: int | None = None


@dataclass(frozen=True)
class Scenario:
    location: str
    name: str
    run_id: str
    other_id: str
    kind: str  # dir | file | missing | symlink | junction
    link_target: str  # outside | inside (chỉ dùng khi kind là link)
    marker: MarkerSpec
    data: str  # absent | dir | file | symlink | junction
    expected: str | None  # None | own | other


def _draw_marker(data: st.DataObject, support: LinkSupport) -> MarkerSpec:
    kinds = ["ok", "ok", "ok", "missing", "dir", "invalid_json", "invalid_utf8", "non_object", "wrong_tool", "no_tool"]
    if support.file_symlink:
        kinds.append("file_symlink")
    kind = data.draw(st.sampled_from(kinds), label="marker")
    payload: Any = None
    if kind == "wrong_tool":
        payload = data.draw(_WRONG_TOOLS, label="tool")
    elif kind == "invalid_json":
        payload = data.draw(_INVALID_JSON, label="json")
    elif kind == "non_object":
        payload = data.draw(_NON_OBJECT, label="json")
    choice = data.draw(st.sampled_from(["own", "own", "other", "absent", "non_string"]), label="marker_run_id")
    indent = data.draw(st.sampled_from([None, 2]), label="indent")
    return MarkerSpec(kind=kind, payload=payload, run_id_choice=choice, indent=indent)


def _draw_other_id(data: st.DataObject, run_id: str) -> str:
    return data.draw(RUN_IDS.filter(lambda r: r.lower() != run_id.lower()), label="other_id")


def _draw_scenario(data: st.DataObject, support: LinkSupport) -> Scenario:
    run_id = data.draw(RUN_IDS, label="run_id")
    other_id = _draw_other_id(data, run_id)
    location = data.draw(st.sampled_from(_LOCATIONS + _IN_ROOT), label="location")
    if data.draw(st.integers(min_value=0, max_value=2), label="name_kind") == 0:
        name = data.draw(
            st.one_of(st.sampled_from(_NAME_MUTATIONS).map(lambda f: f(run_id)), _RANDOM_NAME), label="name"
        )
    else:
        name = f"run-{run_id}"
    kind = data.draw(st.sampled_from(("dir", "dir", "dir", "file", "missing") + support.dir_kinds), label="kind")
    link_target = data.draw(st.sampled_from(["outside", "inside"]), label="link_target")
    marker = _draw_marker(data, support)
    data_kind = data.draw(st.sampled_from(("absent", "dir", "dir", "file") + support.dir_kinds), label="data")
    expected = data.draw(st.sampled_from([None, "own", "own", "other"]), label="expected")
    return Scenario(location, name, run_id, other_id, kind, link_target, marker, data_kind, expected)


# ---------------------------------------------------------------------------
# Dựng cây thư mục
# ---------------------------------------------------------------------------


def _marker_run_id(spec: MarkerSpec, run_id: str, other_id: str) -> Any:
    return {"own": run_id, "other": other_id, "non_string": 12345}.get(spec.run_id_choice)


def _marker_bytes(spec: MarkerSpec, run_id: str, other_id: str) -> bytes:
    if spec.kind in ("invalid_json", "non_object"):
        return str(spec.payload).encode("utf-8")
    if spec.kind == "invalid_utf8":
        return b'{"tool": "dwh_warehouse", "run_id": "\xff\xfe"}'
    content: dict[str, Any] = {"tool": MARKER_TOOL, "created_at": "2026-01-01T00:00:00+00:00"}
    if spec.kind == "wrong_tool":
        content["tool"] = spec.payload
    elif spec.kind == "no_tool":
        del content["tool"]
    if spec.run_id_choice != "absent":
        content["run_id"] = _marker_run_id(spec, run_id, other_id)
    return (json.dumps(content, ensure_ascii=False, indent=spec.indent) + "\n").encode("utf-8")


_VALID_MARKER = MarkerSpec(kind="ok")


def _write_marker(run_dir: Path, spec: MarkerSpec, run_id: str, other_id: str, aux: Path) -> None:
    marker = run_dir / MARKER_NAME
    if spec.kind == "missing":
        return
    if spec.kind == "dir":
        marker.mkdir()
        (marker / "inner.json").write_bytes(_marker_bytes(_VALID_MARKER, run_id, other_id))
        return
    if spec.kind == "file_symlink":
        real = aux / "marker-target.json"
        real.write_bytes(_marker_bytes(_VALID_MARKER, run_id, other_id))
        os.symlink(real, marker)
        return
    marker.write_bytes(_marker_bytes(spec, run_id, other_id))


def _write_data(run_dir: Path, kind: str, aux: Path) -> None:
    data = run_dir / "data"
    if kind == "absent":
        return
    if kind == "dir":
        data.mkdir()
        (data / "PG_VERSION").write_text("16\n", encoding="utf-8")
        return
    if kind == "file":
        data.write_text("không phải thư mục\n", encoding="utf-8")
        return
    target = aux / "data-target"
    target.mkdir()
    (target / "PG_VERSION").write_text("16\n", encoding="utf-8")
    _make_dir_link(kind, target, data)


def _make_valid_run_dir(path: Path, run_id: str, other_id: str) -> None:
    """Run dir hợp lệ đầy đủ (dùng làm đích của link)."""
    path.mkdir()
    (path / MARKER_NAME).write_bytes(_marker_bytes(_VALID_MARKER, run_id, other_id))
    (path / "data").mkdir()
    (path / "data" / "PG_VERSION").write_text("16\n", encoding="utf-8")


@dataclass(frozen=True)
class Tree:
    base: Path
    pg_root: Path
    candidate: Path
    inside_target: str | None  # tên run dir hợp lệ được tạo trong pg_root làm đích link


def _build(base: Path, sc: Scenario) -> Tree:
    pg_root = base / "pg_root"
    outside = base / "outside"
    sub = pg_root / "sub"
    sub.mkdir(parents=True)
    outside.mkdir()

    if sc.location == "root_itself":
        return Tree(base, pg_root, pg_root, None)
    parent, candidate = {
        "direct": (pg_root, pg_root / sc.name),
        "dotdot_in": (pg_root, sub / ".." / sc.name),
        "nested": (sub, sub / sc.name),
        "outside": (outside, outside / sc.name),
        "dotdot_out": (outside, pg_root / ".." / "outside" / sc.name),
    }[sc.location]
    entry = parent / sc.name
    inside_target: str | None = None

    if sc.kind == "dir":
        entry.mkdir()
        _write_marker(entry, sc.marker, sc.run_id, sc.other_id, outside)
        _write_data(entry, sc.data, outside)
    elif sc.kind == "file":
        entry.write_bytes(_marker_bytes(_VALID_MARKER, sc.run_id, sc.other_id))
    elif sc.kind in _LINK_KINDS:
        # Đích của link là run dir hợp lệ (marker đúng run_id): chỉ riêng việc là link phải bị từ chối.
        if sc.link_target == "inside":
            inside_target = f"run-{sc.other_id}"
            target = pg_root / inside_target
        else:
            target = outside / "lt-real"
        _make_valid_run_dir(target, sc.run_id, sc.other_id)
        _make_dir_link(sc.kind, target, entry)
    return Tree(base, pg_root, candidate, inside_target)


# ---------------------------------------------------------------------------
# Mô hình tham chiếu (độc lập với embedded_pg)
# ---------------------------------------------------------------------------


def _name_ok(name: str) -> bool:
    if not name.startswith("run-"):
        return False
    stamp, sep, token = name[len("run-"):].rpartition("-")
    return (
        sep == "-"
        and stamp != ""
        and all(c in _STAMP_CHARS for c in stamp)
        and len(token) == 8
        and all(c in _HEX_CHARS for c in token)
    )


def _defects(sc: Scenario, expected_run_id: str | None) -> set[str]:
    """Tập khiếm khuyết của ứng viên; rỗng ⇔ được phép xóa."""
    if sc.location == "root_itself":
        return {"NOT_DIRECT_CHILD", "BAD_NAME"}
    found: set[str] = set()
    if sc.location not in _IN_ROOT:
        found.add("NOT_DIRECT_CHILD")
    if not _name_ok(sc.name):
        found.add("BAD_NAME")
    if sc.kind in _LINK_KINDS:
        found.add("IS_LINK")
    elif sc.kind in ("file", "missing"):
        found.add("NOT_DIRECTORY")
    else:
        if sc.data in _LINK_KINDS:
            found.add("DATA_IS_LINK")
        if sc.marker.kind != "ok":
            found.add(_MARKER_REASON[sc.marker.kind])
        elif expected_run_id is not None and _marker_run_id(sc.marker, sc.run_id, sc.other_id) != expected_run_id:
            found.add("RUN_ID_MISMATCH")
    return found


def _expected_run_id(sc: Scenario) -> str | None:
    return {"own": sc.run_id, "other": sc.other_id}.get(sc.expected)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Ảnh chụp cây thư mục (không đi theo link)
# ---------------------------------------------------------------------------


def _is_link(path: Path) -> bool:
    return os.path.islink(path) or path.is_junction()


def _snapshot(root: Path) -> dict[str, tuple[Any, ...]]:
    out: dict[str, tuple[Any, ...]] = {}

    def walk(directory: Path, rel: str) -> None:
        for name in sorted(os.listdir(directory)):
            path = directory / name
            key = f"{rel}/{name}" if rel else name
            if _is_link(path):
                try:
                    out[key] = ("link", os.readlink(path))
                except OSError:
                    out[key] = ("link", None)
            elif path.is_dir():
                out[key] = ("dir",)
                walk(path, key)
            else:
                out[key] = ("file", path.read_bytes())

    walk(root, "")
    return out


def _without(snapshot: dict[str, tuple[Any, ...]], removed: set[str]) -> dict[str, tuple[Any, ...]]:
    return {
        key: value
        for key, value in snapshot.items()
        if not any(key == r or key.startswith(r + "/") for r in removed)
    }


# ---------------------------------------------------------------------------
# Phụ thuộc giả cho EmbeddedPgManager (không có tiến trình thật nào)
# ---------------------------------------------------------------------------


class _NoProcesses:
    def state(self, pid: int) -> str:
        return "NONE"

    def terminate(self, pid: int) -> None:  # pragma: no cover - không được gọi
        raise AssertionError("không được terminate tiến trình nào")

    def kill(self, pid: int) -> None:  # pragma: no cover - không được gọi
        raise AssertionError("không được kill tiến trình nào")


def _forbidden_pg_ctl_stop(pgdata: Path) -> None:  # pragma: no cover - không được gọi
    raise AssertionError("không được gọi pg_ctl stop")


def _forbidden_server_factory(*args: Any, **kwargs: Any) -> Any:  # pragma: no cover - không được gọi
    raise AssertionError("cleanup_all không được khởi chạy server")


def _new_base(tmp_path: Path, prefix: str) -> Path:
    base = tmp_path / f"{prefix}-{next(_COUNTER)}"
    base.mkdir()
    return base


# ---------------------------------------------------------------------------
# Property: safe_to_delete + cleanup_all
# ---------------------------------------------------------------------------


@_SETTINGS
@given(data=st.data())
def test_safe_to_delete_matches_reference_model(
    tmp_path: Path, link_support: LinkSupport, data: st.DataObject
) -> None:
    sc = _draw_scenario(data, link_support)
    tree = _build(_new_base(tmp_path, "p09a"), sc)
    expected_run_id = _expected_run_id(sc)
    defects = _defects(sc, expected_run_id)
    before = _snapshot(tree.base)

    decision = safe_to_delete(tree.candidate, tree.pg_root, expected_run_id)

    assert decision.allowed == (not defects), (decision, defects)
    if decision.allowed:
        assert decision.reason == "OK"
        assert decision.target is not None
        assert os.path.normcase(decision.target) == os.path.normcase(tree.pg_root.resolve() / sc.name)
    else:
        assert decision.reason in _KNOWN_REASONS
        assert decision.reason in defects, (decision.reason, defects)
    # Thuần: không thay đổi gì trên đĩa.
    assert _snapshot(tree.base) == before

    # cleanup_all: chỉ xóa pg_root/run-* hợp lệ (không chỉ định run_id), phần còn lại giữ nguyên.
    removed: set[str] = set()
    candidate_entry: str | None = None
    if sc.location in _IN_ROOT and sc.kind != "missing":
        candidate_entry = sc.name
        if not _defects(sc, None):
            removed.add(f"pg_root/{sc.name}")
    if tree.inside_target is not None:
        removed.add(f"pg_root/{tree.inside_target}")
    manager = EmbeddedPgManager(
        tree.pg_root,
        "20260101T000000-00000000",
        server_factory=_forbidden_server_factory,
        processes=_NoProcesses(),
        pg_ctl_stop=_forbidden_pg_ctl_stop,
    )
    results = manager.cleanup_all()

    assert _snapshot(tree.base) == _without(before, removed)
    by_name = {Path(r.path).name: r for r in results}
    if candidate_entry is not None and candidate_entry.startswith("run-"):
        result = by_name[candidate_entry]
        assert result.deleted == (f"pg_root/{candidate_entry}" in removed), result
        if not result.deleted:
            assert result.reason in _KNOWN_REASONS
    for result in results:
        if not result.deleted:
            assert result.reason is not None


# ---------------------------------------------------------------------------
# Property: EmbeddedPgManager.delete sau khi run dir bị làm hỏng
# ---------------------------------------------------------------------------


@_SETTINGS
@given(data=st.data())
def test_manager_delete_only_valid_stopped_run_dir(
    tmp_path: Path, link_support: LinkSupport, data: st.DataObject
) -> None:
    run_id = data.draw(RUN_IDS, label="run_id")
    other_id = _draw_other_id(data, run_id)
    stop_first = data.draw(st.integers(min_value=0, max_value=4), label="stop") != 0
    run_dir_kind = data.draw(
        st.sampled_from(("keep", "keep", "keep", "missing", "file") + link_support.dir_kinds), label="run_dir"
    )
    marker = _draw_marker(data, link_support)
    data_kind = data.draw(
        st.sampled_from(("keep", "keep", "absent", "file") + link_support.dir_kinds), label="data"
    )

    base = _new_base(tmp_path, "p09b")
    pg_root = base / "pg_root"
    outside = base / "outside"
    outside.mkdir()
    manager = EmbeddedPgManager(
        pg_root,
        run_id,
        server_factory=FakeServerFactory(),
        processes=_NoProcesses(),
        pg_ctl_stop=_forbidden_pg_ctl_stop,
    )
    manager.start()
    if stop_first:
        assert manager.stop().stopped

    run_dir = manager.run_dir
    # Làm hỏng file đánh dấu (giữ nguyên file do start ghi khi hợp lệ và đúng run_id).
    if marker.kind != "ok" or marker.run_id_choice != "own":
        (run_dir / MARKER_NAME).unlink()
        _write_marker(run_dir, marker, run_id, other_id, outside)
    # Làm hỏng data dir.
    if data_kind != "keep":
        shutil.rmtree(run_dir / "data")
        _write_data(run_dir, data_kind, outside)
    # Làm hỏng chính run dir.
    if run_dir_kind == "missing":
        shutil.rmtree(run_dir)
    elif run_dir_kind == "file":
        shutil.rmtree(run_dir)
        run_dir.write_bytes(_marker_bytes(_VALID_MARKER, run_id, other_id))
    elif run_dir_kind in _LINK_KINDS:
        moved = outside / "moved"
        os.replace(run_dir, moved)
        _make_dir_link(run_dir_kind, moved, run_dir)

    before = _snapshot(base)
    result = manager.delete()

    marker_ok = marker.kind == "ok" and marker.run_id_choice == "own"
    allowed = stop_first and run_dir_kind == "keep" and data_kind not in _LINK_KINDS and marker_ok
    assert result.deleted == allowed, result
    if allowed:
        assert result.reason is None
        assert not os.path.lexists(run_dir)
        assert _snapshot(base) == _without(before, {f"pg_root/{run_dir.name}"})
    else:
        assert result.reason is not None
        if not stop_first:
            assert result.reason == "NOT_STOPPED"
        assert _snapshot(base) == before
