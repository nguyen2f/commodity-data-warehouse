"""Unit test cho ``watermark.analyze_history_pair`` (Req 9.6).

Dùng cặp ``orders``/``ordershist`` mẫu với cột và số liệu tự đặt (không phải giá trị khảo sát thật):

- ``orders``: ``orderid`` (bigint, ``nextval``, PK), ``side``, ``qty``, ``txdate`` (date),
  ``lastchange`` (timestamp), ``status`` (chỉ có ở bảng hiện hành).
- ``ordershist``: ``orderid`` (bigint, không gắn sequence), ``side``, ``qty``, ``txdate``,
  ``lastchange``, ``archived_at`` (chỉ có ở bảng lịch sử).

Watermark_Column chung là ``lastchange`` (xếp hạng cao nhất ở ``orders``) và ``txdate``;
``orderid`` chỉ là ứng viên ở ``orders`` nên không được tính là chung.
"""

from __future__ import annotations

from dwh_discovery.models import (
    ColumnInfo,
    ColumnProfile,
    HistoryPairAnalysis,
    RelationInfo,
    TableInfo,
    TableStats,
)
from dwh_discovery.watermark import NEEDS_CONFIRMATION_LABEL, analyze_history_pair

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _profile(min_value: str | None = None, max_value: str | None = None, *,
             null_count: int | None = 0, method: str = "FULL") -> ColumnProfile:
    return ColumnProfile(
        total_rows=None, null_count=null_count, null_ratio=None if null_count is None else 0.0,
        distinct_count=None, distinct_na=False, min_value=min_value, max_value=max_value,
        minmax_status="VALUE", method=method, pg_stats=None, observed_values=None,
        observed_truncated=False,
    )


def _col(name: str, ordinal: int, data_type: str = "character varying", *,
         profile: ColumnProfile | None = None, default: str | None = None,
         is_pk: bool = False) -> ColumnInfo:
    return ColumnInfo(
        name=name, ordinal=ordinal, data_type=data_type, udt_name=None, char_max_len=None,
        num_precision=None, num_scale=None, is_nullable=not is_pk, default=default,
        is_identity=False, comment=None, is_pk=is_pk, is_fk=False, is_pii=False, pii_reason=None,
        value_class=None, source_tag="LIVE", profile=profile or _profile(), meaning=None,
    )


def _table(name: str, cols: list[ColumnInfo], *, row_count: int | None = None,
           row_count_method: str = "EXACT", schema: str = "s") -> TableInfo:
    return TableInfo(
        schema=schema, name=name, comment=None, source_tag="LIVE", size_class="SMALL",
        row_count=row_count, row_count_method=row_count_method, columns=cols, attributes=[],
        constraints=[], indexes=[], sequences=[],
    )


def _stats(*, ins: int | None, upd: int | None, dele: int | None, dead: int | None) -> TableStats:
    return TableStats(
        total_bytes=8192, heap_bytes=8192, index_bytes=0, n_live_tup=None, n_dead_tup=dead,
        n_tup_ins=ins, n_tup_upd=upd, n_tup_del=dele, last_vacuum=None, last_autovacuum=None,
        last_analyze=None, last_autoanalyze=None, storage_per_row=None,
    )


def _rel(name: str, stats: TableStats | None, *, schema: str = "s", reltuples: int = -1,
         has_stats: bool = False, row_count: int | None = None,
         row_count_method: str = "UNKNOWN") -> RelationInfo:
    return RelationInfo(
        relid=1, schema=schema, name=name, kind="table", partition_of=None, partkey=None,
        reltuples=reltuples, has_stats=has_stats, row_count=row_count,
        row_count_method=row_count_method, size_class="SMALL", stats=stats, has_pk=None,
        is_core=True, is_related=False,
    )


CUR_TXDATE = ("2024-03-01", "2024-03-31")
CUR_LASTCHANGE = ("2024-03-01 08:00:00", "2024-03-31 17:00:00")
HIS_TXDATE = ("2024-01-02", "2024-02-28")
HIS_LASTCHANGE = ("2024-01-02 08:00:00", "2024-02-28 17:00:00")


def _orders(*, lastchange: tuple[str | None, str | None] = CUR_LASTCHANGE,
            txdate: tuple[str | None, str | None] = CUR_TXDATE,
            row_count: int | None = 120, row_count_method: str = "EXACT",
            lastchange_method: str = "FULL") -> TableInfo:
    return _table("orders", [
        _col("orderid", 1, "bigint", default="nextval('seq_orders'::regclass)", is_pk=True,
             profile=_profile("1", "500")),
        _col("side", 2),
        _col("qty", 3, "numeric"),
        _col("txdate", 4, "date", profile=_profile(*txdate)),
        _col("lastchange", 5, "timestamp without time zone",
             profile=_profile(*lastchange, method=lastchange_method)),
        _col("status", 6),
    ], row_count=row_count, row_count_method=row_count_method)


def _ordershist(*, lastchange: tuple[str | None, str | None] = HIS_LASTCHANGE,
                txdate: tuple[str | None, str | None] = HIS_TXDATE,
                row_count: int | None = 4500, row_count_method: str = "EXACT") -> TableInfo:
    return _table("ordershist", [
        _col("orderid", 1, "bigint", profile=_profile("1", "380")),
        _col("side", 2),
        _col("qty", 3, "numeric"),
        _col("txdate", 4, "date", profile=_profile(*txdate)),
        _col("lastchange", 5, "timestamp without time zone", profile=_profile(*lastchange)),
        _col("archived_at", 6, "timestamp without time zone",
             profile=_profile("2024-02-01 00:00:00", "2024-03-01 00:00:00")),
    ], row_count=row_count, row_count_method=row_count_method)


def _rels(*, cur: TableStats | None = None, his: TableStats | None = None) -> list[RelationInfo]:
    cur = cur if cur is not None else _stats(ins=900, upd=250, dele=780, dead=15)
    his = his if his is not None else _stats(ins=780, upd=0, dele=0, dead=0)
    return [_rel("orders", cur), _rel("ordershist", his)]


def _analyze(current: TableInfo | None = None, history: TableInfo | None = None,
             rels: list[RelationInfo] | None = None) -> HistoryPairAnalysis:
    return analyze_history_pair(
        current or _orders(), history or _ordershist(), _rels() if rels is None else rels,
    )


# ---------------------------------------------------------------------------
# Cột chung / riêng
# ---------------------------------------------------------------------------


def test_common_and_exclusive_columns_follow_ordinal_order():
    a = _analyze()
    assert a.current == "orders" and a.history == "ordershist"
    assert a.common_columns == ["orderid", "side", "qty", "txdate", "lastchange"]
    assert a.only_current == ["status"]
    assert a.only_history == ["archived_at"]
    assert a.evidence["common_columns"] == "5"
    assert a.evidence["only_orders"] == "status"
    assert a.evidence["only_ordershist"] == "archived_at"
    assert "5 cột chung; 1 cột chỉ có ở orders, 1 cột chỉ có ở ordershist" in a.description


def test_columns_sorted_by_ordinal_not_list_order():
    cur = _orders()
    cur.columns.reverse()
    a = _analyze(current=cur)
    assert a.common_columns == ["orderid", "side", "qty", "txdate", "lastchange"]


def test_identical_column_sets():
    cur = _table("orders", [_col("a", 1), _col("b", 2)])
    his = _table("ordershist", [_col("b", 1), _col("a", 2)])
    a = _analyze(cur, his)
    assert a.common_columns == ["a", "b"]
    assert a.only_current == [] and a.only_history == []
    assert a.evidence["only_orders"] == "—"
    assert a.evidence["only_ordershist"] == "—"
    assert "cùng tập cột" in a.description


def test_no_common_columns():
    cur = _table("orders", [_col("a", 1)])
    his = _table("ordershist", [_col("z", 1)])
    a = _analyze(cur, his)
    assert a.common_columns == []
    assert a.evidence["common_columns"] == "0"
    assert "không có cột chung" in a.description


# ---------------------------------------------------------------------------
# Evidence: số dòng, thống kê
# ---------------------------------------------------------------------------


def test_row_count_evidence_includes_method():
    a = _analyze(history=_ordershist(row_count=4400, row_count_method="ESTIMATE"))
    assert a.evidence["orders.row_count"] == "120 (EXACT)"
    assert a.evidence["ordershist.row_count"] == "4400 (ESTIMATE)"


def test_row_count_falls_back_to_relation():
    cur = _orders(row_count=None, row_count_method="UNKNOWN")
    his = _ordershist(row_count=None, row_count_method="UNKNOWN")
    rels = [
        _rel("orders", None, row_count=130, row_count_method="EXACT"),
        _rel("ordershist", None, reltuples=4321, has_stats=True),
    ]
    a = _analyze(cur, his, rels)
    assert a.evidence["orders.row_count"] == "130 (EXACT)"
    assert a.evidence["ordershist.row_count"] == "4321 (ESTIMATE)"


def test_row_count_unknown_when_missing():
    cur = _orders(row_count=None, row_count_method="TIMEOUT")
    his = _ordershist(row_count=None, row_count_method="UNKNOWN")
    # reltuples = -1 (chưa ANALYZE) không được dùng làm ước lượng.
    rels = [_rel("ordershist", None, reltuples=-1, has_stats=False)]
    a = _analyze(cur, his, rels)
    assert a.evidence["orders.row_count"] == "UNKNOWN (TIMEOUT)"
    assert a.evidence["ordershist.row_count"] == "UNKNOWN (UNKNOWN)"


def test_stats_evidence_per_table():
    a = _analyze()
    ev = a.evidence
    assert (ev["orders.n_tup_ins"], ev["orders.n_tup_upd"], ev["orders.n_tup_del"],
            ev["orders.n_dead_tup"]) == ("900", "250", "780", "15")
    assert (ev["ordershist.n_tup_ins"], ev["ordershist.n_tup_upd"], ev["ordershist.n_tup_del"],
            ev["ordershist.n_dead_tup"]) == ("780", "0", "0", "0")


def test_missing_relation_gives_unknown_stats():
    a = _analyze(rels=[_rel("orders", _stats(ins=900, upd=250, dele=780, dead=15))])
    for metric in ("n_tup_ins", "n_tup_upd", "n_tup_del", "n_dead_tup"):
        assert a.evidence[f"ordershist.{metric}"] == "UNKNOWN"
    assert a.evidence["orders.n_tup_del"] == "780"
    assert "Thiếu thống kê pg_stat_user_tables" in a.description


def test_partial_stats_none_values_are_unknown():
    rels = _rels(cur=_stats(ins=900, upd=None, dele=None, dead=None))
    a = _analyze(rels=rels)
    assert a.evidence["orders.n_tup_ins"] == "900"
    assert a.evidence["orders.n_tup_upd"] == "UNKNOWN"
    assert a.evidence["orders.n_tup_del"] == "UNKNOWN"
    assert a.evidence["orders.n_dead_tup"] == "UNKNOWN"
    assert "Thiếu thống kê pg_stat_user_tables" in a.description


def test_no_rels_at_all():
    a = _analyze(rels=[])
    assert all(a.evidence[f"{t}.{m}"] == "UNKNOWN"
               for t in ("orders", "ordershist")
               for m in ("n_tup_ins", "n_tup_upd", "n_tup_del", "n_dead_tup"))
    assert a.source_tag == "INFERRED"


def test_relation_prefers_same_schema():
    rels = [
        _rel("ordershist", _stats(ins=1, upd=1, dele=1, dead=1), schema="other"),
        _rel("ordershist", _stats(ins=780, upd=0, dele=0, dead=0), schema="s"),
        _rel("orders", _stats(ins=900, upd=250, dele=780, dead=15)),
    ]
    a = _analyze(rels=rels)
    assert a.evidence["ordershist.n_tup_ins"] == "780"


# ---------------------------------------------------------------------------
# Diễn giải insert/delete
# ---------------------------------------------------------------------------


def test_delete_and_insert_suggest_batch_move():
    a = _analyze()
    assert "orders có n_tup_del = 780 và ordershist có n_tup_ins = 780" in a.description
    assert "theo lô" in a.description


def test_no_delete_in_current_with_history_inserts():
    a = _analyze(rels=_rels(cur=_stats(ins=900, upd=250, dele=0, dead=0)))
    assert "n_tup_del = 0" in a.description
    assert "ghi song song hoặc thống kê đã bị reset" in a.description


def test_no_insert_in_history():
    a = _analyze(rels=_rels(his=_stats(ins=0, upd=0, dele=0, dead=0)))
    assert "ordershist chưa ghi nhận lần insert nào (n_tup_ins = 0)" in a.description


# ---------------------------------------------------------------------------
# Watermark_Column chung và khoảng giá trị
# ---------------------------------------------------------------------------


def test_common_watermark_columns_in_rank_order():
    a = _analyze()
    # orderid chỉ là ứng viên SEQUENCE ở orders; archived_at chỉ có ở ordershist.
    assert a.evidence["common_watermark_columns"] == "lastchange, txdate"


def test_common_watermark_range_evidence():
    a = _analyze()
    ev = a.evidence
    assert ev["orders.lastchange.range"] == "2024-03-01 08:00:00 .. 2024-03-31 17:00:00 (FULL)"
    assert ev["ordershist.lastchange.range"] == "2024-01-02 08:00:00 .. 2024-02-28 17:00:00 (FULL)"
    assert ev["orders.txdate.range"] == "2024-03-01 .. 2024-03-31 (FULL)"
    assert ev["ordershist.txdate.range"] == "2024-01-02 .. 2024-02-28 (FULL)"
    assert "orders.orderid.range" not in ev
    assert "ordershist.archived_at.range" not in ev


def test_range_evidence_missing_bounds_and_method():
    cur = _orders(lastchange=(None, None), lastchange_method="TIMEOUT")
    a = _analyze(current=cur)
    assert a.evidence["orders.lastchange.range"] == "UNKNOWN .. UNKNOWN (TIMEOUT)"
    assert "Không so sánh được khoảng giá trị lastchange" in a.description


def test_non_overlapping_ranges():
    a = _analyze()
    assert "Theo lastchange" in a.description
    assert "hai khoảng không chồng lấn" in a.description
    # Chỉ diễn giải cho Watermark_Column chung xếp hạng cao nhất.
    assert "Theo txdate" not in a.description


def test_touching_ranges_count_as_non_overlapping():
    his = _ordershist(lastchange=("2024-01-02 08:00:00", CUR_LASTCHANGE[0]))
    a = _analyze(history=his)
    assert "hai khoảng không chồng lấn" in a.description


def test_overlapping_ranges():
    his = _ordershist(lastchange=("2024-02-01 00:00:00", "2024-03-15 00:00:00"))
    a = _analyze(history=his)
    assert "khoảng giá trị của hai bảng chồng lấn" in a.description
    assert "cần kiểm tra trùng dòng" in a.description


def test_history_newer_than_current():
    his = _ordershist(lastchange=("2024-04-01 00:00:00", "2024-04-30 00:00:00"))
    a = _analyze(history=his)
    assert "ordershist mới hơn toàn bộ dữ liệu orders" in a.description


def test_unparseable_bounds_not_compared():
    his = _ordershist(lastchange=("không phải thời gian", "2024-02-28 17:00:00"))
    a = _analyze(history=his)
    assert a.evidence["ordershist.lastchange.range"] == "không phải thời gian .. 2024-02-28 17:00:00 (FULL)"
    assert "Không so sánh được khoảng giá trị lastchange" in a.description


def test_no_common_watermark_column():
    cur = _table("orders", [_col("orderid", 1, "bigint"), _col("txdate", 2, "date")])
    his = _table("ordershist", [_col("orderid", 1, "bigint"), _col("txdate", 2, "character varying")])
    a = _analyze(cur, his)
    assert a.evidence["common_watermark_columns"] == "—"
    assert "Không có Watermark_Column chung" in a.description
    assert not any(k.endswith(".range") for k in a.evidence)


# ---------------------------------------------------------------------------
# Tag INFERRED và nhãn CẦN XÁC NHẬN
# ---------------------------------------------------------------------------


def test_inferred_tag_and_confirmation_label():
    for a in (
        _analyze(),
        _analyze(rels=[]),
        _analyze(_table("orders", [_col("a", 1)]), _table("ordershist", [_col("z", 1)])),
    ):
        assert a.source_tag == "INFERRED"
        assert a.description.startswith("Suy luận (INFERRED) về cặp orders / ordershist:")
        assert a.description.endswith(NEEDS_CONFIRMATION_LABEL)
        assert NEEDS_CONFIRMATION_LABEL == "CẦN XÁC NHẬN"


def test_evidence_values_are_strings():
    a = _analyze(rels=[])
    assert all(isinstance(k, str) and isinstance(v, str) for k, v in a.evidence.items())
