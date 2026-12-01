# Feature: dwh-phase5-operations, Property 11: Scheduler_Definition là XML hợp lệ và giữ nguyên giá trị
"""Property test cho ``dwh_ops.scheduler.render_task_xml`` và ``parse_hhmm``.

Với mọi đường dẫn ``uv`` và thư mục ``ops`` (Unicode, khoảng trắng, ``&``, ``<``, ``>``, nháy đơn,
nháy kép), mọi giờ hợp lệ và mọi ngày bắt đầu, văn bản của ``render_task_xml`` mã hóa UTF-16 được
``xml.etree.ElementTree`` phân tích thành công với namespace Task Scheduler; ``Command``,
``WorkingDirectory`` bằng đúng giá trị đầu vào, ``Arguments`` bằng ``list2cmdline(task_arguments(...))``,
``StartBoundary`` mang đúng ngày giờ; có ``InteractiveToken``, ``LeastPrivilege``, ``IgnoreNew``,
``PT8H``; không có phần tử ``Password`` hay ``UserId``. Với mọi chuỗi giờ không đúng dạng ``HH:MM`` 24
giờ, ``parse_hhmm`` raise ``ValueError``.

Đường dẫn kiểu Windows được ghép lúc chạy (ký tự ổ đĩa sinh bằng ``chr``), nên file này không chứa
đường dẫn tuyệt đối dạng literal. ``Arguments`` được so với ``subprocess.list2cmdline`` của CPython
(bản tham chiếu độc lập với bản sao trong module).

**Validates: Requirements 8.2, 8.3, 8.6**
"""

from __future__ import annotations

import subprocess
import xml.etree.ElementTree as ET
from datetime import date
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_ops.scheduler import (
    EXECUTION_TIME_LIMIT,
    TASK_NS,
    list2cmdline,
    parse_hhmm,
    render_task_xml,
    task_arguments,
)

_NS = {"t": TASK_NS}

# Ký tự hợp lệ XML 1.0, bỏ CR (parser XML chuẩn hóa CR thành LF nên không round trip được trong
# nội dung phần tử) và bỏ surrogate. Thêm có chủ đích các ký tự cần escape và ký tự Unicode.
_SPECIAL = st.sampled_from(list("&<>'\" ") + ["é", "ữ", "中", "😀", "\t", "\\", "/", ":", ";", "%", "$", "]]>"])
_PLAIN = st.characters(
    blacklist_categories=("Cs",),
    blacklist_characters="\r",
    min_codepoint=0x20,
    max_codepoint=0x10FFFF,
).filter(lambda c: c not in "\ufffe\uffff")
_segment = st.lists(st.one_of(_PLAIN, _SPECIAL), min_size=1, max_size=12).map("".join)


@st.composite
def windows_paths(draw: Any) -> str:
    """Đường dẫn tuyệt đối kiểu Windows ghép lúc chạy: ``<ổ đĩa>:<sep><đoạn>...``."""
    drive = chr(ord("A") + draw(st.integers(min_value=0, max_value=25)))
    sep = draw(st.sampled_from(("\\", "/")))
    parts = draw(st.lists(_segment, min_size=1, max_size=5))
    return drive + ":" + sep + sep.join(parts)


# Giá trị tùy ý không rỗng (không nhất thiết là đường dẫn) cũng phải được giữ nguyên.
path_values = st.one_of(windows_paths(), _segment)
job_names = st.from_regex(r"[a-z0-9][a-z0-9_-]{0,20}", fullmatch=True)
descriptions = st.lists(st.one_of(_PLAIN, _SPECIAL, st.just("\n")), max_size=40).map("".join)
dates = st.dates(min_value=date(2000, 1, 1), max_value=date(2099, 12, 31))
hhmms = st.tuples(st.integers(min_value=0, max_value=23), st.integers(min_value=0, max_value=59))


def _only(root: ET.Element, path: str) -> ET.Element:
    found = root.findall(path, _NS)
    assert len(found) == 1, path
    return found[0]


@settings(max_examples=100, deadline=None)
@given(uv_path=path_values, ops_dir=path_values, hhmm=hhmms, start=dates, job=job_names, desc=descriptions)
def test_task_xml_parses_and_preserves_values(
    uv_path: str, ops_dir: str, hhmm: tuple[int, int], start: date, job: str, desc: str
) -> None:
    text = render_task_xml(
        uv_path=uv_path, ops_dir=ops_dir, hhmm=hhmm, start_date=start, job_name=job, description=desc
    )

    # Mã hóa UTF-16 (kèm BOM) như khi ghi file, rồi phân tích lại.
    root = ET.fromstring(text.encode("utf-16"))
    assert root.tag == f"{{{TASK_NS}}}Task"
    # Mọi phần tử nằm trong namespace Task Scheduler.
    assert all(el.tag.startswith(f"{{{TASK_NS}}}") for el in root.iter())

    exec_el = _only(root, "t:Actions/t:Exec")
    assert _only(exec_el, "t:Command").text == uv_path
    assert _only(exec_el, "t:WorkingDirectory").text == ops_dir
    args = task_arguments(job, uv_path)
    expected_args = subprocess.list2cmdline(args)
    assert list2cmdline(args) == expected_args
    assert _only(exec_el, "t:Arguments").text == expected_args
    assert _only(root, "t:Actions").get("Context") == "Author"

    hh, mm = hhmm
    assert _only(root, "t:Triggers/t:CalendarTrigger/t:StartBoundary").text == (
        f"{start.isoformat()}T{hh:02d}:{mm:02d}:00"
    )
    assert _only(root, "t:Triggers/t:CalendarTrigger/t:ScheduleByDay/t:DaysInterval").text == "1"

    principal = _only(root, "t:Principals/t:Principal")
    assert _only(principal, "t:LogonType").text == "InteractiveToken"
    assert _only(principal, "t:RunLevel").text == "LeastPrivilege"
    assert _only(root, "t:Settings/t:MultipleInstancesPolicy").text == "IgnoreNew"
    assert _only(root, "t:Settings/t:ExecutionTimeLimit").text == EXECUTION_TIME_LIMIT == "PT8H"

    assert (_only(root, "t:RegistrationInfo/t:Description").text or "") == desc

    local_names = {el.tag.rsplit("}", 1)[-1] for el in root.iter()}
    assert "Password" not in local_names
    assert "UserId" not in local_names


@settings(max_examples=100, deadline=None)
@given(hhmm=hhmms)
def test_parse_hhmm_accepts_valid(hhmm: tuple[int, int]) -> None:
    hh, mm = hhmm
    assert parse_hhmm(f"{hh:02d}:{mm:02d}") == (hh, mm)


def _is_valid_hhmm(s: str) -> bool:
    """Mô hình tham chiếu: đúng 5 ký tự ASCII ``HH:MM``, 00 ≤ HH ≤ 23, 00 ≤ MM ≤ 59."""
    if len(s) != 5 or s[2] != ":":
        return False
    hh, mm = s[:2], s[3:]
    ascii_digits = set("0123456789")
    if not (set(hh) <= ascii_digits and set(mm) <= ascii_digits):
        return False
    return int(hh) <= 23 and int(mm) <= 59


# Chuỗi gần đúng dạng (dễ lọt qua kiểm tra lỏng) và chuỗi tùy ý.
_near = st.builds(
    lambda a, b, sep, pre, post: f"{pre}{a}{sep}{b}{post}",
    st.one_of(st.integers(min_value=0, max_value=99).map(lambda n: f"{n:02d}"), st.integers(0, 9).map(str),
              st.just("٠٦"), st.just("-1")),
    st.one_of(st.integers(min_value=0, max_value=99).map(lambda n: f"{n:02d}"), st.integers(0, 9).map(str),
              st.just("٠٠")),
    st.sampled_from((":", ".", "h", "", " : ")),
    st.sampled_from(("", " ", "\n", "0")),
    st.sampled_from(("", " ", "\n", ":00", "0")),
)
invalid_times = st.one_of(_near, st.text(max_size=12)).filter(lambda s: not _is_valid_hhmm(s))


@settings(max_examples=100, deadline=None)
@given(text=invalid_times)
def test_parse_hhmm_rejects_invalid(text: str) -> None:
    try:
        parse_hhmm(text)
    except ValueError:
        return
    raise AssertionError(f"parse_hhmm chấp nhận giờ sai dạng: {text!r}")
