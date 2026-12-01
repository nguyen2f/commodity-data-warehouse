"""Property 2 (dwh-cleanup-start-fix): ``evict_stale_server`` chỉ bỏ Stale_Server_Entry của đúng data dir.

**Validates: Requirements 6.3, 6.9**
"""

# Feature: dwh-cleanup-start-fix, Property 2: evict_stale_server chỉ bỏ Stale_Server_Entry của đúng data dir

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_analytics.local_dwh import evict_stale_server

_ABSENT = object()  # đánh dấu "không có thuộc tính"


class _Info:
    """``PostmasterInfo`` giả; ``status`` có thể vắng mặt."""

    def __init__(self, status: Any) -> None:
        if status is not _ABSENT:
            self.status = status


class _Server:
    """Handle pgserver giả; ``_postmaster_info`` có thể vắng mặt, ``None`` hoặc ``_Info``."""

    def __init__(self, info: Any) -> None:
        if info is not _ABSENT:
            self._postmaster_info = info

    def _cleanup(self) -> None:  # chưa từng đăng ký atexit; unregister là no-op
        pass


# Mô tả entry: ("no_info",) | ("none",) | ("info", status) với status có thể _ABSENT.
_STATUSES = st.one_of(
    st.sampled_from(["ready", "starting", "stopping", "READY", "ready ", ""]),
    st.text(max_size=8),
    st.just(_ABSENT),
)
_ENTRY_SPECS = st.one_of(
    st.just(("no_info",)),
    st.just(("none",)),
    st.tuples(st.just("info"), _STATUSES),
)


def _make_server(spec: tuple) -> _Server:
    if spec[0] == "no_info":
        return _Server(_ABSENT)
    if spec[0] == "none":
        return _Server(None)
    return _Server(_Info(spec[1]))


def _model_is_stale(spec: tuple) -> bool:
    """Mô hình tham chiếu: stale khi ``_postmaster_info is None`` hoặc có ``status`` khác ``ready``;
    thiếu ``_postmaster_info`` hoặc thiếu ``status`` → giữ."""
    if spec[0] == "none":
        return True
    if spec[0] == "info":
        return spec[1] is not _ABSENT and spec[1] != "ready"
    return False


@pytest.fixture(scope="module")
def dirs(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    base = tmp_path_factory.mktemp("cl_p02")
    target = base / "dwh_pg"
    other = base / "dwh_pg_other"
    child = target / "sub"
    for p in (target, other, child, base / "x"):
        p.mkdir(parents=True, exist_ok=True)
    return {"base": base, "target": target, "other": other, "child": child}


def _target_keys(d: dict[str, Path]) -> list[Any]:
    """Các khóa khác nhau trong dict nhưng tương đương data dir sau ``resolve()``."""
    t, b = d["target"], d["base"]
    return [
        t,
        str(t),
        t / ".",
        str(t / "."),
        b / "x" / ".." / t.name,
        str(b / "x" / ".." / t.name),
        d["child"] / "..",
    ]


def _other_keys(d: dict[str, Path]) -> list[Any]:
    return [d["other"], str(d["other"]), d["child"], d["base"], str(d["base"] / "missing_dir")]


_DATA_DIR_FORMS = st.sampled_from(["path", "str", "dot"])


def _data_dir(d: dict[str, Path], form: str) -> Any:
    t = d["target"]
    return {"path": t, "str": str(t), "dot": t / "."}[form]


@settings(max_examples=100, deadline=None)
@given(
    target_choice=st.lists(st.tuples(st.integers(0, 6), _ENTRY_SPECS), max_size=7),
    other_choice=st.lists(st.tuples(st.integers(0, 4), _ENTRY_SPECS), max_size=5),
    form=_DATA_DIR_FORMS,
)
def test_evict_only_stale_entries_of_data_dir(dirs, target_choice, other_choice, form) -> None:
    tkeys, okeys = _target_keys(dirs), _other_keys(dirs)
    specs: dict[Any, tuple[tuple, bool]] = {}  # key -> (spec, cùng data dir?)
    for idx, spec in target_choice:
        specs[tkeys[idx]] = (spec, True)
    for idx, spec in other_choice:
        specs[okeys[idx]] = (spec, False)

    instances = {k: _make_server(spec) for k, (spec, _) in specs.items()}
    before = dict(instances)

    class _Cls:
        _instances = instances

    evicted = evict_stale_server(_Cls, _data_dir(dirs, form))

    expected_removed = {k for k, (spec, same) in specs.items() if same and _model_is_stale(spec)}
    assert evicted == len(expected_removed)
    assert _Cls._instances is instances
    assert set(instances) == set(before) - expected_removed
    for k, server in instances.items():
        assert server is before[k]  # giữ nguyên đúng đối tượng


@settings(max_examples=100, deadline=None)
@given(
    entries=st.lists(st.tuples(st.integers(0, 6), _ENTRY_SPECS), max_size=4),
    shape=st.sampled_from(["no_attr", "none", "list", "tuple", "cls_none"]),
)
def test_missing_or_odd_cache_is_ignored(dirs, entries, shape) -> None:
    tkeys = _target_keys(dirs)
    items = [(tkeys[i], _make_server(s)) for i, s in entries]
    snapshot = list(items)

    if shape == "cls_none":
        assert evict_stale_server(None, dirs["target"]) == 0
        return

    class _Cls:
        pass

    if shape == "none":
        _Cls._instances = None
    elif shape == "list":
        _Cls._instances = items
    elif shape == "tuple":
        _Cls._instances = tuple(items)

    assert evict_stale_server(_Cls, dirs["target"]) == 0
    if shape == "list":
        assert items == snapshot
