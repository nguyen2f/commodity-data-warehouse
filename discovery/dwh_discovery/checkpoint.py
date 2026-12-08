"""Checkpoint_Report (design component 22; Req 13.8, 17.8, 19.3, 20.2–20.5).

- ``render`` là hàm thuần: nhận ``DiscoveryModel``, ``SecretScanResult``, ``PublicationResult``
  và trả văn bản Markdown có thứ tự xác định (D8). Không I/O, không kết nối DB.
- ``write_and_print`` chỉ sinh report khi quét Secret **và** Publication_Check cùng đạt; ghi
  ``discovery/output/checkpoint_report.md`` qua ``ArtifactWriter`` rồi in ra console. Một kiểm
  tra chưa đạt thì raise ``CheckpointNotAllowed`` mà không ghi file nào.

Nội dung report (Req 20.2, 20.3):

1. Trạng thái kết nối CCP_DB, ``is_superuser``, so sánh mốc môi trường.
2. Số bảng đã khảo sát; số dòng Core_Tables kèm phương pháp đo.
3. So sánh Verified_PK_Baseline; Candidate_Business_Key.
4. Số risk theo từng mã; Watermark_Column đề xuất.
5. Câu hỏi mở (dùng chung với ``PROJECT_PLAN.md``); CD-1..CD-5 kèm số liệu
   (``project_plan_doc.decision_impacts``).
6. Mọi Needs_Confirmation_Column (bảng, cột, kiểu) và hướng dẫn điền ``confirmed_meanings.json``
   từ template rồi chạy ``--docs-only``.
7. Kết quả sinh lại từ Confirmed_Meanings_File khi có (Req 13.8, 17.8).
8. Kết quả quét Secret (Req 19.3) và Publication_Check.
9. Đường dẫn 4 Discovery_Docs; ghi chú Data_Engineer tự commit/push (Req 20.5); điểm dừng chờ
   nghiệm thu (Req 20.4).

Report là Local_Only_Artifact (``discovery/output/``). Report không chứa user, password, host
hay giá trị dữ liệu của cột: chỉ có tên bảng/cột, số đếm, nhãn và đường dẫn tương đối.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

from .artifact_writer import (
    CONFIRMED_MEANINGS_RELPATH,
    DOC_NAMES,
    DOCS_DIR,
    DOCS_ONLY_COMMAND,
    OUTPUT_DIR,
    ArtifactWriter,
)
from .collectors import CORE_TABLES
from .confirmed_meanings import PII_UNSET_IGNORED_MESSAGE
from .docgen.markdown import EMPTY_CELL, md_escape, md_table, require_source_tag
from .docgen.project_plan_doc import _open_questions, decision_impacts
from .keys import NO_KEY_FOUND_TEXT
from .models import (
    DiscoveryModel,
    PublicationResult,
    RegenerationResult,
    SecretScanResult,
)
from .publication import render_report
from .risks import RISK_CODES, count_by_code

__all__ = [
    "CHECKPOINT_RELPATH",
    "CheckpointNotAllowed",
    "ENV_LINE_PREFIX",
    "GIT_NOTE",
    "STOP_NOTE",
    "TEMPLATE_RELPATH",
    "doc_paths",
    "render",
    "should_generate",
    "write_and_print",
]

CHECKPOINT_RELPATH = f"{OUTPUT_DIR}/checkpoint_report.md"
TEMPLATE_RELPATH = f"{OUTPUT_DIR}/confirmed_meanings.template.json"
ENV_LINE_PREFIX = "Môi trường: "

GIT_NOTE = (
    "Discovery_Tool không chạy git add/commit/push. "
    "Data_Engineer tự quyết định commit và push Committable_File"
)
STOP_NOTE = (
    "Discovery_Tool dừng tại đây. Phase 2 chỉ bắt đầu sau khi Data_Engineer xác nhận nghiệm thu Phase 1"
)


class CheckpointNotAllowed(Exception):
    """Quét Secret hoặc Publication_Check chưa đạt: không sinh Checkpoint_Report."""


# ---------------------------------------------------------------------------
# Tiện ích
# ---------------------------------------------------------------------------


def doc_paths(docs_dir: str = DOCS_DIR) -> list[str]:
    """Đường dẫn 4 Discovery_Docs, tương đối Git_Repo (``docs_dir`` theo Active_Environment)."""
    return [f"{docs_dir}/{name}" for name in DOC_NAMES]


def _in_output(relpath: str, output_dir: str) -> str:
    """Đổi tiền tố logic ``discovery/output`` sang Discovery_Output_Root của Active_Environment."""
    if output_dir != OUTPUT_DIR and relpath.startswith(OUTPUT_DIR + "/"):
        return output_dir + relpath[len(OUTPUT_DIR):]
    return relpath


def should_generate(secret: SecretScanResult, publication: PublicationResult) -> bool:
    """Checkpoint_Report chỉ được sinh khi cả hai kiểm tra đạt (Req 20.2)."""
    return bool(secret.passed) and bool(publication.passed)


def _yes_no(flag: bool) -> str:
    return "đạt" if flag else "chưa đạt"


def _cols(columns: Sequence[str] | None) -> str:
    if columns is None:
        return "chưa đặt"
    if not columns:
        return "không có PK"
    return "(" + ", ".join(columns) + ")"


def _count(value: int | None) -> str:
    return EMPTY_CELL if value is None else str(value)


def _list(items: Sequence[str]) -> str:
    return ", ".join(items) if items else EMPTY_CELL


# ---------------------------------------------------------------------------
# Các mục
# ---------------------------------------------------------------------------


def _section_connection(model: DiscoveryModel) -> str:
    snap = model.snapshot
    ro = snap.session_settings.get("transaction_read_only")
    rows = [
        ["Trạng thái kết nối CCP_DB", snap.status],
        ["Môi trường (ENV_LABEL)", snap.env_label],
        ["Database / schema", f"{snap.dbname} / {snap.source_schema}"],
        ["transaction_read_only", ro if ro is not None else EMPTY_CELL],
        ["is_superuser", "on" if snap.is_superuser else "off"],
        ["Phiên bản PostgreSQL", snap.server_version or EMPTY_CELL],
        ["Thời điểm khám phá", snap.discovered_at.isoformat()],
        ["Exchange_DB", "Ngoài phạm vi Phase 1 (CD-1)"],
    ]
    out = ["## 1. Kết nối CCP_DB và mốc môi trường\n", md_table(["Hạng mục", "Giá trị"], rows)]
    if snap.baseline_diffs:
        brows = [
            [d.metric, d.status, d.observed or EMPTY_CELL, d.baseline or EMPTY_CELL, d.note or EMPTY_CELL]
            for d in snap.baseline_diffs
        ]
        out.append("Mốc môi trường:\n")
        out.append(md_table(["Chỉ số", "Kết quả", "Quan sát", "Mốc", "Ghi chú"], brows))
    else:
        out.append("Mốc môi trường: chưa có kết quả so sánh.\n")
    return "\n".join(out)


def _section_tables(model: DiscoveryModel) -> str:
    snap = model.snapshot
    core = snap.core_tables
    missing = {f.table for f in snap.missing_core}
    rows = [
        ["Số bảng trong schema (relkind r, p)", str(snap.table_count)],
        ["Partition con", str(snap.partition_child_count)],
        ["Relation trong inventory (bảng, view, matview, foreign table)", str(len(snap.relations))],
        ["Core_Tables đã khảo sát", f"{len(core)}/{len(CORE_TABLES)}"],
        ["Core_Tables vắng mặt", _list(sorted(missing))],
    ]
    out = ["## 2. Bảng đã khảo sát\n", md_table(["Hạng mục", "Giá trị"], rows)]

    crow = []
    names = list(CORE_TABLES) + sorted(n for n in core if n not in CORE_TABLES)
    for name in names:
        t = core.get(name)
        if t is None:
            crow.append([name, EMPTY_CELL, "vắng mặt" if name in missing else "chưa khảo sát", EMPTY_CELL])
            continue
        crow.append([name, _count(t.row_count), t.row_count_method, t.size_class])
    out.append("Số dòng Core_Tables:\n")
    out.append(md_table(["Bảng", "Số dòng", "Phương pháp đo", "Phân loại kích thước"], crow))
    return "\n".join(out)


def _section_keys(model: DiscoveryModel) -> str:
    snap = model.snapshot
    out = ["## 3. Khóa\n"]
    if snap.pk_baseline:
        rows = [
            [d.table, _cols(d.actual), _cols(d.baseline), d.status]
            for d in sorted(snap.pk_baseline, key=lambda d: d.table)
        ]
        out.append("So sánh với Verified_PK_Baseline:\n")
        out.append(md_table(["Bảng", "PK thực tế", "PK baseline", "Kết quả"], rows))
    else:
        out.append("So sánh với Verified_PK_Baseline: chưa có kết quả.\n")

    rows = []
    for name in sorted(snap.candidate_keys):
        s = snap.candidate_keys[name]
        tag = require_source_tag(s, f"Candidate_Business_Key của {name}")
        if s.candidate_keys:
            for k in s.candidate_keys:
                rows.append([
                    name, "(" + ", ".join(k.columns) + ")",
                    f"{_count(k.total)} dòng, {_count(k.distinct)} tổ hợp phân biệt, {_count(k.null_rows)} dòng null",
                    tag,
                ])
        else:
            best = s.best_non_key
            detail = NO_KEY_FOUND_TEXT
            if best is not None:
                ratio = EMPTY_CELL if best.duplicate_ratio is None else f"{best.duplicate_ratio:.4f}"
                detail += f"; tổ hợp tốt nhất ({', '.join(best.columns)}) tỷ lệ trùng {ratio}"
            rows.append([name, EMPTY_CELL, detail, tag])
        if s.excluded_columns:
            rows.append([
                name, EMPTY_CELL,
                f"{len(s.excluded_columns)} cột ứng viên bị loại khỏi tổ hợp 2–3 cột "
                f"(vượt giới hạn): {', '.join(s.excluded_columns)}",
                tag,
            ])
    out.append("Candidate_Business_Key (bảng không có PK):\n")
    if rows:
        out.append(md_table(["Bảng", "Khóa", "Số đo", "Fact_Source_Tag"], rows))
    else:
        out.append("Không có Core_Tables nào thiếu PK cần tìm khóa nghiệp vụ ứng viên.\n")
    return "\n".join(out)


def _section_risks_watermarks(model: DiscoveryModel) -> str:
    counts = count_by_code(model.risks)
    rows = [[code, str(counts[code])] for code in RISK_CODES]
    out = [
        "## 4. Rủi ro và Watermark_Column\n",
        "Số rủi ro theo mã:\n",
        md_table(["Mã rủi ro", "Số lượng"], rows),
        f"Tổng: {sum(counts.values())} rủi ro. Chi tiết trong `docs/DATABASE_DISCOVERY.md`.\n",
    ]
    if model.watermarks:
        wrows = [
            [w.table, w.strategy, w.primary or EMPTY_CELL, w.fallback or EMPTY_CELL, w.rationale,
             require_source_tag(w, f"watermark {w.table}")]
            for w in sorted(model.watermarks, key=lambda w: w.table)
        ]
        out.append("Watermark_Column đề xuất (CẦN XÁC NHẬN):\n")
        out.append(md_table(
            ["Bảng", "Chiến lược", "Watermark_Column chính", "Dự phòng", "Lý do", "Fact_Source_Tag"], wrows,
        ))
    else:
        out.append("Watermark_Column đề xuất: chưa có.\n")
    return "\n".join(out)


def _section_questions(model: DiscoveryModel) -> str:
    rows = [[f"Q-{i:02d}", *row] for i, row in enumerate(_open_questions(model), start=1)]
    return (
        "## 5. Câu hỏi mở\n\n"
        + md_table(["#", "Nhóm", "Câu hỏi"], rows)
        + "\nCùng danh sách với mục câu hỏi mở của `docs/PROJECT_PLAN.md`.\n"
    )


def _section_decisions(model: DiscoveryModel) -> str:
    rows = [
        [d.code, d.statement, str(d.affected_tables), str(d.affected_relationships), d.detail]
        for d in decision_impacts(model)
    ]
    return "## 6. Confirmed_Decision đã áp dụng\n\n" + md_table(
        ["Mã", "Nội dung", "Số bảng chịu tác động", "Số quan hệ chịu tác động", "Chi tiết"], rows,
    )


def _section_needs_confirmation(model: DiscoveryModel, output_dir: str = OUTPUT_DIR) -> str:
    items = sorted(model.needs_confirmation, key=lambda i: (i.table, i.column))
    out = ["## 7. Cột CẦN XÁC NHẬN (Needs_Confirmation_Column)\n"]
    if items:
        rows = [[str(n), i.table, i.column, i.data_type] for n, i in enumerate(items, start=1)]
        out.append(f"Có {len(items)} cột cần Data_Engineer giải nghĩa:\n")
        out.append(md_table(["#", "Bảng", "Cột", "Kiểu dữ liệu"], rows))
    else:
        out.append("Không có cột nào cần Data_Engineer giải nghĩa.\n")
    out.append("Yêu cầu Data_Engineer giải nghĩa các cột trên:\n")
    out.append(
        f"1. Sao chép `{_in_output(TEMPLATE_RELPATH, output_dir)}` thành "
        f"`{_in_output(CONFIRMED_MEANINGS_RELPATH, output_dir)}`."
    )
    out.append(
        "2. Với mỗi khóa `<table>.<column>`, điền `meaning` (diễn giải nghiệp vụ) và `is_pii` "
        "(`true` nếu cột chứa dữ liệu cá nhân); điền `confirmed_by`, `confirmed_at` ở cấp file. "
        "`meaning` để trống thì cột giữ nhãn CẦN XÁC NHẬN."
    )
    out.append("3. Trong thư mục `discovery`, chạy lệnh sinh lại tài liệu (không kết nối database):")
    out.append("")
    out.append("```powershell")
    out.append(DOCS_ONLY_COMMAND)
    out.append("```")
    return "\n".join(out) + "\n"


def _keys_cell(keys: Sequence[str]) -> str:
    return f"{len(keys)}: {', '.join(keys)}" if keys else "0"


def _section_regeneration(regen: RegenerationResult | None) -> str:
    out = ["## 8. Kết quả sinh lại từ Confirmed_Meanings_File\n"]
    if regen is None:
        out.append("Lần chạy này không sinh lại từ Confirmed_Meanings_File.\n")
        return "\n".join(out)
    rows = [
        ["Cột đã áp dụng diễn giải (applied)", _keys_cell(regen.applied)],
        ["Cột để trống meaning (skipped_empty)", _keys_cell(regen.skipped_empty)],
        ["Tham chiếu không có trong kết quả khám phá (unknown_refs)", _keys_cell(regen.unknown_refs)],
        ["Cột được xác nhận là PII (pii_added)", _keys_cell(regen.pii_added)],
        ["Yêu cầu gỡ cờ PII bị bỏ qua (pii_unset_ignored)", _keys_cell(regen.pii_unset_ignored)],
        ["Cảnh báo", str(len(regen.warnings))],
    ]
    out.append(md_table(["Hạng mục", "Kết quả"], rows))
    if regen.pii_unset_ignored:
        out.append(
            "Các cột trong `pii_unset_ignored`: " + md_escape(PII_UNSET_IGNORED_MESSAGE) + ".\n"
        )
    if regen.warnings:
        out.append("Cảnh báo:\n")
        out.extend(f"- {md_escape(w)}" for w in regen.warnings)
        out.append("")
    return "\n".join(out)


def _section_checks(secret: SecretScanResult, publication: PublicationResult) -> str:
    rows = [
        ["Quét Secret", _yes_no(secret.passed)],
        ["Số finding Secret", str(len(secret.findings))],
        ["File bỏ qua khi quét (nhị phân, symlink, không đọc được)", str(len(secret.skipped_files))],
        ["Publication_Check", _yes_no(publication.passed)],
        ["Committable_File đã quét", str(publication.committable_scanned)],
        ["Local_Only_Artifact xác nhận bị ignore", str(publication.local_only_confirmed)],
        ["Mẫu .gitignore đã bổ sung", _list(publication.gitignore_added)],
    ]
    out = ["## 9. Quét Secret và Publication_Check\n", md_table(["Kiểm tra", "Kết quả"], rows)]
    lines = render_report(publication)
    if lines:
        out.append("Finding Publication_Check (chỉ gồm loại, file, số dòng):\n")
        out.extend(f"- {md_escape(line)}" for line in lines)
        out.append("")
    return "\n".join(out)


def _section_paths(docs_dir: str = DOCS_DIR, output_dir: str = OUTPUT_DIR) -> str:
    out = ["## 10. Sản phẩm\n", "Discovery_Docs (Local_Only_Artifact):\n"]
    out.extend(f"- `{p}`" for p in doc_paths(docs_dir))
    out.append("")
    out.append(
        f"Checkpoint_Report: `{_in_output(CHECKPOINT_RELPATH, output_dir)}`. "
        f"Template giải nghĩa cột: `{_in_output(TEMPLATE_RELPATH, output_dir)}`."
    )
    out.append("")
    out.append(f"{GIT_NOTE}.")
    out.append("")
    out.append(f"**{STOP_NOTE}.**")
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


def render(
    model: DiscoveryModel,
    secret: SecretScanResult,
    publication: PublicationResult,
    *,
    env_label: str | None = None,
    docs_dir: str = DOCS_DIR,
    output_dir: str = OUTPUT_DIR,
) -> str:
    """Nội dung Checkpoint_Report (hàm thuần, xác định).

    ``env_label`` (Env_Label của Active_Environment) có giá trị → thêm dòng
    ``Môi trường: <Env_Label>`` ngay sau tiêu đề (Req 9.4); hàng ``Môi trường (ENV_LABEL)`` của
    Phase 1 giữ nguyên. ``docs_dir``/``output_dir``: thư mục của Active_Environment.
    """
    snap = model.snapshot
    overall = should_generate(secret, publication) and snap.status == "OK"
    parts = [
        "# Checkpoint_Report – Phase 1 Database Discovery\n",
        "> Local_Only_Artifact: báo cáo chứa kết quả khảo sát nội bộ, không commit lên repo public.\n",
    ]
    if env_label:
        parts.append(f"{ENV_LINE_PREFIX}{env_label}\n")
    parts += [
        f"Kết luận Phase 1: **{_yes_no(overall)}**, chờ Data_Engineer nghiệm thu.\n",
        _section_connection(model),
        _section_tables(model),
        _section_keys(model),
        _section_risks_watermarks(model),
        _section_questions(model),
        _section_decisions(model),
        _section_needs_confirmation(model, output_dir),
        _section_regeneration(model.regeneration),
        _section_checks(secret, publication),
        _section_paths(docs_dir, output_dir),
    ]
    return "\n".join(p.rstrip("\n") + "\n" for p in parts)


def write_and_print(
    model: DiscoveryModel,
    secret: SecretScanResult,
    publication: PublicationResult,
    writer: ArtifactWriter,
    *,
    out: Callable[[str], object] = print,
) -> Path:
    """Sinh, ghi ``discovery/output[.<env>]/checkpoint_report.md`` và in ra console.

    Dòng ``Môi trường: <Env_Label>`` và đường dẫn trong report lấy từ Active_Environment của
    ``writer``.

    Raise ``CheckpointNotAllowed`` (không ghi, không in) khi quét Secret hoặc Publication_Check
    chưa đạt. Trả đường dẫn file đã ghi.
    """
    if not should_generate(secret, publication):
        failed = [
            name for name, ok in (("quét Secret", secret.passed), ("Publication_Check", publication.passed))
            if not ok
        ]
        raise CheckpointNotAllowed(
            "Không sinh Checkpoint_Report: " + ", ".join(failed) + " chưa đạt"
        )
    text = render(
        model, secret, publication,
        env_label=getattr(writer, "env_label", None),
        docs_dir=getattr(writer, "docs_dir", DOCS_DIR),
        output_dir=getattr(writer, "output_dir", OUTPUT_DIR),
    )
    path = writer.write_output(CHECKPOINT_RELPATH, text)
    out(text)
    return path
