"""Unit test ``checkpoint`` (Checkpoint_Report; Req 20.2, 20.3, 20.5; task 25.3).

Model dựng lại từ ``tests/unit/test_discovery_doc.py``. Tên bảng/cột, host và số liệu là dữ liệu
bịa, không lấy từ DB. Test không kết nối database và không chạy git.
"""

from __future__ import annotations

import pytest

from dwh_discovery.artifact_writer import (
    CONFIRMED_MEANINGS_RELPATH,
    DOC_NAMES,
    DOCS_ONLY_COMMAND,
    ArtifactWriter,
)
from dwh_discovery.checkpoint import (
    CHECKPOINT_RELPATH,
    GIT_NOTE,
    STOP_NOTE,
    TEMPLATE_RELPATH,
    CheckpointNotAllowed,
    doc_paths,
    render,
    should_generate,
    write_and_print,
)
from dwh_discovery.docgen.project_plan_doc import _open_questions
from dwh_discovery.models import (
    DiscoveryModel,
    NeedsConfirmationItem,
    PublicationFinding,
    PublicationResult,
    RegenerationResult,
    SampleValue,
    SecretFinding,
    SecretScanResult,
)
from dwh_discovery.risks import RISK_CODES
from tests.unit.test_discovery_doc import HOST
from tests.unit.test_discovery_doc import _model as _discovery_model

SAMPLE_SECRET_VALUE = "zz-sample-value-must-not-leak"


def _model() -> DiscoveryModel:
    m = _discovery_model()
    m.needs_confirmation = [
        NeedsConfirmationItem(
            table="orders", column="zz_flag", data_type="character varying", null_ratio=0.1,
            distinct_count=3, method="FULL",
            samples=[SampleValue(kind="CODE_VALUE", value=SAMPLE_SECRET_VALUE, table="orders",
                                 column="zz_flag")],
            hint=None,
        ),
        NeedsConfirmationItem(
            table="accounts", column="zz_kind", data_type="smallint", null_ratio=0.0,
            distinct_count=2, method="SAMPLED", samples=[], hint=None,
        ),
    ]
    return m


def _secret(passed: bool = True) -> SecretScanResult:
    findings = [] if passed else [SecretFinding(file="README.md", line=7, kind="PASSWORD_VALUE")]
    return SecretScanResult(passed=passed, findings=findings, skipped_files=["zz.bin"])


def _publication(passed: bool = True) -> PublicationResult:
    findings = [] if passed else [
        PublicationFinding(file="docs/SOURCE_SCHEMA.md", line=None, kind="NOT_IGNORED",
                           severity="ERROR"),
    ]
    return PublicationResult(passed=passed, findings=findings, committable_scanned=12,
                             local_only_confirmed=6, gitignore_added=[])


def _sec(text: str, n: int) -> str:
    """Nội dung mục ``## n.`` (tới mục cấp 2 tiếp theo)."""
    return text.split(f"\n## {n}.")[1].split("\n## ")[0]


# ---------------------------------------------------------------------------
# render: nội dung Req 20.2
# ---------------------------------------------------------------------------


def test_render_is_deterministic_and_has_all_sections():
    text = render(_model(), _secret(), _publication())
    assert text == render(_model(), _secret(), _publication())
    assert text.startswith("# Checkpoint_Report")
    assert "Kết luận Phase 1: **đạt**" in text
    for n in range(1, 11):
        assert f"\n## {n}." in text
    assert text.endswith("\n") and not text.endswith("\n\n\n")


def test_connection_tables_and_row_count_methods():
    text = render(_model(), _secret(), _publication())
    conn = _sec(text, 1)
    assert "| Trạng thái kết nối CCP_DB | OK |" in conn
    assert "| is_superuser | on |" in conn
    assert "| TABLE_COUNT | DIFF | 5 | 7 |" in conn
    tables = _sec(text, 2)
    assert "| Số bảng trong schema (relkind r, p) | 5 |" in tables
    assert "| Core_Tables đã khảo sát | 3/8 |" in tables
    assert "| orders | 10 | EXACT | SMALL |" in tables
    # Core_Table chưa có trong model vẫn có dòng, không có số đếm.
    assert "| members | — | chưa khảo sát | — |" in tables


def test_pk_baseline_candidate_key_risks_and_watermarks():
    text = render(_model(), _secret(), _publication())
    keys = _sec(text, 3)
    assert "| accounts | (acctno) | (acctno, zz) | DIFF |" in keys
    assert "| ordershist | không có PK | không có PK | MATCH |" in keys
    assert ("| ordershist | (orderid, txdate) | 10 dòng, 10 tổ hợp phân biệt, 0 dòng null "
            "| INFERRED |") in keys
    assert "1 cột ứng viên bị loại" in keys and "zz_extra_no" in keys
    risks = _sec(text, 4)
    for code in RISK_CODES:
        assert f"| {code} |" in risks
    assert "| MISSING_PK | 1 |" in risks and "| NO_WATERMARK | 0 |" in risks
    assert "Tổng: 2 rủi ro." in risks
    assert "| orders | INCREMENTAL | txdate | — | r1 |" in risks
    assert "| accounts | FULL_LOAD | — | — | r2 |" in risks


def test_open_questions_decisions_checks_and_doc_paths():
    m = _model()
    text = render(m, _secret(), _publication())
    questions = _sec(text, 5)
    n_q = len(_open_questions(m))
    assert n_q > 0
    assert f"| Q-{n_q:02d} |" in questions and f"| Q-{n_q + 1:02d} |" not in questions
    assert "docs/PROJECT_PLAN.md" in questions
    decisions = _sec(text, 6)
    for code in ("CD-1", "CD-2", "CD-3", "CD-4", "CD-5"):
        assert f"| {code} |" in decisions
    checks = _sec(text, 9)
    assert "| Quét Secret | đạt |" in checks
    assert "| Publication_Check | đạt |" in checks
    assert "| Committable_File đã quét | 12 |" in checks
    assert "| Local_Only_Artifact xác nhận bị ignore | 6 |" in checks
    paths = _sec(text, 10)
    assert doc_paths() == [f"docs/{name}" for name in DOC_NAMES] and len(DOC_NAMES) == 4
    for p in doc_paths():
        assert f"- `{p}`" in paths
    assert CHECKPOINT_RELPATH in paths


# ---------------------------------------------------------------------------
# render: Needs_Confirmation_Column (Req 20.3), ghi chú git và điểm dừng (Req 20.4, 20.5)
# ---------------------------------------------------------------------------


def test_needs_confirmation_list_sorted_with_template_instructions():
    text = render(_model(), _secret(), _publication())
    nc = _sec(text, 7)
    assert "Có 2 cột cần Data_Engineer giải nghĩa" in nc
    # Sắp theo (bảng, cột): accounts trước orders.
    assert "| 1 | accounts | zz_kind | smallint |" in nc
    assert "| 2 | orders | zz_flag | character varying |" in nc
    assert f"`{TEMPLATE_RELPATH}`" in nc and f"`{CONFIRMED_MEANINGS_RELPATH}`" in nc
    assert "`meaning`" in nc and "`is_pii`" in nc
    assert f"```powershell\n{DOCS_ONLY_COMMAND}\n```" in nc
    # Giá trị mẫu của cột không được đưa vào report.
    assert SAMPLE_SECRET_VALUE not in text


def test_needs_confirmation_empty_still_has_instructions():
    m = _model()
    m.needs_confirmation = []
    nc = _sec(render(m, _secret(), _publication()), 7)
    assert "Không có cột nào cần Data_Engineer giải nghĩa." in nc
    assert DOCS_ONLY_COMMAND in nc


def test_git_note_and_stop_note():
    paths = _sec(render(_model(), _secret(), _publication()), 10)
    assert f"{GIT_NOTE}." in paths
    assert f"**{STOP_NOTE}.**" in paths
    assert "không chạy git add/commit/push" in GIT_NOTE


def test_regeneration_section_when_present():
    m = _model()
    assert "không sinh lại" in _sec(render(m, _secret(), _publication()), 8)
    m.regeneration = RegenerationResult(applied=["orders.zz_flag"], skipped_empty=[],
                                        unknown_refs=["zz_none.zz"], pii_added=[],
                                        pii_unset_ignored=[], warnings=[])
    regen = _sec(render(m, _secret(), _publication()), 8)
    assert "| Cột đã áp dụng diễn giải (applied) | 1: orders.zz_flag |" in regen
    assert "| Tham chiếu không có trong kết quả khám phá (unknown_refs) | 1: zz_none.zz |" in regen
    assert "| Cột để trống meaning (skipped_empty) | 0 |" in regen


def test_report_has_no_credentials_or_host():
    text = render(_model(), _secret(), _publication())
    lower = text.lower()
    assert "password" not in lower
    assert "ccp_db_user" not in lower and "ccp_db_host" not in lower
    assert HOST not in text
    assert "postgresql://" not in lower and "postgres://" not in lower


# ---------------------------------------------------------------------------
# should_generate / write_and_print
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("secret_ok", "pub_ok", "expected"),
    [(True, True, True), (False, True, False), (True, False, False), (False, False, False)],
)
def test_should_generate_requires_both_checks(secret_ok, pub_ok, expected):
    assert should_generate(_secret(secret_ok), _publication(pub_ok)) is expected


def test_write_and_print_writes_report_and_prints(tmp_path):
    writer = ArtifactWriter(tmp_path)
    printed: list[str] = []
    m = _model()
    path = write_and_print(m, _secret(), _publication(), writer, out=printed.append)
    # Writer mặc định là dev: report có dòng "Môi trường: DEV" (dwh-env-config Req 9.4).
    expected = render(m, _secret(), _publication(), env_label="DEV")
    assert "Môi trường: DEV" in expected
    assert path == tmp_path.resolve().joinpath(*CHECKPOINT_RELPATH.split("/"))
    assert path.read_text(encoding="utf-8") == expected
    assert printed == [expected]


@pytest.mark.parametrize(("secret_ok", "pub_ok"), [(False, True), (True, False), (False, False)])
def test_write_and_print_refuses_when_a_check_fails(tmp_path, secret_ok, pub_ok):
    writer = ArtifactWriter(tmp_path)
    printed: list[str] = []
    with pytest.raises(CheckpointNotAllowed) as exc:
        write_and_print(_model(), _secret(secret_ok), _publication(pub_ok), writer,
                        out=printed.append)
    assert printed == []
    assert list(tmp_path.iterdir()) == []
    msg = str(exc.value)
    assert ("quét Secret" in msg) is (not secret_ok)
    assert ("Publication_Check" in msg) is (not pub_ok)
    assert "password" not in msg.lower()
