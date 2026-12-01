"""Property 22: Báo cáo và Checkpoint_Report_P2 nhất quán với kết quả.

**Validates: Requirements 17.4, 19.10, 19.11, 24.1, 24.2, 24.3, 24.4**

``RunResult`` được sinh ngẫu nhiên (trạng thái từng check, Migration_File, số dòng, kết quả dừng/xóa,
finding mapping và hygiene, PA status, câu hỏi Phase 2) rồi đi qua ``build_report``,
``render_report_json`` và ``render_checkpoint``. Các khẳng định được so với mô hình tham chiếu viết
độc lập trong file này:

- trạng thái tổng ``PASSED`` khi và chỉ khi mọi check (kể cả H01..H05 gộp từ ``hygiene``) có trạng
  thái ``PASSED`` hoặc ``INFO``;
- ``exit_code`` theo thứ tự ưu tiên 6, 3, 2, 5, 4 rồi 1 (V01–V03 → 6, ``G01_GUARD`` → 3,
  S01/S02/S04/V18 → 2, H* → 4, ``X01_UNEXPECTED_ERROR`` → 1, còn lại → 5);
- mỗi check không đạt có dòng trong mục 1 của Checkpoint_Report_P2 kèm tên, giá trị mong đợi và giá
  trị quan sát; check đạt không có dòng ở mục đó;
- Verification_Report có phiên bản Embedded_PG, mọi Migration_File, số dòng mỗi bảng và kết quả
  dừng/xóa;
- Checkpoint_Report_P2 có mọi Dropped_Attribute, mọi PA có trong Source_Mapping_File kèm câu trả lời
  (PA thiếu được liệt kê), mọi câu hỏi Phase 2 kèm trạng thái; câu đã trả lời và câu còn mở nằm ở hai
  mục riêng; dòng cuối là ``FINAL_LINE``;
- không văn bản nào chứa giá trị của ``ScanSecrets`` (truyền qua ``mask_values``), URI dạng
  ``<scheme>`` + ``:`` + ``//`` hay địa chỉ ``listen_addresses`` không phải loopback.

Quy ước dữ liệu để các khẳng định không phụ thuộc lẫn nhau:

- Giá trị được khẳng định nguyên văn (marker) chỉ gồm ``m`` + ``[a-p0-9_]``: không có ``|``, khoảng
  trắng, dấu chấm, ``z`` hay ``q``.
- Mật khẩu sinh lúc chạy luôn chứa ``~`` (ký tự không có trong báo cáo hay marker); host là hostname
  có nhãn ``[r-y]+[0-9]`` hoặc IP dải 10/8 dựng từ số nguyên. Hai loại này chỉ được chèn vào trường văn
  bản tự do (details, lỗi khởi chạy, thông báo SQL, diễn giải finding), không vào trường được khẳng định.
- Phần sau scheme của URI luôn bắt đầu bằng ``zq``; báo cáo không được chứa ``zq``.
- ``listen_addresses`` gồm loopback (127/8, ``::1`` dựng từ số nguyên), IP dải 172.16/12 hoặc ``*``.

File không chứa literal mật khẩu, IP, host hay connection string.
"""

from __future__ import annotations

import ipaddress
import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from dwh_warehouse import report
from dwh_warehouse.embedded_pg import DeleteResult, StopResult
from dwh_warehouse.hygiene import CHECK_IDS as HYGIENE_CHECK_IDS
from dwh_warehouse.hygiene import HygieneResult
from dwh_warehouse.mapping import DroppedAttribute, MappingFinding, OpenQuestion, PaStatus
from dwh_warehouse.models import AppliedFile, CheckResult, HygieneFinding, MigrationFile, ScanSecrets, ServerInfo
from dwh_warehouse.report import RunResult, build_report, render_checkpoint, render_report_json
from dwh_warehouse.runner import ApplyResult

# ---------------------------------------------------------------------------
# Mô hình tham chiếu
# ---------------------------------------------------------------------------

_OK = frozenset({"PASSED", "INFO"})
_STATUSES = ("PASSED", "FAILED", "SKIPPED", "INFO")
_PRIORITY = (6, 3, 2, 5, 4, 1)
_EXIT_6 = frozenset({"V01_EMBEDDED_PG_START", "V02_PG_MAJOR_16", "V03_LOOPBACK_ONLY"})
_EXIT_2 = frozenset({"S01_MIGRATION_FILENAMES", "S02_MIGRATION_LINT", "S04_INPUT_FILES", "V18_APPENDS"})
_EXTRA_IDS = ("H09_EXTRA_STEP", "V99_EXTRA_CHECK", "S99_EXTRA_INPUT", "Z01_EXTRA")
_ALL_IDS: tuple[str, ...] = tuple(report.CHECK_IDS) + _EXTRA_IDS
_URI_SEP = ":" + "//"
_NON_LOOPBACK = "NON_LOOPBACK"


def expected_category(check_id: str) -> int:
    if check_id in _EXIT_6:
        return 6
    if check_id == "G01_GUARD":
        return 3
    if check_id in _EXIT_2:
        return 2
    if check_id == "X01_UNEXPECTED_ERROR":
        return 1
    if check_id.startswith("H"):
        return 4
    return 5


def expected_exit(failed: Sequence[CheckResult]) -> int:
    if not failed:
        return 0
    cats = {expected_category(c.check_id) for c in failed}
    return next(code for code in _PRIORITY if code in cats)


def merged_checks(run: RunResult) -> list[CheckResult]:
    checks = list(run.checks)
    if run.hygiene is not None:
        present = {c.check_id for c in checks}
        checks += [c for c in run.hygiene.check_results() if c.check_id not in present]
    return checks


def cell(v: Any) -> str:
    """Ô bảng mong đợi cho giá trị marker / int / bool / None."""
    if v is None:
        return "—"
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v)


def section(md: str, number: int) -> str:
    start = md.index(f"\n## {number}. ")
    nxt = md.find("\n## ", start + 1)
    end = md.index("\n---\n", start) if nxt == -1 else nxt
    return md[start:end]


def lines_of(text: str) -> list[str]:
    return text.splitlines()


# ---------------------------------------------------------------------------
# Strategy
# ---------------------------------------------------------------------------

_MARK_ALPHA = "abcdefghijklmnop0123456789_"
_SECRET_ALPHA = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789!#%&()+=-@^"
_HOST_LETTERS = "rstuvwxy"
_DIGITS = "0123456789"
_HEX = "0123456789abcdef"


def markers(max_size: int = 8) -> st.SearchStrategy[str]:
    return st.text(_MARK_ALPHA, max_size=max_size).map(lambda s: "m" + s)


_SECRETS_PW = st.builds(lambda a, b: f"{a}~{b}", st.text(_SECRET_ALPHA, max_size=5),
                        st.text(_SECRET_ALPHA, min_size=3, max_size=10))
_LABEL = st.builds(lambda a, d: a + d, st.text(_HOST_LETTERS, min_size=1, max_size=5), st.sampled_from(_DIGITS))
_HOSTNAMES = st.lists(_LABEL, min_size=2, max_size=3).map(".".join)
_PRIVATE_10 = st.integers(0, 2**24 - 1).map(lambda n: str(ipaddress.IPv4Address((10 << 24) | n)))
_SECRET_HOSTS = st.one_of(_HOSTNAMES, _PRIVATE_10)

_LOOPBACK = st.one_of(
    st.integers(0, 2**24 - 1).map(lambda n: str(ipaddress.IPv4Address((127 << 24) | n))),
    st.just(str(ipaddress.IPv6Address(1))),
)
_NON_LOOPBACK_ADDR = st.one_of(
    st.integers(0, 2**20 - 1).map(lambda n: str(ipaddress.IPv4Address((172 << 24) | (16 << 16) | n))),
    st.just("*"),
)
_SCHEMES = st.one_of(
    st.sampled_from(("post" + "gresql", "post" + "gres", "ht" + "tps", "jd" + "bc:" + "post" + "gresql")),
    st.text("abcdefghijklmnop", min_size=1, max_size=6),
)

_SCALARS = st.one_of(st.none(), st.booleans(), st.integers(-10**6, 10**9), markers())


@st.composite
def noise(draw: st.DrawFn, pws: tuple[str, ...], hosts: tuple[str, ...]) -> str:
    """Văn bản tự do: marker + mật khẩu/host chèn ở vị trí bất kỳ + URI (có thể chứa mật khẩu, host)."""
    out = draw(markers())
    for _ in range(draw(st.integers(0, 3))):
        kind = draw(st.sampled_from(("pw", "host", "uri")))
        if kind == "pw" and pws:
            out += draw(st.sampled_from(("", " ", "=", "@", "/", ":"))) + draw(st.sampled_from(pws))
        elif kind == "host" and hosts:
            out += draw(st.sampled_from(("", " ", "@", "/", "="))) + draw(st.sampled_from(hosts))
        else:
            user = "zq" + draw(st.text(_MARK_ALPHA, min_size=1, max_size=6))
            if pws and draw(st.booleans()):
                user += ":" + draw(st.sampled_from(pws))
            host = draw(st.sampled_from(hosts)) if hosts and draw(st.booleans()) else draw(markers())
            out += f" {draw(_SCHEMES)}{_URI_SEP}{user}@{host}:{draw(st.integers(1, 65535))}/{draw(markers())}"
    return out


def details(text: st.SearchStrategy[str]) -> st.SearchStrategy[tuple[dict, ...]]:
    one = st.dictionaries(st.one_of(markers(), text), st.one_of(text, st.integers(), st.none()), max_size=3)
    return st.lists(one, max_size=3).map(tuple)


@st.composite
def check_list(draw: st.DrawFn, text: st.SearchStrategy[str]) -> tuple[CheckResult, ...]:
    ids = draw(st.lists(st.sampled_from(_ALL_IDS), unique=True, max_size=len(_ALL_IDS)))
    statuses = st.sampled_from(("PASSED", "INFO")) if draw(st.booleans()) else st.sampled_from(_STATUSES)
    return tuple(
        CheckResult(cid, draw(statuses), draw(_SCALARS), draw(_SCALARS), draw(details(text))) for cid in ids
    )


_HYG_KINDS = ("PRIVATE_IP", "PASSWORD_ASSIGNMENT", "SOURCE_SCHEMA", "CODE_LITERAL", "NOT_IGNORED", "TRACKED",
              "ENV_VAR_REFERENCE", "GIT_UNAVAILABLE")
_HYG_FINDING = st.builds(
    HygieneFinding,
    file=markers().map(lambda m: f"warehouse/{m}.py"),
    line=st.one_of(st.none(), st.integers(1, 5000)),
    kind=st.sampled_from(_HYG_KINDS),
    severity=st.sampled_from(("ERROR", "INFO")),
)
_HYGIENE = st.one_of(
    st.none(),
    st.builds(
        HygieneResult,
        steps=st.dictionaries(st.sampled_from(HYGIENE_CHECK_IDS), st.lists(_HYG_FINDING, max_size=3).map(tuple),
                              max_size=5),
        files_scanned=st.dictionaries(st.sampled_from(HYGIENE_CHECK_IDS), st.integers(0, 500), max_size=5),
    ),
)

_MAPPING_CODES = ("SOURCE_COLUMN_MISSING", "TYPE_MISMATCH", "PII_COLUMN", "DROPPED_MISMATCH", "FACT_GRAIN_DATE")
_PG_CODES = st.one_of(st.none(), st.text("0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ", min_size=5, max_size=5))
_RUN_PATH = markers().map(lambda m: f"warehouse/local/pg/{m}")


@st.composite
def mapping_finding(draw: st.DrawFn, text: st.SearchStrategy[str]) -> MappingFinding:
    code = draw(st.sampled_from(_MAPPING_CODES))
    # Theo hợp đồng của MappingFinding: chỉ FACT_GRAIN_DATE có dwh_column là None.
    column = None if code == "FACT_GRAIN_DATE" else draw(markers())
    return MappingFinding(code, "dwh." + draw(markers()), column, draw(text))


@st.composite
def migrations(draw: st.DrawFn, text: st.SearchStrategy[str]) -> tuple[tuple[MigrationFile, ...], ApplyResult | None]:
    numbers = sorted(draw(st.lists(st.integers(1, 999), unique=True, max_size=8)))
    files = [
        MigrationFile(n, name := f"{n:03d}_{draw(markers(6))}.sql", Path("migrations") / name, "",
                      draw(st.text(_HEX, min_size=64, max_size=64)))
        for n in numbers
    ]
    applied = None
    if draw(st.booleans()):
        applied = ApplyResult(tuple(
            AppliedFile(f.name, f.sha256, draw(st.sampled_from(("APPLIED", "FAILED", "NOT_RUN"))), draw(_PG_CODES),
                        draw(st.one_of(st.none(), text)))
            for f in files
        ))
    return tuple(draw(st.permutations(files))), applied


@dataclass(frozen=True)
class Scenario:
    run: RunResult
    pa_status: tuple[PaStatus, ...]
    questions: tuple[OpenQuestion, ...]
    secrets: ScanSecrets
    listen_expected: tuple[str, ...]
    non_loopback_ips: tuple[str, ...]


@st.composite
def scenarios(draw: st.DrawFn) -> Scenario:
    pws = tuple(draw(st.lists(_SECRETS_PW, max_size=3)))
    hosts = tuple(draw(st.lists(_SECRET_HOSTS, max_size=3)))
    secrets = ScanSecrets(passwords=list(pws), hosts=list(hosts))
    text = noise(pws, hosts)

    listen = draw(st.lists(st.one_of(_LOOPBACK.map(lambda a: (a, True)), _NON_LOOPBACK_ADDR.map(lambda a: (a, False))),
                           max_size=3))
    server_info = None
    if draw(st.booleans()):
        major, minor = draw(st.integers(9, 18)), draw(st.integers(0, 30))
        server_info = ServerInfo(
            version=f"PostgreSQL {major}.{minor} on {draw(markers())}",
            server_version=f"{major}.{minor}",
            server_version_num=major * 10000 + minor,
            listen_addresses=tuple(a for a, _ in listen),
            hba_addresses=(),
        )
    files, first_apply = draw(migrations(text))
    run = RunResult(
        run_id=draw(markers()),
        started_at=draw(markers()),
        finished_at=draw(markers()),
        checks=draw(check_list(text)),
        python_version=draw(st.one_of(st.none(), st.integers(0, 9).map(lambda k: f"3.12.{k}"))),
        server_info=server_info,
        embedded_pg_error=draw(st.one_of(st.none(), text)),
        migration_files=files,
        first_apply=first_apply,
        row_counts=draw(st.dictionaries(
            st.tuples(st.sampled_from(("dwh", "etl")), markers()).map(".".join), st.integers(0, 10**7), max_size=8)),
        mapping_ran=draw(st.booleans()),
        mapping_findings=tuple(draw(st.lists(mapping_finding(text), max_size=4))),
        hygiene=draw(_HYGIENE),
        dropped_attributes=tuple(draw(st.lists(st.builds(
            DroppedAttribute, plan_table=markers(), attribute=markers(),
            status=st.one_of(st.none(), st.sampled_from(("DROPPED", "MOVED"))),
            evidence=st.one_of(st.none(), markers())), max_size=5))),
        stop=draw(st.one_of(st.none(), st.builds(
            StopResult, stopped=st.booleans(), method=st.sampled_from(("PG_CTL", "TERMINATE", "KILL", "NOT_RUNNING")),
            elapsed_s=st.floats(0, 120, allow_nan=False, allow_infinity=False),
            error=st.one_of(st.none(), markers())))),
        delete=draw(st.one_of(st.none(), st.builds(
            DeleteResult, path=_RUN_PATH, deleted=st.booleans(), kept=st.booleans(),
            reason=st.one_of(st.none(), markers())))),
        keep_data_dir=draw(st.booleans()),
        run_dir=draw(st.one_of(st.none(), _RUN_PATH)),
    )
    pa_codes = draw(st.lists(st.sampled_from(report.EXPECTED_PA_CODES), unique=True))
    pa_status = tuple(
        PaStatus(code, draw(st.sampled_from(("CONFIRMED", "PENDING"))), draw(st.one_of(st.none(), markers())),
                 draw(st.one_of(st.none(), markers())))
        for code in pa_codes
    )
    q_numbers = draw(st.lists(st.integers(1, 20), unique=True, max_size=8))
    questions = tuple(
        OpenQuestion(f"Q-P2-{i:02d}", draw(markers()), draw(st.sampled_from(("ANSWERED", "OPEN"))),
                     draw(st.one_of(st.none(), st.just(""), st.just("  "), markers())))
        for i in q_numbers
    )
    return Scenario(
        run=run,
        pa_status=pa_status,
        questions=questions,
        secrets=secrets,
        listen_expected=tuple(a if loop else _NON_LOOPBACK for a, loop in listen) if server_info else (),
        non_loopback_ips=tuple(a for a, loop in listen if not loop and a != "*") if server_info else (),
    )


# ---------------------------------------------------------------------------
# Property 22
# ---------------------------------------------------------------------------


# Feature: dwh-phase2-star-schema, Property 22: Báo cáo và Checkpoint_Report_P2 nhất quán với kết quả
@settings(
    max_examples=200,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)
@given(sc=scenarios())
def test_p22_reports_consistent_with_run(sc: Scenario) -> None:
    run = sc.run
    masks = [*sc.secrets.passwords, *sc.secrets.hosts, ""]
    r = build_report(run)
    js = render_report_json(r, mask_values=masks)
    md = render_checkpoint(r, sc.pa_status, sc.questions, mask_values=masks)
    doc = json.loads(js)

    # Trạng thái tổng và exit code.
    merged = merged_checks(run)
    failed = [c for c in merged if c.status not in _OK]
    status = "FAILED" if failed else "PASSED"
    code = expected_exit(failed)
    for c in merged:
        assert report.exit_category(c.check_id) == expected_category(c.check_id), c.check_id
    assert report.overall_status(r) == r.status == doc["status"] == status
    assert report.exit_code(r) == r.exit_code == doc["exit_code"] == code
    assert f"({status})\n- Exit code: {code}\n" in md

    # Mọi check có trong Verification_Report kèm giá trị mong đợi và quan sát.
    assert [c["check_id"] for c in doc["checks"]] == [c.check_id for c in merged]
    assert [(c["status"], c["expected"], c["observed"]) for c in doc["checks"]] == [
        (c.status, c.expected, c.observed) for c in merged
    ]
    assert doc["failed_checks"] == [c.check_id for c in failed]

    # Mục 1 của Checkpoint_Report_P2: đúng các check không đạt, kèm tên, mong đợi, quan sát.
    rows = [ln for ln in lines_of(section(md, 1)) if ln.startswith("| `")]
    assert {ln.split("`")[1] for ln in rows} == {c.check_id for c in failed}
    for c in failed:
        tail = f" | {cell(c.expected)} | {cell(c.observed)} |"
        assert any(ln.startswith(f"| `{c.check_id}` | ") and ln.endswith(tail) for ln in rows), c.check_id

    # Verification_Report: phiên bản Embedded_PG.
    info = run.server_info
    e = doc["embedded_pg"]
    assert e["package"] == report.EMBEDDED_PG_PACKAGE
    assert e["version"] == (info.version if info else None)
    assert e["server_version"] == (info.server_version if info else None)
    assert e["server_version_num"] == (info.server_version_num if info else None)
    assert e["listen_addresses"] == list(sc.listen_expected)
    sec2 = lines_of(section(md, 2))
    assert f"| `version()` | {cell(info.version if info else None)} |" in sec2
    assert f"| `server_version` | {cell(info.server_version if info else None)} |" in sec2

    # Verification_Report và mục 3: mọi Migration_File.
    if run.first_apply is not None:
        exp_mig = [(f.name, f.sha256, f.status, f.pgcode) for f in run.first_apply.files]
    else:
        exp_mig = [(f.name, f.sha256, "NOT_RUN", None) for f in sorted(run.migration_files, key=lambda f: f.number)]
    assert [(m["name"], m["sha256"], m["status"], m["pgcode"]) for m in doc["migrations"]] == exp_mig
    sec3 = lines_of(section(md, 3))
    for name, sha, st_, pg in exp_mig:
        assert any(ln.startswith(f"| {name} | {sha} | {st_} | {cell(pg)} | ") for ln in sec3), name

    # Số dòng mỗi bảng.
    assert doc["row_counts"] == dict(run.row_counts)
    sec4 = lines_of(section(md, 4))
    for table, n in run.row_counts.items():
        assert f"| {table} | {n} |" in sec4

    # Kết quả dừng và xóa Embedded_PG.
    stop, delete = run.stop, run.delete
    assert e["stop"] == (None if stop is None else {
        "stopped": stop.stopped, "method": stop.method, "elapsed_s": round(stop.elapsed_s, 3), "error": stop.error,
    })
    deleted = bool(delete.deleted) if delete is not None else False
    assert e["delete"]["deleted"] is deleted
    assert e["delete"]["kept"] is bool(run.keep_data_dir and not deleted)
    assert e["delete"]["path"] == (delete.path if delete is not None else run.run_dir)
    if delete is not None:
        assert e["delete"]["reason"] == delete.reason
    sec8 = lines_of(section(md, 8))
    assert f"| Đã xóa data dir | {cell(deleted)} |" in sec8
    assert f"| Đã dừng | {cell(stop.stopped if stop else None)} |" in sec8

    # Mapping_Checker và hygiene.
    assert sorted(f["code"] for f in doc["mapping"]["findings"]) == sorted(f.code for f in run.mapping_findings)
    if run.hygiene is not None:
        assert doc["hygiene"]["status"] == ("PASSED" if not run.hygiene.errors else "FAILED")

    # Mục 13: mọi Dropped_Attribute kèm bằng chứng.
    sec13 = lines_of(section(md, 13))
    assert [d["attribute"] for d in doc["dropped_attributes"]] == [d.attribute for d in run.dropped_attributes]
    for d in run.dropped_attributes:
        assert f"| {d.plan_table} | {d.attribute} | {cell(d.status)} | {cell(d.evidence)} |" in sec13

    # Mục 14: PA kèm câu trả lời; PA thiếu được liệt kê.
    sec14 = section(md, 14)
    for p in sc.pa_status:
        assert f"| {p.code} | {cell(p.text)} | {p.status} | {cell(p.answer)} |" in lines_of(sec14)
    missing = [c for c in report.EXPECTED_PA_CODES if c not in {p.code for p in sc.pa_status}]
    if missing:
        assert f"Thiếu trong Source_Mapping_File: {', '.join(missing)}" in sec14
    else:
        assert "Thiếu trong Source_Mapping_File" not in sec14

    # Mục 15/16: câu đã trả lời và câu còn mở ở hai danh sách riêng.
    sec15, sec16 = section(md, 15), section(md, 16)
    for q in sc.questions:
        if q.answer is not None and q.answer.strip():
            assert f"| {q.code} | {q.text} | {q.status} | {q.answer} |" in lines_of(sec15)
            assert f"| {q.code} |" not in sec16
        else:
            assert f"| {q.code} | {q.text} | {q.status} |" in lines_of(sec16)
            assert f"| {q.code} |" not in sec15

    assert md.endswith("\n" + report.FINAL_LINE + "\n")

    # Không văn bản nào chứa giá trị ScanSecrets, URI hay địa chỉ không phải loopback.
    for text in (js, md):
        for value in (*sc.secrets.passwords, *sc.secrets.hosts, *sc.non_loopback_ips):
            assert value not in text
        assert "zq" not in text
        assert _URI_SEP not in text
    for value in (*sc.secrets.passwords, *sc.secrets.hosts):
        assert value not in repr(sc.secrets)


# Feature: dwh-phase2-star-schema, Property 22: Báo cáo và Checkpoint_Report_P2 nhất quán với kết quả
@settings(max_examples=300, deadline=None)
@given(st.lists(st.tuples(st.sampled_from(_ALL_IDS), st.sampled_from(_STATUSES)), unique_by=lambda t: t[0],
                max_size=6))
def test_p22_exit_code_priority(pairs: list[tuple[str, str]]) -> None:
    """Ít check mỗi lần để phủ đều mọi tổ hợp nhóm không đạt của thứ tự ưu tiên 6, 3, 2, 5, 4, 1."""
    checks = tuple(CheckResult(cid, status, None, None) for cid, status in pairs)  # type: ignore[arg-type]
    r = build_report(RunResult(run_id="m", started_at="m", finished_at="m", checks=checks))
    failed = [c for c in checks if c.status not in _OK]
    code = expected_exit(failed)
    assert report.exit_code(r) == code
    assert report.overall_status(r) == ("FAILED" if failed else "PASSED")
    assert json.loads(render_report_json(r))["exit_code"] == code
    assert f"- Exit code: {code}\n" in render_checkpoint(r)
