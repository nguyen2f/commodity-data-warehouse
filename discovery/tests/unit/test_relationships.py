"""Unit test cho ``relationships`` (Req 6.10, 7.1–7.5)."""

from __future__ import annotations

import subprocess
import sys
from typing import Any

import pytest

from dwh_discovery import relationships as rl
from dwh_discovery import sql_catalog, sql_guard
from dwh_discovery.errors import QueryTimeout
from dwh_discovery.models import (
    ColumnInfo,
    ColumnProfile,
    ConstraintInfo,
    IndexInfo,
    TableInfo,
)
from tests.conftest import FakeSession

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _profile() -> ColumnProfile:
    return ColumnProfile(
        total_rows=None, null_count=None, null_ratio=None, distinct_count=None, distinct_na=False,
        min_value=None, max_value=None, minmax_status="VALUE", method="FULL", pg_stats=None,
        observed_values=None, observed_truncated=False,
    )


def _col(name: str, data_type: str = "character varying", ordinal: int = 1) -> ColumnInfo:
    return ColumnInfo(
        name=name, ordinal=ordinal, data_type=data_type, udt_name=None, char_max_len=None,
        num_precision=None, num_scale=None, is_nullable=True, default=None, is_identity=False,
        comment=None, is_pk=False, is_fk=False, is_pii=False, pii_reason=None, value_class=None,
        source_tag="LIVE", profile=_profile(), meaning=None,
    )


def _pk(*cols: str, name: str = "pk") -> ConstraintInfo:
    return ConstraintInfo(name, "p", list(cols), f"PRIMARY KEY ({', '.join(cols)})", None, None, [])


def _uq(*cols: str, name: str = "uq") -> ConstraintInfo:
    return ConstraintInfo(name, "u", list(cols), f"UNIQUE ({', '.join(cols)})", None, None, [])


def _fk(cols: list[str], ref_table: str, ref_cols: list[str], name: str = "fk") -> ConstraintInfo:
    return ConstraintInfo(name, "f", cols, "FOREIGN KEY ...", "s", ref_table, ref_cols)


def _uix(*cols: str | None, name: str = "uix", where: bool = False) -> IndexInfo:
    definition = "CREATE UNIQUE INDEX uix ON s.t USING btree (x)" + (" WHERE (x > 0)" if where else "")
    return IndexInfo(name, list(cols), len(cols), True, False, "btree", definition, None)


def _table(name: str, cols: list[ColumnInfo], *, constraints=(), indexes=(),
           size_class: str = "SMALL", row_count_method: str = "EXACT") -> TableInfo:
    return TableInfo(
        schema="s", name=name, comment=None, source_tag="LIVE", size_class=size_class,
        row_count=10, row_count_method=row_count_method, columns=cols, attributes=[],
        constraints=list(constraints), indexes=list(indexes), sequences=[],
    )


# ---------------------------------------------------------------------------
# match_rule, compatible
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("a, b, rule", [
    ("membercode", "MemberCode", "EXACT"),
    ("membercode", "member_code", "UNDERSCORE_INSENSITIVE"),
    ("member", "memberid", "KEY_SUFFIX"),
    ("member_no", "member", "KEY_SUFFIX"),
    ("symbol", "symbolcd", "KEY_SUFFIX"),
    ("sym", "symid", None),            # gốc < 4 ký tự
    ("acct", "acctno", "KEY_SUFFIX"),  # gốc đúng 4 ký tự
    ("acctno", "account", "ALIAS"),
    ("acct_no", "account_no", "ALIAS"),
    ("account", "accountno", "KEY_SUFFIX"),  # KEY_SUFFIX đứng trước ALIAS
    ("status", "side", None),
    ("member", "memberxx", None),
])
def test_match_rule(a, b, rule):
    assert rl.match_rule(a, b) == rule
    assert rl.match_rule(b, a) == rule


def test_aliases_are_generic_pairs():
    assert all(len(p) == 2 for p in rl.ALIASES)
    assert frozenset({"acctno", "account"}) in rl.ALIASES


@pytest.mark.parametrize("t1, t2, ok", [
    ("character varying", "text", True),
    ("integer", "numeric", True),
    ("bigint", "smallint", True),
    ("date", "timestamp without time zone", True),
    ("boolean", "boolean", True),
    ("uuid", "uuid", True),
    ("integer", "character varying", False),
    ("boolean", "integer", False),
    ("real", "integer", False),
])
def test_compatible(t1, t2, ok):
    assert rl.compatible(t1, t2) is ok


# ---------------------------------------------------------------------------
# key_side
# ---------------------------------------------------------------------------


def test_key_side_kinds_and_priority():
    t = _table("t", [_col("a"), _col("b", ordinal=2), _col("c", ordinal=3), _col("d", ordinal=4)],
               constraints=[_pk("a", "b"), _uq("c")],
               indexes=[_uix("b", name="ub"), _uix(None, name="expr"), _uix("d", where=True)])
    ka = rl.key_side(t, "a")
    assert ka is not None and ka.kind == "PK" and ka.composite
    kb = rl.key_side(t, "b")  # khóa một cột (unique index) trước khóa ghép (PK)
    assert kb is not None and kb.kind == "UNIQUE_INDEX" and not kb.composite
    kc = rl.key_side(t, "c")
    assert kc is not None and kc.kind == "UNIQUE" and not kc.composite
    assert rl.key_side(t, "d") is None  # partial unique index bị bỏ


# ---------------------------------------------------------------------------
# inferred_pairs, physical_fks, selection
# ---------------------------------------------------------------------------


def _model() -> dict[str, TableInfo]:
    accounts = _table("accounts", [_col("acctno"), _col("status", ordinal=2)], constraints=[_pk("acctno")])
    orders = _table("orders", [_col("orderid"), _col("account", ordinal=2), _col("status", ordinal=3),
                               _col("symbol", ordinal=4)], constraints=[_pk("orderid")])
    instruments = _table("instruments", [_col("symbol")], constraints=[_pk("symbol")])
    hist = _table("ordershist", [_col("orderid"), _col("symbol", ordinal=2)],
                  indexes=[_uix("orderid", name="u_hist")])
    return {t.name: t for t in (accounts, orders, instruments, hist)}


def _key(r) -> tuple:
    return (r.from_table, tuple(r.from_columns), r.to_table, tuple(r.to_columns))


def test_inferred_pairs_classification():
    rels = rl.inferred_pairs(_model())
    by = {_key(r): r for r in rels}
    assert all(r.kind == "INFERRED" and r.source_tag == "INFERRED" for r in rels)

    # Một phía khóa: phía đó là cha.
    r = by[("orders", ("account",), "accounts", ("acctno",))]
    assert r.key_side and r.key_side_kind == "PK" and r.match_rule == "ALIAS"
    assert ("accounts", ("acctno",), "orders", ("account",)) not in by

    # Cả hai phía khóa: hai chiều.
    assert by[("orders", ("orderid",), "ordershist", ("orderid",))].key_side_kind == "UNIQUE_INDEX"
    assert by[("ordershist", ("orderid",), "orders", ("orderid",))].key_side_kind == "PK"

    # Không phía nào khóa: một quan hệ, NOT_APPLICABLE.
    st = [r for r in rels if r.from_columns == ["status"] or r.to_columns == ["status"]]
    assert len(st) == 1 and not st[0].key_side and st[0].orphan_method == "NOT_APPLICABLE"
    assert st[0].match_rule == "EXACT" and st[0].key_side_kind is None

    # orders.symbol / ordershist.symbol: cả hai phía không phải khóa.
    non_key = rl.non_key_pairs(rels)
    assert {_key(r) for r in non_key} == {
        _key(st[0]), ("orders", ("symbol",), "ordershist", ("symbol",)),
    }
    assert all(r.key_side for r in rl.select_for_orphan_check(rels))
    assert not any(r in rl.select_for_er(rels) for r in non_key)
    assert len(rl.select_for_orphan_check(rels)) == len(rels) - len(non_key)


def test_incompatible_types_not_paired():
    a = _table("a", [_col("memberid", "integer")], constraints=[_pk("memberid")])
    b = _table("b", [_col("memberid", "character varying")])
    assert rl.inferred_pairs([a, b]) == []


def test_physical_fk_live_and_excluded_from_inferred():
    m = _model()
    m["orders"].constraints.append(_fk(["symbol"], "instruments", ["symbol"]))
    fks = rl.physical_fks(m)
    assert len(fks) == 1
    fk = fks[0]
    assert (fk.kind, fk.source_tag, fk.match_rule) == ("FK", "LIVE", "PHYSICAL_FK")
    assert fk.key_side and fk.key_side_kind == "PK" and fk.note == rl.FK_NOTE
    inferred = {_key(r) for r in rl.inferred_pairs(m)}
    assert ("orders", ("symbol",), "instruments", ("symbol",)) not in inferred
    assert ("ordershist", ("symbol",), "instruments", ("symbol",)) in inferred
    assert fk in rl.select_for_er(fks)


def test_physical_fk_parent_outside_scope():
    t = _table("orders", [_col("x")], constraints=[
        ConstraintInfo("fk", "f", ["x"], "FOREIGN KEY ...", "other", "p", ["y"])])
    fk = rl.physical_fks([t])[0]
    assert fk.to_table == "other.p" and fk.key_side and fk.key_side_kind is None


# ---------------------------------------------------------------------------
# run_orphan_checks
# ---------------------------------------------------------------------------

_Q13_TEXT = sql_catalog.statements("Q13_orphan")[0]


class Q13Responder:
    def __init__(self, result: dict[str, int], *, timeout_full: bool = False,
                 timeout_sampled: bool = False) -> None:
        self.result = result
        self.timeout_full = timeout_full
        self.timeout_sampled = timeout_sampled
        self.log: list[bool] = []

    def __call__(self, qid: str, params: dict, idents: dict, fragments: dict) -> list[dict[str, Any]]:
        final = sql_catalog.render_preview(_Q13_TEXT, params, idents, fragments)
        assert sql_guard.check(final).allowed, final
        sampled = fragments["sample"] == sql_catalog.SAMPLE_SYSTEM
        self.log.append(sampled)
        if (sampled and self.timeout_sampled) or (not sampled and self.timeout_full):
            raise QueryTimeout(qid)
        return [dict(self.result)]


def _one_rel(m: dict[str, TableInfo]):
    rels = rl.inferred_pairs(m)
    return [r for r in rels if _key(r) == ("orders", ("account",), "accounts", ("acctno",))][0]


def test_orphan_full():
    m = _model()
    rel = _one_rel(m)
    resp = Q13Responder({"child_rows": 10, "non_null_rows": 8, "orphan_rows": 2})
    s = FakeSession({"Q13_orphan": resp})
    rl.run_orphan_checks(s, [rel], m)
    assert resp.log == [False]
    assert rel.orphan_method == "FULL" and rel.orphan_ratio == 0.25
    call = s.calls[0]
    assert call.idents == {"cschema": "s", "ctable": "orders", "ccol": "account",
                           "pschema": "s", "ptable": "accounts", "pcol": "acctno"}


def test_orphan_large_child_sampled_directly():
    m = _model()
    m["orders"].size_class = "LARGE"
    rel = _one_rel(m)
    resp = Q13Responder({"child_rows": 0, "non_null_rows": 0, "orphan_rows": 0})
    rl.run_orphan_checks(FakeSession({"Q13_orphan": resp}), [rel], m)
    assert resp.log == [True]
    assert rel.orphan_method == "SAMPLED" and rel.orphan_ratio is None
    assert rl.NO_NON_NULL_NOTE in rel.note and rl.EMPTY_SAMPLE_NOTE in rel.note


def test_orphan_timeout_chain():
    m = _model()
    rel = _one_rel(m)
    resp = Q13Responder({"child_rows": 5, "non_null_rows": 5, "orphan_rows": 0}, timeout_full=True)
    rl.run_orphan_checks(FakeSession({"Q13_orphan": resp}), [rel], m)
    assert resp.log == [False, True] and rel.orphan_method == "SAMPLED" and rel.orphan_ratio == 0.0

    rel2 = _one_rel(m)
    resp2 = Q13Responder({}, timeout_full=True, timeout_sampled=True)
    rl.run_orphan_checks(FakeSession({"Q13_orphan": resp2}), [rel2], m)
    assert rel2.orphan_method == "TIMEOUT" and rel2.orphan_rows is None


def test_orphan_skips_non_key_and_unknown_tables():
    m = _model()
    rels = rl.inferred_pairs(m)
    s = FakeSession({"Q13_orphan": Q13Responder({"child_rows": 1, "non_null_rows": 1, "orphan_rows": 0})})
    only_orders = {"orders": m["orders"]}
    rl.run_orphan_checks(s, rels, only_orders)
    assert s.calls == []
    for r in rels:
        assert r.orphan_method == "NOT_APPLICABLE"
        if r.key_side:
            assert rl.PARENT_UNKNOWN_NOTE in r.note


def test_relationships_imports_without_psycopg2():
    code = (
        "import sys; import dwh_discovery.relationships; "
        "sys.exit(1 if 'psycopg2' in sys.modules else 0)"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                          cwd=str(sql_catalog.SQL_DIR.parent))
    assert proc.returncode == 0, proc.stderr
