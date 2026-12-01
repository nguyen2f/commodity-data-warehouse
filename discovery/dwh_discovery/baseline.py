"""So sánh mốc môi trường CCP_DB: số bảng và phiên bản PostgreSQL (Req 2.9, 2.10).

Module thuần, không kết nối DB.

- Mốc (``Baseline.table_count``, ``Baseline.pg_version``) đọc từ ``.env`` qua ``config.load_config``
  (biến ``CCP_BASELINE_TABLE_COUNT``, ``BASELINE_PG_VERSION``; quyết định D14). Module này không
  chứa giá trị mốc nào.
- ``count_tables`` đếm relation loại ``table`` (relkind ``r``) và ``partitioned_table``
  (relkind ``p``), gồm cả partition con. Số partition con được đếm riêng bằng
  ``count_partition_children`` để giải thích chênh lệch khi mốc đo theo cách khác.
- ``compare`` trả đúng một ``BaselineDiff`` cho mỗi chỉ số, theo thứ tự ``TABLE_COUNT``,
  ``PG_VERSION``: ``BASELINE_NOT_SET`` khi mốc chưa đặt, ``MATCH`` khi bằng mốc, ``DIFF`` khi khác.
  Phiên bản không parse được từ ``server_version`` luôn là ``DIFF`` khi mốc đã đặt.
"""

from __future__ import annotations

import re
from typing import Iterable

from .models import Baseline, BaselineDiff, RelationInfo

__all__ = [
    "TABLE_KINDS",
    "compare",
    "count_partition_children",
    "count_tables",
    "parse_pg_version",
]

# relkind r -> "table", p -> "partitioned_table" (collectors._RELKIND_TO_KIND).
TABLE_KINDS = frozenset({"table", "partitioned_table"})

# Tiền tố số dạng <major>.<minor>[.<patch>...] ở đầu chuỗi server_version,
# ví dụ "16.6 (Ubuntu 16.6-1.pgdg22.04+1)" -> "16.6".
_VERSION_RE = re.compile(r"\s*(\d+(?:\.\d+)+)")


def count_tables(relations: Iterable[RelationInfo]) -> int:
    """Số bảng (relkind ``r``, ``p``) trong inventory, gồm partition con."""
    return sum(1 for r in relations if r.kind in TABLE_KINDS)


def count_partition_children(relations: Iterable[RelationInfo]) -> int:
    """Số partition con (bảng có ``partition_of``) trong tập được ``count_tables`` đếm."""
    return sum(1 for r in relations if r.kind in TABLE_KINDS and r.partition_of is not None)


def parse_pg_version(server_version: str | None) -> str | None:
    """Lấy tiền tố phiên bản số có dấu chấm từ ``SHOW server_version``.

    ``"16.6 (Ubuntu ...)"`` -> ``"16.6"``; bản cũ dạng ``"9.6.3"`` giữ nguyên ``"9.6.3"``.
    Hàm idempotent: kết quả đưa lại vào hàm cho lại chính nó.
    Trả ``None`` khi không có tiền tố số có dấu chấm (ví dụ ``"17devel"``, chuỗi rỗng).
    """
    if server_version is None:
        return None
    m = _VERSION_RE.match(server_version)
    return m.group(1) if m else None


def _table_count_diff(observed: int, baseline: int | None, partition_children: int | None) -> BaselineDiff:
    observed_s = str(observed)
    if baseline is None:
        return BaselineDiff(
            metric="TABLE_COUNT", status="BASELINE_NOT_SET", observed=observed_s, baseline=None,
            note="Chưa đặt CCP_BASELINE_TABLE_COUNT trong .env.",
        )
    if observed == baseline:
        return BaselineDiff(
            metric="TABLE_COUNT", status="MATCH", observed=observed_s, baseline=str(baseline), note=None,
        )
    note = f"Số bảng thực tế khác mốc ({observed - baseline:+d})."
    if partition_children:
        note += (
            f" Số bảng thực tế gồm {partition_children} partition con;"
            " mốc có thể được đo theo cách khác."
        )
    return BaselineDiff(
        metric="TABLE_COUNT", status="DIFF", observed=observed_s, baseline=str(baseline), note=note,
    )


def _pg_version_diff(server_version: str | None, baseline: str | None) -> BaselineDiff:
    parsed = parse_pg_version(server_version)
    raw = server_version.strip() if server_version is not None else None
    observed = parsed if parsed is not None else (raw or None)
    base = baseline.strip() if baseline is not None else None
    if not base:
        return BaselineDiff(
            metric="PG_VERSION", status="BASELINE_NOT_SET", observed=observed, baseline=None,
            note="Chưa đặt BASELINE_PG_VERSION trong .env.",
        )
    if parsed is None:
        return BaselineDiff(
            metric="PG_VERSION", status="DIFF", observed=observed, baseline=base,
            note="Không xác định được phiên bản <major>.<minor> từ server_version.",
        )
    if parsed == base:
        return BaselineDiff(metric="PG_VERSION", status="MATCH", observed=parsed, baseline=base, note=None)
    return BaselineDiff(
        metric="PG_VERSION", status="DIFF", observed=parsed, baseline=base,
        note="Phiên bản PostgreSQL thực tế khác mốc.",
    )


def compare(
    observed_tables: int,
    observed_version: str | None,
    baseline: Baseline,
    *,
    partition_child_count: int | None = None,
) -> list[BaselineDiff]:
    """So sánh số bảng và phiên bản PostgreSQL với mốc trong ``.env``.

    ``observed_version`` là giá trị ``SHOW server_version`` (thô hoặc đã parse).
    ``partition_child_count`` (tùy chọn) chỉ dùng để ghi chú khi số bảng ``DIFF``.
    """
    return [
        _table_count_diff(observed_tables, baseline.table_count, partition_child_count),
        _pg_version_diff(observed_version, baseline.pg_version),
    ]
