"""View_Lint: kiểm tĩnh View_Migration của Phase 4 (Req 3.1–3.5, 3.8).

Bổ sung cho ``migrations.lint`` của Phase 2 (không kiểm ``CREATE OR REPLACE VIEW``). Dùng lexer
``sql_lexer`` của Phase 2 (``tokenize``/``split_statements``) qua ``reuse.reused()``; không sửa mã
Phase 2. Hàm ``lint_views`` thuần, không I/O.

Mã finding (design mục 3):

- ``VL_LEX_ERROR``: lexer lỗi (comment, string, identifier không đóng...). Khi có lỗi này, không
  kiểm gì thêm.
- ``VL_STATEMENT_KIND``: câu lệnh không thuộc 4 dạng cho phép::

      CREATE SCHEMA IF NOT EXISTS <schema>
      CREATE OR REPLACE VIEW <schema>.<view> AS <truy vấn>
      COMMENT ON SCHEMA <schema> IS '<văn bản>'
      COMMENT ON VIEW <schema>.<view> IS '<văn bản>'

- ``VL_SCHEMA``: đối tượng được tạo hoặc comment không thuộc schema của View_Manifest (``mart``),
  gồm cả tên view không ghi schema; hoặc view được tạo trước khi có
  ``CREATE SCHEMA IF NOT EXISTS <schema>`` (Req 3.1).
- ``VL_RELATION``: token sau ``FROM``/``JOIN`` không phải ``(``, tên CTE của cùng câu lệnh,
  ``dwh.<bảng trong dwh_tables>`` hay ``<schema>.<view đã tạo trước trong file>``. ``FROM`` của
  ``IS [NOT] DISTINCT FROM`` được bỏ qua; ``EXTRACT(... FROM ...)``/``SUBSTRING(... FROM ...)``
  bị báo (View_Migration không dùng các cú pháp này).
- ``VL_STRING_LITERAL``: string literal (``'...'``, ``E'...'``, dollar-quote) trong câu lệnh không
  phải ``COMMENT``.
- ``VL_STAR``: ``*`` đứng ngay sau ``SELECT``, ``DISTINCT``, ``ALL``, ``,`` hoặc ``.``
  (``count(*)`` và phép nhân hợp lệ).
- ``VL_VIEW_SET``: view được tạo không có trong View_Manifest, bị tạo lại, tạo sai thứ tự, view
  của manifest không được tạo, view thiếu ``COMMENT ON VIEW``, hoặc ``COMMENT ON VIEW`` cho view
  chưa được tạo trước đó trong file.

Tên CTE là ``WORD`` (hoặc quoted identifier) đứng sau ``WITH`` (hay ``WITH RECURSIVE``) hoặc ``,``
và ngay trước ``AS (``. Số dòng của finding là dòng của token vi phạm (câu lệnh sai loại: token
đầu câu lệnh; view của manifest không được tạo: dòng cuối file). Finding chỉ gồm tên file, dòng,
mã và mô tả ngắn không chứa string literal của file.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .view_manifest import ViewManifest

__all__ = [
    "DWH_SCHEMA",
    "LINT_CODES",
    "ViewLintFinding",
    "dwh_tables_from_manifest",
    "lint_views",
]

#: Schema của bảng DWH mà Analytics_View được phép đọc.
DWH_SCHEMA = "dwh"

LINT_CODES: tuple[str, ...] = (
    "VL_LEX_ERROR",
    "VL_STATEMENT_KIND",
    "VL_SCHEMA",
    "VL_RELATION",
    "VL_STRING_LITERAL",
    "VL_STAR",
    "VL_VIEW_SET",
)

_STAR_PREDECESSOR_WORDS = frozenset({"select", "distinct", "all"})
_STAR_PREDECESSOR_PUNCT = frozenset({",", "."})


@dataclass(frozen=True, order=True)
class ViewLintFinding:
    """Một vi phạm View_Lint: file, dòng (từ 1), mã ``VL_*`` và mô tả ngắn."""

    file: str
    line: int
    code: str
    detail: str

    def __str__(self) -> str:
        return f"{self.file}:{self.line}: {self.code} {self.detail}"


def dwh_tables_from_manifest(schema_manifest: Mapping[str, Any]) -> frozenset[str]:
    """Tên bảng (không kèm schema) thuộc schema ``dwh`` trong Schema_Manifest."""
    return frozenset(
        str(t.get("name", ""))
        for t in schema_manifest.get("tables", ()) or ()
        if isinstance(t, Mapping) and t.get("schema") == DWH_SCHEMA
    )


# ---------------------------------------------------------------------------
# Tiện ích token
# ---------------------------------------------------------------------------


def _ident(tok: Any) -> str | None:
    """Tên định danh của token: WORD fold chữ thường, quoted identifier giữ nguyên; khác: None."""
    if tok is None:
        return None
    if tok.kind == "WORD":
        return tok.folded
    if tok.kind == "QUOTED_IDENT":
        return tok.value
    return None


def _is_word(tok: Any, *names: str) -> bool:
    return tok is not None and tok.kind == "WORD" and tok.folded in names


def _is_punct(tok: Any, text: str) -> bool:
    return tok is not None and tok.kind == "OTHER" and tok.text == text


def _at(stmt: Sequence[Any], i: int) -> Any:
    return stmt[i] if 0 <= i < len(stmt) else None


def _match_words(stmt: Sequence[Any], words: Sequence[str]) -> bool:
    return len(stmt) >= len(words) and all(_is_word(stmt[i], w) for i, w in enumerate(words))


def _qualified_name(stmt: Sequence[Any], i: int) -> tuple[str | None, str | None, int, int]:
    """Đọc ``[schema.]name`` bắt đầu tại ``i``.

    Trả ``(schema hoặc None, name hoặc None, vị trí sau tên, dòng của tên)``; name None khi tại
    ``i`` không có định danh.
    """
    first = _at(stmt, i)
    first_name = _ident(first)
    if first_name is None:
        return None, None, i, first.line if first is not None else 0
    if _is_punct(_at(stmt, i + 1), "."):
        second_name = _ident(_at(stmt, i + 2))
        if second_name is not None:
            return first_name, second_name, i + 3, first.line
        return first_name, None, i + 2, first.line
    return None, first_name, i + 1, first.line


def _cte_names(stmt: Sequence[Any]) -> frozenset[str]:
    """Tên CTE: định danh sau ``WITH``/``WITH RECURSIVE``/``,`` và ngay trước ``AS (``."""
    names: set[str] = set()
    for i, tok in enumerate(stmt):
        name = _ident(tok)
        if name is None:
            continue
        prev = _at(stmt, i - 1)
        after_with = _is_word(prev, "with") or (_is_word(prev, "recursive") and _is_word(_at(stmt, i - 2), "with"))
        if not (after_with or _is_punct(prev, ",")):
            continue
        if _is_word(_at(stmt, i + 1), "as") and _is_punct(_at(stmt, i + 2), "("):
            names.add(name)
    return frozenset(names)


# ---------------------------------------------------------------------------
# Phân loại câu lệnh
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Stmt:
    kind: str  # create_schema | create_view | comment_schema | comment_view | comment_other | other
    schema: str | None = None
    name: str | None = None
    name_line: int = 0
    body_start: int = 0


def _classify(stmt: Sequence[Any]) -> _Stmt:
    if _match_words(stmt, ("create", "schema", "if", "not", "exists")):
        schema = _ident(_at(stmt, 5))
        if schema is not None and len(stmt) == 6:
            return _Stmt("create_schema", schema=schema, name=schema, name_line=stmt[5].line)
        return _Stmt("other")
    if _match_words(stmt, ("create", "or", "replace", "view")):
        schema, name, j, line = _qualified_name(stmt, 4)
        if name is not None and _is_word(_at(stmt, j), "as") and j + 1 < len(stmt):
            return _Stmt("create_view", schema=schema, name=name, name_line=line, body_start=j + 1)
        return _Stmt("other")
    if _match_words(stmt, ("comment", "on")):
        target = _at(stmt, 2)
        if _is_word(target, "schema"):
            schema = _ident(_at(stmt, 3))
            if schema is not None and _is_comment_tail(stmt, 4):
                return _Stmt("comment_schema", schema=schema, name=schema, name_line=stmt[3].line)
        elif _is_word(target, "view"):
            schema, name, j, line = _qualified_name(stmt, 3)
            if name is not None and _is_comment_tail(stmt, j):
                return _Stmt("comment_view", schema=schema, name=name, name_line=line)
        return _Stmt("comment_other")
    return _Stmt("other")


def _is_comment_tail(stmt: Sequence[Any], j: int) -> bool:
    """``IS '<văn bản>'`` và hết câu lệnh."""
    return len(stmt) == j + 2 and _is_word(stmt[j], "is") and stmt[j + 1].kind == "STRING"


# ---------------------------------------------------------------------------
# Kiểm thân câu lệnh
# ---------------------------------------------------------------------------


def _string_findings(stmt: Sequence[Any]) -> Iterable[tuple[int, str, str]]:
    for tok in stmt:
        if tok.kind == "STRING" or (tok.kind == "DOLLAR" and tok.text != "$"):
            yield tok.line, "VL_STRING_LITERAL", "string literal ngoài câu lệnh COMMENT"


def _star_findings(stmt: Sequence[Any]) -> Iterable[tuple[int, str, str]]:
    for i, tok in enumerate(stmt):
        if not _is_punct(tok, "*"):
            continue
        prev = _at(stmt, i - 1)
        if prev is None:
            continue
        if (prev.kind == "WORD" and prev.folded in _STAR_PREDECESSOR_WORDS) or (
            prev.kind == "OTHER" and prev.text in _STAR_PREDECESSOR_PUNCT
        ):
            yield tok.line, "VL_STAR", "dùng * thay vì liệt kê cột"


def _relation_findings(
    stmt: Sequence[Any],
    start: int,
    *,
    mart_schema: str,
    dwh_tables: frozenset[str],
    created_views: frozenset[str],
) -> Iterable[tuple[int, str, str]]:
    ctes = _cte_names(stmt)
    for i in range(start, len(stmt)):
        tok = stmt[i]
        if not _is_word(tok, "from", "join"):
            continue
        if tok.folded == "from" and _is_word(_at(stmt, i - 1), "distinct"):
            continue  # IS [NOT] DISTINCT FROM
        nxt = _at(stmt, i + 1)
        if nxt is None:
            yield tok.line, "VL_RELATION", f"thiếu quan hệ sau {tok.folded.upper()}"
            continue
        if _is_punct(nxt, "("):
            continue
        schema, name, _, line = _qualified_name(stmt, i + 1)
        if name is None:
            yield nxt.line, "VL_RELATION", f"quan hệ không hợp lệ sau {tok.folded.upper()}"
        elif schema is None:
            if name not in ctes:
                yield line, "VL_RELATION", f"quan hệ {name} không ghi schema và không phải CTE"
        elif schema == DWH_SCHEMA:
            if name not in dwh_tables:
                yield line, "VL_RELATION", f"{schema}.{name} không có trong Schema_Manifest"
        elif schema == mart_schema:
            if name not in created_views:
                yield line, "VL_RELATION", f"{schema}.{name} chưa được tạo trước trong file"
        else:
            yield line, "VL_RELATION", f"quan hệ thuộc schema {schema} không được phép"


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


def lint_views(
    name: str,
    sql: str,
    vm: ViewManifest,
    dwh_tables: frozenset[str],
    *,
    lexer: Any = None,
) -> list[ViewLintFinding]:
    """Kiểm View_Migration ``sql`` (tên file ``name``) theo View_Manifest ``vm``.

    ``dwh_tables`` là tên bảng của schema ``dwh`` trong Schema_Manifest (xem
    ``dwh_tables_from_manifest``). ``lexer`` mặc định là ``sql_lexer`` của Phase 2 qua
    ``reuse.reused()``. Trả finding sắp theo (dòng, mã); rỗng khi file hợp lệ.
    """
    if lexer is None:
        from .reuse import reused

        lexer = reused().sql_lexer

    try:
        tokens = lexer.tokenize(sql)
    except lexer.SqlLexError as exc:
        return [ViewLintFinding(name, int(exc.line), "VL_LEX_ERROR", str(exc.code))]

    mart = vm.schema
    raw: list[tuple[int, str, str]] = []
    schema_created = False
    created: list[tuple[str, int]] = []  # (view, dòng) theo thứ tự tạo, chỉ view thuộc mart
    created_set: set[str] = set()
    commented: set[str] = set()

    for stmt in lexer.split_statements(tokens):
        first_line = stmt[0].line
        info = _classify(stmt)

        if info.kind in ("other", "comment_other"):
            raw.append((first_line, "VL_STATEMENT_KIND", "câu lệnh không thuộc 4 loại cho phép"))
            if info.kind == "other":
                raw.extend(_string_findings(stmt))
                raw.extend(_star_findings(stmt))
                raw.extend(
                    _relation_findings(
                        stmt, 0, mart_schema=mart, dwh_tables=dwh_tables, created_views=frozenset(created_set)
                    )
                )
            continue

        in_mart = info.schema == mart
        if not in_mart:
            raw.append((info.name_line, "VL_SCHEMA", f"đối tượng không thuộc schema {mart}"))

        if info.kind == "create_schema":
            if in_mart:
                schema_created = True
        elif info.kind == "create_view":
            body = stmt[info.body_start:]
            raw.extend(_string_findings(body))
            raw.extend(_star_findings(stmt))
            raw.extend(
                _relation_findings(
                    stmt,
                    info.body_start,
                    mart_schema=mart,
                    dwh_tables=dwh_tables,
                    created_views=frozenset(created_set),
                )
            )
            if in_mart:
                if not schema_created:
                    raw.append((info.name_line, "VL_SCHEMA", f"view được tạo trước CREATE SCHEMA {mart}"))
                if info.name not in vm.names:
                    raw.append((info.name_line, "VL_VIEW_SET", f"view {info.name} không có trong View_Manifest"))
                elif info.name in created_set:
                    raw.append((info.name_line, "VL_VIEW_SET", f"view {info.name} bị tạo lại"))
                else:
                    created.append((info.name, info.name_line))
                created_set.add(info.name)
        elif info.kind == "comment_view":
            if in_mart:
                if info.name not in created_set:
                    raw.append((info.name_line, "VL_VIEW_SET", f"COMMENT ON VIEW cho view {info.name} chưa được tạo"))
                else:
                    commented.add(info.name)
        # comment_schema: chỉ cần kiểm schema (đã làm ở trên).

    # Thứ tự view theo View_Manifest (so trên các view của manifest đã được tạo).
    created_names = [n for n, _ in created]
    expected = [n for n in vm.names if n in set(created_names)]
    for (actual_name, line), expected_name in zip(created, expected):
        if actual_name != expected_name:
            raw.append((line, "VL_VIEW_SET", f"view {actual_name} sai thứ tự so với View_Manifest"))
            break

    for view_name, line in created:
        if view_name not in commented:
            raw.append((line, "VL_VIEW_SET", f"view {view_name} thiếu COMMENT ON VIEW"))

    eof_line = sql.count("\n") + 1
    for view_name in vm.names:
        if view_name not in created_set:
            raw.append((eof_line, "VL_VIEW_SET", f"view {view_name} của View_Manifest không được tạo"))

    findings = {ViewLintFinding(name, line, code, detail) for line, code, detail in raw}
    return sorted(findings, key=lambda f: (f.line, LINT_CODES.index(f.code), f.detail))
