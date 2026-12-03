"""Unit test trên Migration_Set thật và Schema_Manifest (Req 1.4, 3.9, 16.1, 16.5).

Chỉ phân tích tĩnh (không Embedded_PG):

- ``load_migration_set`` + ``lint`` trên 9 Migration_File thật (``001``–``009``): không vi phạm, không finding.
- ``INSERT`` chỉ có trong ``004``–``006`` và chỉ vào ``dwh.dim_*`` (Req 1.4).
- ``007`` (View_Migration của Phase 4, schema ``mart``) chỉ có ``CREATE``/``COMMENT``, không ``INSERT``.
- ``008`` (Change_Migration, bảng ``etl.etl_change_watermark``) chỉ có ``CREATE``/``COMMENT``, không ``INSERT``.
- ``009`` (nới cột, PA-UC-14) chỉ có ``ALTER TABLE dwh.<bảng> ALTER COLUMN <cột> TYPE character varying(n)``;
  mỗi cột được nới khớp kiểu trong Schema_Manifest và không hẹp hơn kiểu khai báo ở ``003``.
- Mọi ``CHECK`` trong ``001``–``003`` chỉ tham chiếu Technical_Column/Derived_Column (theo phân loại
  mẫu dựng trong test từ ``schema_manifest.json``) hoặc cột của bảng ``etl`` (Req 3.9).
- Tập bảng và cột (theo thứ tự) trong ``CREATE TABLE`` khớp ``schema_manifest.json``.
- Migration_File và Schema_Manifest không chứa tên schema nguồn, ``<core_table>.<cột>`` hay literal
  bằng giá trị mã. Các tên này đọc lúc chạy từ Phase1_Snapshot nên file test không chứa tên nguồn;
  thiếu Phase1_Snapshot thì bỏ qua các kiểm tra đó. Thông báo lỗi chỉ ghi file và dòng.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from typing import Any

import pytest

from dwh_warehouse.migrations import REQUIRED_PREFIX, lint_migration_set, load_migration_set
from dwh_warehouse.models import MigrationFile
from dwh_warehouse.paths import MANIFEST_PATH, MIGRATIONS_DIR, SNAPSHOT_PATH
from dwh_warehouse.sql_lexer import Token, split_statements, string_literals, tokenize

VIEW_FILES = ("007_create_analytics_views.sql",)
TECH_FILES = ("008_create_change_watermark.sql",)
WIDEN_FILES = ("009_widen_source_key_columns.sql",)
EXPECTED_FILES = (
    *REQUIRED_PREFIX,
    "004_seed_unknown_members.sql",
    "005_seed_dim_date.sql",
    "006_seed_dim_time.sql",
    *VIEW_FILES,
    *TECH_FILES,
    *WIDEN_FILES,
)
DDL_FILES = EXPECTED_FILES[:3]
# File có ``CREATE TABLE`` được so với Schema_Manifest.
TABLE_FILES = DDL_FILES + TECH_FILES
SEED_FILES = EXPECTED_FILES[3:6]
UNKNOWN_MEMBER_ORDER = (
    "dwh.dim_date", "dwh.dim_time", "dwh.dim_commodity",
    "dwh.dim_contract", "dwh.dim_member", "dwh.dim_account",
)

# Từ khóa SQL được phép trong biểu thức CHECK; mọi WORD khác phải là cột của chính bảng đó.
CHECK_KEYWORDS = frozenset({"and", "or", "not", "is", "null", "in", "between", "date", "true", "false"})
TABLE_CONSTRAINT_WORDS = frozenset({"constraint", "primary", "unique", "foreign", "check", "exclude", "like"})

# Phân loại mẫu (theo bảng cột "Phân loại" của design). Surrogate_Key lấy từ ``primary_key`` và
# khóa tra Dimension lấy từ ``foreign_keys`` của Schema_Manifest; phần còn lại liệt kê ở đây.
AUDIT_COLUMNS = frozenset({"dwh_inserted_at", "dwh_updated_at", "dwh_job_id"})
SCD2_COLUMNS = {"dim_member": frozenset({"effective_from", "effective_to", "is_current"})}
CALENDAR_COLUMNS = {
    "dim_date": frozenset({"full_date", "day_of_month", "month", "quarter", "year", "day_of_week", "is_weekend"}),
    "dim_time": frozenset({"full_time", "hour", "minute", "second"}),
}
AGGREGATE_COLUMNS = {
    "fact_daily_trading_summary": frozenset({"order_count", "trade_row_count", "buy_match_qty", "sell_match_qty"}),
}


# ---------------------------------------------------------------------------
# Nạp dữ liệu
# ---------------------------------------------------------------------------


@lru_cache(maxsize=1)
def _migration_files() -> tuple[MigrationFile, ...]:
    mset = load_migration_set(MIGRATIONS_DIR)
    assert mset.ok, [(v.code, v.name, v.detail) for v in mset.violations]
    return mset.files


def _by_name() -> dict[str, MigrationFile]:
    return {f.name: f for f in _migration_files()}


@lru_cache(maxsize=1)
def _manifest() -> dict[str, Any]:
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


def _manifest_tables() -> dict[str, dict[str, Any]]:
    return {f"{t['schema']}.{t['name']}": t for t in _manifest()["tables"]}


def _statements(f: MigrationFile) -> list[list[Token]]:
    return split_statements(tokenize(f.sql))


# ---------------------------------------------------------------------------
# Tiện ích token
# ---------------------------------------------------------------------------


def _punct(tok: Token, ch: str) -> bool:
    return tok.kind == "OTHER" and tok.value == ch


def _qualified_name(stmt: list[Token], i: int) -> tuple[str, int]:
    """Đọc ``schema.name`` tại ``i``; trả (tên đầy đủ chữ thường, vị trí sau tên)."""
    assert stmt[i].kind == "WORD" and _punct(stmt[i + 1], ".") and stmt[i + 2].kind == "WORD", stmt[i].line
    return f"{stmt[i].folded}.{stmt[i + 2].folded}", i + 3


def _matching_paren(stmt: list[Token], open_i: int) -> int:
    assert _punct(stmt[open_i], "(")
    depth = 0
    for k in range(open_i, len(stmt)):
        if _punct(stmt[k], "("):
            depth += 1
        elif _punct(stmt[k], ")"):
            depth -= 1
            if depth == 0:
                return k
    raise AssertionError(f"ngoặc không đóng tại dòng {stmt[open_i].line}")


def _split_elements(body: list[Token]) -> list[list[Token]]:
    """Tách nội dung trong ngoặc của ``CREATE TABLE`` theo dấu phẩy ở mức ngoặc ngoài cùng."""
    out: list[list[Token]] = [[]]
    depth = 0
    for tok in body:
        if _punct(tok, "("):
            depth += 1
        elif _punct(tok, ")"):
            depth -= 1
        if depth == 0 and _punct(tok, ","):
            out.append([])
        else:
            out[-1].append(tok)
    return [e for e in out if e]


def _create_tables(f: MigrationFile) -> list[tuple[str, list[str], list[tuple[str, list[Token]]]]]:
    """Mỗi ``CREATE TABLE``: (tên bảng, danh sách cột theo thứ tự, [(tên CHECK, token biểu thức)])."""
    out = []
    for stmt in _statements(f):
        if not (stmt[0].is_word("create") and stmt[1].is_word("table")):
            continue
        j = 2
        if stmt[j].is_word("if"):
            j += 3
        table, j = _qualified_name(stmt, j)
        close = _matching_paren(stmt, j)
        columns: list[str] = []
        checks: list[tuple[str, list[Token]]] = []
        for elem in _split_elements(stmt[j + 1:close]):
            head = elem[0]
            if head.kind == "WORD" and head.folded in TABLE_CONSTRAINT_WORDS:
                pass
            else:
                columns.append(head.folded if head.kind == "WORD" else head.value)
            for k, tok in enumerate(elem):
                if tok.is_word("check"):
                    end = _matching_paren(elem, k + 1)
                    name = elem[1].folded if head.is_word("constraint") else "?"
                    checks.append((name, elem[k + 2:end]))
        out.append((table, columns, checks))
    return out


# ---------------------------------------------------------------------------
# Discover + lint (Req 16.1, 16.5)
# ---------------------------------------------------------------------------


def test_real_migration_set_discovered_in_order() -> None:
    assert tuple(f.name for f in _migration_files()) == EXPECTED_FILES
    assert [f.number for f in _migration_files()] == list(range(1, len(EXPECTED_FILES) + 1))


def test_real_migration_set_has_no_lint_findings() -> None:
    findings = lint_migration_set(load_migration_set(MIGRATIONS_DIR))
    assert [(x.file, x.line, x.code, x.detail) for x in findings] == []


def test_statement_kinds_per_file() -> None:
    """``001``–``003``, ``007``, ``008`` chỉ có CREATE/COMMENT; ``004``–``006`` chỉ có INSERT; ``009`` chỉ có ALTER."""
    for f in _migration_files():
        create_only = f.name in DDL_FILES or f.name in VIEW_FILES or f.name in TECH_FILES
        if f.name in WIDEN_FILES:
            allowed = {"alter"}
        else:
            allowed = {"create", "comment"} if create_only else {"insert"}
        bad = [(f.name, s[0].line, s[0].folded) for s in _statements(f) if s[0].folded not in allowed]
        assert bad == []


# ---------------------------------------------------------------------------
# INSERT chỉ vào dwh.dim_* trong 004–006 (Req 1.4)
# ---------------------------------------------------------------------------


def _insert_targets(f: MigrationFile) -> list[tuple[str, list[Token]]]:
    out = []
    for stmt in _statements(f):
        for k, tok in enumerate(stmt):
            if tok.is_word("insert"):
                assert stmt[k + 1].is_word("into"), (f.name, tok.line)
                name, _ = _qualified_name(stmt, k + 2)
                out.append((name, stmt))
    return out


_VARCHAR_LEN = re.compile(r"character varying\(([0-9]+)\)")


def _widen_statements(f: MigrationFile) -> list[tuple[str, str, int]]:
    """Mỗi câu của file nới cột: ``(bảng đầy đủ, cột, n)``; câu sai dạng làm test fail."""
    out = []
    for stmt in _statements(f):
        words = [t.folded if t.kind == "WORD" else t.value for t in stmt]
        assert words[:2] == ["alter", "table"], (f.name, stmt[0].line)
        table, j = _qualified_name(stmt, 2)
        tail = words[j:]
        assert len(tail) == 9 and tail[:2] == ["alter", "column"] and tail[3:6] == ["type", "character", "varying"] \
            and tail[6] == "(" and tail[8] == ")" and re.fullmatch(r"[0-9]+", tail[7]), (f.name, stmt[0].line)
        out.append((table, tail[2], int(tail[7])))
    return out


def test_widen_file_only_widens_varchar_columns_to_manifest_types() -> None:
    by_name = _by_name()
    manifest = _manifest_tables()
    declared: dict[tuple[str, str], str] = {}
    for name in DDL_FILES:
        for table, _cols, _checks in _create_tables(by_name[name]):
            for col, typ in _declared_types(by_name[name], table).items():
                declared[(table, col)] = typ
    for name in WIDEN_FILES:
        widened = _widen_statements(by_name[name])
        assert widened, name
        for table, col, n in widened:
            assert table.startswith("dwh."), (name, table)
            cols = {c["name"]: c["type"] for c in manifest[table]["columns"]}
            assert cols[col] == f"character varying({n})", (name, table, col)
            old = _VARCHAR_LEN.fullmatch(declared[(table, col)])
            assert old is not None and int(old.group(1)) <= n, (name, table, col)


def _declared_types(f: MigrationFile, wanted: str) -> dict[str, str]:
    """Kiểu cột (chuẩn hóa ``character varying(n)``) trong ``CREATE TABLE wanted`` của ``f``."""
    out: dict[str, str] = {}
    for stmt in _statements(f):
        if not (stmt[0].is_word("create") and stmt[1].is_word("table")):
            continue
        j = 5 if stmt[2].is_word("if") else 2
        table, j = _qualified_name(stmt, j)
        if table != wanted:
            continue
        close = _matching_paren(stmt, j)
        for elem in _split_elements(stmt[j + 1:close]):
            head = elem[0]
            if head.kind != "WORD" or head.folded in TABLE_CONSTRAINT_WORDS:
                continue
            words = [t.folded if t.kind == "WORD" else t.value for t in elem[1:]]
            if words[:2] == ["character", "varying"] and words[2] == "(":
                out[head.folded] = f"character varying({words[3]})"
            elif words[:1] == ["varchar"] and words[1] == "(":
                out[head.folded] = f"character varying({words[2]})"
            else:
                out[head.folded] = " ".join(words)
    return out


def test_insert_only_in_seed_files_and_only_into_dimensions() -> None:
    by_name = _by_name()
    for name in DDL_FILES + VIEW_FILES + TECH_FILES + WIDEN_FILES:
        assert _insert_targets(by_name[name]) == [], name
    for name in SEED_FILES:
        targets = [t for t, _ in _insert_targets(by_name[name])]
        assert targets, name
        assert all(re.fullmatch(r"dwh\.dim_[a-z0-9_]+", t) for t in targets), (name, targets)
        assert set(targets) <= set(_manifest_tables()), (name, targets)


def test_seed_files_insert_only_self_generated_rows() -> None:
    """``004``: dòng -1 của 6 Dimension (``dim_commodity`` trước ``dim_contract``); ``005``: ``dim_date``; ``006``: ``dim_time``."""
    by_name = _by_name()
    unknown = _insert_targets(by_name["004_seed_unknown_members.sql"])
    assert tuple(t for t, _ in unknown) == UNKNOWN_MEMBER_ORDER
    for target, stmt in unknown:
        k = next(i for i, tok in enumerate(stmt) if tok.is_word("values"))
        first_value = [tok.value for tok in stmt[k + 1:k + 4]]
        assert first_value == ["(", "-", "1"], target
    assert [t for t, _ in _insert_targets(by_name["005_seed_dim_date.sql"])] == ["dwh.dim_date"]
    assert [t for t, _ in _insert_targets(by_name["006_seed_dim_time.sql"])] == ["dwh.dim_time"]


# ---------------------------------------------------------------------------
# CREATE TABLE khớp Schema_Manifest
# ---------------------------------------------------------------------------


def _all_create_tables() -> list[tuple[str, str, list[str], list[tuple[str, list[Token]]]]]:
    by_name = _by_name()
    return [(n, *t) for n in TABLE_FILES for t in _create_tables(by_name[n])]


def test_create_tables_match_manifest_tables_and_columns() -> None:
    created = _all_create_tables()
    names = [t for _, t, _, _ in created]
    assert len(names) == len(set(names))
    manifest = _manifest_tables()
    assert set(names) == set(manifest)
    for _, table, columns, _ in created:
        assert columns == [c["name"] for c in manifest[table]["columns"]], table
    schemas = {t.split(".")[0] for t in names}
    assert schemas == set(_manifest()["schemas"]) == {"dwh", "etl"}
    # Bảng etl ở 001 (riêng etl_change_watermark ở 008), Dimension ở 002, Fact ở 003.
    for file, table, _, _ in created:
        schema, short = table.split(".")
        if schema == "etl":
            expected_file = "008" if short == "etl_change_watermark" else "001"
        else:
            expected_file = "002" if short.startswith("dim_") else "003"
        assert file.startswith(expected_file) and (schema == "etl" or short.startswith(("dim_", "fact_"))), table


def test_check_constraint_names_match_manifest() -> None:
    manifest = _manifest_tables()
    for _, table, _, checks in _all_create_tables():
        assert [n for n, _ in checks] == manifest[table]["checks"], table


# ---------------------------------------------------------------------------
# CHECK chỉ trên Technical_Column/Derived_Column hoặc cột etl (Req 3.9)
# ---------------------------------------------------------------------------


def _non_source_columns() -> dict[str, frozenset[str]]:
    """Phân loại mẫu: tập Technical_Column/Derived_Column của mỗi bảng ``dwh``."""
    out: dict[str, frozenset[str]] = {}
    for table in _manifest()["tables"]:
        if table["schema"] != "dwh":
            continue
        name = table["name"]
        cols = {c["name"] for c in table["columns"]}
        technical = set(table["primary_key"]["columns"]) | AUDIT_COLUMNS | SCD2_COLUMNS.get(name, frozenset())
        lookups = {
            c for fk in table["foreign_keys"] if fk["ref_table"].startswith("dwh.dim_") for c in fk["columns"]
        }
        derived = lookups | CALENDAR_COLUMNS.get(name, frozenset()) | AGGREGATE_COLUMNS.get(name, frozenset())
        classified = technical | derived
        assert classified <= cols, (name, sorted(classified - cols))
        out[name] = frozenset(classified)
    return out


def test_sample_classification_covers_expected_columns() -> None:
    """Phân loại mẫu không trôi khỏi design: Surrogate_Key, Audit_Column, khóa tra Dimension."""
    classified = _non_source_columns()
    assert len(classified) == 10
    for name, cols in classified.items():
        assert AUDIT_COLUMNS <= cols, name
    assert {"date_key", "full_date", "is_weekend"} <= classified["dim_date"]
    assert {"time_key", "full_time", "second"} <= classified["dim_time"]
    assert {"commodity_key"} <= classified["dim_contract"]
    assert {"trade_date_key", "created_date_key", "created_time_key", "contract_key", "account_key", "member_key"} \
        <= classified["fact_orders"]
    assert {"summary_date_key", "order_count", "trade_row_count"} <= classified["fact_daily_trading_summary"]
    # Natural_Key và mã trạng thái là Source_Column, không được coi là kỹ thuật.
    assert "commodity_code" not in classified["dim_commodity"]
    assert "status_code" not in classified["fact_orders"]


def test_checks_reference_only_technical_or_derived_columns() -> None:
    manifest = _manifest_tables()
    non_source = _non_source_columns()
    seen = 0
    for file, table, _, checks in _all_create_tables():
        schema, short = table.split(".")
        cols = {c["name"] for c in manifest[table]["columns"]}
        allowed = cols if schema == "etl" else non_source[short]
        for check_name, expr in checks:
            seen += 1
            words = [t.folded for t in expr if t.kind == "WORD"]
            assert not [t for t in expr if t.kind == "QUOTED_IDENT"], (file, check_name)
            unknown = sorted({w for w in words if w not in cols and w not in CHECK_KEYWORDS})
            assert unknown == [], (file, check_name, unknown)
            refs = {w for w in words if w in cols}
            assert refs, (file, check_name)
            assert refs <= allowed, (file, check_name, sorted(refs - allowed))
    assert seen == sum(len(t["checks"]) for t in _manifest()["tables"])


def test_dwh_checks_have_no_string_literals() -> None:
    """CHECK của bảng ``dwh`` không so với tập giá trị mã (không có string literal)."""
    for file, table, _, checks in _all_create_tables():
        if table.startswith("dwh."):
            for check_name, expr in checks:
                strings = [t for t in expr if t.kind == "STRING"]
                # Chỉ cho phép literal ngày dạng DATE 'YYYY-MM-DD'.
                for t in strings:
                    k = expr.index(t)
                    assert k > 0 and expr[k - 1].is_word("date"), (file, check_name, t.line)
                    assert re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", t.value), (file, check_name, t.line)


# ---------------------------------------------------------------------------
# Không chứa tên nguồn hay giá trị mã (đọc lúc chạy từ Phase1_Snapshot)
# ---------------------------------------------------------------------------


@lru_cache(maxsize=1)
def _snapshot() -> dict[str, Any] | None:
    if not SNAPSHOT_PATH.is_file():
        return None
    return json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))


def _require_snapshot() -> dict[str, Any]:
    snap = _snapshot()
    if snap is None:
        pytest.skip("không có Phase1_Snapshot; bỏ qua kiểm tra tên nguồn và giá trị mã")
    return snap


def _committable_texts() -> list[tuple[str, str]]:
    texts = [(f.name, f.sql) for f in _migration_files()]
    texts.append((MANIFEST_PATH.name, MANIFEST_PATH.read_text(encoding="utf-8")))
    return texts


def _lines_matching(pattern: re.Pattern[str], text: str) -> list[int]:
    return [i for i, line in enumerate(text.splitlines(), start=1) if pattern.search(line)]


def test_no_source_schema_name() -> None:
    snap = _require_snapshot()
    schema = snap["source_schema"]
    assert schema
    pattern = re.compile(rf"\b{re.escape(schema)}\b", re.IGNORECASE)
    hits = [(name, _lines_matching(pattern, text)) for name, text in _committable_texts()]
    assert [(n, lines) for n, lines in hits if lines] == []


def test_no_core_table_column_reference() -> None:
    snap = _require_snapshot()
    tables = sorted(snap["core_tables"])
    assert tables
    alternation = "|".join(re.escape(t) for t in tables)
    pattern = re.compile(rf"(?<![\w.])(?:{alternation})\.[a-z_][a-z0-9_]*\b")
    hits = [(name, _lines_matching(pattern, text)) for name, text in _committable_texts()]
    assert [(n, lines) for n, lines in hits if lines] == []


def test_no_code_value_literal_in_migrations() -> None:
    snap = _require_snapshot()
    values = {str(v["cdval"]) for v in snap["allcode"]["values"] if v.get("cdval") is not None}
    assert values
    hits = [
        (f.name, line) for f in _migration_files() for line, value in string_literals(f.sql) if value in values
    ]
    assert hits == []
