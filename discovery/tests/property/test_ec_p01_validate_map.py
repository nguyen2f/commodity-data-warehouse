"""Property test cho ``validate_map`` (Environment_Map_File).

# Feature: dwh-env-config, Property 1: Validate Environment_Map_File đúng quy tắc
**Validates: Requirements 1.3, 1.4, 1.5, 1.6**

- Document sinh ngẫu nhiên (thiếu/thừa khóa, ``lookback_days`` trong/ngoài 0..90 gồm bool,
  ``pattern`` trùng/duy nhất/sai dạng, ``/*`` map tới mọi env, số exact rule của ``stg``/``uat``
  bằng 0, 1 hay nhiều, có/không ``prod``) được so với một oracle viết độc lập từ Req 1.1–1.6:
  ``validate_map`` chấp nhận khi và chỉ khi oracle chấp nhận.
- Khi từ chối: ``ENV_PROD_UNSUPPORTED`` nếu có env ``prod``, ngược lại ``ENV_MAP_INVALID`` với
  ``detail`` dạng ``rule=<quy tắc> key=<khóa>`` và không chứa giá trị ``pattern`` nào.
- Khi chấp nhận: ``EnvironmentMap`` giữ đúng thứ tự Branch_Rule và ``lookback_days``.

Generator định nghĩa cục bộ trong file này. Mọi giá trị ``pattern`` sinh ra đều chứa ký tự
``Q`` (khóa lạ chỉ dùng chữ thường) để kiểm ``detail`` không lộ giá trị.
"""

from __future__ import annotations

import re
from typing import Any

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from dwh_discovery.environment import (
    ENV_MAP_INVALID,
    ENV_PROD_UNSUPPORTED,
    BranchRule,
    EnvironmentMap,
    MapError,
    validate_map,
)

_SETTINGS = settings(
    max_examples=300,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much],
)

_VALID_ENVS = ("dev", "stg", "uat")
_TOP_KEYS = ("format", "version", "branches", "environments")
_DETAIL_RE = re.compile(r"rule=[a-z_]+ key=\S+")
_TAG = "Q"

# --------------------------------------------------------------------------- oracle


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _pattern_ok(p: Any) -> bool:
    if not isinstance(p, str) or p == "" or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in p):
        return False
    if p.endswith("/*"):
        base = p[:-2]
        return base != "" and "*" not in base
    return "*" not in p


def _oracle(doc: Any) -> str | None:
    """Mã lỗi mong đợi theo Req 1.1–1.6; ``None`` khi document hợp lệ."""
    if isinstance(doc, dict):
        envs, branches = doc.get("environments"), doc.get("branches")
        if isinstance(envs, dict) and "prod" in envs:
            return ENV_PROD_UNSUPPORTED
        if isinstance(branches, list) and any(
            isinstance(r, dict) and r.get("environment") == "prod" for r in branches
        ):
            return ENV_PROD_UNSUPPORTED
    bad = ENV_MAP_INVALID
    if not isinstance(doc, dict) or set(doc) != set(_TOP_KEYS):
        return bad
    if doc["format"] != "dwh-environments" or not _is_int(doc["version"]) or doc["version"] != 1:
        return bad
    envs = doc["environments"]
    if not isinstance(envs, dict):
        return bad
    for name, conf in envs.items():
        if name not in _VALID_ENVS or not isinstance(conf, dict) or set(conf) != {"lookback_days"}:
            return bad
        days = conf["lookback_days"]
        if not _is_int(days) or not 0 <= days <= 90:
            return bad
    branches = doc["branches"]
    if not isinstance(branches, list):
        return bad
    patterns: list[str] = []
    exact_count = {"stg": 0, "uat": 0}
    for r in branches:
        if not isinstance(r, dict) or set(r) != {"pattern", "environment"}:
            return bad
        p, e = r["pattern"], r["environment"]
        if not _pattern_ok(p) or p in patterns:
            return bad
        patterns.append(p)
        if not isinstance(e, str) or e not in envs:
            return bad
        if p.endswith("/*"):
            if e != "dev":
                return bad
        elif e in exact_count:
            exact_count[e] += 1
    if any(n != 1 for n in exact_count.values()):
        return bad
    return None


# --------------------------------------------------------------------------- generator

_NAME_ALPHABET = st.sampled_from("abcz019-_./")
_tagged = st.builds(lambda a, b: a + _TAG + b, st.text(_NAME_ALPHABET, max_size=5), st.text(_NAME_ALPHABET, max_size=5))
# Pattern chính xác hợp lệ: không '*', không khoảng trắng.
_exact_pattern = _tagged.filter(lambda s: not s.endswith("/"))
_prefix_pattern = _tagged.filter(lambda s: s.strip("/") != "").map(lambda s: s.rstrip("/") + "/*")
_bad_pattern = st.sampled_from(
    ["", " ", "a Q", "Q\tb", "*", "/*", "Q*", "Q/**", "*Q/*", "Q*b", "Q\x00"]
)
_any_pattern = st.one_of(
    _exact_pattern, _exact_pattern, _prefix_pattern, _bad_pattern, st.sampled_from(["Qdev", "feature/Q/*"])
)
_rule_env = st.one_of(
    st.sampled_from(_VALID_ENVS),
    st.sampled_from(_VALID_ENVS),
    st.sampled_from(["prod", "qa", "DEV", ""]),
    st.sampled_from([None, 1, True]),
)
_lookback = st.one_of(
    st.integers(0, 90),
    st.integers(0, 90),
    st.integers(-20, 200),
    st.booleans(),
    st.sampled_from(["7", 7.0, None]),
)


@st.composite
def valid_docs(draw: st.DrawFn) -> dict[str, Any]:
    """Document hợp lệ: đúng một exact rule cho ``stg`` và ``uat``; ``/*`` chỉ tới ``dev``."""
    has_dev = draw(st.booleans())
    envs = ["stg", "uat"] + (["dev"] if has_dev else [])
    lookback = {e: draw(st.integers(0, 90)) for e in envs}
    n_dev_exact = draw(st.integers(0, 3)) if has_dev else 0
    exacts = draw(st.lists(_exact_pattern, min_size=2 + n_dev_exact, max_size=2 + n_dev_exact, unique=True))
    rules = [{"pattern": exacts[0], "environment": "stg"}, {"pattern": exacts[1], "environment": "uat"}]
    rules += [{"pattern": p, "environment": "dev"} for p in exacts[2:]]
    if has_dev:
        prefixes = draw(st.lists(_prefix_pattern, max_size=3, unique=True))
        rules += [{"pattern": p, "environment": "dev"} for p in prefixes]
    rules = draw(st.permutations(rules))
    env_items = draw(st.permutations(envs))
    return {
        "format": "dwh-environments",
        "version": 1,
        "branches": list(rules),
        "environments": {e: {"lookback_days": lookback[e]} for e in env_items},
    }


@st.composite
def noisy_rule(draw: st.DrawFn) -> Any:
    kind = draw(st.integers(0, 9))
    if kind == 0:
        return draw(st.sampled_from([None, "x", 3, ["pattern"]]))
    rule: dict[str, Any] = {"pattern": draw(_any_pattern), "environment": draw(_rule_env)}
    if kind == 1:
        del rule[draw(st.sampled_from(["pattern", "environment"]))]
    elif kind == 2:
        rule[draw(st.sampled_from(["extra", "name"]))] = 1
    return rule


@st.composite
def noisy_docs(draw: st.DrawFn) -> Any:
    """Document lệch: trộn đột biến cấu trúc với rule/env/lookback ngẫu nhiên."""
    if draw(st.integers(0, 29)) == 0:
        return draw(st.sampled_from([None, [], "map", 1]))
    env_names = draw(st.lists(st.sampled_from(_VALID_ENVS + ("prod", "qa")), max_size=4, unique=True))
    envs: Any = {}
    for name in env_names:
        conf: Any = {"lookback_days": draw(_lookback)}
        mut = draw(st.integers(0, 11))
        if mut == 0:
            conf = {}
        elif mut == 1:
            conf["extra"] = 1
        elif mut == 2:
            conf = draw(st.sampled_from([7, None, "x"]))
        envs[name] = conf
    rules = draw(st.lists(noisy_rule(), max_size=6))
    # Cho phép trùng pattern bằng cách nhân bản một rule.
    if rules and draw(st.booleans()):
        rules.append(dict(rules[0]) if isinstance(rules[0], dict) else rules[0])
    doc: dict[str, Any] = {
        "format": draw(st.sampled_from(["dwh-environments"] * 6 + ["dwh-env", ""])),
        "version": draw(st.sampled_from([1] * 6 + [2, 0, True, "1", 1.0])),
        "branches": rules,
        "environments": envs,
    }
    mut = draw(st.integers(0, 9))
    if mut == 0:
        del doc[draw(st.sampled_from(_TOP_KEYS))]
    elif mut == 1:
        doc[draw(st.sampled_from(["extra", "lookback_days", "secrets"]))] = 1
    elif mut == 2:
        doc["environments"] = draw(st.sampled_from([[], "dev", None]))
    elif mut == 3:
        doc["branches"] = draw(st.sampled_from([{}, "dev", None]))
    return doc


@st.composite
def mutated_valid_docs(draw: st.DrawFn) -> Any:
    """Document hợp lệ bị một đột biến nhỏ (gần biên quy tắc)."""
    doc = draw(valid_docs())
    rules, envs = doc["branches"], doc["environments"]
    mut = draw(st.integers(0, 9))
    if mut == 0:  # thêm exact rule thứ hai cho stg/uat
        rules.append({"pattern": "Q2nd" + draw(st.sampled_from(["s", "u"])), "environment": draw(st.sampled_from(["stg", "uat"]))})
    elif mut == 1:  # bỏ exact rule của stg/uat
        target = draw(st.sampled_from(["stg", "uat"]))
        doc["branches"] = [r for r in rules if not (r["environment"] == target and not r["pattern"].endswith("/*"))]
    elif mut == 2:  # prefix rule tới env bất kỳ
        envs.setdefault("dev", {"lookback_days": 7})
        rules.append({"pattern": "Qpfx/*", "environment": draw(st.sampled_from(_VALID_ENVS))})
    elif mut == 3:  # trùng pattern
        rules.append(dict(draw(st.sampled_from(rules))))
    elif mut == 4:  # lookback biên
        envs[draw(st.sampled_from(sorted(envs)))]["lookback_days"] = draw(
            st.sampled_from([-1, 0, 90, 91, True, False, 7.0])
        )
    elif mut == 5:  # rule trỏ env không khai báo
        envs.pop("dev", None)
        rules.append({"pattern": "Qdevonly", "environment": "dev"})
    elif mut == 6:  # prod ở environments hoặc ở rule
        if draw(st.booleans()):
            envs["prod"] = {"lookback_days": 7}
        else:
            rules.append({"pattern": "Qprod", "environment": "prod"})
    elif mut == 7:  # tên env lạ
        envs[draw(st.sampled_from(["qa", "DEV", "Stg"]))] = {"lookback_days": 7}
    elif mut == 8:  # pattern sai dạng
        rules[draw(st.integers(0, len(rules) - 1))]["pattern"] = draw(_bad_pattern)
    return doc


_any_doc = st.one_of(valid_docs(), mutated_valid_docs(), mutated_valid_docs(), noisy_docs(), noisy_docs())


# --------------------------------------------------------------------------- properties


def _assert_rejected(doc: Any, expected: str) -> None:
    try:
        validate_map(doc)
    except MapError as exc:
        assert exc.code == expected, (exc.code, exc.detail)
        if expected == ENV_MAP_INVALID:
            assert _DETAIL_RE.fullmatch(exc.detail), exc.detail
        assert _TAG not in exc.detail, exc.detail
        assert _TAG not in str(exc), str(exc)
    else:
        raise AssertionError(f"validate_map chấp nhận document vi phạm (mong đợi {expected})")


@_SETTINGS
@given(doc=_any_doc)
def test_validate_map_accepts_iff_rules_hold(doc: Any) -> None:
    expected = _oracle(doc)
    if expected is None:
        result = validate_map(doc)
        assert isinstance(result, EnvironmentMap)
    else:
        _assert_rejected(doc, expected)


@_SETTINGS
@given(doc=valid_docs())
def test_valid_map_preserves_rules_and_lookback(doc: dict[str, Any]) -> None:
    assert _oracle(doc) is None
    result = validate_map(doc)
    assert result.branches == tuple(BranchRule(r["pattern"], r["environment"]) for r in doc["branches"])
    assert dict(result.lookback_days) == {e: c["lookback_days"] for e, c in doc["environments"].items()}


@_SETTINGS
@given(doc=st.one_of(valid_docs(), noisy_docs()), where=st.booleans())
def test_prod_always_rejected_first(doc: Any, where: bool) -> None:
    if not isinstance(doc, dict):
        doc = {}
    if where or not isinstance(doc.get("branches"), list):
        envs = doc.get("environments")
        doc["environments"] = {**(envs if isinstance(envs, dict) else {}), "prod": {"lookback_days": 7}}
    else:
        doc["branches"] = [*doc["branches"], {"pattern": "Qprod", "environment": "prod"}]
    _assert_rejected(doc, ENV_PROD_UNSUPPORTED)
