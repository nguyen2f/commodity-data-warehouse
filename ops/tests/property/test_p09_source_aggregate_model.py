"""Property 9: câu tổng hợp nguồn khớp mô hình Python (task 5.8).

Chạy trên Throwaway_PG (loopback, data dir tạm của fixture ``throwaway_pg``); không kết nối CCP_DB,
Persistent_DWH hay đích ngoài. Mỗi ví dụ:

1. Bằng một kết nối **ghi riêng** tới Throwaway_PG: tạo bảng nguồn tổng hợp trong schema có tên ghép
   lúc chạy (không giống tên nguồn thật), chèn dòng sinh ngẫu nhiên, commit.
2. Dựng ``ReconTableSpec`` tổng hợp và chạy câu của ``build_source_statement`` qua ``SourceSession``:
   ``open_readonly`` của Phase 1 (``set_session(readonly)``, xác nhận ``transaction_read_only``,
   ``application_name``) rồi ``EtlSqlSource.register`` + ``ReadOnlySession.query`` (``sql_guard`` thật).
3. So ``SourceAggregate`` với mô hình Python viết riêng trong file này (không gọi lại mã được kiểm).
4. Xóa bảng bằng kết nối ghi.
"""

# Feature: dwh-phase5-operations, Property 9: Câu tổng hợp nguồn bằng mô hình Python

from __future__ import annotations

import secrets as _secrets
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from itertools import count
from types import SimpleNamespace
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from psycopg2 import sql

from dwh_ops.recon_manifest import ReconTable
from dwh_ops.recon_source import APPLICATION_NAME, SourceSession, load_template_text
from dwh_ops.recon_spec import ReconTableSpec, SourceMeasure

pytestmark = pytest.mark.embedded_pg

BASE_TS = datetime(2026, 3, 1, 12, 0, 0)
BASE_DATE = date(2026, 3, 1)
_TABLE_NO = count(1)

# Hậu tố gắn vào mọi tên cột để kiểm identifier có '%', '{', '}', khoảng trắng, nháy kép.
NAME_DECOR = st.sampled_from(["", "%", " {x}", '"q', "%{}%"])


# ---------------------------------------------------------------------------
# Sinh dữ liệu
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Case:
    key_type: str  # "varchar" | "numeric"
    wm_type: str  # "timestamp" | "bigint"
    has_grain: bool
    scales: tuple[int | None, ...]
    decor: str
    rows: tuple[tuple[Any, Any, Any, tuple[Decimal | None, ...]], ...]  # (k, w, g, measures)
    load_start_date: date | None
    watermark: Any  # datetime | int | None


varchar_keys = st.one_of(st.none(), st.text(alphabet="ab ", min_size=0, max_size=3))
numeric_keys = st.one_of(
    st.none(),
    st.decimals(min_value=-5, max_value=5, places=1, allow_nan=False, allow_infinity=False),
)
timestamps = st.one_of(st.none(), st.integers(-4, 4).map(lambda h: BASE_TS + timedelta(hours=h)))
bigints = st.one_of(st.none(), st.integers(-4, 4).map(lambda v: 1000 + v))
grains = st.one_of(st.none(), st.integers(-3, 3).map(lambda d: BASE_DATE + timedelta(days=d)))
measure_values = st.one_of(
    st.none(),
    st.decimals(min_value=-100000, max_value=100000, places=4, allow_nan=False, allow_infinity=False),
)


@st.composite
def cases(draw: st.DrawFn) -> Case:
    key_type = draw(st.sampled_from(["varchar", "numeric"]))
    wm_type = draw(st.sampled_from(["timestamp", "bigint"]))
    # Bảng không có Fact_Grain_Date dùng cột watermark cho {g} và so với CAST(... AS date) (cùng quy ước
    # khung SQL Phase 3), nên chỉ kiểu watermark TIMESTAMP hợp lệ khi không có Fact_Grain_Date.
    has_grain = True if wm_type == "bigint" else draw(st.booleans())
    scales = tuple(draw(st.lists(st.sampled_from([None, 0, 1, 2, 4]), min_size=0, max_size=3)))
    keys = varchar_keys if key_type == "varchar" else numeric_keys
    wms = timestamps if wm_type == "timestamp" else bigints
    row = st.tuples(
        keys,
        wms,
        grains if has_grain else st.none(),
        st.tuples(*[measure_values for _ in scales]),
    )
    rows = tuple(draw(st.lists(row, min_size=0, max_size=25)))
    lsd = draw(st.one_of(st.none(), st.integers(-2, 2).map(lambda d: BASE_DATE + timedelta(days=d))))
    watermark = draw(wms)
    return Case(key_type, wm_type, has_grain, scales, draw(NAME_DECOR), rows, lsd, watermark)


# ---------------------------------------------------------------------------
# Mô hình Python (độc lập với mã được kiểm)
# ---------------------------------------------------------------------------


def _key_text(k: Any) -> str | None:
    if k is None:
        return None
    if isinstance(k, Decimal):
        return str(k)  # numeric không bao giờ có dạng text rỗng
    return k


def model(case: Case) -> dict[str, Any]:
    lsd = case.load_start_date if case.has_grain else None
    scope = before = empty = late = 0
    distinct: set[Any] = set()
    sums = [Decimal(0) for _ in case.scales]
    for k, w, g, ms in case.rows:
        in_scope = lsd is None or g is None or g >= lsd
        if not in_scope:
            before += 1
            continue
        scope += 1
        text = _key_text(k)
        if text is None or len(text) == 0:
            empty += 1
        else:
            distinct.add(k)  # Decimal: so theo giá trị như numeric của PostgreSQL
            for i, (v, scale) in enumerate(zip(ms, case.scales)):
                if v is None:
                    continue
                if scale is not None:
                    v = v.quantize(Decimal(1).scaleb(-scale), rounding=ROUND_HALF_UP)
                sums[i] += v
        if case.watermark is not None and w is not None and w > case.watermark:
            late += 1
    return {
        "scope_rows": scope,
        "before_lsd_rows": before,
        "empty_key_rows": empty,
        "distinct_keys": len(distinct),
        "late_rows": late,
        "measures": {f"q{i + 1}": s for i, s in enumerate(sums)},
    }


# ---------------------------------------------------------------------------
# Fixture: kết nối ghi riêng + phiên nguồn read-only, cùng Throwaway_PG
# ---------------------------------------------------------------------------


@dataclass
class Env:
    write_conn: Any
    session: SourceSession
    schema: str
    reused: Any


@pytest.fixture(scope="module")
def env(throwaway_pg: Any, reused: Any) -> Iterator[Env]:
    schema = "p9synth_" + _secrets.token_hex(4)
    write_conn = throwaway_pg.connect(application_name="dwh_phase5_p9_writer")
    write_conn.autocommit = True
    with write_conn.cursor() as cur:
        cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    t = throwaway_pg._target  # host/cổng loopback của Throwaway_PG
    cfg = SimpleNamespace(
        ccp=reused.connection.DbTarget(host=t.host, port=t.port, dbname=t.dbname, user=t.user, password=""),
        secrets=(),
    )
    session = SourceSession(config=cfg, reused=reused, template_text=load_template_text())
    try:
        session.open()
        yield Env(write_conn, session, schema, reused)
    finally:
        session.close()
        try:
            with write_conn.cursor() as cur:
                cur.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
        finally:
            write_conn.close()


def test_session_is_read_only_with_ops_application_name(env: Env) -> None:
    info = env.session._session.info
    assert info.session_settings["transaction_read_only"] == "on"
    assert info.session_settings["application_name"] == APPLICATION_NAME


# ---------------------------------------------------------------------------
# Property
# ---------------------------------------------------------------------------


def _create_and_fill(env: Env, case: Case, table: str, cols: dict[str, Any]) -> None:
    key_sql = "character varying(10)" if case.key_type == "varchar" else "numeric"
    wm_sql = "timestamp without time zone" if case.wm_type == "timestamp" else "bigint"
    defs = [
        sql.SQL("{} {}").format(sql.Identifier(cols["k"]), sql.SQL(key_sql)),
        sql.SQL("{} {}").format(sql.Identifier(cols["w"]), sql.SQL(wm_sql)),
    ]
    if case.has_grain:
        defs.append(sql.SQL("{} date").format(sql.Identifier(cols["g"])))
    defs += [sql.SQL("{} numeric").format(sql.Identifier(c)) for c in cols["m"]]
    names = [cols["k"], cols["w"], *([cols["g"]] if case.has_grain else []), *cols["m"]]
    ident_t = sql.Identifier(env.schema, table)
    with env.write_conn.cursor() as cur:
        cur.execute(sql.SQL("CREATE TABLE {} ({})").format(ident_t, sql.SQL(", ").join(defs)))
        for k, w, g, ms in case.rows:
            values = [k, w, *([g] if case.has_grain else []), *ms]
            # Giá trị ghép bằng sql.Literal (không bind param) để '%' trong identifier không bị driver
            # hiểu là placeholder.
            cur.execute(
                sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
                    ident_t,
                    sql.SQL(", ").join(sql.Identifier(n) for n in names),
                    sql.SQL(", ").join(sql.Literal(v) for v in values),
                )
            )


@settings(
    max_examples=100,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
@given(case=cases())
def test_source_aggregate_matches_python_model(env: Env, case: Case) -> None:
    """**Validates: Requirements 9.5, 9.6**"""
    table = f"synth_t{next(_TABLE_NO)}"
    d = case.decor
    cols = {
        "k": f"kc{d}",
        "w": f"wc{d}",
        "g": f"gc{d}",
        "m": [f"mv{i + 1}{d}" for i in range(len(case.scales))],
    }
    wm_cast = env.reused.cast_type_sql("timestamp without time zone" if case.wm_type == "timestamp" else "bigint")
    if case.watermark is None:
        wm_text = None
    elif case.wm_type == "timestamp":
        wm_text = case.watermark.isoformat(sep=" ")
    else:
        wm_text = str(case.watermark)
    spec = ReconTableSpec(
        table=ReconTable(
            dwh_table="fact_synth",
            kind="FACT",
            key="synth_id",
            surrogate_key="synth_key",
            measures=tuple(f"q{i + 1}" for i in range(len(case.scales))),
        ),
        logical="synth_logical",
        schema=env.schema,
        source_table=table,
        key_column=cols["k"],
        watermark_column=cols["w"],
        watermark_cast=wm_cast,
        grain_column=cols["g"] if case.has_grain else None,
        measures=tuple(
            SourceMeasure(alias=f"m{i + 1}", source_column=cols["m"][i], dwh_column=f"q{i + 1}", scale=s)
            for i, s in enumerate(case.scales)
        ),
    )
    _create_and_fill(env, case, table, cols)
    try:
        agg = env.session.aggregate(spec, load_start_date=case.load_start_date, watermark_value=wm_text)
    finally:
        with env.write_conn.cursor() as cur:
            cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(env.schema, table)))

    expected = model(case)
    actual = {
        "scope_rows": agg.scope_rows,
        "before_lsd_rows": agg.before_lsd_rows,
        "empty_key_rows": agg.empty_key_rows,
        "distinct_keys": agg.distinct_keys,
        "late_rows": agg.late_rows,
        "measures": dict(agg.measures),
    }
    assert actual == expected
