"""Scheduler_Definition (XML Task Scheduler) và Registration_Helper (PowerShell) (Req 8, design mục 14, D16).

Module này chỉ dựng văn bản và ghi hai file vào thư mục được truyền vào. Nó không đăng ký, sửa hay
xóa tác vụ Task Scheduler, không chạy Registration_Helper và không gọi tiến trình con nào (Req 1.8,
8.5). Data_Engineer tự chạy ``register_task.ps1 -Register`` khi sẵn sàng.

Đường dẫn tuyệt đối của ``uv`` và thư mục ``ops`` chỉ có trong file sinh ra (Local_Only_Artifact
dưới ``ops/local/scheduler/``), không có trong mã nguồn này.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from datetime import date
from pathlib import Path

from .job_def import ALLOWED_WITH, PYTHON_LAUNCH, UV_PREFIX
from .paths import ENV_RESOLUTION, REGISTER_SCRIPT_NAME, SCHEDULER_XML_NAME
from .paths import environment as _env_mod

__all__ = [
    "DEFAULT_TIME",
    "EXECUTION_TIME_LIMIT",
    "EXPECT_ENV_OPTION",
    "TASK_FOLDER",
    "TASK_NAME",
    "TASK_NAME_PREFIX",
    "TASK_NS",
    "list2cmdline",
    "parse_hhmm",
    "render_register_script",
    "render_task_xml",
    "task_arguments",
    "task_name",
    "write_scheduler_files",
]

TASK_NS = "http://schemas.microsoft.com/windows/2004/02/mit/task"
TASK_SCHEMA_VERSION = "1.2"
TASK_NAME_PREFIX = "DWH Daily Chain"
EXPECT_ENV_OPTION = "--expect-env"
_VALID_ENVS: tuple[str, ...] = tuple(getattr(_env_mod, "VALID_ENVS", ("dev", "stg", "uat")))


def task_name(label: str) -> str:
    """Tên tác vụ ``DWH Daily Chain <Env_Label>`` (thuần, dwh-env-config Req 10.1, PA-EC-13).

    ``label`` phải là Env_Label (``DEV``, ``STG``, ``UAT``); ngược lại ``ValueError("ENV_LABEL_INVALID")``.
    """
    if not isinstance(label, str) or label.lower() not in _VALID_ENVS or label != label.upper():
        raise ValueError("ENV_LABEL_INVALID")
    return f"{TASK_NAME_PREFIX} {label}"


# Tên tác vụ của Active_Environment lúc import; Unresolved → chỉ tiền tố (CLI từ chối trước khi dùng).
TASK_NAME = task_name(ENV_RESOLUTION.label) if ENV_RESOLUTION.label else TASK_NAME_PREFIX
_BS = "\\"
# Thư mục tác vụ trong Task Scheduler Library (dạng ``<BS>CommodityDWH<BS>``); ghép bằng biến để mã nguồn
# không chứa chuỗi giống tiền tố UNC.
TASK_FOLDER = f"{_BS}CommodityDWH{_BS}"
DEFAULT_TIME = "06:00"
EXECUTION_TIME_LIMIT = "PT8H"

_HHMM_RE = re.compile(r"([01][0-9]|2[0-3]):([0-5][0-9])")
_JOB_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
# Ký tự không hợp lệ trong XML 1.0 (điều khiển C0 trừ TAB/LF/CR, surrogate, U+FFFE/U+FFFF).
_XML_INVALID_RE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_CRLF = "\r\n"
_UTF16_LE_BOM = b"\xff\xfe"
_UTF8_BOM = b"\xef\xbb\xbf"


def parse_hhmm(text: str) -> tuple[int, int]:
    """Đọc giờ dạng ``HH:MM`` 24 giờ (thuần, Req 8.6). Sai dạng → ``ValueError("TIME_INVALID")``."""
    if not isinstance(text, str):
        raise ValueError("TIME_INVALID")
    m = _HHMM_RE.fullmatch(text)
    if m is None:
        raise ValueError("TIME_INVALID")
    return int(m.group(1)), int(m.group(2))


def list2cmdline(args: Sequence[str]) -> str:
    """Ghép danh sách đối số thành dòng lệnh Windows theo quy tắc MS C runtime (thuần).

    Cùng thuật toán với ``subprocess.list2cmdline`` của CPython; viết lại ở đây vì module này không
    import ``subprocess`` (ranh giới Req 8.5, kiểm bằng AST).
    """
    result: list[str] = []
    for arg in args:
        bs_buf: list[str] = []
        if result:
            result.append(" ")
        needquote = (" " in arg) or ("\t" in arg) or not arg
        if needquote:
            result.append('"')
        for c in arg:
            if c == "\\":
                bs_buf.append(c)
            elif c == '"':
                result.append("\\" * len(bs_buf) * 2)
                bs_buf = []
                result.append('\\"')
            else:
                if bs_buf:
                    result.extend(bs_buf)
                    bs_buf = []
                result.append(c)
        if bs_buf:
            result.extend(bs_buf)
        if needquote:
            result.extend(bs_buf)
            result.append('"')
    return "".join(result)


def _check_text(value: str, what: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{what}_EMPTY")
    if _XML_INVALID_RE.search(value) is not None:
        raise ValueError(f"{what}_INVALID_CHAR")
    return value


def _check_job_name(job_name: str) -> str:
    if not isinstance(job_name, str) or _JOB_NAME_RE.fullmatch(job_name) is None:
        raise ValueError("JOB_NAME_INVALID")
    return job_name


def _check_expect_env(expect_env: str | None) -> str | None:
    if expect_env is None:
        return None
    if not isinstance(expect_env, str) or expect_env not in _VALID_ENVS:
        raise ValueError("EXPECT_ENV_INVALID")
    return expect_env


def task_arguments(job_name: str, uv_path: str, expect_env: str | None = None) -> list[str]:
    """Đối số cho ``uv`` trong hành động ``Exec`` (thuần, Req 8.2; dwh-env-config Req 10.2).

    ``run --no-project --python 3.12 --with <gói ghim>... python -B -m dwh_ops run --job <job>
    [--expect-env <env>] --uv <uv_path> --trigger scheduler``. Token ``uv`` đầu của tiền tố không nằm
    trong danh sách vì ``Command`` của hành động đã là đường dẫn tuyệt đối của ``uv``. ``expect_env``
    (Active_Environment, một trong ``dev``/``stg``/``uat``) buộc tác vụ vào đúng một môi trường.
    """
    _check_job_name(job_name)
    _check_text(uv_path, "UV_PATH")
    env = _check_expect_env(expect_env)
    args: list[str] = list(UV_PREFIX[1:])
    for pkg in sorted(ALLOWED_WITH):
        args += ["--with", pkg]
    args += [*PYTHON_LAUNCH, "dwh_ops", "run", "--job", job_name]
    if env is not None:
        args += [EXPECT_ENV_OPTION, env]
    args += ["--uv", uv_path, "--trigger", "scheduler"]
    return args


def _sub(parent: ET.Element, tag: str, text: str | None = None, **attrs: str) -> ET.Element:
    # Thẻ không tiền tố; namespace mặc định khai báo bằng thuộc tính xmlns ở gốc (thuộc tính
    # ``version``/``id``/``Context`` không có namespace nên không dùng được ``default_namespace``).
    el = ET.SubElement(parent, tag, attrs)
    if text is not None:
        el.text = text
    return el


def render_task_xml(
    *,
    uv_path: str,
    ops_dir: str,
    hhmm: tuple[int, int],
    start_date: date,
    job_name: str,
    description: str,
    expect_env: str | None = None,
) -> str:
    """Văn bản Scheduler_Definition (thuần, Req 8.2, 8.3; dwh-env-config Req 10.2).

    ``expect_env`` được truyền vào ``task_arguments`` (``--expect-env <env>``).

    Dựng bằng ElementTree nên mọi giá trị được escape đúng XML. Có ``CalendarTrigger`` hằng ngày tại
    ``hhmm`` bắt đầu từ ``start_date``, ``Principal`` ``InteractiveToken``/``LeastPrivilege`` không có
    ``UserId`` hay ``Password``, ``MultipleInstancesPolicy IgnoreNew``, ``ExecutionTimeLimit PT8H`` và
    một ``Exec`` chạy ``uv_path`` với thư mục làm việc ``ops_dir``. Khai báo XML ghi ``UTF-16``; ghi
    file bằng ``write_scheduler_files``.
    """
    _check_text(uv_path, "UV_PATH")
    _check_text(ops_dir, "OPS_DIR")
    _check_job_name(job_name)
    _check_expect_env(expect_env)
    if not isinstance(description, str) or _XML_INVALID_RE.search(description) is not None:
        raise ValueError("DESCRIPTION_INVALID_CHAR")
    if not isinstance(start_date, date):
        raise ValueError("START_DATE_INVALID")
    try:
        hh, mm = hhmm
    except (TypeError, ValueError):
        raise ValueError("TIME_INVALID") from None
    if (
        isinstance(hh, bool)
        or isinstance(mm, bool)
        or not isinstance(hh, int)
        or not isinstance(mm, int)
        or not (0 <= hh <= 23 and 0 <= mm <= 59)
    ):
        raise ValueError("TIME_INVALID")

    task = ET.Element("Task", {"version": TASK_SCHEMA_VERSION, "xmlns": TASK_NS})

    reg = _sub(task, "RegistrationInfo")
    _sub(reg, "Description", description)

    triggers = _sub(task, "Triggers")
    cal = _sub(triggers, "CalendarTrigger")
    _sub(cal, "StartBoundary", f"{start_date.isoformat()}T{hh:02d}:{mm:02d}:00")
    _sub(cal, "Enabled", "true")
    by_day = _sub(cal, "ScheduleByDay")
    _sub(by_day, "DaysInterval", "1")

    principals = _sub(task, "Principals")
    principal = _sub(principals, "Principal", id="Author")
    _sub(principal, "LogonType", "InteractiveToken")
    _sub(principal, "RunLevel", "LeastPrivilege")

    settings = _sub(task, "Settings")
    _sub(settings, "MultipleInstancesPolicy", "IgnoreNew")
    _sub(settings, "DisallowStartIfOnBatteries", "false")
    _sub(settings, "StopIfGoingOnBatteries", "false")
    _sub(settings, "StartWhenAvailable", "true")
    _sub(settings, "ExecutionTimeLimit", EXECUTION_TIME_LIMIT)
    _sub(settings, "Enabled", "true")

    actions = _sub(task, "Actions", Context="Author")
    exe = _sub(actions, "Exec")
    _sub(exe, "Command", uv_path)
    _sub(exe, "Arguments", list2cmdline(task_arguments(job_name, uv_path, expect_env)))
    _sub(exe, "WorkingDirectory", ops_dir)

    ET.indent(task, space="  ")
    body = ET.tostring(task, encoding="unicode")
    return '<?xml version="1.0" encoding="UTF-16"?>\n' + body + "\n"


def _ps_quote(value: str) -> str:
    """Chuỗi PowerShell nháy đơn (nhân đôi dấu nháy đơn bên trong)."""
    return "'" + value.replace("'", "''") + "'"


def render_register_script(xml_file_name: str, task_name: str, task_folder: str) -> str:
    """Văn bản Registration_Helper (thuần, Req 8.4).

    ``param([switch]$Register)`` là câu lệnh đầu; XML được tìm cạnh script qua ``$PSScriptRoot``.
    Không có ``-Register``: chỉ in lệnh ``Register-ScheduledTask`` rồi thoát 0. Có ``-Register``: chạy
    lệnh đó. Script không chứa mật khẩu; tác vụ chạy dưới người dùng đang đăng nhập.
    """
    for value, what in ((xml_file_name, "XML_FILE_NAME"), (task_name, "TASK_NAME"), (task_folder, "TASK_FOLDER")):
        _check_text(value, what)
        if "\r" in value or "\n" in value:
            raise ValueError(f"{what}_INVALID_CHAR")
    if "/" in xml_file_name or _BS in xml_file_name:
        raise ValueError("XML_FILE_NAME_INVALID_CHAR")
    lines = [
        "# Registration_Helper cho Scheduler_Definition của DWH Phase 5 (sinh bởi dwh_ops scheduler).",
        "# Chạy không có -Register: chỉ in lệnh đăng ký. Chạy với -Register: đăng ký tác vụ cho người dùng hiện tại.",
        "param([switch]$Register)",
        "",
        "$ErrorActionPreference = 'Stop'",
        f"$xmlPath = Join-Path $PSScriptRoot {_ps_quote(xml_file_name)}",
        f"$taskName = {_ps_quote(task_name)}",
        f"$taskPath = {_ps_quote(task_folder)}",
        "",
        "if (-not $Register) {",
        "    Write-Output 'Chưa đăng ký. Lệnh đăng ký (chạy lại script với -Register để thực hiện):'",
        "    Write-Output (\"Register-ScheduledTask -TaskName '{0}' -TaskPath '{1}' "
        "-Xml (Get-Content -Raw -Encoding Unicode -LiteralPath '{2}')\" -f $taskName, $taskPath, $xmlPath)",
        "    exit 0",
        "}",
        "",
        "Register-ScheduledTask -TaskName $taskName -TaskPath $taskPath "
        "-Xml (Get-Content -Raw -Encoding Unicode -LiteralPath $xmlPath)",
        "",
    ]
    return _CRLF.join(lines)


def write_scheduler_files(xml_text: str, script_text: str, out_dir: Path) -> tuple[Path, Path]:
    """Ghi Scheduler_Definition (UTF-16 LE có BOM) và Registration_Helper (UTF-8 có BOM) vào ``out_dir``.

    Chỉ tạo ``out_dir`` (nếu chưa có) và hai file ``dwh_daily_chain.xml``, ``register_task.ps1`` trong
    đó; ghi đè bản cũ. Không chạy file nào (Req 8.1, 8.5).
    """
    if not isinstance(xml_text, str) or not isinstance(script_text, str):
        raise ValueError("SCHEDULER_TEXT_INVALID")
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    xml_path = out / SCHEDULER_XML_NAME
    script_path = out / REGISTER_SCRIPT_NAME
    xml_body = xml_text.replace("\r\n", "\n").replace("\n", _CRLF)
    script_body = script_text.replace("\r\n", "\n").replace("\n", _CRLF)
    xml_path.write_bytes(_UTF16_LE_BOM + xml_body.encode("utf-16-le"))
    script_path.write_bytes(_UTF8_BOM + script_body.encode("utf-8"))
    return xml_path, script_path
