"""Integration test read-only trên CCP DEV (task 27.7).

Chỉ chạy khi:

- có Env_File ``f:\\commodity-data-warehouse\\.env`` (kiểm tra bằng ``Path.exists``, không đọc
  nội dung ở mức module), và
- đặt ``DWH_RUN_INTEGRATION=1`` (marker ``integration`` trong ``tests/conftest.py``).

Quy ước:

- Cấu hình nạp bằng ``config.load_config``; không in giá trị nào của cấu hình (host, user,
  password...). ``ConfigError``/``SourceUnavailable`` chỉ mang tên biến hoặc thông điệp đã mask.
- Mọi truy vấn khám phá đi qua ``ReadOnlySession.query`` (trực tiếp hoặc qua collector,
  profiler, keys, relationships, code_values). Ngoại lệ duy nhất là test ``INSERT``: câu lệnh
  được đưa vào đường ``GuardedCursor`` để xác nhận guard chặn trước khi tới DB.
- Không có giá trị thực (host, số dòng, mốc, giá trị ``allcode``) trong mã nguồn. Mốc so sánh
  lấy từ ``.env`` qua ``AppConfig.baseline``; mốc chưa đặt (``BASELINE_NOT_SET``) thì bỏ qua
  phần so sánh.
- Kiểm tra có thể dính tới giá trị dữ liệu được tính thành ``bool`` trước khi ``assert`` để
  thông báo lỗi của pytest không in giá trị dữ liệu.
- Một phiên read-only duy nhất cho cả session pytest; fixture đóng phiên khi kết thúc.

Validates: Requirements 2.5, 2.8, 2.9, 4.1, 4.2, 4.3, 5.1, 5.2, 5.3, 6.1, 6.2, 7.4, 8.4, 11.1
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from dwh_discovery import (
    baseline as baseline_mod,
    code_values,
    collectors,
    keys,
    pii,
    profiler,
    relationships,
    sql_catalog,
)
from dwh_discovery.config import AppConfig, ConfigError, load_config
from dwh_discovery.connection import (
    APPLICATION_NAME,
    LOCK_TIMEOUT,
    QID_VERSION,
    STATEMENT_TIMEOUT,
    GuardedCursor,
    GuardedCursorProxy,
    QueryTimeout,
    ReadOnlySession,
    SourceUnavailable,
    open_readonly,
)
from dwh_discovery.ddl_builder import build_ddl, quote_ident
from dwh_discovery.models import RelationInfo, Relationship, TableInfo
from dwh_discovery.sql_guard import GuardViolation

# discovery/tests/integration/<file> -> parents[3] = thư mục gốc commodity-data-warehouse
REPO_ROOT = Path(__file__).resolve().parents[3]
ENV_PATH = REPO_ROOT / ".env"

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not ENV_PATH.exists(), reason="không có Env_File .env"),
]

Q12_TABLES = ("commodity", "ordershist")

Q04_COLUMNS = frozenset({
    "relid", "rel_name", "reltuples", "has_stats",
    "n_live_tup", "n_dead_tup", "n_tup_ins", "n_tup_upd", "n_tup_del",
    "last_vacuum", "last_autovacuum", "last_analyze", "last_autoanalyze",
    "total_bytes", "heap_bytes", "index_bytes",
})

# Câu lệnh ghi cố ý; tên bảng không tồn tại và câu lệnh không bao giờ được gửi tới DB.
FORBIDDEN_INSERT = "INSERT INTO dwh_guard_probe (probe_col) VALUES (1)"


# ---------------------------------------------------------------------------
# Fixtures (một phiên read-only cho cả session pytest)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def cfg() -> AppConfig:
    try:
        return load_config(ENV_PATH)
    except ConfigError as exc:  # chỉ chứa tên biến, không chứa giá trị
        pytest.fail(f"cấu hình không hợp lệ: {exc}", pytrace=False)


@pytest.fixture(scope="session")
def session(cfg: AppConfig) -> Iterator[ReadOnlySession]:
    try:
        s = open_readonly(cfg.ccp, secrets=cfg.secrets)
    except SourceUnavailable as exc:  # thông điệp đã mask
        pytest.fail(f"không mở được phiên read-only: {exc}", pytrace=False)
    try:
        yield s
    finally:
        s.close()


@pytest.fixture(scope="session")
def inventory(session: ReadOnlySession, cfg: AppConfig) -> list[RelationInfo]:
    """Q01 + Q04 (+ Q04P, Q05) cho toàn schema; Q10 chỉ cho Core_Tables."""
    inv = collectors.collect_inventory(session, cfg.source_schema)
    collectors.apply_exact_counts(session, [r for r in inv if r.is_core])
    return inv


@pytest.fixture(scope="session")
def core(session: ReadOnlySession, cfg: AppConfig, inventory: list[RelationInfo]) -> dict[str, TableInfo]:
    """Q02, Q02D, Q03, Q05, Q06, Q07 cho các Core_Tables có mặt."""
    present, _missing = collectors.split_core_tables(inventory)
    return collectors.collect_core_tables(session, cfg.source_schema, present, inventory=inventory)


@pytest.fixture(scope="session")
def accounts_profiled(session: ReadOnlySession, core: dict[str, TableInfo]) -> TableInfo:
    """``accounts`` sau PII classifier và profiling Q11 ``FULL`` (không lấy mẫu)."""
    if "accounts" not in core:
        pytest.fail("Core_Tables accounts không có trong SOURCE_SCHEMA", pytrace=False)
    table = core["accounts"]
    pii.apply_pii(table)
    profiler.profile_table(session, table, large=False)
    return table


def _rel_by_name(inventory: list[RelationInfo]) -> dict[str, RelationInfo]:
    return {r.name: r for r in inventory}


# ---------------------------------------------------------------------------
# Phiên read-only (Req 2.3, 2.5, 2.8)
# ---------------------------------------------------------------------------


def test_session_is_read_only(session: ReadOnlySession) -> None:
    info = session.info
    assert info is not None
    settings = info.session_settings
    assert settings.get("transaction_read_only", "").strip().lower() == "on"
    assert settings.get("default_transaction_read_only", "").strip().lower() == "on"
    assert settings.get("statement_timeout", "").strip() == STATEMENT_TIMEOUT
    assert settings.get("lock_timeout", "").strip() == LOCK_TIMEOUT
    assert settings.get("application_name", "").strip() == APPLICATION_NAME


def test_is_superuser_recorded(session: ReadOnlySession) -> None:
    info = session.info
    assert info is not None
    assert "is_superuser" in info.session_settings
    # Chỉ ghi nhận (Req 2.8); không có nhánh nào phụ thuộc giá trị này.
    assert info.is_superuser in (True, False)


def test_version_database_and_time_recorded(session: ReadOnlySession) -> None:
    info = session.info
    assert info is not None
    assert bool(info.dbname)
    assert bool(info.version)
    assert bool(info.server_version)
    assert info.discovered_at is not None
    # Phiên vẫn dùng được qua API duy nhất của collector.
    rows = session.query(QID_VERSION)
    assert len(rows) == 1


# ---------------------------------------------------------------------------
# Q01 + mốc môi trường (Req 2.9, 4.1)
# ---------------------------------------------------------------------------


def test_q01_inventory_matches_baseline(
    session: ReadOnlySession, cfg: AppConfig, inventory: list[RelationInfo]
) -> None:
    assert inventory, "Q01 không trả relation nào trong SOURCE_SCHEMA"
    assert all(r.schema == cfg.source_schema for r in inventory)
    assert all(r.kind in ("table", "partitioned_table", "view", "matview", "foreign_table")
               for r in inventory)

    table_count = baseline_mod.count_tables(inventory)
    assert table_count > 0
    diffs = baseline_mod.compare(
        table_count,
        session.info.server_version if session.info else None,
        cfg.baseline,
        partition_child_count=baseline_mod.count_partition_children(inventory),
    )
    assert [d.metric for d in diffs] == ["TABLE_COUNT", "PG_VERSION"]
    checked = [d for d in diffs if d.status != "BASELINE_NOT_SET"]
    if not checked:
        pytest.skip("mốc CCP_BASELINE_TABLE_COUNT và BASELINE_PG_VERSION chưa đặt trong .env")
    for d in checked:
        matched = d.status == "MATCH"
        assert matched, f"{d.metric} khác mốc trong .env: {d.note}"


def test_all_core_tables_present(inventory: list[RelationInfo]) -> None:
    _present, missing = collectors.split_core_tables(inventory)
    assert missing == [], f"Core_Tables vắng mặt trong SOURCE_SCHEMA: {', '.join(missing)}"


# ---------------------------------------------------------------------------
# Q02–Q07, Q02D cho 8 Core_Tables (Req 4.2, 4.3, 6.1, 6.2)
# ---------------------------------------------------------------------------


def test_core_table_metadata(core: dict[str, TableInfo]) -> None:
    assert list(core) == [t for t in collectors.CORE_TABLES if t in core]
    assert set(core) == set(collectors.CORE_TABLES)

    for name, table in core.items():
        # Q02: cột theo ordinal_position, đủ thuộc tính kiểu.
        assert table.columns, f"{name}: Q02 không trả cột"
        ordinals = [c.ordinal for c in table.columns]
        assert ordinals == sorted(set(ordinals)), f"{name}: ordinal_position không tăng dần"
        assert all(c.data_type for c in table.columns), f"{name}: thiếu data_type"
        col_names = [c.name for c in table.columns]
        col_set = set(col_names)

        # Q02D: cùng tập cột, cùng thứ tự với Q02.
        attr_names = [a.name for a in sorted(table.attributes, key=lambda a: a.attnum)]
        assert attr_names == col_names, f"{name}: Q02D khác Q02"
        assert all(a.type_sql for a in table.attributes), f"{name}: Q02D thiếu type_sql"

        # Q03: comment cột chỉ gắn cho cột có thật.
        assert table.comment is None or isinstance(table.comment, str)

        # Q05: constraint có định nghĩa pg_get_constraintdef, cột thuộc bảng.
        for con in table.constraints:
            assert con.type in ("p", "u", "c", "f")
            assert con.definition, f"{name}.{con.name}: thiếu định nghĩa"
            assert set(con.columns) <= col_set, f"{name}.{con.name}: cột lạ"
            if con.type == "f":
                assert con.ref_table, f"{name}.{con.name}: FK thiếu bảng tham chiếu"
                assert len(con.ref_columns) == len(con.columns)
        assert sum(1 for c in table.constraints if c.type == "p") <= 1

        # Q06: index có định nghĩa, phương thức; cột không phải biểu thức thuộc bảng.
        for ix in table.indexes:
            assert ix.definition, f"{name}.{ix.name}: thiếu pg_get_indexdef"
            assert ix.method, f"{name}.{ix.name}: thiếu phương thức index"
            assert {c for c in ix.columns if c is not None} <= col_set
            if ix.is_primary:
                assert ix.is_unique
                assert any(c.type == "p" for c in table.constraints)

        # Q07 (+ identity, nextval): sequence gắn cột có thật.
        for seq in table.sequences:
            assert seq.column in col_set
            assert seq.kind in ("OWNED", "IDENTITY", "DEFAULT_NEXTVAL")


# ---------------------------------------------------------------------------
# Q04 thống kê và kích thước (Req 5.1, 5.2, 5.3)
# ---------------------------------------------------------------------------


def test_q04_has_all_stat_columns(
    session: ReadOnlySession, cfg: AppConfig, inventory: list[RelationInfo]
) -> None:
    rows = session.query(collectors.QID_TABLE_STATS, {"schema": cfg.source_schema})
    assert rows
    for row in rows:
        missing = Q04_COLUMNS - set(row)
        assert not missing, f"Q04 thiếu cột: {sorted(missing)}"

    by_name = {str(r.get("rel_name")) for r in rows}
    rels = _rel_by_name(inventory)
    for name in collectors.CORE_TABLES:
        if name not in rels:
            continue
        assert name in by_name, f"Q04 không có dòng cho {name}"
        stats = rels[name].stats
        assert stats is not None, f"{name}: thiếu TableStats"
        sizes_ok = (
            stats.total_bytes >= 0 and stats.heap_bytes >= 0 and stats.index_bytes >= 0
            and stats.total_bytes >= stats.heap_bytes and stats.total_bytes >= stats.index_bytes
        )
        assert sizes_ok, f"{name}: kích thước Q04 không nhất quán"


# ---------------------------------------------------------------------------
# Q10 đếm chính xác (Req 5.1)
# ---------------------------------------------------------------------------


def test_q10_exact_counts_for_core_tables(inventory: list[RelationInfo]) -> None:
    core_rels = [r for r in inventory if r.is_core]
    assert core_rels
    for rel in core_rels:
        plan = collectors.plan_row_count(rel, True)
        if not plan.run_exact:
            assert rel.row_count_method == plan.method, f"{rel.name}: phương pháp sai kế hoạch"
            continue
        assert rel.row_count_method in ("EXACT", "TIMEOUT"), f"{rel.name}: Q10 không chạy"
        if rel.row_count_method == "EXACT":
            count_ok = rel.row_count is not None and rel.row_count >= 0
            assert count_ok, f"{rel.name}: số đếm Q10 không hợp lệ"
            assert rel.size_class == collectors.size_class_for_rows(rel.row_count)
            if rel.stats is not None:
                assert rel.stats.storage_per_row is not None
        else:
            assert rel.row_count is None


# ---------------------------------------------------------------------------
# Q11 FULL trên accounts + Q09 pg_stats (Req 8.1, 8.4)
# ---------------------------------------------------------------------------


def test_q11_full_profile_on_accounts(accounts_profiled: TableInfo) -> None:
    table = accounts_profiled
    assert table.columns
    for col in table.columns:
        p = col.profile
        assert p.method == "FULL", f"accounts.{col.name}: {p.method} (yêu cầu FULL trong statement_timeout)"
        counts_ok = (
            p.total_rows is not None and p.total_rows >= 0
            and p.null_count is not None and 0 <= p.null_count <= p.total_rows
        )
        assert counts_ok, f"accounts.{col.name}: số đếm null không nhất quán"
        if p.distinct_na:
            assert p.distinct_count is None
        else:
            distinct_ok = (
                p.distinct_count is not None
                and 0 <= p.distinct_count <= p.total_rows - p.null_count
            )
            assert distinct_ok, f"accounts.{col.name}: số giá trị phân biệt không nhất quán"
        if col.is_pii:
            assert p.minmax_status == "SKIPPED_PII"
            no_values = p.min_value is None and p.max_value is None and p.observed_values is None
            assert no_values, f"accounts.{col.name}: cột PII còn giữ giá trị"
        else:
            assert p.minmax_status in ("VALUE", "N/A")
            if p.minmax_status == "N/A":
                assert p.min_value is None and p.max_value is None


def test_q09_pg_stats_kept_separate(
    session: ReadOnlySession, cfg: AppConfig, accounts_profiled: TableInfo
) -> None:
    table = accounts_profiled
    before = {c.name: (c.profile.total_rows, c.profile.null_count, c.profile.distinct_count)
              for c in table.columns}
    rows = session.query(profiler.PG_STATS_QID, {"schema": cfg.source_schema, "tables": [table.name]})
    profiler.apply_pg_stats(table, rows)
    after = {c.name: (c.profile.total_rows, c.profile.null_count, c.profile.distinct_count)
             for c in table.columns}
    unchanged = before == after
    assert unchanged, "pg_stats ghi đè số đo toàn bảng"
    for col in table.columns:
        st = col.profile.pg_stats
        if st is None:
            continue
        frac_ok = st.null_frac is None or 0.0 <= st.null_frac <= 1.0
        assert frac_ok, f"accounts.{col.name}: null_frac ngoài [0, 1]"
        if col.is_pii:
            assert st.most_common_vals is None, f"accounts.{col.name}: MCV của cột PII"


# ---------------------------------------------------------------------------
# Q12 trên commodity và ordershist (Req 6.7)
# ---------------------------------------------------------------------------


def _q12_combos(table: TableInfo) -> list[tuple[str, ...]]:
    combos: list[tuple[str, ...]] = []
    pk = next((c for c in table.constraints if c.type == "p"), None)
    if pk is not None and 1 <= len(pk.columns) <= keys.MAX_KEY_ARITY:
        combos.append(tuple(pk.columns))
    kc = keys.classify_key_columns(table)
    for col in kc.ordered:
        if (col,) not in combos:
            combos.append((col,))
            break
    return combos


@pytest.mark.parametrize("table_name", Q12_TABLES)
def test_q12_key_uniqueness(
    session: ReadOnlySession,
    core: dict[str, TableInfo],
    inventory: list[RelationInfo],
    table_name: str,
) -> None:
    if table_name not in core:
        pytest.fail(f"Core_Tables {table_name} không có trong SOURCE_SCHEMA", pytrace=False)
    table = core[table_name]
    combos = _q12_combos(table)
    if not combos:
        pytest.skip(f"{table_name}: không có PK ≤ 3 cột hay cột ứng viên khóa đo được")

    exprs = [e for combo in combos
             for e in (keys.KeyExpr("NULL_ROWS", combo), keys.KeyExpr("DISTINCT", combo))]
    batch = sql_catalog.build_exprs([sql_catalog.Expr(e.catalog_kind(), e.columns) for e in exprs])
    try:
        rows = session.query(
            keys.KEY_QID,
            idents={"schema": table.schema, "table": table.name},
            fragments={"exprs": batch.fragment},
        )
    except QueryTimeout:
        rel = _rel_by_name(inventory).get(table_name)
        large = rel is not None and collectors.is_large_table(rel)
        assert large, f"{table_name}: Q12 timeout trên bảng không phải Large_Table"
        pytest.skip(f"{table_name}: Q12 toàn bảng vượt statement_timeout (Large_Table)")

    assert len(rows) == 1
    row = rows[0]
    total = row.get("total")
    assert total is not None
    values = {e: row.get(a) for a, e in zip(batch.aliases, exprs)}
    pk = next((c for c in table.constraints if c.type == "p"), None)
    for combo in combos:
        null_rows = values[keys.KeyExpr("NULL_ROWS", combo)]
        distinct = values[keys.KeyExpr("DISTINCT", combo)]
        result = keys.evaluate_key(int(total), int(null_rows), int(distinct), combo)
        consistent = (
            0 <= result.null_rows <= result.total and 0 <= result.distinct <= result.total
        )
        assert consistent, f"{table_name}{combo}: số đo Q12 không nhất quán"
        if pk is not None and list(combo) == list(pk.columns):
            pk_unique = result.null_rows == 0 and result.distinct == result.total
            assert pk_unique, f"{table_name}: PK không duy nhất theo Q12"
            assert result.is_candidate_key or result.total == 0


# ---------------------------------------------------------------------------
# Q13 orphan check cho một quan hệ có Key_Side_Column (Req 7.4)
# ---------------------------------------------------------------------------


def _orphan_candidates(core: dict[str, TableInfo]) -> list[Relationship]:
    rels = relationships.physical_fks(core) + relationships.inferred_pairs(core)
    cands = [
        r for r in relationships.select_for_orphan_check(rels)
        if len(r.from_columns) == 1 and len(r.to_columns) == 1
        and r.from_table in core and r.to_table in core
    ]
    cands.sort(key=lambda r: (
        collectors.is_large_table(core[r.from_table]),
        r.kind != "FK",
        r.from_table, r.from_columns[0], r.to_table, r.to_columns[0],
    ))
    return cands


def test_q13_orphan_check_on_key_side_relationship(
    session: ReadOnlySession, core: dict[str, TableInfo]
) -> None:
    cands = _orphan_candidates(core)
    if not cands:
        pytest.skip("không có quan hệ một cột có Key_Side_Column giữa Core_Tables")
    rel = cands[0]
    assert rel.key_side
    if rel.kind == "INFERRED":
        assert relationships.key_side(core[rel.to_table], rel.to_columns[0]) is not None

    relationships.run_orphan_checks(session, [rel], core)
    assert rel.orphan_method in ("FULL", "SAMPLED", "TIMEOUT")
    if collectors.is_large_table(core[rel.from_table]):
        assert rel.orphan_method != "FULL"
    if rel.orphan_method == "TIMEOUT":
        assert rel.orphan_rows is None and rel.orphan_ratio is None
        return
    counts_ok = (
        rel.child_rows is not None and rel.non_null_rows is not None and rel.orphan_rows is not None
        and 0 <= rel.orphan_rows <= rel.non_null_rows <= rel.child_rows
    )
    assert counts_ok, "số đo Q13 không nhất quán"
    if rel.non_null_rows:
        ratio_ok = rel.orphan_ratio is not None and 0.0 <= rel.orphan_ratio <= 1.0
        assert ratio_ok, "orphan_ratio ngoài [0, 1]"
    else:
        assert rel.orphan_ratio is None


# ---------------------------------------------------------------------------
# Q15–Q18 trên allcode (Req 10.1–10.4)
# ---------------------------------------------------------------------------


def test_q15_to_q18_on_allcode(
    session: ReadOnlySession, cfg: AppConfig, core: dict[str, TableInfo]
) -> None:
    start = len(session.timings)
    snap, mappings = code_values.collect_allcode(session, cfg.source_schema, core)
    ran = [qid for qid, _ in session.timings[start:]]

    assert ran and ran[0] == code_values.QID_FIND_ALLCODE
    assert snap.location is not None, snap.note or "không tìm thấy allcode"
    assert snap.location[0] == cfg.source_schema

    # Q16 đọc cấu trúc cột trước mọi truy vấn dữ liệu của allcode (Req 10.1).
    assert code_values.QID_ALLCODE_COLUMNS in ran
    i16 = ran.index(code_values.QID_ALLCODE_COLUMNS)
    data_qids = (code_values.QID_ALLCODE_NAMES, code_values.QID_ALLCODE_VALUES)
    assert all(ran.index(q) > i16 for q in data_qids if q in ran)

    lower_cols = {c.lower() for c in snap.columns}
    assert {"cdname", "cdval"} <= lower_cols, snap.note or "allcode thiếu cdname/cdval"
    assert code_values.QID_ALLCODE_NAMES in ran

    names_ok = all(isinstance(t, str) and isinstance(n, str) and n for t, n in snap.names)
    assert names_ok, "Q17 trả cặp (cdtype, cdname) không hợp lệ"
    name_keys = {n.upper() for _, n in snap.names}

    for m in mappings:
        assert m.status in ("MAPPED", "AMBIGUOUS", "UNMAPPED_CODE")
        if m.status == "UNMAPPED_CODE":
            assert m.cdname is None
        else:
            known = m.cdname is not None and m.cdname.upper() in name_keys
            assert known, f"{m.table}.{m.column}: cdname không có trong Q17"
            assert (len(m.cdtypes) == 1) == (m.status == "MAPPED")

    matched = {m.cdname.upper() for m in mappings if m.cdname is not None}
    if matched:
        assert code_values.QID_ALLCODE_VALUES in ran
        values_ok = all(v.cdname.upper() in matched and isinstance(v.cdval, str) for v in snap.values)
        assert values_ok, "Q18 trả giá trị ngoài các cdname đã khớp"
        return

    # Không cột nào khớp cdname: vẫn kiểm Q18 với một cdname lấy từ Q17.
    if not snap.names:
        pytest.skip("allcode không có cdname nào để kiểm Q18")
    col_rows = session.query(
        code_values.QID_ALLCODE_COLUMNS,
        {"schema": snap.location[0], "tables": [snap.location[1]]},
    )
    cmap = code_values.resolve_allcode_columns(col_rows)
    assert cmap is not None
    probe = snap.names[0][1].upper()
    rows = session.query(
        code_values.QID_ALLCODE_VALUES,
        {"names": [probe]},
        {"schema": snap.location[0], "allcode_table": snap.location[1],
         "cdname": cmap.cdname, "cdval": cmap.cdval},
        {"cols": sql_catalog.column_list(cmap.present())},
    )
    assert rows, "Q18 không trả dòng cho cdname lấy từ Q17"
    rows_ok = all(str(r.get(cmap.cdname) or "").upper() == probe for r in rows)
    assert rows_ok, "Q18 trả dòng ngoài cdname yêu cầu"


# ---------------------------------------------------------------------------
# DDL dựng từ kết quả thật (Req 11.1)
# ---------------------------------------------------------------------------


def test_ddl_from_live_catalog_has_all_columns_in_order(
    core: dict[str, TableInfo], inventory: list[RelationInfo]
) -> None:
    rels = _rel_by_name(inventory)
    for name, table in core.items():
        rel = rels.get(name)
        bundle = build_ddl(table, partkey=rel.partkey if rel is not None else None)
        assert bundle.source_tag == "LIVE"
        ddl = bundle.create_table
        assert ddl.startswith("CREATE TABLE ")
        assert ddl.rstrip().endswith(";")

        attrs = sorted(table.attributes, key=lambda a: a.attnum)
        assert len(attrs) == len(table.columns), f"{name}: số cột DDL khác Q02"
        pos = 0
        for a in attrs:
            marker = f"\n    {quote_ident(a.name)} {a.type_sql}"
            idx = ddl.find(marker, pos)
            assert idx >= 0, f"{name}.{a.name}: thiếu hoặc sai thứ tự trong DDL"
            pos = idx + len(marker)
        for con in table.constraints:
            assert f"CONSTRAINT {quote_ident(con.name)} " in ddl, f"{name}.{con.name}: thiếu trong DDL"
        assert len(bundle.indexes) == len(table.indexes)
        if rel is not None and rel.partkey:
            assert f"PARTITION BY {rel.partkey}" in ddl


# ---------------------------------------------------------------------------
# Guard chặn INSERT trước khi tới DB (Req 3.1, 3.2)
# ---------------------------------------------------------------------------


class _RecordingCursor:
    """Bọc cursor thật: ``mogrify`` dùng driver thật, ``execute`` chỉ ghi lại (không gửi)."""

    def __init__(self, real: object) -> None:
        self._real = real
        self.executed: list[object] = []

    def mogrify(self, query: object, vars: object = None) -> object:
        return self._real.mogrify(query, vars)  # type: ignore[attr-defined]

    def execute(self, query: object, vars: object = None) -> None:
        self.executed.append(query)


def test_insert_blocked_by_guard_before_reaching_db(session: ReadOnlySession) -> None:
    conn = session._conn  # kết nối thật của phiên đã xác nhận read-only
    assert conn is not None
    cur = conn.cursor()
    try:
        assert isinstance(cur, GuardedCursor)

        # 1. Đường GuardedCursor thật: bị từ chối, driver chưa nhận câu lệnh nào.
        with pytest.raises(GuardViolation) as ei:
            cur.execute(FORBIDDEN_INSERT)
        assert "INSERT" in ei.value.reason
        assert cur.query is None, "câu lệnh đã được gửi tới driver"

        # 2. Cùng đường guard (mogrify thật → sql_guard → execute) với execute ghi lại.
        recorder = _RecordingCursor(cur)
        proxy = GuardedCursorProxy(recorder, session.secrets)
        with pytest.raises(GuardViolation):
            proxy.execute(FORBIDDEN_INSERT)
        assert recorder.executed == []
        proxy.execute("SELECT 1")  # đối chứng: câu hợp lệ đi qua guard (chỉ ghi lại)
        assert len(recorder.executed) == 1
    finally:
        cur.close()

    # Phiên vẫn dùng được sau khi guard từ chối.
    assert len(session.query(QID_VERSION)) == 1
