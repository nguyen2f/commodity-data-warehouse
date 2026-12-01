"""Property 17: Kiểm tra Compose_File.

**Validates: Requirements 20.1, 20.2, 20.3**

Sinh ngẫu nhiên tài liệu Compose dạng dict (như kết quả ``yaml.safe_load``) từ một mô hình có cấu
trúc: thiếu service hoặc service không phải mapping; image không tag, ``latest``, tag chứa biến, tag
sai cú pháp, repository khác ``postgres``, tag ``postgres`` khác major 16, có digest; cổng dạng
ngắn/dài/số nguyên/sai dạng với IP loopback (IPv4, IPv6), ``0.0.0.0``, IP khác, hostname hoặc không
có IP; ``postgres_dwh`` sai ánh xạ ``127.0.0.1:5433:5432`` hoặc có nhiều ánh xạ; ``network_mode: host``;
volume named (khai báo/không khai báo ở cấp cao nhất), bind, anonymous, tmpfs; biến môi trường thiếu,
giá trị cứng, ``${TÊN}``, ``${TÊN:-x}``, ``$TÊN``, ``$$``; biến không có trong ``.env.example``.

Mô hình tham chiếu tính kỳ vọng từ chính cấu trúc đã sinh (không phân tích lại chuỗi bằng mã nguồn)
theo quy tắc của ``compose_check``:

- ``postgres_dwh`` cần đúng một ánh xạ ``127.0.0.1:5433:5432`` (tcp hoặc bỏ trống), image
  repository ``postgres`` với tag bắt đầu ``16.``;
- quy tắc image cố định và cổng loopback áp dụng cho mọi service; ``network_mode: host`` bị báo;
- ``ENV_NOT_VARIABLE`` cho từng khóa trong 5 khóa bắt buộc thiếu hoặc không đúng dạng ``${TÊN}``;
- ``ENV_VAR_NOT_IN_EXAMPLE`` đúng một lần cho mỗi biến thiếu, tại vị trí xuất hiện đầu tiên;
- finding không bao giờ chứa giá trị (giá trị cứng, IP, chuỗi cổng).

So sánh multiset ``(code, service, key)``; đạt khi và chỉ khi tập kỳ vọng rỗng. Mọi chuỗi IP được
dựng lúc chạy từ số nguyên.
"""

from __future__ import annotations

import copy
import re
from collections import Counter
from dataclasses import dataclass
from typing import Iterator

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_warehouse.compose_check import COMPOSE_CODES, ComposeFinding, check_compose

# ---------------------------------------------------------------------------
# Hằng số của mô hình tham chiếu (độc lập với mã nguồn)
# ---------------------------------------------------------------------------

PG = "postgres_dwh"
PGADMIN = "pgadmin"
REQUIRED_ENV = {
    PG: ("POSTGRES_DB", "POSTGRES_USER", "POSTGRES_PASSWORD"),
    PGADMIN: ("PGADMIN_DEFAULT_EMAIL", "PGADMIN_DEFAULT_PASSWORD"),
}
DATA_PATH = "/var/lib/postgresql/data"
PG_VOLUME = "postgres_dwh_data"
OTHER_VOLUME = "other_vol"


def _ipv4(*octets: int) -> str:
    return ".".join(str(o) for o in octets)


LOOP = _ipv4(127, 0, 0, 1)
V6_LOOP = ":".join(["", "", str(1)])
V6_ANY = ":" * 2
LOOPBACK_HOSTS = [LOOP, _ipv4(127, 0, 0, 2), _ipv4(127, 255, 255, 254), V6_LOOP]
NON_LOOPBACK_HOSTS = [_ipv4(0, 0, 0, 0), _ipv4(10, 0, 0, 5), _ipv4(192, 0, 2, 10), "localhost", V6_ANY]
PUBLISHED = ["5433", "5434", "15433", "5050"]
TARGETS = ["5432", "5433", "80"]

UPPER_VARS = [
    "DWH_DB_NAME",
    "DWH_DB_USER",
    "DWH_DB_PASSWORD",
    "PGADMIN_DEFAULT_EMAIL",
    "PGADMIN_DEFAULT_PASSWORD",
    "EXTRA_VAR",
    "PG_TAG",
    "PG_VOL",
]
LOWER_VAR = "dwh_lower"
VAR_POOL = UPPER_VARS + [LOWER_VAR]

_MISSING = object()
_VAR_TAG = object()

_HARD_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789abcdefghijkmnpqrstuvwxyz"


@dataclass(frozen=True)
class _PortCase:
    entry: object
    valid: bool
    loopback: bool
    exact: bool


@dataclass(frozen=True)
class _VolCase:
    entry: object
    at_data_path: bool
    named_source: str | None  # tên named volume nếu là named volume, ngược lại None


@dataclass
class _Case:
    doc: object
    example_vars: object
    expected: list[tuple[str, str, str]]
    expected_vars: list[tuple[str, str]]  # (key, var) của ENV_VAR_NOT_IN_EXAMPLE
    hidden: set[str]
    all_valid: bool


class _Ctx:
    def __init__(self, draw: st.DrawFn, valid: bool) -> None:
        self.draw = draw
        self.valid = valid
        self.expected: list[tuple[str, str, str]] = []
        self.refs: dict[str, tuple[str, ...]] = {}
        self.hidden: set[str] = set(LOOPBACK_HOSTS + NON_LOOPBACK_HOSTS)

    def pick(self, good: list, bad: list | None = None):
        options = list(good) if self.valid or not bad else list(good) + list(bad)
        return self.draw(st.sampled_from(options))

    def expect(self, code: str, service: str, key: str) -> None:
        self.expected.append((code, service, key))

    def ref(self, text: str, *names: str) -> str:
        self.refs[text] = names
        return text

    def hard(self) -> str:
        value = "Zq" + self.draw(st.text(alphabet=_HARD_ALPHABET, min_size=6, max_size=10))
        self.hidden.add(value)
        return value


# ---------------------------------------------------------------------------
# Image
# ---------------------------------------------------------------------------

_PG_IMAGE_GOOD = [
    "postgres:16.6-bookworm",
    "library/postgres:16.4",
    "docker.io/library/postgres:16.10-alpine",
    "registry.local:5000/postgres:16.6",
    "postgres:16.6@sha256:" + "a" * 64,
]
_PG_IMAGE_BAD = [
    _MISSING, 16, "", "   ", "postgres", "postgres@sha256:" + "c" * 64, "postgres:latest",
    "postgres:LATEST", "postgres:-x", "postgres:16.6!", "mysql:16.6", "postgresx:16.6",
    "postgres:15.8", "postgres:17.2", "postgres:16", "registry.local:5000/postgres", _VAR_TAG,
]
_OTHER_IMAGE_GOOD = [
    "dpage/pgadmin4:8.14",
    "redis:7.2.4",
    "registry.local:5000/pgadmin4:8.14",
    "postgres:15.8",
    "dpage/pgadmin4:8.14@sha256:" + "b" * 64,
]
_OTHER_IMAGE_BAD = [
    _MISSING, 814, "", "dpage/pgadmin4", "dpage/pgadmin4:latest", "dpage/pgadmin4:-x",
    "registry.local:5000/pgadmin4", _VAR_TAG,
]


def _build_image(ctx: _Ctx, name: str, svc: dict) -> None:
    if name == PG:
        good, bad, repo = _PG_IMAGE_GOOD, _PG_IMAGE_BAD, "postgres"
    else:
        good, bad, repo = _OTHER_IMAGE_GOOD, _OTHER_IMAGE_BAD, "dpage/pgadmin4"
    choice = ctx.pick(good, bad)
    if choice is _VAR_TAG:
        choice = ctx.ref(repo + ":${PG_TAG}", "PG_TAG")
    if choice is not _MISSING:
        svc["image"] = choice
    if choice not in good:
        ctx.expect("IMAGE_NOT_PINNED", name, f"services.{name}.image")


# ---------------------------------------------------------------------------
# Ports
# ---------------------------------------------------------------------------


@st.composite
def _port_entry(draw: st.DrawFn, loopback_only: bool) -> _PortCase:
    if loopback_only:
        form = draw(st.sampled_from(["short3", "long"]))
        host = draw(st.sampled_from(LOOPBACK_HOSTS))
    else:
        form = draw(st.sampled_from(["short3", "short3", "short2", "short1", "int", "long", "long", "invalid"]))
        host = draw(st.sampled_from(LOOPBACK_HOSTS + NON_LOOPBACK_HOSTS))
    published = draw(st.sampled_from(PUBLISHED))
    target = draw(st.sampled_from(TARGETS))
    if form == "short3":
        proto = draw(st.sampled_from(["", "/tcp", "/udp"]))
        host_part = f"[{host}]" if ":" in host else host
        exact = host == LOOP and published == "5433" and target == "5432" and proto != "/udp"
        return _PortCase(f"{host_part}:{published}:{target}{proto}", True, host in LOOPBACK_HOSTS, exact)
    if form == "short2":
        proto = draw(st.sampled_from(["", "/tcp"]))
        return _PortCase(f"{published}:{target}{proto}", True, False, False)
    if form == "short1":
        return _PortCase(target + draw(st.sampled_from(["", "/udp"])), True, False, False)
    if form == "int":
        return _PortCase(int(target), True, False, False)
    if form == "long":
        entry: dict[str, object] = {"target": draw(st.sampled_from([int(target), target]))}
        if loopback_only or draw(st.booleans()):
            entry["published"] = draw(st.sampled_from([int(published), published]))
        host_kind = "str" if loopback_only else draw(st.sampled_from(["str", "str", "absent", "int"]))
        if host_kind == "str":
            entry["host_ip"] = host
        elif host_kind == "int":
            entry["host_ip"] = 1
        proto = draw(st.sampled_from([None, "tcp", "udp"]))
        if proto is not None:
            entry["protocol"] = proto
        h = host if host_kind == "str" else None
        exact = (
            h == LOOP
            and "published" in entry
            and str(entry["published"]) == "5433"
            and target == "5432"
            and proto in (None, "tcp")
        )
        return _PortCase(entry, True, h in LOOPBACK_HOSTS, exact)
    invalid = draw(st.sampled_from([True, False, None, 1.5, [5433], f"[{V6_LOOP}]5433", f"[{V6_LOOP}]:5433"]))
    return _PortCase(invalid, False, False, False)


@st.composite
def _pg_exact_entry(draw: st.DrawFn) -> _PortCase:
    form = draw(st.sampled_from(["short", "short_tcp", "long"]))
    if form == "short":
        return _PortCase(f"{LOOP}:5433:5432", True, True, True)
    if form == "short_tcp":
        return _PortCase(f"{LOOP}:5433:5432/tcp", True, True, True)
    entry: dict[str, object] = {
        "target": draw(st.sampled_from([5432, "5432"])),
        "published": draw(st.sampled_from([5433, "5433"])),
        "host_ip": LOOP,
    }
    proto = draw(st.sampled_from([None, "tcp"]))
    if proto is not None:
        entry["protocol"] = proto
    return _PortCase(entry, True, True, True)


def _build_ports(ctx: _Ctx, name: str, svc: dict) -> None:
    draw = ctx.draw
    if name == PG:
        kind = ctx.pick(["exact"], ["exact", "exact_plus", "absent", "null", "empty", "list", "nonlist"])
    elif name == PGADMIN:
        kind = ctx.pick(["loop_list"], ["loop_list", "absent", "null", "empty", "list", "nonlist"])
    else:
        kind = ctx.pick(["absent", "empty", "loop_list"], ["list", "nonlist", "null"])

    entries: list[_PortCase] = []
    nonlist = False
    if kind == "exact":
        entries = [draw(_pg_exact_entry())]
    elif kind == "exact_plus":
        entries = [draw(_pg_exact_entry()), draw(_port_entry(False))]
        entries = draw(st.permutations(entries))
    elif kind == "loop_list":
        entries = draw(st.lists(_port_entry(True), min_size=1, max_size=2))
    elif kind == "list":
        entries = draw(st.lists(_port_entry(False), min_size=1, max_size=3))
    elif kind == "nonlist":
        nonlist = True

    if kind in ("exact", "exact_plus", "loop_list", "list", "empty"):
        svc["ports"] = [e.entry for e in entries]
    elif kind == "null":
        svc["ports"] = None
    elif kind == "nonlist":
        svc["ports"] = draw(st.sampled_from(["5433:5432", {"target": 5432}]))
    for e in entries:
        if isinstance(e.entry, str) and ":" in e.entry:
            ctx.hidden.add(e.entry)
    ctx.hidden.add("5433:5432")

    base = f"services.{name}"
    if nonlist:
        ctx.expect("PORT_NOT_LOOPBACK", name, f"{base}.ports")
    for i, e in enumerate(entries):
        if not e.valid or not e.loopback:
            ctx.expect("PORT_NOT_LOOPBACK", name, f"{base}.ports[{i}]")
    if name == PG:
        if not (len(entries) == 1 and entries[0].exact):
            ctx.expect("PORT_NOT_LOOPBACK", name, f"{base}.ports")
    elif name == PGADMIN and not entries:
        ctx.expect("PORT_NOT_LOOPBACK", name, f"{base}.ports")


def _build_network_mode(ctx: _Ctx, name: str, svc: dict) -> None:
    mode = ctx.pick(["absent", "bridge"], ["host"])
    if mode != "absent":
        svc["network_mode"] = mode
    if mode == "host":
        ctx.expect("PORT_NOT_LOOPBACK", name, f"services.{name}.network_mode")


# ---------------------------------------------------------------------------
# Environment
# ---------------------------------------------------------------------------


def _env_value(ctx: _Ctx) -> tuple[object, tuple[str, ...], bool]:
    """``(giá trị hoặc _MISSING, tên biến được tham chiếu, có vi phạm ENV_NOT_VARIABLE)``."""
    kind = ctx.pick(["pure"], ["missing", "default", "required", "bare", "lower", "hard", "escaped", "none", "int"])
    name = ctx.draw(st.sampled_from(UPPER_VARS))
    if kind == "pure":
        return "${" + name + "}", (name,), False
    if kind == "missing":
        return _MISSING, (), True
    if kind == "default":
        return "${" + name + ":-dflt}", (name,), True
    if kind == "required":
        return "${" + name + ":?unset}", (name,), True
    if kind == "bare":
        return "$" + name, (name,), True
    if kind == "lower":
        return "${" + LOWER_VAR + "}", (LOWER_VAR,), True
    if kind == "hard":
        return ctx.hard(), (), True
    if kind == "escaped":
        return ctx.hard() + "$$" + ctx.hard(), (), True
    if kind == "none":
        return None, (), True
    return 5432, (), True


def _build_env(ctx: _Ctx, name: str, svc: dict) -> None:
    draw = ctx.draw
    base = f"services.{name}.environment"
    form = ctx.pick(["dict", "list"], ["absent", "null", "string", "badlist"])
    keys = REQUIRED_ENV[name]
    if form in ("absent", "null", "string", "badlist"):
        if form == "null":
            svc["environment"] = None
        elif form == "string":
            svc["environment"] = "TZ=UTC"
        elif form == "badlist":
            svc["environment"] = ["TZ=UTC", 5]
        for k in keys:
            ctx.expect("ENV_NOT_VARIABLE", name, f"{base}.{k}")
        return

    items: list[tuple[str, object, tuple[str, ...]]] = []
    for k in keys:
        value, refs, bad = _env_value(ctx)
        if bad:
            ctx.expect("ENV_NOT_VARIABLE", name, f"{base}.{k}")
        if value is not _MISSING:
            items.append((k, value, refs))
    if draw(st.booleans()):
        items.append(("TZ", "UTC", ()))
    if draw(st.booleans()):
        items.append(("PGDATA_HINT", "${EXTRA_VAR}", ("EXTRA_VAR",)))
    items = draw(st.permutations(items))

    if form == "dict":
        env: dict[str, object] = {}
        for k, v, refs in items:
            if isinstance(v, str):
                ctx.ref(v, *refs)
            env[k] = v
        svc["environment"] = env
    else:
        lines: list[str] = []
        for k, v, refs in items:
            line = k if v is None else f"{k}={v}"
            lines.append(ctx.ref(line, *refs))
        svc["environment"] = lines


# ---------------------------------------------------------------------------
# Volumes
# ---------------------------------------------------------------------------


@st.composite
def _vol_entry(draw: st.DrawFn, ctx: _Ctx, off_path_only: bool = False) -> _VolCase:
    vol = draw(st.sampled_from([PG_VOLUME, OTHER_VOLUME]))
    slash = draw(st.sampled_from(["", "/"]))
    if off_path_only:
        kinds = ["other_short", "other_long", "invalid"]
    else:
        kinds = [
            "named_short", "named_long", "other_short", "other_long", "bind_rel", "bind_abs", "bind_home",
            "bind_win", "bind_var", "anonymous", "long_anonymous", "long_bind", "long_tmpfs", "long_notype",
            "invalid",
        ]
    kind = draw(st.sampled_from(kinds))
    if kind == "named_short":
        suffix = draw(st.sampled_from(["", ":rw", ":ro"]))
        return _VolCase(f"{vol}:{DATA_PATH}{slash}{suffix}", True, vol)
    if kind == "named_long":
        return _VolCase({"type": "volume", "source": vol, "target": DATA_PATH + slash}, True, vol)
    if kind == "other_short":
        return _VolCase(f"{vol}:/backup", False, vol)
    if kind == "other_long":
        return _VolCase({"type": "volume", "source": vol, "target": "/backup"}, False, vol)
    if kind == "bind_rel":
        return _VolCase(f"./pgdata:{DATA_PATH}", True, None)
    if kind == "bind_abs":
        return _VolCase(f"/srv/pg:{DATA_PATH}", True, None)
    if kind == "bind_home":
        return _VolCase(f"~/pg:{DATA_PATH}", True, None)
    if kind == "bind_win":
        return _VolCase("C:\\pg:" + DATA_PATH, True, None)
    if kind == "bind_var":
        return _VolCase(ctx.ref("${PG_VOL}:" + DATA_PATH, "PG_VOL"), True, None)
    if kind == "anonymous":
        return _VolCase(DATA_PATH + slash, True, None)
    if kind == "long_anonymous":
        return _VolCase({"type": "volume", "target": DATA_PATH}, True, None)
    if kind == "long_bind":
        return _VolCase({"type": "bind", "source": "./pgdata", "target": DATA_PATH}, True, None)
    if kind == "long_tmpfs":
        return _VolCase({"type": "tmpfs", "target": DATA_PATH}, True, None)
    if kind == "long_notype":
        return _VolCase({"source": PG_VOLUME, "target": DATA_PATH}, True, None)
    return _VolCase(5, False, None)


def _build_top_volumes(ctx: _Ctx, doc: dict) -> set[str]:
    kind = ctx.pick(["with"], ["absent", "without", "list", "null"])
    if kind == "with":
        names = [PG_VOLUME] + ([OTHER_VOLUME] if ctx.draw(st.booleans()) else [])
        doc["volumes"] = {n: ctx.draw(st.sampled_from([None, {}])) for n in names}
        return set(names)
    if kind == "without":
        doc["volumes"] = ctx.draw(st.sampled_from([{}, {OTHER_VOLUME: None}]))
        return set(doc["volumes"])
    if kind == "list":
        doc["volumes"] = [PG_VOLUME]
    elif kind == "null":
        doc["volumes"] = None
    return set()


def _build_pg_volumes(ctx: _Ctx, svc: dict, declared: set[str]) -> None:
    draw = ctx.draw
    kind = ctx.pick(["ok"], ["absent", "null", "string", "random"])
    entries: list[_VolCase] = []
    if kind == "ok":
        ok = _VolCase(
            draw(st.sampled_from([f"{PG_VOLUME}:{DATA_PATH}", {"type": "volume", "source": PG_VOLUME, "target": DATA_PATH}])),
            True,
            PG_VOLUME,
        )
        extras = draw(st.lists(_vol_entry(ctx, off_path_only=True), max_size=2))
        entries = draw(st.permutations([ok] + extras))
    elif kind == "random":
        entries = draw(st.lists(_vol_entry(ctx), max_size=3))
    if kind in ("ok", "random"):
        svc["volumes"] = [e.entry for e in entries]
    elif kind == "null":
        svc["volumes"] = None
    elif kind == "string":
        svc["volumes"] = f"{PG_VOLUME}:{DATA_PATH}"

    at_path = [e for e in entries if e.at_data_path]
    bad = any(e.named_source is None or e.named_source not in declared for e in at_path)
    if bad or not at_path:
        ctx.expect("VOLUME_NOT_NAMED", PG, f"services.{PG}.volumes")


# ---------------------------------------------------------------------------
# Tài liệu
# ---------------------------------------------------------------------------


def _walk(node: object, path: str) -> Iterator[tuple[str, str]]:
    if isinstance(node, str):
        yield path, node
    elif isinstance(node, dict):
        for k, v in node.items():
            yield from _walk(v, f"{path}.{k}" if path else str(k))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _walk(v, f"{path}[{i}]")


def _service_of(path: str) -> str:
    parts = path.split(".")
    if len(parts) > 1 and parts[0] == "services":
        return parts[1].split("[", 1)[0]
    return ""


@st.composite
def _cases(draw: st.DrawFn) -> _Case:
    valid = draw(st.integers(min_value=0, max_value=3)) == 0
    ctx = _Ctx(draw, valid)

    if not valid and draw(st.integers(min_value=0, max_value=14)) == 0:
        doc = draw(st.sampled_from(["none", "list", "services_null", "services_list", "services_str"]))
        if doc == "none":
            built: object = None
        elif doc == "list":
            built = [ctx.ref("${EXTRA_VAR}", "EXTRA_VAR")]
        elif doc == "services_null":
            built = {"services": None}
        elif doc == "services_list":
            built = {"services": [ctx.ref("${PG_TAG}", "PG_TAG")]}
        else:
            built = {"services": "x"}
        for n in (PG, PGADMIN):
            ctx.expect("SERVICE_MISSING", n, f"services.{n}")
    else:
        doc_dict: dict[str, object] = {}
        if draw(st.booleans()):
            doc_dict["name"] = ctx.ref("${EXTRA_VAR}", "EXTRA_VAR")
        services: dict[str, object] = {}
        doc_dict["services"] = services
        top: dict[str, object] = {}
        declared = _build_top_volumes(ctx, top)

        names = [PG, PGADMIN]
        extra = draw(st.sampled_from([None, "worker", "redis_cache"]))
        if extra:
            names.append(extra)
        for name in draw(st.permutations(names)):
            if name in (PG, PGADMIN):
                state = ctx.pick(["dict"], ["dict", "dict", "absent", "null", "string"])
                if state != "dict":
                    ctx.expect("SERVICE_MISSING", name, f"services.{name}")
                    if state == "null":
                        services[name] = None
                    elif state == "string":
                        services[name] = "placeholder"
                    continue
            svc: dict[str, object] = {}
            _build_image(ctx, name, svc)
            _build_ports(ctx, name, svc)
            _build_network_mode(ctx, name, svc)
            if name in REQUIRED_ENV:
                _build_env(ctx, name, svc)
            elif draw(st.booleans()):
                svc["environment"] = {"TZ": "UTC", "EXTRA": ctx.ref("${EXTRA_VAR}", "EXTRA_VAR")}
            if name == PG:
                _build_pg_volumes(ctx, svc, declared)
            services[name] = svc
        if "volumes" in top:
            doc_dict["volumes"] = top["volumes"]
        built = doc_dict

    if valid:
        example = frozenset(VAR_POOL)
    else:
        example = frozenset(draw(st.sets(st.sampled_from(VAR_POOL + ["UNUSED_VAR"]))))

    expected_vars: list[tuple[str, str]] = []
    seen: set[str] = set()
    for path, text in _walk(built, ""):
        for var in ctx.refs.get(text, ()):
            if var in example or var in seen:
                continue
            seen.add(var)
            ctx.expect("ENV_VAR_NOT_IN_EXAMPLE", _service_of(path), path)
            expected_vars.append((path, var))

    example_arg = draw(st.sampled_from([frozenset, set, sorted]))(example)
    return _Case(built, example_arg, ctx.expected, expected_vars, ctx.hidden, valid)


# ---------------------------------------------------------------------------
# Property
# ---------------------------------------------------------------------------


def _vars_in(detail: str) -> set[str]:
    return {v for v in VAR_POOL if re.search(rf"(?<![A-Za-z0-9_]){re.escape(v)}(?![A-Za-z0-9_])", detail)}


@settings(max_examples=400, deadline=None)
@given(case=_cases())
def test_check_compose_matches_reference(case: _Case) -> None:
    snapshot = copy.deepcopy(case.doc)
    result = check_compose(case.doc, case.example_vars)
    assert case.doc == snapshot  # hàm thuần, không sửa tài liệu

    assert all(isinstance(f, ComposeFinding) for f in result)
    assert all(f.code in COMPOSE_CODES for f in result)
    assert result == sorted(result)

    actual = Counter((f.code, f.service, f.key) for f in result)
    assert actual == Counter(case.expected)
    assert (result == []) == (not case.expected)
    if case.all_valid:
        assert result == []

    # ENV_VAR_NOT_IN_EXAMPLE: mỗi finding nêu đúng một tên biến, khớp kỳ vọng tại vị trí đầu tiên.
    actual_vars = []
    for f in result:
        if f.code == "ENV_VAR_NOT_IN_EXAMPLE":
            names = _vars_in(f.detail)
            assert len(names) == 1, f.detail
            actual_vars.append((f.key, names.pop()))
    assert Counter(actual_vars) == Counter(case.expected_vars)

    # Finding không chứa giá trị: giá trị cứng, IP, chuỗi cổng.
    for f in result:
        for value in case.hidden:
            assert value not in f.detail
            assert value not in f.key
