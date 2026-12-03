"""Sổ sách ETL trên DWH_Target: ``etl.etl_job_log``, ``etl.etl_watermark``, ``etl.data_quality_log``.

(D10, D16; Req 14.1–14.6, 15.3.)

- ``start_job``: chèn ``etl_job_log`` với ``status = 'RUNNING'``, ``start_time = now()``; trả
  ``job_id``.
- ``finish_job``: đặt ``SUCCEEDED``/``FAILED``, ``end_time``, ``rows_extracted``, ``rows_loaded``,
  ``error_message`` đã che Secret (``masking.mask`` của Phase 1 với tập Secret do caller truyền, cộng
  che mật khẩu trong connection string/URI). Chỉ cập nhật job đang ``RUNNING``.
- ``update_watermark``: upsert ``etl_watermark`` theo ``table_name``. Truyền ``job_id`` thì từ chối
  khi Job_Run không còn ``RUNNING`` (watermark chỉ tiến khi thành công, Req 14.5). Giá trị luôn là
  watermark mới do ``extractor.next_watermark`` tính (không bao giờ nhỏ hơn giá trị cũ); backfill
  không gọi hàm này (Req 6.3).
- ``update_change_watermark``: upsert ``etl_change_watermark`` theo ``table_name``, cùng quy ước với
  ``update_watermark`` (không commit, kiểm ``RUNNING`` khi có ``job_id``); giá trị do
  ``capture.next_change_watermark`` tính nên không lùi; backfill không gọi.
- ``log_dq``: chèn các ``DqEvent`` với ``job_id`` của Job_Run (Req 14.6); ``record_key`` chỉ là
  khóa nghiệp vụ (L9).

Executor không commit. Pipeline commit ``start_job`` ngay để dòng ``RUNNING`` còn lại kể cả khi
bảng sau rollback, và ghi ``finish_job`` trong transaction riêng sau cùng (Req 15.3).

``max_watermark``/``next_watermark`` được tái xuất từ ``extractor`` (Design mục 11).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from typing import Any

from psycopg2 import sql

from ..extractor import max_watermark, next_watermark
from ..models import JOB_STATUSES, RULE_CODES, WATERMARK_TYPES, ChangeWatermark, DqEvent, Watermark
from ..source_reader import bind_text
from .common import Statement, etl_table

__all__ = [
    "DQ_PAGE_SIZE",
    "STATUS_FAILED",
    "STATUS_RUNNING",
    "STATUS_SUCCEEDED",
    "build_finish_job",
    "build_job_status",
    "build_log_dq",
    "build_start_job",
    "build_update_change_watermark",
    "build_update_watermark",
    "finish_job",
    "log_dq",
    "mask_error",
    "max_watermark",
    "next_watermark",
    "save_change_watermark",
    "save_watermark",
    "start_job",
    "update_change_watermark",
    "update_watermark",
]

STATUS_RUNNING, STATUS_SUCCEEDED, STATUS_FAILED = JOB_STATUSES
DQ_PAGE_SIZE = 500

# Độ dài cột (001_create_technical_tables.sql).
_JOB_NAME_LEN = 100
_TABLE_NAME_LEN = 128
_RECORD_KEY_LEN = 500
_RULE_CODE_LEN = 50

MASK = "***"
# password=..., pwd=... trong DSN/connection string; user:pass@ trong URI.
_DSN_PASSWORD = re.compile(r"(?i)\b(password|passwd|pwd)\s*=\s*('[^']*'|\"[^\"]*\"|[^\s;,&]+)")
_URI_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.\-]*://[^:/@\s]+):[^@\s]+@")


def _check_job_id(job_id: Any) -> int:
    if isinstance(job_id, bool) or not isinstance(job_id, int) or job_id < 1:
        raise ValueError("job_id phải là số nguyên dương")
    return job_id


def _check_count(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} phải là số nguyên không âm")
    return value


def mask_error(message: str | None, secrets: Iterable[str | None] = ()) -> str | None:
    """Che Secret trong thông báo lỗi: giá trị trong ``secrets`` (nguyên văn và URL-encoded, qua
    ``masking.mask`` Phase 1) và mật khẩu dạng ``password=...`` hoặc ``user:pass@`` trong URI."""
    if message is None:
        return None
    text = str(message)
    secret_list = [s for s in secrets if s]
    if secret_list:
        from ..reuse import load_reused_modules  # noqa: PLC0415 - import trễ (cần Phase 1)

        text = load_reused_modules().mask(text, secret_list)
    text = _DSN_PASSWORD.sub(lambda m: f"{m.group(1)}={MASK}", text)
    text = _URI_USERINFO.sub(lambda m: f"{m.group(1)}:{MASK}@", text)
    return text


# ---------------------------------------------------------------------------
# etl_job_log
# ---------------------------------------------------------------------------


def build_start_job(job_name: str) -> Statement:
    if not isinstance(job_name, str) or not job_name.strip():
        raise ValueError("job_name rỗng")
    query = sql.SQL(
        "INSERT INTO {t} (job_name, status, start_time) VALUES (%(job_name)s, %(status)s, now()) "
        "RETURNING job_id"
    ).format(t=etl_table("etl_job_log"))
    return Statement(query, {"job_name": job_name.strip()[:_JOB_NAME_LEN], "status": STATUS_RUNNING})


def build_finish_job(
    job_id: int,
    status: str,
    rows_extracted: int,
    rows_loaded: int,
    error_message: str | None = None,
    *,
    secrets: Iterable[str | None] = (),
) -> Statement:
    if status not in (STATUS_SUCCEEDED, STATUS_FAILED):
        raise ValueError(f"status kết thúc phải là {STATUS_SUCCEEDED} hoặc {STATUS_FAILED}")
    query = sql.SQL(
        "UPDATE {t} SET status = %(status)s, end_time = GREATEST(clock_timestamp(), start_time), "
        "rows_extracted = %(rows_extracted)s, rows_loaded = %(rows_loaded)s, "
        "error_message = %(error_message)s "
        "WHERE job_id = %(job_id)s AND status = %(running)s"
    ).format(t=etl_table("etl_job_log"))
    return Statement(
        query,
        {
            "status": status,
            "rows_extracted": _check_count("rows_extracted", rows_extracted),
            "rows_loaded": _check_count("rows_loaded", rows_loaded),
            "error_message": mask_error(error_message, secrets),
            "job_id": _check_job_id(job_id),
            "running": STATUS_RUNNING,
        },
    )


def build_job_status(job_id: int) -> Statement:
    query = sql.SQL("SELECT status FROM {t} WHERE job_id = %(job_id)s").format(t=etl_table("etl_job_log"))
    return Statement(query, {"job_id": _check_job_id(job_id)})


def start_job(conn: Any, job_name: str) -> int:
    """Chèn dòng ``RUNNING`` (Req 14.1); trả ``job_id``."""
    stmt = build_start_job(job_name)
    with conn.cursor() as cur:
        cur.execute(stmt.query, stmt.params)
        row = cur.fetchone()
    if row is None:
        raise RuntimeError("không nhận được job_id")
    return int(row[0] if not isinstance(row, dict) else next(iter(row.values())))


def finish_job(
    conn: Any,
    job_id: int,
    status: str,
    rows_extracted: int,
    rows_loaded: int,
    error_message: str | None = None,
    *,
    secrets: Iterable[str | None] = (),
) -> None:
    """Kết thúc Job_Run (Req 14.2, 14.3). ``error_message`` được che Secret trước khi ghi."""
    stmt = build_finish_job(job_id, status, rows_extracted, rows_loaded, error_message, secrets=secrets)
    with conn.cursor() as cur:
        cur.execute(stmt.query, stmt.params)
        n = getattr(cur, "rowcount", -1)
    if n != 1:
        raise RuntimeError("không cập nhật được đúng một dòng etl_job_log đang RUNNING")


# ---------------------------------------------------------------------------
# etl_watermark
# ---------------------------------------------------------------------------


def build_update_watermark(table_name: str, wm_column: str, wm_value: Any, wm_type: str) -> Statement:
    if not isinstance(table_name, str) or not table_name or len(table_name) > _TABLE_NAME_LEN:
        raise ValueError("table_name không hợp lệ")
    if not isinstance(wm_column, str) or not wm_column or len(wm_column) > _TABLE_NAME_LEN:
        raise ValueError("watermark_column không hợp lệ")
    if wm_type not in WATERMARK_TYPES:
        raise ValueError(f"last_watermark_type phải thuộc {WATERMARK_TYPES}")
    if wm_value is None:
        raise ValueError("không ghi watermark null")
    value = wm_value if isinstance(wm_value, str) else bind_text(wm_value)
    query = sql.SQL(
        "INSERT INTO {t} AS w (table_name, watermark_column, last_watermark_value, last_watermark_type, "
        "updated_at) VALUES (%(table_name)s, %(watermark_column)s, %(value)s, %(wm_type)s, now()) "
        "ON CONFLICT (table_name) DO UPDATE SET watermark_column = EXCLUDED.watermark_column, "
        "last_watermark_value = EXCLUDED.last_watermark_value, "
        "last_watermark_type = EXCLUDED.last_watermark_type, updated_at = now()"
    ).format(t=etl_table("etl_watermark"))
    return Statement(
        query,
        {"table_name": table_name, "watermark_column": wm_column, "value": value, "wm_type": wm_type},
    )


def update_watermark(
    conn: Any,
    table_name: str,
    wm_column: str,
    wm_value: Any,
    wm_type: str,
    *,
    job_id: int | None = None,
) -> None:
    """Upsert ``etl.etl_watermark`` (Req 14.4). Với ``job_id``: Job_Run phải còn ``RUNNING``."""
    stmt = build_update_watermark(table_name, wm_column, wm_value, wm_type)
    with conn.cursor() as cur:
        if job_id is not None:
            chk = build_job_status(job_id)
            cur.execute(chk.query, chk.params)
            row = cur.fetchone()
            status = None if row is None else (row[0] if not isinstance(row, dict) else next(iter(row.values())))
            if status != STATUS_RUNNING:
                raise RuntimeError("Job_Run không ở trạng thái RUNNING; không cập nhật watermark")
        cur.execute(stmt.query, stmt.params)


def save_watermark(conn: Any, watermark: Watermark | None, *, job_id: int | None = None) -> bool:
    """Ghi ``Watermark`` (kết quả ``next_watermark``); ``None`` hoặc giá trị null → không ghi."""
    if watermark is None or watermark.value is None:
        return False
    update_watermark(
        conn, watermark.table_name, watermark.column, watermark.value, watermark.wm_type, job_id=job_id
    )
    return True


# ---------------------------------------------------------------------------
# etl_change_watermark (dwh-etl-update-capture, design mục 6)
# ---------------------------------------------------------------------------


def build_update_change_watermark(
    table_name: str, change_column: str, value: Any, change_type: str
) -> Statement:
    """Một câu ``INSERT ... ON CONFLICT (table_name) DO UPDATE`` vào ``etl.etl_change_watermark``.

    Tên bảng ghép bằng ``sql.Identifier``; mọi giá trị là bind param. Giá trị là Change_Watermark mới
    do ``capture.next_change_watermark`` tính (max của cũ và dòng đã trích xuất, không lùi)."""
    if not isinstance(table_name, str) or not table_name or len(table_name) > _TABLE_NAME_LEN:
        raise ValueError("table_name không hợp lệ")
    if not isinstance(change_column, str) or not change_column or len(change_column) > _TABLE_NAME_LEN:
        raise ValueError("change_column không hợp lệ")
    if change_type not in WATERMARK_TYPES:
        raise ValueError(f"last_change_type phải thuộc {WATERMARK_TYPES}")
    if value is None:
        raise ValueError("không ghi Change_Watermark null")
    text = value if isinstance(value, str) else bind_text(value)
    query = sql.SQL(
        "INSERT INTO {t} AS w (table_name, change_column, last_change_value, last_change_type, "
        "updated_at) VALUES (%(table_name)s, %(change_column)s, %(value)s, %(change_type)s, now()) "
        "ON CONFLICT (table_name) DO UPDATE SET change_column = EXCLUDED.change_column, "
        "last_change_value = EXCLUDED.last_change_value, "
        "last_change_type = EXCLUDED.last_change_type, updated_at = now()"
    ).format(t=etl_table("etl_change_watermark"))
    return Statement(
        query,
        {"table_name": table_name, "change_column": change_column, "value": text, "change_type": change_type},
    )


def update_change_watermark(
    conn: Any,
    table_name: str,
    change_column: str,
    value: Any,
    change_type: str,
    *,
    job_id: int | None = None,
) -> None:
    """Upsert ``etl.etl_change_watermark`` (Req 5.1, 6.1, 6.4). Không commit: Pipeline gọi trong cùng
    transaction với ``update_watermark``. Với ``job_id``: Job_Run phải còn ``RUNNING`` (Req 6.5)."""
    stmt = build_update_change_watermark(table_name, change_column, value, change_type)
    with conn.cursor() as cur:
        if job_id is not None:
            chk = build_job_status(job_id)
            cur.execute(chk.query, chk.params)
            row = cur.fetchone()
            status = None if row is None else (row[0] if not isinstance(row, dict) else next(iter(row.values())))
            if status != STATUS_RUNNING:
                raise RuntimeError("Job_Run không ở trạng thái RUNNING; không cập nhật Change_Watermark")
        cur.execute(stmt.query, stmt.params)


def save_change_watermark(conn: Any, cw: ChangeWatermark | None, *, job_id: int | None = None) -> bool:
    """Ghi ``ChangeWatermark`` (kết quả ``next_change_watermark``); ``None`` hoặc giá trị null → không ghi."""
    if cw is None or cw.value is None:
        return False
    update_change_watermark(conn, cw.table_name, cw.column, cw.value, cw.change_type, job_id=job_id)
    return True


# ---------------------------------------------------------------------------
# data_quality_log
# ---------------------------------------------------------------------------


def _dq_params(event: DqEvent) -> tuple[Any, ...]:
    if event.rule_code not in RULE_CODES or len(event.rule_code) > _RULE_CODE_LEN:
        raise ValueError(f"rule_code không hợp lệ: {event.rule_code!r}")
    if not event.table_name:
        raise ValueError("DqEvent thiếu table_name")
    key = None if event.record_key is None else str(event.record_key)[:_RECORD_KEY_LEN]
    return (event.table_name[:_TABLE_NAME_LEN], key, event.rule_code, event.message or event.rule_code)


def build_log_dq(job_id: int, events: Sequence[DqEvent]) -> Statement:
    """``INSERT`` nhiều dòng ``data_quality_log``; ``params`` là danh sách phẳng."""
    job_id = _check_job_id(job_id)
    if not events:
        raise ValueError("events rỗng")
    one = sql.SQL("({})").format(sql.SQL(", ").join(sql.Placeholder() for _ in range(5)))
    query = sql.SQL(
        "INSERT INTO {t} (job_id, table_name, record_key, rule_code, message) VALUES {rows}"
    ).format(t=etl_table("data_quality_log"), rows=sql.SQL(", ").join(one for _ in events))
    params: list[Any] = []
    for e in events:
        params.append(job_id)
        params.extend(_dq_params(e))
    return Statement(query, params)


def log_dq(conn: Any, job_id: int, events: Iterable[DqEvent], *, page_size: int = DQ_PAGE_SIZE) -> int:
    """Chèn ``events`` vào ``etl.data_quality_log`` theo trang; trả số dòng đã chèn (Req 14.6)."""
    _check_job_id(job_id)
    if page_size < 1:
        raise ValueError("page_size phải >= 1")
    total = 0
    page: list[DqEvent] = []

    def flush() -> None:
        nonlocal total
        if not page:
            return
        stmt = build_log_dq(job_id, page)
        with conn.cursor() as cur:
            cur.execute(stmt.query, stmt.params)
        total += len(page)
        page.clear()

    for e in events:
        page.append(e)
        if len(page) >= page_size:
            flush()
    flush()
    return total
