# Feature: dwh-phase4-analytics, Property 6: View_Lint chấp nhận file hợp lệ và báo đúng vi phạm được chèn
"""Property 6 (Req 3.2, 3.3, 3.4, 3.5, 3.8): ``lint_views`` trên View_Migration sinh ngẫu nhiên.

Mỗi ví dụ dựng một View_Migration hợp lệ theo View_Manifest thật (``analytics/view_manifest.json``)
và tập bảng ``dwh`` của Schema_Manifest thật: ``CREATE SCHEMA IF NOT EXISTS``, ``COMMENT ON SCHEMA``,
rồi mỗi view của manifest theo thứ tự (``CREATE OR REPLACE VIEW`` + ``COMMENT ON VIEW``). Thân view
gồm ``dwh.<bảng có thật>``, CTE (cả ``WITH RECURSIVE``), subquery, ``mart.<view đã tạo trước>``,
``count(*)``, phép nhân, ``IS [NOT] DISTINCT FROM`` và ``COLLATE "C"``; string literal chỉ nằm trong
``COMMENT``. Giữa các câu lệnh có dòng trống và comment; xuống dòng ``\\n`` hoặc ``\\r\\n``; từ khóa
hoa hoặc thường.

Ví dụ hợp lệ: ``lint_views`` trả rỗng. Ví dụ có đúng một vi phạm được chèn: kết quả có finding
đúng mã tại đúng dòng, và mọi finding đều mang mã đó (không báo nhầm loại khác).

Tên view, schema, bảng và string literal được chèn đều sinh lúc chạy (string có tiền tố riêng nên
không trùng giá trị mã hay tên nguồn); file không chứa tên nguồn, giá trị mã hay host.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_analytics.paths import MANIFEST_PATH, VIEW_MANIFEST_PATH
from dwh_analytics.view_lint import DWH_SCHEMA, dwh_tables_from_manifest, lint_views
from dwh_analytics.view_manifest import parse_view_manifest

VM = parse_view_manifest(VIEW_MANIFEST_PATH.read_text(encoding="utf-8"))
DWH_TABLES = dwh_tables_from_manifest(json.loads(MANIFEST_PATH.read_text(encoding="utf-8")))
TABLES = tuple(sorted(DWH_TABLES))
MART = VM.schema
DWH = DWH_SCHEMA
FILE_NAME = VM.migration

assert TABLES, "Schema_Manifest không có bảng dwh"
assert VM.names, "View_Manifest không có view"


# ---------------------------------------------------------------------------
# Câu lệnh và văn bản
# ---------------------------------------------------------------------------


@dataclass(eq=False)
class Stmt:
    """Một câu lệnh dạng danh sách dòng (chưa có ``;``).

    ``header_len``: số dòng phần đầu ``CREATE OR REPLACE VIEW ... AS`` (0 với câu lệnh khác);
    ``name_offset``: dòng (tính từ dòng đầu câu lệnh) chứa tên đối tượng.
    """

    lines: list[str]
    name_offset: int = 0
    header_len: int = 0


_TEXT_CHARS = st.characters(categories=("Lu", "Ll", "Nd"), codec="utf-8") | st.just(" ")
_TEXT = st.text(alphabet=_TEXT_CHARS, max_size=16)
_COMMENT_TEXT = st.text(alphabet=_TEXT_CHARS | st.just("'"), max_size=24)
_IDENT = st.from_regex(r"[a-z][a-z0-9_]{0,10}", fullmatch=True)
_TABLE = st.sampled_from(TABLES)


def _quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


_FILLER_LINE = st.one_of(
    st.just(""),
    _TEXT.map(lambda s: "-- " + s),
    _TEXT.map(lambda s: "/* " + s + " */"),
)
_FILLER = st.one_of(
    st.lists(_FILLER_LINE, max_size=2),
    st.tuples(_TEXT, _TEXT).map(lambda p: ["/* " + p[0], "   " + p[1] + " */"]),
)

_ITEMS = (
    "a.k",
    "count(*) AS n",
    "coalesce(sum(a.v), 0) AS s",
    "a.v * a.w AS p",
    "CAST(a.v AS numeric(20,6)) AS c",
    "count(*) FILTER (WHERE a.v > 0) AS e",
    "round(CAST(a.v AS numeric) / nullif(a.w, 0), 6) AS r",
    "max(a.v) - min(a.v) AS d",
    "count(DISTINCT a.k) AS u",
)
_SELECT_ITEMS = st.lists(st.sampled_from(_ITEMS), min_size=1, max_size=4, unique=True)


def _select_lines(items: list[str]) -> list[str]:
    lines = []
    for i, item in enumerate(items):
        prefix = "SELECT " if i == 0 else "       "
        suffix = "," if i < len(items) - 1 else ""
        lines.append(prefix + item + suffix)
    return lines


# ---------------------------------------------------------------------------
# Thân view hợp lệ
# ---------------------------------------------------------------------------


@st.composite
def _body_simple(draw: st.DrawFn) -> list[str]:
    lines = _select_lines(draw(_SELECT_ITEMS))
    lines.append(f"FROM {DWH}.{draw(_TABLE)} AS a")
    if draw(st.booleans()):
        join = draw(st.sampled_from(("JOIN", "LEFT JOIN", "INNER JOIN", "LEFT OUTER JOIN")))
        lines.append(f"{join} {DWH}.{draw(_TABLE)} AS b ON b.k = a.k")
    if draw(st.booleans()):
        lines.append("WHERE a.k IS NOT DISTINCT FROM a.j AND a.v >= 2 * a.w")
    lines.append("GROUP BY a.k")
    if draw(st.booleans()):
        lines.append('ORDER BY a.k COLLATE "C" DESC')
    return lines


@st.composite
def _body_cte(draw: st.DrawFn) -> list[str]:
    names = draw(st.lists(st.from_regex(r"c_[a-z0-9]{1,6}", fullmatch=True), min_size=1, max_size=3, unique=True))
    head = draw(st.sampled_from(("WITH", "WITH RECURSIVE")))
    lines: list[str] = []
    for i, name in enumerate(names):
        lines.append(f"{head} {name} AS (" if i == 0 else f"), {name} AS (")
        items = draw(_SELECT_ITEMS)
        lines.append("    SELECT " + ", ".join(items) + f" FROM {DWH}.{draw(_TABLE)} AS a GROUP BY a.k")
    lines.append(")")
    first = names[0]
    lines.append(f"SELECT {first}.k, {first}.k * {first}.k AS sq")
    lines.append(f"FROM {first}")
    for name in names[1:]:
        lines.append(f"JOIN {name} ON {name}.k = {first}.k")
    return lines


@st.composite
def _body_mart(draw: st.DrawFn, earlier: tuple[str, ...]) -> list[str]:
    lines = ["SELECT m.k, count(*) AS n", f"FROM {MART}.{draw(st.sampled_from(earlier))} AS m"]
    if draw(st.booleans()):
        lines.append(f"JOIN (SELECT q.k FROM {DWH}.{draw(_TABLE)} AS q) AS z ON z.k = m.k")
    lines.append("GROUP BY m.k")
    return lines


def _body(earlier: tuple[str, ...]) -> st.SearchStrategy[list[str]]:
    options = [_body_simple(), _body_cte()]
    if earlier:
        options.append(_body_mart(earlier))
    return st.one_of(options)


@st.composite
def _view_stmt(draw: st.DrawFn, schema: str | None, view: str, earlier: tuple[str, ...] = ()) -> Stmt:
    qualified = f"{schema}.{view}" if schema is not None else view
    if draw(st.booleans()):
        header = [f"CREATE OR REPLACE VIEW {qualified} AS"]
    else:
        header = ["CREATE OR REPLACE VIEW", f"    {qualified} AS"]
    return Stmt(header + draw(_body(earlier)), name_offset=len(header) - 1, header_len=len(header))


@st.composite
def _comment_view_stmt(draw: st.DrawFn, schema: str, view: str) -> Stmt:
    return Stmt([f"COMMENT ON VIEW {schema}.{view} IS {_quote(draw(_COMMENT_TEXT))}"])


@st.composite
def _valid_plan(draw: st.DrawFn) -> tuple[list[Stmt], dict[str, tuple[Stmt, Stmt]]]:
    stmts = [
        Stmt([f"CREATE SCHEMA IF NOT EXISTS {MART}"]),
        Stmt([f"COMMENT ON SCHEMA {MART} IS {_quote(draw(_COMMENT_TEXT))}"]),
    ]
    views: dict[str, tuple[Stmt, Stmt]] = {}
    for i, name in enumerate(VM.names):
        create = draw(_view_stmt(MART, name, VM.names[:i]))
        comment = draw(_comment_view_stmt(MART, name))
        stmts += [create, comment]
        views[name] = (create, comment)
    return stmts, views


# ---------------------------------------------------------------------------
# Vi phạm được chèn
# ---------------------------------------------------------------------------

KINDS = (
    "statement_kind",
    "schema",
    "relation_unqualified",
    "relation_dwh_unknown",
    "relation_mart_not_created",
    "relation_other_schema",
    "string_literal",
    "star",
    "view_unknown",
    "view_without_comment",
)

_LITERAL_TEXT = _TEXT.map(lambda s: "p4 lit " + s)


@st.composite
def _literal(draw: st.DrawFn) -> str:
    text = draw(_LITERAL_TEXT)
    form = draw(st.sampled_from(("standard", "escape", "dollar")))
    if form == "standard":
        return _quote(text)
    if form == "escape":
        return "E" + _quote(text)
    tag = draw(st.from_regex(r"[a-z]{0,4}", fullmatch=True))
    return f"${tag}${text}${tag}$"


def _inject_into_view(draw: st.DrawFn, stmt: Stmt, line: str) -> tuple[Stmt, int]:
    """Chèn ``line`` vào thân view tại vị trí bất kỳ; trả (câu lệnh, dòng tương đối)."""
    pos = draw(st.integers(stmt.header_len, len(stmt.lines)))
    stmt.lines.insert(pos, line)
    return stmt, pos


def _apply(draw: st.DrawFn, kind: str, stmts: list[Stmt], views: dict[str, tuple[Stmt, Stmt]]) -> tuple[Stmt, int, str]:
    """Chèn đúng một vi phạm loại ``kind``; trả (câu lệnh chứa vi phạm, dòng tương đối, mã)."""
    if kind == "statement_kind":
        first_view = VM.views[0]
        stmt = Stmt([draw(st.sampled_from((
            f"GRANT SELECT ON ALL TABLES IN SCHEMA {MART} TO PUBLIC",
            f"CREATE TABLE {MART}.{draw(_IDENT)} (k integer)",
            f"ANALYZE {DWH}.{draw(_TABLE)}",
            f"CREATE SCHEMA {MART}",
            f"SET LOCAL search_path TO {MART}",
            f"COMMENT ON TABLE {DWH}.{draw(_TABLE)} IS {_quote(draw(_COMMENT_TEXT))}",
            f"COMMENT ON COLUMN {MART}.{first_view.name}.{first_view.columns[0].name} IS {_quote(draw(_COMMENT_TEXT))}",
        )))])
        stmts.insert(draw(st.integers(0, len(stmts))), stmt)
        return stmt, 0, "VL_STATEMENT_KIND"

    if kind == "schema":
        other = draw(_IDENT.filter(lambda s: s != MART))
        vname = draw(_IDENT)
        form = draw(st.sampled_from(("view", "unqualified_view", "comment_view", "comment_schema", "create_schema")))
        if form == "view":
            stmt = draw(_view_stmt(other, vname))
        elif form == "unqualified_view":
            stmt = draw(_view_stmt(None, vname))
        elif form == "comment_view":
            stmt = Stmt([f"COMMENT ON VIEW {other}.{vname} IS {_quote(draw(_COMMENT_TEXT))}"])
        elif form == "comment_schema":
            stmt = Stmt([f"COMMENT ON SCHEMA {other} IS {_quote(draw(_COMMENT_TEXT))}"])
        else:
            stmt = Stmt([f"CREATE SCHEMA IF NOT EXISTS {other}"])
        stmts.insert(draw(st.integers(0, len(stmts))), stmt)
        return stmt, stmt.name_offset, "VL_SCHEMA"

    if kind.startswith("relation_"):
        index = draw(st.integers(0, len(VM.names) - 1))
        if kind == "relation_unqualified":
            rel = draw(st.from_regex(r"x_[a-z0-9_]{1,10}", fullmatch=True))
        elif kind == "relation_dwh_unknown":
            rel = f"{DWH}.{draw(_IDENT.filter(lambda s: s not in DWH_TABLES))}"
        elif kind == "relation_mart_not_created":
            rel = f"{MART}.{draw(st.sampled_from(VM.names[index:]))}"
        else:
            other = draw(_IDENT.filter(lambda s: s not in (MART, DWH)))
            rel = f"{other}.{draw(_IDENT)}"
        keyword = draw(st.sampled_from(("JOIN", "LEFT JOIN", "FROM")))
        stmt, offset = _inject_into_view(draw, views[VM.names[index]][0], f"{keyword} {rel} AS z ON true")
        return stmt, offset, "VL_RELATION"

    if kind == "string_literal":
        template = draw(st.sampled_from(("WHERE a.k IS DISTINCT FROM {}", "AND a.k <> {}")))
        line = template.format(draw(_literal()))
        stmt, offset = _inject_into_view(draw, views[draw(st.sampled_from(VM.names))][0], line)
        return stmt, offset, "VL_STRING_LITERAL"

    if kind == "star":
        select = draw(st.sampled_from(("*", "DISTINCT *", "ALL *", "q.*", "q.k, *", "q.k, q.*")))
        line = f"JOIN (SELECT {select} FROM {DWH}.{draw(_TABLE)} AS q) AS z ON true"
        stmt, offset = _inject_into_view(draw, views[draw(st.sampled_from(VM.names))][0], line)
        return stmt, offset, "VL_STAR"

    if kind == "view_unknown":
        name = draw(st.from_regex(r"v_[a-z0-9_]{1,10}", fullmatch=True).filter(lambda n: n not in VM.names))
        stmt = draw(_view_stmt(MART, name))
        pos = draw(st.integers(1, len(stmts)))  # sau CREATE SCHEMA IF NOT EXISTS mart
        stmts.insert(pos, stmt)
        if draw(st.booleans()):
            stmts.insert(pos + 1, draw(_comment_view_stmt(MART, name)))
        return stmt, stmt.name_offset, "VL_VIEW_SET"

    assert kind == "view_without_comment"
    create, comment = views[draw(st.sampled_from(VM.names))]
    stmts[:] = [s for s in stmts if s is not comment]
    return create, create.name_offset, "VL_VIEW_SET"


# ---------------------------------------------------------------------------
# Ghép file
# ---------------------------------------------------------------------------


@st.composite
def _case(draw: st.DrawFn) -> tuple[str, str | None, tuple[int, str] | None]:
    """(văn bản View_Migration, loại vi phạm hoặc None, (dòng, mã) kỳ vọng hoặc None)."""
    stmts, views = draw(_valid_plan())
    kind = draw(st.sampled_from((None, *KINDS)))
    target = _apply(draw, kind, stmts, views) if kind is not None else None

    fillers = draw(st.lists(_FILLER, min_size=len(stmts) + 1, max_size=len(stmts) + 1))
    newline = draw(st.sampled_from(("\n", "\r\n")))
    out: list[str] = []
    starts: dict[int, int] = {}
    for stmt, filler in zip(stmts, fillers):
        out.extend(filler)
        starts[id(stmt)] = len(out) + 1
        lines = list(stmt.lines)
        lines[-1] += ";"
        out.extend(lines)
    out.extend(fillers[-1])
    sql = newline.join(out) + newline
    if draw(st.booleans()):
        sql = sql.lower()

    expected = None
    if target is not None:
        stmt, offset, code = target
        expected = (starts[id(stmt)] + offset, code)
    return sql, kind, expected


@settings(max_examples=300, deadline=None)
@given(case=_case())
def test_view_lint_accepts_valid_and_reports_injected_violation(
    case: tuple[str, str | None, tuple[int, str] | None],
) -> None:
    sql, kind, expected = case
    findings = lint_views(FILE_NAME, sql, VM, DWH_TABLES)

    if expected is None:
        assert findings == [], [str(f) for f in findings]
        return

    line, code = expected
    assert any(f.file == FILE_NAME and f.line == line and f.code == code for f in findings), (
        kind,
        line,
        [str(f) for f in findings],
    )
    assert {f.code for f in findings} == {code}, (kind, [str(f) for f in findings])
