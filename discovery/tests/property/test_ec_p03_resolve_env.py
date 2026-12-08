"""Property test cho ``resolve_env`` và ``label_of`` (dwh-env-config, Property 3).

**Validates: Requirements 2.4, 2.5, 2.6, 2.8**

Property 3: với mọi EnvironmentMap hợp lệ và mọi tên nhánh, ``resolve_env`` trả
``environment`` của exact Branch_Rule khi tên khớp chính xác; nếu không có exact rule nhưng
khớp một hay nhiều prefix rule thì trả ``environment`` của rule có prefix dài nhất; không khớp
rule nào → ``ENV_BRANCH_UNMAPPED``; khi có kết quả, ``label_of(env)`` bằng env viết hoa và thuộc
{``DEV``, ``STG``, ``UAT``}.

Mô hình tham chiếu được viết lại độc lập ở đây (không gọi ``BranchRule.prefix``) để test cũng
kiểm tra cách module tách tiền tố. Generator được định nghĩa cục bộ.
"""

from __future__ import annotations

import pytest
from hypothesis import event, given, settings
from hypothesis import strategies as st

from dwh_discovery import environment as envmod

SPEC_ENVS = ("dev", "stg", "uat")
SPEC_LABELS = frozenset({"DEV", "STG", "UAT"})

# Ký tự tên nhánh: không khoảng trắng, không ký tự điều khiển, không ``*``.
_SEGMENT = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyz0123456789-_.", min_size=1, max_size=6
)
# Tên nhiều đoạn ngăn bởi ``/`` (ví dụ ``feature/x/y``).
_NAME = st.lists(_SEGMENT, min_size=1, max_size=3).map("/".join)


def expected_env(branch: str, rules: list[tuple[str, str]]) -> str | None:
    """Mô hình tham chiếu theo Req 2.4–2.6; ``None`` = không khớp."""
    for pattern, env in rules:
        if not pattern.endswith("/*") and pattern == branch:
            return env
    best: tuple[int, str] | None = None
    for pattern, env in rules:
        if not pattern.endswith("/*"):
            continue
        base = pattern[: -len("/*")]
        head = base + "/"
        if branch.startswith(head) and len(branch) > len(head):
            if best is None or len(base) > best[0]:
                best = (len(base), env)
    return None if best is None else best[1]


@st.composite
def valid_maps(draw) -> tuple[envmod.EnvironmentMap, list[tuple[str, str]]]:
    """EnvironmentMap hợp lệ: dựng document rồi qua ``validate_map``.

    Đúng một exact rule cho ``stg`` và ``uat``; thêm exact rule ``dev`` và prefix rule (luôn
    ``dev``), gồm prefix lồng nhau để có nhiều prefix cùng khớp.
    """
    pool = draw(st.lists(_NAME, min_size=2, max_size=8, unique=True))
    stg_name, uat_name, *rest = pool
    rules: list[tuple[str, str]] = [(stg_name, "stg"), (uat_name, "uat")]
    for name in rest:
        kind = draw(st.sampled_from(("exact_dev", "prefix", "prefix_nested")))
        if kind == "exact_dev":
            rules.append((name, "dev"))
        elif kind == "prefix":
            rules.append((name + "/*", "dev"))
        else:
            sub = draw(_SEGMENT)
            rules.append((name + "/*", "dev"))
            rules.append((f"{name}/{sub}/*", "dev"))
    # Trùng pattern sau khi thêm prefix lồng nhau → bỏ bản sau.
    seen: set[str] = set()
    unique_rules = []
    for pattern, env in rules:
        if pattern not in seen:
            seen.add(pattern)
            unique_rules.append((pattern, env))
    rules = draw(st.permutations(unique_rules))
    doc = {
        "format": "dwh-environments",
        "version": 1,
        "branches": [{"pattern": p, "environment": e} for p, e in rules],
        "environments": {e: {"lookback_days": 7} for e in SPEC_ENVS},
    }
    return envmod.validate_map(doc), list(rules)


def branches_for(rules: list[tuple[str, str]]) -> st.SearchStrategy[str]:
    """Nhánh gần các rule: khớp chính xác, tiền tố + đuôi, tiền tố trơn, hoặc tên ngẫu nhiên."""
    exact = [p for p, _ in rules if not p.endswith("/*")]
    bases = [p[:-2] for p, _ in rules if p.endswith("/*")]
    options = [_NAME]
    if exact:
        options.append(st.sampled_from(exact))
    if bases:
        base = st.sampled_from(bases)
        options.append(st.tuples(base, _NAME).map(lambda t: f"{t[0]}/{t[1]}"))
        options.append(base)  # ``feature`` không khớp ``feature/*``
        options.append(base.map(lambda b: b + "/"))  # ``feature/`` không có gì sau
    return st.one_of(options)


def _check(branch: str, m: envmod.EnvironmentMap, rules: list[tuple[str, str]]) -> None:
    want = expected_env(branch, rules)
    if want is None:
        event("unmapped")
        with pytest.raises(envmod.ResolveError) as info:
            envmod.resolve_env(branch, m)
        assert info.value.code == envmod.ENV_BRANCH_UNMAPPED
        assert info.value.detail == f"branch={branch}"
        return
    event(f"mapped:{want}")
    got = envmod.resolve_env(branch, m)
    assert got == want
    label = envmod.label_of(got)
    assert label == got.upper()
    assert label in SPEC_LABELS


@settings(max_examples=200, deadline=None)
@given(data=st.data())
def test_resolve_env_matches_model_on_valid_maps(data) -> None:
    m, rules = data.draw(valid_maps())
    branch = data.draw(branches_for(rules))
    _check(branch, m, rules)


@st.composite
def relaxed_maps(draw) -> tuple[envmod.EnvironmentMap, list[tuple[str, str]]]:
    """Map dựng trực tiếp (không qua validate_map) để prefix rule mang env khác nhau.

    Chỉ dùng để phân biệt rule nào thắng: exact vs prefix, và prefix dài nhất giữa các prefix
    lồng nhau (map hợp lệ chỉ cho prefix ``dev`` nên không phân biệt được bằng kết quả).
    """
    root = draw(_SEGMENT)
    mid = draw(_SEGMENT)
    leaf = draw(_SEGMENT)
    envs = draw(st.lists(st.sampled_from(SPEC_ENVS), min_size=3, max_size=3))
    rules = [
        (f"{root}/*", envs[0]),
        (f"{root}/{mid}/*", envs[1]),
        (f"{root}/{mid}/{leaf}", envs[2]),  # exact nằm trong vùng của cả hai prefix
    ]
    rules = draw(st.permutations(rules))
    m = envmod.EnvironmentMap(
        branches=tuple(envmod.BranchRule(p, e) for p, e in rules),
        lookback_days={e: 7 for e in SPEC_ENVS},
    )
    return m, list(rules)


@settings(max_examples=200, deadline=None)
@given(data=st.data())
def test_resolve_env_exact_then_longest_prefix(data) -> None:
    m, rules = data.draw(relaxed_maps())
    bases = [p[:-2] for p, _ in rules if p.endswith("/*")]
    exact = [p for p, _ in rules if not p.endswith("/*")]
    branch = data.draw(
        st.one_of(
            st.sampled_from(exact),
            st.tuples(st.sampled_from(bases), _NAME).map(lambda t: f"{t[0]}/{t[1]}"),
            st.sampled_from(bases),
            st.sampled_from(bases).map(lambda b: b + "/"),
            _NAME,
        )
    )
    _check(branch, m, rules)


@settings(max_examples=100, deadline=None)
@given(name=st.text(max_size=8))
def test_label_of_rejects_unknown_env(name: str) -> None:
    if name in SPEC_ENVS:
        assert envmod.label_of(name) == name.upper()
        return
    with pytest.raises(envmod.ResolveError) as info:
        envmod.label_of(name)
    expected = envmod.ENV_PROD_UNSUPPORTED if name == "prod" else envmod.ENV_NAME_INVALID
    assert info.value.code == expected


def test_label_of_prod_and_default_map() -> None:
    with pytest.raises(envmod.ResolveError) as info:
        envmod.label_of("prod")
    assert info.value.code == envmod.ENV_PROD_UNSUPPORTED
    # Map mặc định theo Req 1.2.
    doc = {
        "format": "dwh-environments",
        "version": 1,
        "branches": [
            {"pattern": "dev", "environment": "dev"},
            {"pattern": "stg", "environment": "stg"},
            {"pattern": "uat", "environment": "uat"},
            {"pattern": "feature/*", "environment": "dev"},
        ],
        "environments": {e: {"lookback_days": 7} for e in SPEC_ENVS},
    }
    m = envmod.validate_map(doc)
    assert envmod.resolve_env("feature/dashboard-etl-update-capture", m) == "dev"
    assert envmod.resolve_env("stg", m) == "stg"
    for bad in ("main", "feature", "feature/", "stg/x", "Feature/x"):
        with pytest.raises(envmod.ResolveError) as info:
            envmod.resolve_env(bad, m)
        assert info.value.code == envmod.ENV_BRANCH_UNMAPPED
