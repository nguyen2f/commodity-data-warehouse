"""Unit test cho Registration_Helper và file sinh ra của ``dwh_ops.scheduler`` (Req 8.1, 8.4, 8.5).

Kiểm văn bản ``register_task.ps1``: ``param([switch]$Register)`` là câu lệnh đầu, XML được tìm qua
``$PSScriptRoot``, nhánh không ``-Register`` chỉ in rồi thoát. Kiểm ``write_scheduler_files`` ghi đúng
hai file trong ``tmp_path`` (XML có BOM UTF-16 LE, ps1 có BOM UTF-8). Kiểm AST ``scheduler.py`` không
import ``subprocess`` và không gọi tiến trình con.

Test không bao giờ chạy script sinh ra, ``schtasks`` hay ``Register-ScheduledTask``. Đường dẫn dùng
trong test lấy từ ``tmp_path`` lúc chạy.
"""

from __future__ import annotations

import ast
import xml.etree.ElementTree as ET
from datetime import date
from pathlib import Path

import pytest

from dwh_ops import scheduler
from dwh_ops.paths import REGISTER_SCRIPT_NAME, SCHEDULER_XML_NAME
from dwh_ops.scheduler import (
    TASK_FOLDER,
    TASK_NAME,
    TASK_NS,
    render_register_script,
    render_task_xml,
    write_scheduler_files,
)

_REG_CMD = "Register-" + "ScheduledTask"


def _script() -> str:
    return render_register_script(SCHEDULER_XML_NAME, TASK_NAME, TASK_FOLDER)


def _statements(text: str) -> list[str]:
    """Dòng không rỗng, không phải comment, đã bỏ khoảng trắng hai đầu."""
    out = []
    for raw in text.splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            out.append(line)
    return out


def _sample_xml(tmp_path: Path) -> str:
    uv = str(tmp_path / "bin" / "uv.exe")
    ops_dir = str(tmp_path / "ops")
    return render_task_xml(
        uv_path=uv,
        ops_dir=ops_dir,
        hhmm=(6, 0),
        start_date=date(2025, 1, 2),
        job_name="daily_chain",
        description="DWH daily chain",
    )


# --- Registration_Helper (Req 8.4) ---------------------------------------------------------------


def test_script_param_switch_is_first_statement() -> None:
    stmts = _statements(_script())
    assert stmts[0] == "param([switch]$Register)"
    assert _script().count("param(") == 1


def test_script_locates_xml_via_psscriptroot() -> None:
    text = _script()
    expected = f"$xmlPath = Join-Path $PSScriptRoot '{SCHEDULER_XML_NAME}'"
    assert expected in _statements(text)
    # XML chỉ được tham chiếu qua biến $xmlPath ở nhánh đăng ký.
    assert "-LiteralPath $xmlPath" in text


def test_script_has_no_absolute_path_or_secret() -> None:
    text = _script()
    lower = text.lower()
    assert "password" not in lower
    assert "userid" not in lower
    assert "schtasks" not in lower
    # Không có ký tự ổ đĩa dạng "<chữ>:" + dấu gạch chéo ngược.
    bs = "\\"
    for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        assert f"{letter}:{bs}" not in text.upper()


def test_script_without_register_only_prints_and_exits() -> None:
    stmts = _statements(_script())
    start = stmts.index("if (-not $Register) {")
    end = stmts.index("}", start)
    branch = stmts[start + 1 : end]
    assert branch, "nhánh không -Register rỗng"
    assert branch[-1] == "exit 0"
    for line in branch[:-1]:
        assert line.startswith("Write-Output "), line
    # Lệnh đăng ký chỉ xuất hiện dưới dạng câu lệnh sau nhánh in, đúng một lần.
    reg_stmts = [s for s in stmts if s.startswith(_REG_CMD)]
    assert len(reg_stmts) == 1
    assert stmts.index(reg_stmts[0]) > end
    # Trước nhánh in không có câu lệnh nào chạy lệnh đăng ký.
    assert all(_REG_CMD not in s for s in stmts[:start])


def test_script_quotes_values_with_single_quote() -> None:
    text = render_register_script(SCHEDULER_XML_NAME, "DWH o'clock", TASK_FOLDER)
    assert "$taskName = 'DWH o''clock'" in _statements(text)


@pytest.mark.parametrize("bad", ["", "a\nb", "sub/x.xml", "sub\\x.xml"])
def test_script_rejects_bad_xml_file_name(bad: str) -> None:
    with pytest.raises(ValueError):
        render_register_script(bad, TASK_NAME, TASK_FOLDER)


# --- write_scheduler_files (Req 8.1) -------------------------------------------------------------


def test_write_scheduler_files_writes_exactly_two_files(tmp_path: Path) -> None:
    out_dir = tmp_path / "local" / "scheduler"
    xml_text = _sample_xml(tmp_path)
    xml_path, script_path = write_scheduler_files(xml_text, _script(), out_dir)

    assert xml_path == out_dir / SCHEDULER_XML_NAME
    assert script_path == out_dir / REGISTER_SCRIPT_NAME
    assert sorted(p.name for p in out_dir.iterdir()) == sorted([SCHEDULER_XML_NAME, REGISTER_SCRIPT_NAME])
    # Không ghi gì ngoài out_dir.
    all_files = sorted(p for p in tmp_path.rglob("*") if p.is_file())
    assert all_files == sorted([xml_path, script_path])


def test_xml_file_has_utf16_le_bom_and_parses(tmp_path: Path) -> None:
    xml_text = _sample_xml(tmp_path)
    xml_path, _ = write_scheduler_files(xml_text, _script(), tmp_path / "out")
    data = xml_path.read_bytes()
    assert data[:2] == b"\xff\xfe"
    decoded = data[2:].decode("utf-16-le")
    assert decoded.startswith('<?xml version="1.0" encoding="UTF-16"?>')
    assert "\r\n" in decoded and "\n" not in decoded.replace("\r\n", "")

    root = ET.fromstring(data)
    ns = {"t": TASK_NS}
    assert root.tag == f"{{{TASK_NS}}}Task"
    assert root.findtext("t:Actions/t:Exec/t:Command", namespaces=ns) == str(tmp_path / "bin" / "uv.exe")
    assert root.findtext("t:Actions/t:Exec/t:WorkingDirectory", namespaces=ns) == str(tmp_path / "ops")


def test_script_file_has_utf8_bom_and_crlf(tmp_path: Path) -> None:
    _, script_path = write_scheduler_files(_sample_xml(tmp_path), _script(), tmp_path / "out")
    data = script_path.read_bytes()
    assert data[:3] == b"\xef\xbb\xbf"
    text = data[3:].decode("utf-8")
    assert text.replace("\r\n", "").count("\n") == 0
    assert _statements(text) == _statements(_script())


def test_write_scheduler_files_overwrites(tmp_path: Path) -> None:
    out_dir = tmp_path / "out"
    write_scheduler_files("<a/>", "# one", out_dir)
    xml_path, script_path = write_scheduler_files(_sample_xml(tmp_path), _script(), out_dir)
    assert len(list(out_dir.iterdir())) == 2
    assert "Task" in xml_path.read_bytes()[2:].decode("utf-16-le")
    assert "param([switch]$Register)" in script_path.read_bytes()[3:].decode("utf-8")


def test_write_scheduler_files_rejects_non_text(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        write_scheduler_files(None, _script(), tmp_path / "out")  # type: ignore[arg-type]
    assert not (tmp_path / "out").exists()


# --- Ranh giới: không gọi tiến trình con (Req 8.5) -----------------------------------------------


def _scheduler_tree() -> ast.Module:
    path = Path(scheduler.__file__)
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def test_scheduler_module_does_not_import_subprocess() -> None:
    banned = {"subprocess", "multiprocessing", "ctypes", "winreg"}
    for node in ast.walk(_scheduler_tree()):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in banned, alias.name
        elif isinstance(node, ast.ImportFrom):
            assert (node.module or "").split(".")[0] not in banned, node.module


def test_scheduler_module_has_no_process_calls() -> None:
    banned_attrs = {"system", "popen", "Popen", "startfile", "spawnv", "execv", "kill", "run"}
    for node in ast.walk(_scheduler_tree()):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if isinstance(node.func.value, ast.Name) and node.func.value.id == "os":
                assert node.func.attr not in banned_attrs, node.func.attr
        if isinstance(node, ast.Name):
            assert node.id not in {"Popen", "check_call", "check_output"}, node.id
