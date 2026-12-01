"""Local_Operation_Guide ``docs/OPERATION_GUIDE.md`` (Req 14.4).

``render_local_guide`` là hàm thuần: nhận ``GuideContext`` đã thu thập (đường dẫn tuyệt đối của
Git_Repo và ``uv``, trạng thái Persistent_DWH, Chain_Run gần nhất đọc từ Run_History, giờ trong
Scheduler_Definition) và trả văn bản Markdown. Module không đọc hay ghi file, không kết nối database;
CLI ghi kết quả vào ``LOCAL_GUIDE_PATH`` (Local_Only_Artifact qua mẫu ``docs/*.md``).

Văn bản chứa đường dẫn tuyệt đối của máy nên chỉ được lưu cục bộ. Mọi văn bản đi qua
``mask_output`` với ``GuideContext.secrets`` để không chứa Secret, host hay IP literal.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .masking_ops import mask_output
from .paths import (
    CHECKPOINT_P5_PATH,
    HEALTH_PATH,
    HISTORY_PATH,
    LOCAL_GUIDE_PATH,
    LOCK_PATH,
    OPS_REPORT_PATH,
    PROMOTION_CHECK_PATH,
    REGISTER_SCRIPT_PATH,
    REPO_ROOT,
    RUN_LOG_PATH,
    RUNS_DIR,
    SCHEDULER_XML_PATH,
    SOURCE_RECON_PATH,
    TEST_RESULTS_PATH,
    TESTS_LOG_DIR,
)

__all__ = ["GuideContext", "LOCAL_ARTIFACTS", "local_artifacts", "render_local_guide"]

UNKNOWN = "UNKNOWN"


def _rel(path: Any) -> str:
    return path.relative_to(REPO_ROOT).as_posix()


# (nhãn, đường dẫn tương đối Git_Repo) của Local_Only_Artifact Phase 5.
LOCAL_ARTIFACTS: tuple[tuple[str, str], ...] = (
    ("Run_Lock", _rel(LOCK_PATH)),
    ("Run_History", _rel(HISTORY_PATH)),
    ("Step_Log", _rel(RUNS_DIR) + "/"),
    ("Ops_Report", _rel(OPS_REPORT_PATH)),
    ("Log Ops_Tool", _rel(RUN_LOG_PATH)),
    ("Source_Reconciliation_File", _rel(SOURCE_RECON_PATH)),
    ("Health_File", _rel(HEALTH_PATH)),
    ("Test_Results_Marker", _rel(TEST_RESULTS_PATH)),
    ("Log test", _rel(TESTS_LOG_DIR) + "/"),
    ("Promotion_Check_File", _rel(PROMOTION_CHECK_PATH)),
    ("Scheduler_Definition", _rel(SCHEDULER_XML_PATH)),
    ("Registration_Helper", _rel(REGISTER_SCRIPT_PATH)),
    ("Checkpoint_Report_P5", _rel(CHECKPOINT_P5_PATH)),
    ("Local_Operation_Guide", _rel(LOCAL_GUIDE_PATH)),
)


@dataclass(frozen=True)
class GuideContext:
    """Dữ liệu đầu vào của Local_Operation_Guide (đã thu thập bởi CLI).

    - ``repo_root``, ``uv_path``: đường dẫn tuyệt đối (chuỗi) của Git_Repo và ``uv``; ``uv_path``
      ``None`` khi không tìm thấy.
    - ``dwh_state``: ``RUNNING``, ``STOPPED`` hoặc ``UNKNOWN``.
    - ``last_run``: bản ghi Run_History gần nhất (``history.last_run``) hoặc ``None``.
    - ``schedule_time``: giờ ``HH:MM`` đọc từ Scheduler_Definition, ``None`` khi chưa sinh.
    - ``scheduler_generated``: Scheduler_Definition đã có trên đĩa.
    - ``generated_at``: thời điểm sinh (ISO 8601).
    - ``secrets``: giá trị cần che (chỉ trong bộ nhớ; không bao giờ xuất hiện trong kết quả).
    """

    repo_root: str
    uv_path: str | None
    dwh_state: str
    last_run: Mapping[str, Any] | None
    schedule_time: str | None
    scheduler_generated: bool
    generated_at: str
    secrets: tuple[str, ...] = field(default=(), repr=False)


def _join(repo_root: str, rel: str) -> str:
    """Ghép ``rel`` (POSIX) vào ``repo_root`` theo dấu phân cách của ``repo_root`` (thuần)."""
    windows = "\\" in repo_root or (len(repo_root) >= 2 and repo_root[1] == ":")
    sep = "\\" if windows else "/"
    return repo_root.rstrip("\\/") + sep + rel.replace("/", sep)


def local_artifacts(repo_root: str) -> list[tuple[str, str]]:
    """(nhãn, đường dẫn tuyệt đối) của mọi Local_Only_Artifact Phase 5 dưới ``repo_root`` (thuần)."""
    return [(label, _join(repo_root, rel)) for label, rel in LOCAL_ARTIFACTS]


def _cell(value: Any) -> str:
    text = "—" if value is None or value == "" else str(value)
    return text.replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def _duration(attempts: Sequence[Mapping[str, Any]]) -> str:
    total = 0.0
    seen = False
    for a in attempts:
        d = a.get("duration_s") if isinstance(a, Mapping) else None
        if isinstance(d, (int, float)) and not isinstance(d, bool):
            total += float(d)
            seen = True
    return f"{total:.1f} s" if seen else "—"


def _last_run_lines(run: Mapping[str, Any] | None) -> list[str]:
    if not run:
        return ["Chưa có Chain_Run nào trong Run_History.", ""]
    lines = [
        f"- `run_id`: {_cell(run.get('run_id'))}",
        f"- Job: {_cell(run.get('job'))}",
        f"- Trạng thái: **{_cell(run.get('status'))}**",
        f"- Bắt đầu: {_cell(run.get('started_at'))}",
        f"- Kết thúc: {_cell(run.get('finished_at'))}",
        f"- Kích hoạt: {_cell(run.get('trigger'))}",
        "",
    ]
    steps = run.get("steps")
    if isinstance(steps, list) and steps:
        lines += [
            "| Bước | Ops_Status | Mã thoát cuối | Số Attempt | Thời lượng |",
            "|---|---|---|---|---|",
        ]
        for s in steps:
            if not isinstance(s, Mapping):
                continue
            attempts = s.get("attempts") if isinstance(s.get("attempts"), list) else []
            lines.append(
                f"| {_cell(s.get('id'))} | {_cell(s.get('status'))} | {_cell(s.get('final_exit_code'))}"
                f" | {len(attempts)} | {_duration(attempts)} |"
            )
        lines.append("")
    return lines


def render_local_guide(ctx: GuideContext) -> str:
    """Markdown của Local_Operation_Guide (thuần; Req 14.4). Kết quả đã qua ``mask_output``."""
    root = ctx.repo_root
    ops_path = _join(root, "ops")
    register_script = _join(root, _rel(REGISTER_SCRIPT_PATH))
    uv = ctx.uv_path or "uv"
    uv_note = "" if ctx.uv_path else " (không tìm thấy `uv` trong `PATH`; dùng tham số `--uv`)"
    prefix = f"& '{uv}' run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10"

    if ctx.scheduler_generated and ctx.schedule_time:
        sched = f"Scheduler_Definition đã sinh, chạy hằng ngày lúc {ctx.schedule_time}. Chưa đăng ký bởi Ops_Tool."
    elif ctx.scheduler_generated:
        sched = "Scheduler_Definition đã sinh nhưng không đọc được giờ chạy. Chưa đăng ký bởi Ops_Tool."
    else:
        sched = "Chưa sinh Scheduler_Definition. Chạy lệnh `scheduler` ở dưới."

    lines: list[str] = [
        "# Local_Operation_Guide (chỉ lưu cục bộ)",
        "",
        f"Sinh lúc {_cell(ctx.generated_at)}. File chứa đường dẫn của máy này và bị `.gitignore` bỏ qua;"
        " không commit. Hướng dẫn đầy đủ (Committable): `ops/README.md`.",
        "",
        "## Đường dẫn",
        "",
        f"- Git_Repo: `{root}`",
        f"- Thư mục chạy lệnh Phase 5: `{ops_path}`",
        f"- `uv`: `{uv}`{uv_note}",
        "",
        "## Trạng thái",
        "",
        f"- Persistent_DWH (trước khi sinh hướng dẫn): **{_cell(ctx.dwh_state or UNKNOWN)}**",
        f"- Lịch chạy: {sched}",
        "",
        "## Chain_Run gần nhất",
        "",
        *_last_run_lines(ctx.last_run),
        "## Lệnh thường dùng",
        "",
        "```powershell",
        f"Set-Location '{ops_path}'",
        '$env:PYTHONIOENCODING = "utf-8"',
        f"{prefix} python -B -m dwh_ops plan",
        f"{prefix} python -B -m dwh_ops run --job daily_chain --uv '{uv}'",
        f"{prefix} python -B -m dwh_ops dwh-ensure",
        f"{prefix} python -B -m dwh_ops health",
        f"{prefix} python -B -m dwh_ops scheduler --time {ctx.schedule_time or '06:00'} --uv '{uv}'",
        "```",
        "",
        "Đăng ký lịch (Data_Engineer tự chạy; Ops_Tool không đăng ký):",
        "",
        "```powershell",
        f"& '{register_script}'            # chỉ in lệnh đăng ký",
        f"& '{register_script}' -Register  # đăng ký",
        "```",
        "",
        "## File chỉ lưu cục bộ của Phase 5",
        "",
        "| File | Đường dẫn |",
        "|---|---|",
        *[f"| {label} | `{path}` |" for label, path in local_artifacts(root)],
        "",
    ]
    return mask_output("\n".join(lines), ctx.secrets)
