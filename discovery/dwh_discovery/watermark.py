"""Watermark_Column cho incremental load (Req 6.3, 9.1–9.6; design component 12).

Module phân tích thuần: chỉ đọc ``TableInfo``/``RelationInfo`` đã thu thập (catalog + profiler),
không chạy truy vấn nào tới DB.

Ứng viên (``find_candidates``, Req 9.1):

- (a) cột ``data_type`` thuộc ``{date, timestamp without time zone, timestamp with time zone}``;
- (b) cột ``smallint``/``integer``/``bigint`` hoặc ``numeric`` có ``numeric_scale = 0`` gắn
  sequence/identity/``nextval`` (Req 6.3: ``SequenceLink`` OWNED/IDENTITY/DEFAULT_NEXTVAL,
  ``is_identity`` hoặc default bắt đầu bằng ``nextval(``).
- Cột PII không bao giờ là ứng viên.

Mỗi ứng viên mang ``leading_index`` (cột là ``columns[0]`` của một index, Req 9.2) và
``null_ratio``/``min``/``max``/Profiling_Method lấy nguyên từ profiler (Req 9.3).

Chấm điểm (design component 12), lý do ghi vào ``score_reasons``:

==========================================================  ======
Thành phần                                                   Điểm
==========================================================  ======
Tên thể hiện cập nhật (chứa ``UPDATE_NAME_TOKENS``)          +30
Ngược lại, tên thể hiện phát sinh (chứa ``CREATE_NAME_TOKENS``
hoặc kết thúc bằng ``date``/``time``)                        +20
Gắn sequence/identity/``nextval``                            +15
``leading_index``                                            +20
``null_count = 0``                                           +10
``null_count > 0``                                           −20
Thuộc PK                                                     +5
==========================================================  ======

Hai thành phần tên loại trừ nhau (một cột chỉ được cộng một lần cho tên). ``null_count`` chưa
đo được (``TIMEOUT``) thì không cộng/trừ. So khớp tên trên tên cột lower-case.

Đề xuất (``recommend``, Req 9.4, 9.5): ứng viên sắp theo ``(-score, ordinal_position)``;
``primary`` là phần tử đầu, ``fallback`` là phần tử thứ hai (nếu có), ``strategy = INCREMENTAL``.
Không có ứng viên: ``FULL_LOAD`` khi bảng ``SMALL``, ``SNAPSHOT_DIFF`` với mọi ``size_class``
khác, kèm rủi ro ``NO_WATERMARK`` (``no_watermark_risk``). Mọi đề xuất gắn tag ``INFERRED`` và
nhãn ``CẦN XÁC NHẬN`` trong ``rationale``.

Cặp bảng lịch sử (``analyze_history_pair``, Req 9.6): so sánh cột chung/riêng, số dòng,
``n_tup_ins/upd/del``, ``n_dead_tup`` và khoảng ``min``/``max`` của Watermark_Column chung; mô tả
là suy luận nên luôn gắn ``INFERRED``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import date, datetime

from .models import (
    ColumnInfo,
    HistoryPairAnalysis,
    RelationInfo,
    Risk,
    TableInfo,
    TableStats,
    WatermarkCandidate,
    WatermarkRecommendation,
)

__all__ = [
    "CREATE_NAME_TOKENS",
    "DATE_TYPES",
    "HISTORY_PAIRS",
    "INTEGER_TYPES",
    "NEEDS_CONFIRMATION_LABEL",
    "SCORE_CREATE_NAME",
    "SCORE_LEADING_INDEX",
    "SCORE_NOT_NULL",
    "SCORE_NULLS",
    "SCORE_PK",
    "SCORE_SEQUENCE",
    "SCORE_UPDATE_NAME",
    "TIMESTAMP_TYPES",
    "UPDATE_NAME_TOKENS",
    "analyze_history_pair",
    "analyze_history_pairs",
    "candidate_kind",
    "find_candidates",
    "has_sequence",
    "is_leading_index",
    "no_watermark_risk",
    "rank_candidates",
    "recommend",
    "recommend_all",
    "score_column",
]

NEEDS_CONFIRMATION_LABEL = "CẦN XÁC NHẬN"

DATE_TYPES: frozenset[str] = frozenset({"date"})
TIMESTAMP_TYPES: frozenset[str] = frozenset({
    "timestamp without time zone", "timestamp with time zone",
})
INTEGER_TYPES: frozenset[str] = frozenset({"smallint", "integer", "bigint"})

UPDATE_NAME_TOKENS: tuple[str, ...] = ("lastchange", "last_change", "updated", "modified", "upd")
CREATE_NAME_TOKENS: tuple[str, ...] = ("txdate", "created", "logtime", "time_exec", "tradingtime")
CREATE_NAME_SUFFIXES: tuple[str, ...] = ("date", "time")

SCORE_UPDATE_NAME = 30
SCORE_CREATE_NAME = 20
SCORE_SEQUENCE = 15
SCORE_LEADING_INDEX = 20
SCORE_NOT_NULL = 10
SCORE_NULLS = -20
SCORE_PK = 5

# Cặp (bảng hiện hành, bảng lịch sử) trong Core_Tables (Req 9.6).
HISTORY_PAIRS: tuple[tuple[str, str], ...] = (("orders", "ordershist"),)

_UNKNOWN = "UNKNOWN"


# ---------------------------------------------------------------------------
# Ứng viên
# ---------------------------------------------------------------------------


def has_sequence(table: TableInfo, col: ColumnInfo) -> bool:
    """Cột gắn sequence/identity/``nextval`` (Req 6.3)."""
    if col.is_identity:
        return True
    if col.default and col.default.strip().lower().startswith("nextval("):
        return True
    return any(link.column == col.name for link in table.sequences)


def _is_integer_like(col: ColumnInfo) -> bool:
    dt = (col.data_type or "").lower()
    if dt in INTEGER_TYPES:
        return True
    return dt == "numeric" and col.num_scale == 0


def candidate_kind(table: TableInfo, col: ColumnInfo) -> str | None:
    """``TIMESTAMP``/``DATE``/``SEQUENCE`` khi cột là ứng viên watermark, ngược lại ``None``."""
    if col.is_pii:
        return None
    dt = (col.data_type or "").lower()
    if dt in TIMESTAMP_TYPES:
        return "TIMESTAMP"
    if dt in DATE_TYPES:
        return "DATE"
    if _is_integer_like(col) and has_sequence(table, col):
        return "SEQUENCE"
    return None


def is_leading_index(table: TableInfo, column: str) -> bool:
    """Cột là cột đầu tiên (``columns[0]``) của ít nhất một index (Req 9.2)."""
    return any(ix.columns and ix.columns[0] == column for ix in table.indexes)


def score_column(table: TableInfo, col: ColumnInfo, *, leading_index: bool) -> tuple[int, list[str]]:
    """Điểm và lý do theo bảng chấm điểm ở docstring module."""
    name = col.name.lower()
    score = 0
    reasons: list[str] = []
    update_tok = next((t for t in UPDATE_NAME_TOKENS if t in name), None)
    if update_tok is not None:
        score += SCORE_UPDATE_NAME
        reasons.append(f"tên thể hiện thời điểm cập nhật ('{update_tok}') +{SCORE_UPDATE_NAME}")
    else:
        create_tok = next((t for t in CREATE_NAME_TOKENS if t in name), None)
        if create_tok is None:
            create_tok = next((f"*{s}" for s in CREATE_NAME_SUFFIXES if name.endswith(s)), None)
        if create_tok is not None:
            score += SCORE_CREATE_NAME
            reasons.append(f"tên thể hiện thời điểm phát sinh ('{create_tok}') +{SCORE_CREATE_NAME}")
    if has_sequence(table, col):
        score += SCORE_SEQUENCE
        reasons.append(f"gắn sequence/identity/nextval +{SCORE_SEQUENCE}")
    if leading_index:
        score += SCORE_LEADING_INDEX
        reasons.append(f"là cột đầu của index +{SCORE_LEADING_INDEX}")
    null_count = col.profile.null_count if col.profile is not None else None
    if null_count is not None:
        if null_count == 0:
            score += SCORE_NOT_NULL
            reasons.append(f"không có null +{SCORE_NOT_NULL}")
        elif null_count > 0:
            score += SCORE_NULLS
            reasons.append(f"có {null_count} dòng null {SCORE_NULLS}")
    if col.is_pk:
        score += SCORE_PK
        reasons.append(f"thuộc PK +{SCORE_PK}")
    return score, reasons


def find_candidates(table: TableInfo) -> list[WatermarkCandidate]:
    """Watermark_Column ứng viên theo thứ tự ``ordinal_position`` (Req 9.1–9.3)."""
    out: list[WatermarkCandidate] = []
    for col in sorted(table.columns, key=lambda c: c.ordinal):
        kind = candidate_kind(table, col)
        if kind is None:
            continue
        leading = is_leading_index(table, col.name)
        score, reasons = score_column(table, col, leading_index=leading)
        p = col.profile
        out.append(WatermarkCandidate(
            column=col.name,
            kind=kind,  # type: ignore[arg-type]
            leading_index=leading,
            null_ratio=p.null_ratio,
            min_value=p.min_value,
            max_value=p.max_value,
            method=p.method,
            score=score,
            score_reasons=reasons,
        ))
    return out


def rank_candidates(table: TableInfo, candidates: Sequence[WatermarkCandidate]) -> list[WatermarkCandidate]:
    """Sắp theo điểm giảm dần; hòa thì theo ``ordinal_position``."""
    ordinal = {c.name: c.ordinal for c in table.columns}
    return sorted(candidates, key=lambda c: (-c.score, ordinal.get(c.column, 1 << 30), c.column))


# ---------------------------------------------------------------------------
# Đề xuất
# ---------------------------------------------------------------------------


def _fmt_candidate(c: WatermarkCandidate) -> str:
    reasons = "; ".join(c.score_reasons) if c.score_reasons else "không có thành phần điểm"
    return f"{c.column} ({c.kind}, điểm {c.score}: {reasons})"


def _no_watermark_strategy(table: TableInfo) -> str:
    return "FULL_LOAD" if table.size_class == "SMALL" else "SNAPSHOT_DIFF"


_STRATEGY_RISK = {
    "FULL_LOAD": "FULL_LOAD tải lại toàn bảng mỗi lần chạy, chi phí tăng khi bảng lớn dần",
    "SNAPSHOT_DIFF": (
        "SNAPSHOT_DIFF cần lưu snapshot trước đó để so sánh và không bắt được bản ghi "
        "bị xóa rồi thêm lại giữa hai lần chạy"
    ),
}


def recommend(table: TableInfo) -> WatermarkRecommendation:
    """Watermark_Column chính + dự phòng kèm lý do (Req 9.4); không có ứng viên → Req 9.5."""
    ranked = rank_candidates(table, find_candidates(table))
    if not ranked:
        strategy = _no_watermark_strategy(table)
        rationale = (
            f"Không có Watermark_Column ứng viên (không có cột date/timestamp, không có cột số "
            f"nguyên gắn sequence/identity). Đề xuất {strategy} (size_class {table.size_class}). "
            f"Rủi ro: {_STRATEGY_RISK[strategy]}. {NEEDS_CONFIRMATION_LABEL}"
        )
        return WatermarkRecommendation(
            table=table.name, strategy=strategy,  # type: ignore[arg-type]
            primary=None, fallback=None, rationale=rationale, source_tag="INFERRED",
        )
    primary = ranked[0]
    fallback = ranked[1] if len(ranked) > 1 else None
    parts = [f"Chính: {_fmt_candidate(primary)}."]
    if fallback is not None:
        parts.append(f"Dự phòng: {_fmt_candidate(fallback)}.")
    else:
        parts.append("Dự phòng: không có ứng viên thứ hai.")
    parts.append(NEEDS_CONFIRMATION_LABEL)
    return WatermarkRecommendation(
        table=table.name,
        strategy="INCREMENTAL",
        primary=primary.column,
        fallback=fallback.column if fallback is not None else None,
        rationale=" ".join(parts),
        source_tag="INFERRED",
    )


def recommend_all(tables: Mapping[str, TableInfo] | Iterable[TableInfo]) -> list[WatermarkRecommendation]:
    """Đề xuất cho mọi bảng, theo thứ tự đầu vào."""
    items = tables.values() if isinstance(tables, Mapping) else tables
    return [recommend(t) for t in items]


def no_watermark_risk(rec: WatermarkRecommendation) -> Risk | None:
    """Risk ``NO_WATERMARK`` khi đề xuất không phải ``INCREMENTAL`` (Req 9.5), ngược lại ``None``."""
    if rec.strategy == "INCREMENTAL":
        return None
    return Risk(
        code="NO_WATERMARK",
        table=rec.table,
        column=None,
        evidence="Không có cột date/timestamp hoặc cột số nguyên gắn sequence/identity/nextval",
        impact=f"Không tải incremental được; đề xuất {rec.strategy}. {_STRATEGY_RISK[rec.strategy]}",
    )


# ---------------------------------------------------------------------------
# Cặp bảng lịch sử (Req 9.6)
# ---------------------------------------------------------------------------


def _relation_for(table: TableInfo, rels: Sequence[RelationInfo]) -> RelationInfo | None:
    for r in rels:
        if r.schema == table.schema and r.name == table.name:
            return r
    return next((r for r in rels if r.name == table.name), None)


def _s(value: object) -> str:
    return _UNKNOWN if value is None else str(value)


def _row_count(table: TableInfo, rel: RelationInfo | None) -> tuple[int | None, str]:
    if table.row_count is not None:
        return table.row_count, table.row_count_method
    if rel is not None and rel.row_count is not None:
        return rel.row_count, rel.row_count_method
    if rel is not None and rel.reltuples >= 0 and rel.has_stats:
        return rel.reltuples, "ESTIMATE"
    return None, table.row_count_method


def _parse_bound(kind: str, value: str | None) -> object | None:
    """Giá trị ``min``/``max`` (dạng ``::text``) thành kiểu so sánh được; ``None`` nếu không parse được."""
    if value is None:
        return None
    text = value.strip()
    try:
        if kind == "SEQUENCE":
            return int(text)
        if kind == "DATE":
            return date.fromisoformat(text)
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _comparable(a: object | None, b: object | None) -> bool:
    if a is None or b is None or type(a) is not type(b):
        return False
    if isinstance(a, datetime) and isinstance(b, datetime):
        return (a.tzinfo is None) == (b.tzinfo is None)
    return True


def _stat(stats: TableStats | None, name: str) -> int | None:
    return None if stats is None else getattr(stats, name)


def analyze_history_pair(
    current: TableInfo, history: TableInfo, rels: Sequence[RelationInfo]
) -> HistoryPairAnalysis:
    """Mô tả cơ chế dữ liệu di chuyển giữa bảng hiện hành và bảng lịch sử (Req 9.6, ``INFERRED``)."""
    cur_names = [c.name for c in sorted(current.columns, key=lambda c: c.ordinal)]
    his_names = [c.name for c in sorted(history.columns, key=lambda c: c.ordinal)]
    his_set = set(his_names)
    cur_set = set(cur_names)
    common = [n for n in cur_names if n in his_set]
    only_current = [n for n in cur_names if n not in his_set]
    only_history = [n for n in his_names if n not in cur_set]

    cur_rel = _relation_for(current, rels)
    his_rel = _relation_for(history, rels)
    cur_stats = cur_rel.stats if cur_rel is not None else None
    his_stats = his_rel.stats if his_rel is not None else None

    evidence: dict[str, str] = {}
    findings: list[str] = []

    cur_rows, cur_method = _row_count(current, cur_rel)
    his_rows, his_method = _row_count(history, his_rel)
    evidence[f"{current.name}.row_count"] = f"{_s(cur_rows)} ({cur_method})"
    evidence[f"{history.name}.row_count"] = f"{_s(his_rows)} ({his_method})"
    for t, stats in ((current.name, cur_stats), (history.name, his_stats)):
        for metric in ("n_tup_ins", "n_tup_upd", "n_tup_del", "n_dead_tup"):
            evidence[f"{t}.{metric}"] = _s(_stat(stats, metric))

    evidence["common_columns"] = str(len(common))
    evidence[f"only_{current.name}"] = ", ".join(only_current) if only_current else "—"
    evidence[f"only_{history.name}"] = ", ".join(only_history) if only_history else "—"

    if not only_current and not only_history:
        findings.append("Hai bảng có cùng tập cột, phù hợp với việc chép nguyên dòng sang bảng lịch sử.")
    elif common:
        findings.append(
            f"Hai bảng có {len(common)} cột chung; {len(only_current)} cột chỉ có ở {current.name}, "
            f"{len(only_history)} cột chỉ có ở {history.name}."
        )
    else:
        findings.append("Hai bảng không có cột chung; chưa thấy dấu hiệu chép dòng giữa hai bảng.")

    cur_del = _stat(cur_stats, "n_tup_del")
    his_ins = _stat(his_stats, "n_tup_ins")
    if cur_del is not None and his_ins is not None:
        if cur_del > 0 and his_ins > 0:
            findings.append(
                f"{current.name} có n_tup_del = {cur_del} và {history.name} có n_tup_ins = {his_ins}, "
                f"gợi ý dữ liệu được chuyển từ {current.name} sang {history.name} theo lô "
                f"(xóa ở bảng hiện hành sau khi ghi vào bảng lịch sử)."
            )
        elif cur_del == 0 and his_ins > 0:
            findings.append(
                f"{current.name} chưa ghi nhận lần xóa nào (n_tup_del = 0) trong khi {history.name} có "
                f"n_tup_ins = {his_ins}; dữ liệu lịch sử có thể được ghi song song hoặc thống kê đã bị reset."
            )
        elif his_ins == 0:
            findings.append(f"{history.name} chưa ghi nhận lần insert nào (n_tup_ins = 0) kể từ lần reset thống kê.")
    else:
        findings.append("Thiếu thống kê pg_stat_user_tables để so sánh insert/delete giữa hai bảng.")

    # Watermark_Column chung: ứng viên có ở cả hai bảng với cùng kind.
    cur_cands = {c.column: c for c in rank_candidates(current, find_candidates(current))}
    his_cands = {c.column: c for c in find_candidates(history)}
    common_wm = [c for c in cur_cands.values() if c.column in his_cands and his_cands[c.column].kind == c.kind]
    if common_wm:
        evidence["common_watermark_columns"] = ", ".join(c.column for c in common_wm)
    else:
        evidence["common_watermark_columns"] = "—"
        findings.append("Không có Watermark_Column chung để so sánh khoảng thời gian giữa hai bảng.")
    for i, cc in enumerate(common_wm):
        hc = his_cands[cc.column]
        evidence[f"{current.name}.{cc.column}.range"] = (
            f"{_s(cc.min_value)} .. {_s(cc.max_value)} ({cc.method})"
        )
        evidence[f"{history.name}.{cc.column}.range"] = (
            f"{_s(hc.min_value)} .. {_s(hc.max_value)} ({hc.method})"
        )
        if i > 0:
            continue  # chỉ diễn giải cho Watermark_Column chung xếp hạng cao nhất
        cur_min = _parse_bound(cc.kind, cc.min_value)
        his_max = _parse_bound(cc.kind, hc.max_value)
        cur_max = _parse_bound(cc.kind, cc.max_value)
        his_min = _parse_bound(cc.kind, hc.min_value)
        if _comparable(cur_min, his_max) and _comparable(cur_max, his_min):
            if his_max <= cur_min:  # type: ignore[operator]
                findings.append(
                    f"Theo {cc.column}, dữ liệu {history.name} không muộn hơn dữ liệu {current.name} "
                    f"(max lịch sử ≤ min hiện hành): hai khoảng không chồng lấn, phù hợp với việc "
                    f"chuyển dữ liệu cũ sang bảng lịch sử."
                )
            elif his_min > cur_max:  # type: ignore[operator]
                findings.append(
                    f"Theo {cc.column}, dữ liệu {history.name} mới hơn toàn bộ dữ liệu {current.name}; "
                    f"không khớp mô hình chuyển dữ liệu cũ sang lịch sử."
                )
            else:
                findings.append(
                    f"Theo {cc.column}, khoảng giá trị của hai bảng chồng lấn; cần kiểm tra trùng dòng "
                    f"khi hợp nhất hai bảng trong ETL."
                )
        else:
            findings.append(
                f"Không so sánh được khoảng giá trị {cc.column} (thiếu min/max hoặc khác định dạng)."
            )

    description = (
        f"Suy luận (INFERRED) về cặp {current.name} / {history.name}: "
        + " ".join(findings)
        + f" {NEEDS_CONFIRMATION_LABEL}"
    )
    return HistoryPairAnalysis(
        current=current.name,
        history=history.name,
        common_columns=common,
        only_current=only_current,
        only_history=only_history,
        evidence=evidence,
        description=description,
        source_tag="INFERRED",
    )


def analyze_history_pairs(
    tables: Mapping[str, TableInfo], rels: Sequence[RelationInfo]
) -> list[HistoryPairAnalysis]:
    """Phân tích mọi cặp trong ``HISTORY_PAIRS`` có đủ cả hai bảng."""
    return [
        analyze_history_pair(tables[cur], tables[his], rels)
        for cur, his in HISTORY_PAIRS
        if cur in tables and his in tables
    ]
