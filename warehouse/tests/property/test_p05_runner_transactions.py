"""Property 5: Mỗi Migration_File một transaction, dừng ở file lỗi.

**Validates: Requirements 18.4, 18.5, 18.6**

Sinh danh sách Migration_File hợp lệ (số ``NNN`` khác nhau, truyền vào ``apply`` theo thứ tự xáo
trộn, dưới dạng ``MigrationSet`` hoặc list), văn bản SQL ngẫu nhiên (có thể chứa ``%``), và một
điểm lỗi tùy chọn: file ``k`` raise lỗi PostgreSQL (``psycopg2.Error`` hoặc lớp con) khi chạy văn
bản file hoặc khi chạy một câu lệnh của ``SESSION_SQL``; hoặc raise exception không phải của
PostgreSQL. Với ``FakeConnection`` (không có server thật), kiểm tra:

- chuỗi sự kiện của connection sau ``connect`` đúng bằng mô hình: mỗi file trước ``k`` là
  ``autocommit=False``, 4 câu ``SESSION_SQL``, một ``execute`` văn bản file không tham số,
  ``commit``; file ``k`` dừng ở câu lệnh lỗi rồi ``rollback`` đúng một lần; không có ``execute``
  nào cho file sau ``k``;
- ``FakeConnection.transactions()``: mỗi nhóm bắt đầu bằng đúng ``SESSION_SQL``;
- kết quả: ``APPLIED`` cho file trước ``k``, ``FAILED`` kèm tên file, SQLSTATE và
  ``message_primary`` cho file ``k``, ``NOT_RUN`` cho file sau ``k``, theo thứ tự ``NNN``;
- exception không phải PostgreSQL được raise lại sau ``rollback``.
"""

# Feature: dwh-phase2-star-schema, Property 5: Mỗi Migration_File một transaction, dừng ở file lỗi

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psycopg2
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_warehouse.migrations import MigrationSet
from dwh_warehouse.models import EmbeddedTarget, MigrationFile
from dwh_warehouse.runner import SERVER_ADDR_SQL, SESSION_SQL, MigrationRunner
from tests.conftest import LOOPBACK_V4, FAKE_PORT, FakeConnect, FakeConnection, make_pg_error

TOKEN = "0123456789abcdef0123456789abcdef"

PG_ERROR_BASES = (
    psycopg2.Error,
    psycopg2.DatabaseError,
    psycopg2.ProgrammingError,
    psycopg2.IntegrityError,
    psycopg2.DataError,
    psycopg2.OperationalError,
    psycopg2.InternalError,
)

SQLSTATE_CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"


@dataclass
class FakeManager:
    token: str | None


class OtherFailure(RuntimeError):
    """Exception không phải của PostgreSQL."""


@dataclass(frozen=True)
class Failure:
    index: int  # vị trí file lỗi trong thứ tự NNN
    stage: int | None  # None: văn bản file; 0..3: câu thứ stage của SESSION_SQL
    kind: str  # "pg" hoặc "other"
    base: type
    pgcode: str
    message: str


_SQL_BODY = st.text(
    alphabet=st.characters(codec="utf-8", exclude_categories=("Cs",)),
    max_size=60,
)


@st.composite
def scenarios(draw: Any) -> tuple[list[MigrationFile], Failure | None, bool]:
    numbers = sorted(draw(st.sets(st.integers(0, 999), min_size=1, max_size=8)))
    files: list[MigrationFile] = []
    for i, n in enumerate(numbers):
        name = f"{n:03d}_m{i}.sql"
        body = draw(_SQL_BODY)
        # Dòng đầu bảo đảm văn bản mỗi file khác nhau và khác mọi câu lệnh của runner.
        sql = f"-- migration {name}\n{body}"
        files.append(MigrationFile(n, name, Path(name), sql, hashlib.sha256(sql.encode("utf-8")).hexdigest()))
    failure: Failure | None = None
    if draw(st.booleans()):
        failure = Failure(
            index=draw(st.integers(0, len(files) - 1)),
            stage=draw(st.one_of(st.none(), st.integers(0, len(SESSION_SQL) - 1))),
            kind=draw(st.sampled_from(("pg", "pg", "pg", "other"))),
            base=draw(st.sampled_from(PG_ERROR_BASES)),
            pgcode=draw(st.text(alphabet=SQLSTATE_CHARS, min_size=5, max_size=5)),
            message=draw(st.text(alphabet=st.characters(codec="utf-8", exclude_categories=("Cs",)), min_size=1, max_size=120)),
        )
    as_set = draw(st.booleans())
    shuffled = draw(st.permutations(files))
    return list(shuffled), failure, as_set


def _server_addr(sql: str, params: Any) -> Any:
    return [(LOOPBACK_V4,)] if sql == SERVER_ADDR_SQL else None


def _expected_events(ordered: list[MigrationFile], failure: Failure | None) -> list[tuple[Any, ...]]:
    events: list[tuple[Any, ...]] = []
    stop = len(ordered) if failure is None else failure.index
    for f in ordered[:stop]:
        events.append(("autocommit", False))
        events.extend(("execute", s, None) for s in SESSION_SQL)
        events.append(("execute", f.sql, None))
        events.append(("commit",))
    if failure is not None:
        f = ordered[failure.index]
        events.append(("autocommit", False))
        n_session = len(SESSION_SQL) if failure.stage is None else failure.stage + 1
        events.extend(("execute", s, None) for s in SESSION_SQL[:n_session])
        if failure.stage is None:
            events.append(("execute", f.sql, None))
        events.append(("rollback",))
    return events


@settings(max_examples=300, deadline=None)
@given(scenarios())
def test_one_transaction_per_file_and_stop_at_failure(
    scenario: tuple[list[MigrationFile], Failure | None, bool],
) -> None:
    shuffled, failure, as_set = scenario
    ordered = sorted(shuffled, key=lambda f: f.number)

    conn = FakeConnection(results=_server_addr)
    exc: BaseException | None = None
    if failure is not None:
        if failure.kind == "pg":
            exc = make_pg_error(failure.pgcode, failure.message, base=failure.base)
        else:
            exc = OtherFailure(failure.message)
        target_file = ordered[failure.index]

        def matcher(sql: str, params: Any) -> bool:
            # Số transaction đã commit cho biết file nào đang chạy.
            if conn.commit_count != failure.index:
                return False
            if failure.stage is None:
                return sql == target_file.sql
            return sql == SESSION_SQL[failure.stage]

        conn.errors = [(matcher, exc)]

    connect = FakeConnect(lambda: conn)
    target = EmbeddedTarget(LOOPBACK_V4, FAKE_PORT, "postgres", "postgres", TOKEN)
    runner = MigrationRunner(target, FakeManager(TOKEN), connect)
    runner.connect()
    start = len(conn.events)
    mset: Any = MigrationSet(tuple(shuffled), ()) if as_set else shuffled

    if failure is not None and failure.kind == "other":
        with pytest.raises(OtherFailure) as info:
            runner.apply(mset)
        assert info.value is exc
        result = None
    else:
        result = runner.apply(mset)

    assert connect.call_count == 1
    events = conn.events[start:]
    assert events == _expected_events(ordered, failure)

    # Mỗi transaction (nhóm câu lệnh kết thúc bằng commit/rollback) bắt đầu bằng SESSION_SQL.
    groups = conn.transactions()[1:]  # nhóm đầu là SELECT inet_server_addr() của connect
    assert all(outcome is not None for _, outcome in groups)
    for stmts, outcome in groups:
        if outcome == "commit":
            assert stmts[: len(SESSION_SQL)] == list(SESSION_SQL)
            assert len(stmts) == len(SESSION_SQL) + 1
        else:
            assert list(SESSION_SQL[: len(stmts)]) == stmts[: len(SESSION_SQL)]
    stop = len(ordered) if failure is None else failure.index
    assert [o for _, o in groups] == ["commit"] * stop + ([] if failure is None else ["rollback"])
    assert conn.rollback_count - 1 == (0 if failure is None else 1)  # trừ rollback của connect

    if result is None:
        return
    assert [a.name for a in result.files] == [f.name for f in ordered]
    assert [a.sha256 for a in result.files] == [f.sha256 for f in ordered]
    for i, (applied, f) in enumerate(zip(result.files, ordered)):
        if failure is None or i < failure.index:
            assert (applied.status, applied.pgcode, applied.message) == ("APPLIED", None, None)
        elif i == failure.index:
            assert applied.status == "FAILED"
            assert applied.name == f.name
            assert applied.pgcode == failure.pgcode
            assert applied.message == failure.message
        else:
            assert (applied.status, applied.pgcode, applied.message) == ("NOT_RUN", None, None)
    assert result.ok == (failure is None)
    if failure is None:
        assert result.failed is None
    else:
        assert result.failed is result.files[failure.index]
