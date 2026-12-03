"""Unit test cho Checkpoint_Report_P3 (task 14.2, Req 21.3).

- Báo cáo chứa đủ mục của Req 21.3: số dòng mỗi Dimension/Fact, ``rows_extracted``/``rows_loaded``/
  ``rows_excluded``, ``data_quality_log`` theo ``rule_code``, watermark mỗi bảng, phiên bản DWH_Target,
  so sánh idempotent; dòng cuối là ``FINAL_LINE``.
- ``compare_runs`` đánh dấu idempotent khi hai ``JobResult`` có cùng ``row_counts`` và báo khác biệt khi lệch.
- Văn bản báo cáo không chứa URI, IP ngoài loopback, cổng hay mật khẩu.
- ``write_checkpoint_p3`` chỉ ghi trong ``local_dir`` (``tmp_path``), từ chối đích bên ngoài.

Dữ liệu tổng hợp; IP dựng từ số nguyên, Secret sinh lúc chạy; không DB, không git.
"""

from __future__ import annotations

import re
import secrets
from pathlib import Path

import pytest

from etl_pipeline.models import RULE_CODES, JobResult, UpsertCounts
from etl_pipeline.report_p3 import (
    DIMENSION_TABLES,
    FACT_TABLES,
    FINAL_LINE,
    NON_LOOPBACK,
    TableDiff,
    TargetInfo,
    build_checkpoint_p3,
    compare_runs,
    scrub_text,
    write_checkpoint_p3,
)


def _ip(*parts: int) -> str:
    return ".".join(str(p) for p in parts)


LOOPBACK = _ip(127, 0, 0, 1)

ROW_COUNTS = {f"dwh.{t}": 10 + i for i, t in enumerate(DIMENSION_TABLES + FACT_TABLES)}
DQ_COUNTS = {code: i + 1 for i, code in enumerate(RULE_CODES)}
WATERMARKS = {"src_orders": "2026-01-02T03:04:05", "src_trades": "777"}


def _run(job_id: int, *, status: str = "SUCCEEDED", row_counts: dict[str, int] | None = None,
         error_message: str | None = None, watermarks: dict[str, str | None] | None = None) -> JobResult:
    return JobResult(
        status=status,
        job_id=job_id,
        rows_extracted=1234,
        rows_loaded=1200,
        rows_excluded=34,
        dq_counts=dict(DQ_COUNTS),
        row_counts=dict(ROW_COUNTS if row_counts is None else row_counts),
        watermarks=dict(WATERMARKS if watermarks is None else watermarks),
        error_message=error_message,
    )


def _target(**overrides) -> TargetInfo:
    base = dict(
        kind="EMBEDDED",
        server_version="16.2",
        server_version_num=160002,
        package="pgserver 0.1.4",
        python_version="3.12.7",
        listen_addresses=(LOOPBACK,),
        data_dir="etl/local/pgdata",
        migrations_applied=("V001__init.sql", "V002__etl.sql"),
        schema_matches_manifest=True,
    )
    base.update(overrides)
    return TargetInfo(**base)


def _last_line(text: str) -> str:
    return text.rstrip("\n").splitlines()[-1]


# ---------------------------------------------------------------------------
# Đủ mục Req 21.3
# ---------------------------------------------------------------------------


def test_report_contains_all_req_21_3_sections() -> None:
    first, second = _run(1, watermarks={"src_orders": "2026-01-01T00:00:00", "src_trades": "700"}), _run(2)
    text = build_checkpoint_p3(
        first,
        second,
        _target(),
        watermarks_before={"src_orders": None, "src_trades": None},
        upsert_counts=({"dwh.fact_orders": UpsertCounts(5, 0)}, {"dwh.fact_orders": UpsertCounts(0, 5)}),
    )

    for n in range(1, 9):
        assert re.search(rf"^## {n}\. ", text, re.M), f"thiếu mục {n}"

    # Số dòng mỗi Dimension và Fact (cả hai lần) kèm phân loại.
    for table, count in ROW_COUNTS.items():
        kind = "Dimension" if table[len("dwh."):] in DIMENSION_TABLES else "Fact"
        assert f"| `{table}` | {kind} | {count} | {count} | 0 |" in text

    # Số dòng trích xuất, nạp, loại theo Load_Start_Date.
    assert "| rows_extracted | 1234 | 1234 |" in text
    assert "| rows_loaded | 1200 | 1200 |" in text
    assert "| rows_excluded (loại theo Load_Start_Date) | 34 | 34 |" in text

    # data_quality_log theo rule_code.
    for code, count in DQ_COUNTS.items():
        assert f"| `{code}` | {count} | {count} |" in text

    # Watermark mỗi bảng: trước lần 1, sau lần 1, sau lần 2.
    assert "| `src_orders` | — | 2026-01-01T00:00:00 | 2026-01-02T03:04:05 | thay đổi |" in text
    assert "| `src_trades` | — | 700 | 777 | thay đổi |" in text

    # Phiên bản DWH_Target.
    assert "| `server_version` | 16.2 |" in text
    assert "| `server_version_num` | 160002 |" in text
    assert "| Major (mong đợi 16) | 16 |" in text
    assert "V001__init.sql, V002__etl.sql" in text

    # inserted/updated.
    assert "| `dwh.fact_orders` | 5 | 0 | 0 | 5 |" in text

    # So sánh idempotent và dòng cuối.
    assert "- Kết quả: **IDEMPOTENT**" in text
    assert _last_line(text) == FINAL_LINE
    assert text.count(FINAL_LINE) == 1


# ---------------------------------------------------------------------------
# So sánh idempotent
# ---------------------------------------------------------------------------


def test_compare_runs_idempotent_when_row_counts_equal() -> None:
    result = compare_runs(_run(1), _run(2))
    assert result.idempotent is True
    assert result.both_succeeded is True
    assert result.differences == ()
    assert set(result.tables_compared) == set(ROW_COUNTS)
    assert result.reasons == ()

    text = build_checkpoint_p3(_run(1), _run(2), _target())
    assert "**IDEMPOTENT**" in text and "**KHÔNG IDEMPOTENT**" not in text
    assert "- Idempotent: có" in text
    assert "(PASSED)" in text


def test_compare_runs_reports_differences() -> None:
    changed = dict(ROW_COUNTS)
    changed["dwh.fact_trades"] += 3
    missing = dict(ROW_COUNTS)
    del missing["dwh.dim_member"]
    second = _run(2, row_counts={k: v for k, v in changed.items() if k in missing})

    result = compare_runs(_run(1), second)
    assert result.idempotent is False
    assert result.both_succeeded is True
    assert set(result.differences) == {
        TableDiff("dwh.fact_trades", ROW_COUNTS["dwh.fact_trades"], ROW_COUNTS["dwh.fact_trades"] + 3),
        TableDiff("dwh.dim_member", ROW_COUNTS["dwh.dim_member"], None),
    }
    assert "2 bảng lệch số dòng" in result.reasons

    text = build_checkpoint_p3(_run(1), second, _target())
    assert "**KHÔNG IDEMPOTENT**" in text
    assert "- Idempotent: không" in text
    assert "(FAILED)" in text
    a = ROW_COUNTS["dwh.fact_trades"]
    assert f"| `dwh.fact_trades` | {a} | {a + 3} | 3 |" in text
    assert f"| `dwh.dim_member` | {ROW_COUNTS['dwh.dim_member']} | — | — |" in text
    assert _last_line(text) == FINAL_LINE


def test_compare_runs_not_idempotent_when_a_run_failed() -> None:
    result = compare_runs(_run(1), _run(2, status="FAILED"))
    assert result.idempotent is False
    assert result.both_succeeded is False
    assert result.differences == ()
    assert any("FAILED" in r for r in result.reasons)


def test_compare_runs_not_idempotent_without_row_counts() -> None:
    result = compare_runs(_run(1, row_counts={}), _run(2, row_counts={}))
    assert result.idempotent is False
    assert "không có số dòng để so sánh" in result.reasons


# ---------------------------------------------------------------------------
# Không lộ URI / IP / cổng / mật khẩu
# ---------------------------------------------------------------------------


def test_report_has_no_uri_ip_port_or_password(tmp_path: Path) -> None:
    password = "pw" + secrets.token_hex(8)
    user = "u" + secrets.token_hex(4)
    host_name = "h" + secrets.token_hex(6) + ".example"
    ip = _ip(10, 20 + secrets.randbelow(200), 30, 40)
    port = str(40000 + secrets.randbelow(20000))
    # Ghép scheme lúc chạy để mã nguồn không chứa nguyên mẫu URI có mật khẩu (hygiene H1).
    scheme = "postgresql" + ":" + "//"
    uri = scheme + user + ":" + password + "@" + host_name + ":" + port + "/dwh"
    error = (
        f"connect failed {uri}; dsn host={ip} port={port} user={user} password='{password}' "
        f"peer {ip}:{port} at {host_name}"
    )
    first = _run(1, status="FAILED", error_message=error)
    second = _run(2, error_message=f"retry {ip}:{port} password={password}")
    target = _target(
        kind="EXTERNAL",
        listen_addresses=(LOOPBACK, ip),
        data_dir=str(tmp_path / "pgdata"),
    )

    text = build_checkpoint_p3(first, second, target, mask_values=(password, host_name))

    for leaked in (password, host_name, ip, uri, scheme, "://", user):
        assert leaked not in text, f"lộ giá trị: {leaked[:2]}..."
    assert not re.search(rf"(?<!\d){port}(?!\d)", text)
    assert NON_LOOPBACK in text
    assert LOOPBACK in text
    assert str(tmp_path) not in text
    assert _last_line(text) == FINAL_LINE


def test_scrub_text_masks_without_mask_values() -> None:
    password = secrets.token_hex(8)
    ip = _ip(172, 16, 5, 9)
    port = str(50000 + secrets.randbelow(9000))
    text = f"a https://x.example/p?k={password} b host={ip} port={port} password={password} c {ip}:{port} d"
    out = scrub_text(text)
    assert password not in out and ip not in out and port not in out
    assert "<uri>" in out
    assert "host=***" in out and "port=***" in out and "password=***" in out
    assert "<ip>:***" in out


def test_scrub_text_keeps_loopback_but_masks_its_port() -> None:
    port = str(40000 + secrets.randbelow(20000))
    out = scrub_text(f"listen {LOOPBACK}:{port}")
    assert out == f"listen {LOOPBACK}:***"


def test_scrub_text_masks_given_values() -> None:
    secret = "s" + secrets.token_hex(10)
    assert scrub_text(f"value {secret} end", [secret, None, ""]) == "value *** end"


# ---------------------------------------------------------------------------
# Ghi file chỉ trong local_dir
# ---------------------------------------------------------------------------


def test_write_checkpoint_p3_writes_inside_local_dir(tmp_path: Path) -> None:
    local = tmp_path / "local"
    text = build_checkpoint_p3(_run(1), _run(2), _target())
    written = write_checkpoint_p3(text, local_dir=local)
    assert written.parent == local
    assert written.read_text(encoding="utf-8") == text
    # Ghi đè nguyên khối.
    write_checkpoint_p3("x\n", local_dir=local)
    assert written.read_text(encoding="utf-8") == "x\n"
    assert [p.name for p in local.iterdir()] == [written.name]


@pytest.mark.parametrize("rel", ["outside/report.md", "local/../escape.md"])
def test_write_checkpoint_p3_refuses_outside_local_dir(tmp_path: Path, rel: str) -> None:
    local = tmp_path / "local"
    target = tmp_path / rel
    with pytest.raises(ValueError):
        write_checkpoint_p3("x\n", local_dir=local, path=target)
    assert not target.exists()
    assert not (tmp_path / "outside").exists()
    assert not local.exists()


# ---------------------------------------------------------------------------
# dwh-etl-update-capture: mục "Bắt cập nhật muộn" (task 5.4/5.5)
# ---------------------------------------------------------------------------

CAPTURE_HEADING = "### Bắt cập nhật muộn (Capture_Policy, `etl.etl_change_watermark`)"


def test_report_capture_subsection_lists_policy_mode_and_change_watermark() -> None:
    first = _run(1)
    second = _run(2)
    first.capture_policies.update({"src_orders": "bật (Change_Column, Lookback_Window)", "src_members": "tắt"})
    second.capture_policies.update({"src_orders": "bật (Change_Column, Lookback_Window)", "src_members": "tắt"})
    first.capture_modes.update({"src_orders": "CAPTURE", "src_members": "FULL"})
    second.capture_modes.update({"src_orders": "CAPTURE", "src_members": "INCREMENTAL"})
    first.change_watermarks.update({"src_orders": "2026-01-02T00:00:00"})
    second.change_watermarks.update({"src_orders": "2026-01-03T00:00:00"})

    text = build_checkpoint_p3(first, second, _target())

    assert text.count(CAPTURE_HEADING) == 1
    # Mục con nằm trong mục 5 (watermark), trước mục 6.
    assert text.index("## 5. ") < text.index(CAPTURE_HEADING) < text.index("## 6. ")
    assert (
        "| `src_orders` | bật (Change_Column, Lookback_Window) | CAPTURE | CAPTURE "
        "| 2026-01-02T00:00:00 | 2026-01-03T00:00:00 |"
    ) in text
    assert "| `src_members` | tắt | FULL | INCREMENTAL | — | — |" in text
    assert _last_line(text) == FINAL_LINE


def test_report_capture_subsection_without_data() -> None:
    text = build_checkpoint_p3(_run(1), _run(2), _target())
    assert CAPTURE_HEADING in text
    assert "- Không có dữ liệu Capture_Policy." in text
