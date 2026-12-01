"""Property 6: Chỉ kết nối tới Embedded_PG qua loopback.

**Validates: Requirements 1.2, 17.3, 18.1, 18.2**

Sinh ``EmbeddedTarget`` với host ngẫu nhiên (IPv4 loopback ``127/8``, IPv6 loopback ở nhiều dạng
viết kể cả trong ``[]``, IP riêng IPv4/IPv6, IP công khai, ``localhost`` và biến thể, hostname bất
kỳ, chuỗi rỗng, dạng viết tắt/thập phân/hex của loopback, CIDR, khoảng trắng thừa, giá trị không
phải ``str``) và token ngẫu nhiên so với token của manager. Kiểm tra:

- ``check_target`` chấp nhận khi và chỉ khi token khác rỗng, bằng token của manager và host là IP
  literal loopback; khi từ chối, mã lý do đúng với khiếm khuyết đầu tiên;
- ``MigrationRunner.connect``: khi bị từ chối, ``connect`` giả được gọi 0 lần và môi trường không bị
  đụng tới; khi được chấp nhận, ``connect`` được gọi đúng một lần với tham số tường minh và
  ``inet_server_addr()`` phải là loopback (``NULL``, không có dòng hoặc địa chỉ khác → từ chối và
  đóng connection);
- ``check_server_info`` (qua ``EmbeddedPgManager.server_info`` với connection giả) đạt loopback khi
  và chỉ khi mọi phần tử ``listen_addresses`` và mọi dòng hba loại ``host*`` là loopback, có tính
  netmask (``127.x`` với prefix < 8 hay ``::1`` với prefix < 128 là không đạt; netmask không liên
  tục, dòng hba lỗi, ``all``/``samenet``/hostname là không đạt; dòng ``local`` bị bỏ qua).

Mọi địa chỉ IP được dựng lúc chạy từ số nguyên (không có literal IP trong mã). Nhãn loopback của
mỗi giá trị do generator quyết định theo cách dựng, không dùng ``ipaddress`` để phân loại
(``ipaddress`` chỉ dùng để in dạng nén của IPv6). Chỉ dùng fake, không kết nối database.
"""

# Feature: dwh-phase2-star-schema, Property 6: Chỉ kết nối tới Embedded_PG qua loopback

from __future__ import annotations

import ipaddress
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_warehouse.embedded_pg import EmbeddedPgManager, check_server_info
from dwh_warehouse.models import EmbeddedTarget
from dwh_warehouse.runner import MigrationRunner, TargetRejected, check_target
from tests.conftest import FakeConnect, FakeConnection, TrackingEnviron

_SETTINGS = settings(max_examples=500, deadline=None)

_V4_BITS = 32
_V6_BITS = 128
_V4_MAX = (1 << _V4_BITS) - 1
_V6_MAX = (1 << _V6_BITS) - 1
_V4_LOOPBACK_OCTET = 127
_V6_LOOPBACK_INT = 1
_V4_MAPPED_TAG = 0xFFFF  # ::ffff:0:0/96 – bỏ qua để nhãn không phụ thuộc phiên bản Python
_RUN_ID = "20260101T000000-0123abcd"
_TOKEN_REASONS = {"MANAGER_NOT_RUNNING", "TOKEN_MISSING", "TOKEN_MISMATCH"}
_HOST_TYPES = ("host", "hostssl", "hostnossl", "hostgssenc", "hostnogssenc")


# ---------------------------------------------------------------------------
# Dựng địa chỉ từ số nguyên
# ---------------------------------------------------------------------------


def _v4(value: int) -> str:
    return ".".join(str((value >> shift) & 0xFF) for shift in (24, 16, 8, 0))


def _v6_exploded(value: int) -> str:
    return ":".join(f"{(value >> (112 - 16 * i)) & 0xFFFF:04x}" for i in range(8))


def _v6_unpadded(value: int) -> str:
    return ":".join(f"{(value >> (112 - 16 * i)) & 0xFFFF:x}" for i in range(8))


def _v6_compressed(value: int) -> str:
    return ipaddress.IPv6Address(value).compressed  # chỉ để in, không để phân loại


def _prefix_mask(prefix: int, bits: int) -> int:
    return ((1 << prefix) - 1) << (bits - prefix) if prefix else 0


def _v4_in(first: int, second: int | None, free_bits: int) -> st.SearchStrategy[int]:
    base = first << 24 if second is None else (first << 24) | (second << 16)
    return st.integers(0, (1 << free_bits) - 1).map(lambda n: base | n)


V4_LOOPBACK = _v4_in(_V4_LOOPBACK_OCTET, None, 24)
V4_PRIVATE = st.one_of(_v4_in(10, None, 24), _v4_in(172, 16, 20), _v4_in(192, 168, 16))
V4_OTHER = st.one_of(
    st.just(0),
    st.integers(0, _V4_MAX).filter(lambda v: v >> 24 != _V4_LOOPBACK_OCTET),
)
V4_NON_LOOPBACK = st.one_of(V4_PRIVATE, V4_OTHER)

V6_NON_LOOPBACK = st.one_of(
    st.just(0),  # ::
    st.integers(0, 0xFFFF),  # ::2, ::ffff, ...
    st.just((_V4_LOOPBACK_OCTET << 24) | 1),  # ::7f00:1 (IPv4-compatible, không phải loopback)
    st.integers(0, (1 << 120) - 1).map(lambda n: (0xFD << 120) | n),  # ULA fd00::/8
    st.integers(0, (1 << 118) - 1).map(lambda n: (0x3FA << 118) | n),  # link-local fe80::/10
    st.integers(0, _V6_MAX),
).filter(lambda v: v != _V6_LOOPBACK_INT and v >> 32 != _V4_MAPPED_TAG)

HOSTNAMES = st.one_of(
    st.sampled_from(
        ["localhost", "LOCALHOST", "LocalHost", "localhost.", "localhost.localdomain", "ip6-localhost"]
    ),
    st.from_regex(r"[a-z][a-z0-9-]{0,20}(\.[a-z][a-z0-9]{0,10}){0,2}", fullmatch=True),
)

Labeled = tuple[Any, bool]


def _labeled(strategy: st.SearchStrategy[Any], ok: bool) -> st.SearchStrategy[Labeled]:
    return strategy.map(lambda value: (value, ok))


def _v6_forms(value: int) -> st.SearchStrategy[str]:
    return st.sampled_from(
        [_v6_compressed(value), _v6_exploded(value), _v6_unpadded(value), _v6_exploded(value).upper()]
    )


V6_LOOPBACK_TEXT = _v6_forms(_V6_LOOPBACK_INT)
V6_NON_LOOPBACK_TEXT = V6_NON_LOOPBACK.flatmap(_v6_forms)


def _bracket(text: str) -> str:
    return f"[{text}]"


@st.composite
def _odd_loopback_forms(draw: st.DrawFn) -> str:
    """Dạng viết của loopback mà libpq/hệ điều hành có thể hiểu nhưng không phải IP literal chuẩn."""
    value = draw(V4_LOOPBACK)
    text = _v4(value)
    kind = draw(st.sampled_from(["short", "decimal", "hex", "octal", "pad", "cidr4", "cidr6"]))
    if kind == "short":
        return f"{_V4_LOOPBACK_OCTET}.{value & 0xFFFFFF}"
    if kind == "decimal":
        return str(value)
    if kind == "hex":
        return hex(value)
    if kind == "octal":
        return "0" + text
    if kind == "pad":
        return draw(st.sampled_from([" ", "\t", "\n"])) + text if draw(st.booleans()) else text + " "
    if kind == "cidr4":
        return f"{text}/{draw(st.integers(8, _V4_BITS))}"
    return f"{_v6_compressed(_V6_LOOPBACK_INT)}/{_V6_BITS}"


TARGET_HOSTS: st.SearchStrategy[Labeled] = st.one_of(
    _labeled(V4_LOOPBACK.map(_v4), True),
    _labeled(V6_LOOPBACK_TEXT, True),
    _labeled(V6_LOOPBACK_TEXT.map(_bracket), True),
    _labeled(V4_PRIVATE.map(_v4), False),
    _labeled(V4_OTHER.map(_v4), False),
    _labeled(V6_NON_LOOPBACK_TEXT, False),
    _labeled(V6_NON_LOOPBACK_TEXT.map(_bracket), False),
    _labeled(HOSTNAMES, False),
    _labeled(st.sampled_from(["", "[]", " "]), False),
    _labeled(_odd_loopback_forms(), False),
    _labeled(st.one_of(st.none(), V4_LOOPBACK, V4_LOOPBACK.map(lambda v: _v4(v).encode("ascii"))), False),
)

USERS = st.from_regex(r"[a-z_][a-z0-9_]{0,15}", fullmatch=True)
HEX_TOKENS = st.text(alphabet="0123456789abcdef", min_size=32, max_size=32)
TEXT_TOKENS = st.text(alphabet=st.characters(blacklist_categories=("Cs",)), min_size=1, max_size=40)


@st.composite
def target_cases(draw: st.DrawFn) -> tuple[EmbeddedTarget, str | None, bool, bool]:
    """``(target, manager_token, token_ok, host_ok)``."""
    host, host_ok = draw(TARGET_HOSTS)
    manager_token = draw(st.one_of(st.none(), st.just(""), HEX_TOKENS, TEXT_TOKENS))
    base = manager_token if manager_token else draw(HEX_TOKENS)
    kind = draw(st.sampled_from(["same", "same", "same", "other", "empty", "prefix", "suffix", "upper"]))
    if kind == "same":
        token = base
    elif kind == "other":
        token = draw(st.one_of(HEX_TOKENS, TEXT_TOKENS))
    elif kind == "empty":
        token = ""
    elif kind == "prefix":
        token = base[:-1]
    elif kind == "suffix":
        token = base + draw(st.sampled_from(["0", " ", "\x00"]))
    else:
        token = base.upper()
    token_ok = isinstance(manager_token, str) and manager_token != "" and token == manager_token
    target = EmbeddedTarget(
        host=host,
        port=draw(st.integers(1, 65535)),
        user=draw(USERS),
        dbname=draw(USERS),
        token=token,
    )
    return target, manager_token, token_ok, host_ok


# ---------------------------------------------------------------------------
# check_target
# ---------------------------------------------------------------------------


@_SETTINGS
@given(case=target_cases())
def test_check_target_accepts_iff_token_matches_and_host_is_loopback_literal(case: Any) -> None:
    target, manager_token, token_ok, host_ok = case
    if token_ok and host_ok:
        check_target(target, manager_token)
        return
    with pytest.raises(TargetRejected) as excinfo:
        check_target(target, manager_token)
    if not token_ok:
        assert excinfo.value.reason in _TOKEN_REASONS
    else:
        assert excinfo.value.reason == "HOST_NOT_LOOPBACK_LITERAL"


# ---------------------------------------------------------------------------
# MigrationRunner.connect: từ chối trước connect, kiểm tra inet_server_addr()
# ---------------------------------------------------------------------------


@st.composite
def server_addr_cases(draw: st.DrawFn) -> tuple[list[tuple[Any, ...]], bool]:
    """``(rows trả về cho inet_server_addr(), loopback?)``."""
    value, ok = draw(
        st.one_of(
            _labeled(V4_LOOPBACK.map(_v4), True),
            _labeled(st.just(_v6_compressed(_V6_LOOPBACK_INT)), True),
            _labeled(
                st.tuples(V4_LOOPBACK, st.integers(0, _V4_BITS)).map(lambda t: f"{_v4(t[0])}/{t[1]}"), True
            ),
            _labeled(V4_PRIVATE.map(_v4), False),
            _labeled(V4_OTHER.map(_v4), False),
            _labeled(V6_NON_LOOPBACK.map(_v6_compressed), False),
            _labeled(
                st.tuples(V4_PRIVATE, st.integers(0, _V4_BITS)).map(lambda t: f"{_v4(t[0])}/{t[1]}"), False
            ),
            _labeled(st.sampled_from([None, "", "localhost"]), False),
            _labeled(st.just("NO_ROW"), False),
        )
    )
    if value == "NO_ROW":
        return [], False
    return [(value,)], ok


@_SETTINGS
@given(case=target_cases(), server=server_addr_cases())
def test_connect_guard_rejects_before_connect_and_requires_loopback_server_addr(case: Any, server: Any) -> None:
    target, manager_token, token_ok, host_ok = case
    rows, server_ok = server
    connect = FakeConnect(lambda: FakeConnection(results={"inet_server_addr": rows}))
    initial_env = {"PGHOST": "x", "PGSERVICEFILE": "y", "PATH": "z"}
    env = TrackingEnviron(initial_env)
    runner = MigrationRunner(target, SimpleNamespace(token=manager_token), connect, environ=env)

    if not (token_ok and host_ok):
        with pytest.raises(TargetRejected):
            runner.connect()
        assert connect.call_count == 0
        assert runner.connection is None
        assert env.snapshot() == initial_env and env.deletes == []
        return

    if server_ok:
        conn = runner.connect()
        assert runner.connection is conn
        assert not conn.closed
    else:
        with pytest.raises(TargetRejected) as excinfo:
            runner.connect()
        assert excinfo.value.reason == "SERVER_ADDR_NOT_LOOPBACK"
        assert runner.connection is None
        assert connect.connections[0].closed

    assert connect.call_count == 1
    args, kwargs = connect.calls[0]
    assert args == ()
    assert kwargs == {
        "host": target.host,
        "port": target.port,
        "user": target.user,
        "dbname": target.dbname,
        "connect_timeout": 10,
        "application_name": "dwh_phase2_verify",
    }
    # Biến libpq bị dọn trước khi connect; biến khác giữ nguyên.
    assert env.snapshot() == {"PATH": "z"}


# ---------------------------------------------------------------------------
# server_info + check_server_info: listen_addresses và pg_hba_file_rules
# ---------------------------------------------------------------------------


LISTEN_ITEMS: st.SearchStrategy[Labeled] = st.one_of(
    _labeled(V4_LOOPBACK.map(_v4), True),
    _labeled(st.just(_v6_compressed(_V6_LOOPBACK_INT)), True),
    _labeled(V4_PRIVATE.map(_v4), False),
    _labeled(V4_OTHER.map(_v4), False),
    _labeled(V6_NON_LOOPBACK.map(_v6_compressed), False),
    _labeled(st.sampled_from(["*", _v4(0), _v6_compressed(0)]), False),
    _labeled(HOSTNAMES, False),
)


@st.composite
def _hba_ip_row(draw: st.DrawFn) -> tuple[str | None, str | None, bool]:
    """``(address, netmask, loopback?)`` cho một dòng ``host*`` có địa chỉ IP."""
    family = draw(st.sampled_from(["v4_loop", "v4_other", "v6_loop", "v6_other", "v4_noncontig"]))
    if family == "v4_loop":
        prefix = draw(st.integers(0, _V4_BITS))
        return _v4(draw(V4_LOOPBACK)), _v4(_prefix_mask(prefix, _V4_BITS)), prefix >= 8
    if family == "v4_other":
        prefix = draw(st.integers(0, _V4_BITS))
        return _v4(draw(V4_NON_LOOPBACK)), _v4(_prefix_mask(prefix, _V4_BITS)), False
    if family == "v6_loop":
        prefix = draw(st.integers(0, _V6_BITS))
        mask = _v6_compressed(_prefix_mask(prefix, _V6_BITS))
        return _v6_compressed(_V6_LOOPBACK_INT), mask, prefix == _V6_BITS
    if family == "v6_other":
        prefix = draw(st.integers(0, _V6_BITS))
        return _v6_compressed(draw(V6_NON_LOOPBACK)), _v6_compressed(_prefix_mask(prefix, _V6_BITS)), False
    # Netmask không liên tục: prefix p ≤ 30 cộng một bit 1 cách ranh giới ít nhất một bit 0.
    prefix = draw(st.integers(0, _V4_BITS - 2))
    hole = draw(st.integers(0, _V4_BITS - prefix - 2))
    mask = _prefix_mask(prefix, _V4_BITS) | (1 << hole)
    return _v4(draw(V4_LOOPBACK)), _v4(mask), False


@st.composite
def hba_rows(draw: st.DrawFn) -> tuple[tuple[Any, Any, Any, Any], bool]:
    """``((type, address, netmask, error), dòng đạt?)``; dòng ``local`` không được xét."""
    kind = draw(st.sampled_from(["local", "ip", "ip", "ip", "nomask", "keyword", "none", "error"]))
    host_type = draw(st.sampled_from(_HOST_TYPES))
    if kind == "local":
        return ("local", None, None, None), True
    if kind == "ip":
        address, netmask, ok = draw(_hba_ip_row())
        return (host_type, address, netmask, None), ok
    if kind == "nomask":
        address, ok = draw(
            st.one_of(
                _labeled(V4_LOOPBACK.map(_v4), True),
                _labeled(st.just(_v6_compressed(_V6_LOOPBACK_INT)), True),
                _labeled(V4_NON_LOOPBACK.map(_v4), False),
            )
        )
        return (host_type, address, draw(st.sampled_from([None, ""])), None), ok
    if kind == "keyword":
        address = draw(st.one_of(st.sampled_from(["all", "samehost", "samenet"]), HOSTNAMES))
        return (host_type, address, None, None), False
    if kind == "none":
        return (host_type, None, None, None), False
    row_type = draw(st.sampled_from((*_HOST_TYPES, "local", None)))
    address, netmask, _ = draw(_hba_ip_row())
    return (row_type, address, netmask, draw(st.sampled_from(["invalid IP address", "syntax error"]))), False


@_SETTINGS
@given(
    listen=st.lists(LISTEN_ITEMS, max_size=5),
    separators=st.lists(st.sampled_from([",", ", ", " ,", " , "]), min_size=5, max_size=5),
    hba=st.lists(hba_rows(), max_size=6),
    version_num=st.one_of(st.integers(160000, 169999), st.integers(90000, 189999)),
)
def test_server_info_loopback_iff_all_listen_and_host_hba_are_loopback(
    listen: list[Labeled], separators: list[str], hba: list[Any], version_num: int
) -> None:
    items = [value for value, _ in listen]
    listen_text = items[0] if items else ""
    for sep, item in zip(separators, items[1:]):
        listen_text += sep + item
    rows = [row for row, _ in hba]
    conn = FakeConnection(
        results={
            "pg_hba_file_rules": rows,
            "server_version_num": [(f"PostgreSQL {version_num}", str(version_num), str(version_num), listen_text)],
        }
    )
    # Chỉ dùng ``server_info`` (không start, không chạm đĩa).
    manager = EmbeddedPgManager(pg_root=Path("unused"), run_id=_RUN_ID)

    info = manager.server_info(conn)
    check = check_server_info(info)

    listen_ok = all(ok for _, ok in listen)
    hba_ok = all(ok for _, ok in hba)
    major_ok = version_num // 10000 == 16
    assert info.listen_addresses == tuple(items)
    assert check.loopback_ok == (listen_ok and hba_ok)
    assert check.major_ok == major_ok
    assert check.ok == (major_ok and listen_ok and hba_ok)
    assert ("LISTEN_NOT_LOOPBACK" in check.problems) == (not listen_ok)
    assert ("HBA_NOT_LOOPBACK" in check.problems) == (not hba_ok)
