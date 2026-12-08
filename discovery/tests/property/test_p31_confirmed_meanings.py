"""Property test cho Confirmed_Meanings_File và sinh lại tài liệu xác định (design component 17, 26).

Mỗi ví dụ chạy CLI thật ``main([... "--docs-only", "--meanings", ...])`` trên repo tạm, với
``FailingConnectFactory`` (raise nếu bị gọi) và ``FakeGitRunner`` (git giả, ``check-ignore`` xác
nhận mọi đường dẫn bị ignore). Không DB, không git thật.

Snapshot nền được dựng một lần bằng ``pipeline.run_discover`` với ``FakeSession`` của
``tests/unit/test_pipeline.py`` (Core_Tables ``orders``, ``commodity``), rồi sao chép vào repo tạm
của từng lần chạy.

Kiểm tra (Property 31):

(a) ``parse(render(cm)) == cm``; file ghi khóa khác hoa/thường vẫn parse ra đúng ``cm``;
(b) mỗi khóa hợp lệ có ``meaning`` không rỗng: nguồn ``Data_Engineer xác nhận`` với đúng nội dung
    trong ``DATA_DICTIONARY.md``, không còn nhãn ``CẦN XÁC NHẬN``;
(c) ``unknown_refs`` đúng bằng tập khóa không có trong snapshot; ``applied``/``skipped_empty``/
    ``unknown_refs`` phân hoạch tập khóa;
(d) cột không có trong file giữ nguyên ô ý nghĩa và nguồn diễn giải như lần sinh lại không có file;
(e) hai lần sinh lại độc lập (hai repo tạm, cùng snapshot, cùng file) cho 4 Discovery_Docs giống
    hệt nhau từng byte, và ``connect_factory`` không bao giờ được gọi.

``is_pii`` luôn ``false``: nhánh PII thuộc Property 33. Giữ cờ PII cố định để (d) so sánh được với
lần chạy nền (cột thành PII làm đổi business map/gợi ý của cột khác, ngoài phạm vi property này).

``max_examples=30``: mỗi ví dụ chạy CLI hai lần, mỗi lần ghi khoảng 15 file, quét Secret và
Publication_Check trên repo tạm; 30 ví dụ giữ thời gian chạy vài chục giây mà vẫn phủ các tổ hợp
khóa hợp lệ/không tồn tại, hoa/thường và ``meaning`` rỗng/khoảng trắng/có nội dung.

Bảng chữ của ``meaning``/``confirmed_by`` không có ``=``, ``:``, ``.``, ``|`` hay chữ số để giá trị
sinh ra không bị quét Secret/Private IP nhận nhầm và không cần unescape Markdown đặc biệt.
Password giả được ghép lúc chạy.
"""

# Feature: dwh-phase1-database-discovery, Property 31: Áp dụng Confirmed_Meanings_File và sinh lại xác định

from __future__ import annotations

import json
import subprocess
import tempfile
from functools import lru_cache
from pathlib import Path
from typing import Any

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from dwh_discovery import pipeline
from dwh_discovery.__main__ import main
from dwh_discovery.artifact_writer import DOC_NAMES, ArtifactWriter
from dwh_discovery.confirmed_meanings import FORMAT_VERSION, parse, render
from dwh_discovery.docgen.markdown import md_unescape
from dwh_discovery.git_guard import GitRunner
from dwh_discovery.meanings import NEEDS_CONFIRMATION_LABEL, SOURCE_LABELS
from dwh_discovery.models import ConfirmedMeaningEntry, ConfirmedMeanings

from tests.conftest import FailingConnectFactory, FakeGitRunner
from tests.unit.test_pipeline import _cfg, _git_runner, _InfoSession

SCHEMA = "fcom"
PASSWORD = "pw-" + "p31-" + "k7r"  # ghép lúc chạy
SNAPSHOT_REL = ("discovery", "output", "ccp_snapshot.json")
RUN_META_REL = ("discovery", "output", "run_meta.json")
MEANINGS_REL = ("discovery", "output", "confirmed_meanings.json")
REGEN_REL = ("discovery", "output", "regeneration_result.json")
DE_LABEL = SOURCE_LABELS["DATA_ENGINEER"]

WORD_ALPHABET = "abcdeghiklmnoqrstuvxyđơưạáàảãâầấêềếôồốăắ"
NAME_ALPHABET = "abcxyz_"


# ---------------------------------------------------------------------------
# Repo tạm, git giả, chạy CLI
# ---------------------------------------------------------------------------


class _EchoIgnoreGit(FakeGitRunner):
    """``FakeGitRunner`` có ``check-ignore`` trả lại stdin (mọi Local_Only_Artifact bị ignore)."""

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        result = super().__call__(argv, **kwargs)
        if "check-ignore" in argv:
            return subprocess.CompletedProcess(list(argv), 0, kwargs.get("input") or b"", b"")
        return result


def _env_text() -> str:
    return "\n".join([
        "CCP_DB_HOST=db.example.invalid",
        "CCP_DB_PORT=5432",
        "CCP_DB_NAME=ccp",
        "CCP_DB_USER=u",
        f"CCP_DB_PASSWORD={PASSWORD}",
        f"SOURCE_SCHEMA={SCHEMA}",
        "ENV_LABEL=DEV",  # Env_Guard: dev chỉ chấp nhận ENV_LABEL vắng hoặc DEV
        "",
    ])


ENV_MAP_FILE = Path(__file__).resolve().parents[3] / "config" / "environments.json"


def _prepare_root(root: Path, snapshot_text: str, run_meta_text: str) -> None:
    # Env_Guard: nhánh feature/* ánh xạ dev (Legacy_Layout), map bản sao của repo thật.
    (root / ".git").mkdir(parents=True, exist_ok=True)
    (root / ".git" / "HEAD").write_text("ref: refs/heads/feature/test\n", encoding="utf-8")
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "config" / "environments.json").write_bytes(ENV_MAP_FILE.read_bytes())
    (root / "docs").mkdir(parents=True, exist_ok=True)
    (root / "docs" / ".gitkeep").write_text("", encoding="utf-8")
    out_dir = root.joinpath(*SNAPSHOT_REL).parent
    out_dir.mkdir(parents=True, exist_ok=True)
    root.joinpath(*SNAPSHOT_REL).write_text(snapshot_text, encoding="utf-8")
    root.joinpath(*RUN_META_REL).write_text(run_meta_text, encoding="utf-8")
    (root / ".env").write_text(_env_text(), encoding="utf-8")


def _run_docs_only(root: Path, meanings_text: str | None) -> tuple[int, dict[str, bytes], dict, int, list[str]]:
    """Chạy ``main --docs-only``; trả (exit, docs, regeneration_result, số lần gọi connect, out)."""
    meanings = root.joinpath(*MEANINGS_REL)
    if meanings_text is not None:
        meanings.write_text(meanings_text, encoding="utf-8")
    factory = FailingConnectFactory()
    lines: list[str] = []
    code = main(
        ["--env", str(root / ".env"), "--docs-only", "--meanings", str(meanings)],
        root=root,
        connect_factory=factory,
        git_runner=GitRunner(root, runner=_EchoIgnoreGit()),
        environ={},
        out=lines.append,
    )
    docs = {n: (root / "docs" / n).read_bytes() for n in DOC_NAMES if (root / "docs" / n).is_file()}
    regen_path = root.joinpath(*REGEN_REL)
    regen = json.loads(regen_path.read_text(encoding="utf-8")) if regen_path.is_file() else {}
    return code, docs, regen, factory.calls, lines


# ---------------------------------------------------------------------------
# Đọc DATA_DICTIONARY.md
# ---------------------------------------------------------------------------


def _between(text: str, start: str, end: str | None) -> str:
    i = text.index(start) + len(start)
    if end is None:
        return text[i:]
    j = text.find(end, i)
    return text[i:] if j < 0 else text[i:j]


def _first_table_rows(region: str) -> list[list[str]]:
    """Ô đã unescape của các dòng dữ liệu thuộc bảng Markdown liền khối đầu tiên trong ``region``."""
    block: list[str] = []
    for ln in region.splitlines():
        if ln.startswith("|"):
            block.append(ln)
        elif block:
            break
    return [[md_unescape(c[1:-1]) for c in ln.split("|")[1:-1]] for ln in block[2:]]


def _dictionary_cells(dict_md: str, tables: list[str]) -> dict[tuple[str, str], tuple[str, str]]:
    """``(bảng, cột) -> (ô ý nghĩa, ô nguồn diễn giải)`` trong mục từ điển cột."""
    section = _between(dict_md, "## 2. Từ điển cột theo bảng", "## 3. ")
    cells: dict[tuple[str, str], tuple[str, str]] = {}
    for table in tables:
        for row in _first_table_rows(_between(section, f"### {table}\n", "\n### ")):
            cells[(table, row[1])] = (row[3], row[4])
    return cells


# ---------------------------------------------------------------------------
# Snapshot nền (dựng một lần)
# ---------------------------------------------------------------------------


@lru_cache(maxsize=1)
def _base() -> tuple[str, str, tuple[tuple[str, str], ...], dict[tuple[str, str], tuple[str, str]]]:
    """(snapshot, run_meta, cột của Core_Tables, ô từ điển khi sinh lại không có file)."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "docs").mkdir()
        (root / "docs" / ".gitkeep").write_text("", encoding="utf-8")
        code = pipeline.run_discover(
            _cfg(), ArtifactWriter(root), lambda target, *, secrets: _InfoSession(),
            GitRunner(root, runner=_git_runner), out=lambda s: None,
        )
        assert code == pipeline.EXIT_OK
        snapshot_text = root.joinpath(*SNAPSHOT_REL).read_text(encoding="utf-8")
        run_meta_text = root.joinpath(*RUN_META_REL).read_text(encoding="utf-8")

    data = json.loads(snapshot_text)
    columns = tuple(sorted(
        (t["name"], c["name"]) for t in data["core_tables"].values() for c in t["columns"]
    ))
    tables = sorted({t for t, _ in columns})

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        _prepare_root(root, snapshot_text, run_meta_text)
        code, docs, _, calls, lines = _run_docs_only(root, None)
        assert code == pipeline.EXIT_OK, lines
        assert calls == 0
        baseline = _dictionary_cells(docs["DATA_DICTIONARY.md"].decode("utf-8"), tables)
    assert set(baseline) == set(columns)
    return snapshot_text, run_meta_text, columns, baseline


# ---------------------------------------------------------------------------
# Generators
# ---------------------------------------------------------------------------

words = st.text(alphabet=WORD_ALPHABET, min_size=1, max_size=6)
meaning_texts = st.lists(words, min_size=1, max_size=4).map(" ".join)
meanings = st.one_of(st.just(""), st.text(alphabet=" \t", min_size=1, max_size=3), meaning_texts)
person = st.lists(st.text(alphabet="abcdeghkmnt", min_size=1, max_size=5), min_size=1, max_size=2).map(" ".join)
iso_dates = st.dates().filter(lambda d: d.year >= 1000).map(lambda d: d.isoformat())
names = st.text(alphabet=NAME_ALPHABET, min_size=1, max_size=6)


@st.composite
def case_variant(draw, text: str) -> str:
    flips = draw(st.lists(st.booleans(), min_size=len(text), max_size=len(text)))
    return "".join(ch.upper() if f else ch for ch, f in zip(text, flips))


@st.composite
def scenarios(draw):
    """(cm với khóa lower-case, văn bản file với khóa khác hoa/thường, tập khóa không tồn tại)."""
    _, _, columns, _ = _base()
    known = {f"{t}.{c}" for t, c in columns}
    tables = sorted({t for t, _ in columns})

    keys: set[str] = set(draw(st.lists(st.sampled_from(sorted(known)), unique=True, max_size=len(known))))
    unknown: set[str] = set()
    for _ in range(draw(st.integers(0, 3))):
        kind = draw(st.integers(0, 1))
        if kind == 0:  # bảng có thật, cột không tồn tại
            key = f"{draw(st.sampled_from(tables))}.zz{draw(names)}"
        else:  # bảng không tồn tại
            key = f"zznotbl{draw(names)}.{draw(names)}"
        if key not in known:
            unknown.add(key)
    keys |= unknown

    file_by, file_at = draw(person), draw(iso_dates)
    columns_cm: dict[str, ConfirmedMeaningEntry] = {}
    for key in sorted(keys):
        columns_cm[key] = ConfirmedMeaningEntry(
            meaning=draw(meanings),
            is_pii=False,
            note=draw(st.one_of(st.none(), words)),
            confirmed_by=draw(st.one_of(st.just(file_by), person)),
            confirmed_at=draw(st.one_of(st.just(file_at), iso_dates)),
        )
    cm = ConfirmedMeanings(version=FORMAT_VERSION, confirmed_by=file_by, confirmed_at=file_at,
                           columns=columns_cm)

    doc = json.loads(render(cm))
    doc["columns"] = {draw(case_variant(k)): v for k, v in doc["columns"].items()}
    file_text = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
    return cm, file_text, unknown


# ---------------------------------------------------------------------------
# Property 31
# ---------------------------------------------------------------------------


@settings(max_examples=30, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(scenario=scenarios())
def test_p31_confirmed_meanings_apply_and_deterministic_regeneration(scenario):
    """**Validates: Requirements 17.6, 17.7, 17.8**"""
    cm, file_text, unknown = scenario
    snapshot_text, run_meta_text, columns, baseline = _base()
    tables = sorted({t for t, _ in columns})

    # (a) Round trip và so khớp khóa không phân biệt hoa/thường.
    assert parse(render(cm)) == cm
    assert parse(file_text) == cm

    results = []
    for _ in range(2):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _prepare_root(root, snapshot_text, run_meta_text)
            results.append(_run_docs_only(root, file_text))

    (code1, docs1, regen1, calls1, lines1), (code2, docs2, regen2, calls2, lines2) = results
    assert code1 == pipeline.EXIT_OK, lines1
    assert code2 == pipeline.EXIT_OK, lines2
    # Req 17.6: sinh lại không tạo kết nối DB.
    assert calls1 == 0 and calls2 == 0

    # (e) Sinh lại xác định: cùng snapshot + cùng file -> 4 Discovery_Docs giống hệt từng byte.
    assert set(docs1) == set(DOC_NAMES)
    assert docs1 == docs2
    assert regen1 == regen2

    # (c) Phân hoạch khóa; unknown_refs đúng bằng tập khóa không có trong snapshot (Req 17.8).
    all_keys = set(cm.columns)
    applied, skipped, unknown_refs = (set(regen1[k]) for k in ("applied", "skipped_empty", "unknown_refs"))
    assert len(regen1["applied"]) == len(applied)
    assert len(regen1["skipped_empty"]) == len(skipped)
    assert len(regen1["unknown_refs"]) == len(unknown_refs)
    assert applied | skipped | unknown_refs == all_keys
    assert not (applied & skipped) and not (applied & unknown_refs) and not (skipped & unknown_refs)
    assert unknown_refs == unknown
    assert applied == {k for k in all_keys - unknown if cm.columns[k].meaning.strip()}
    assert regen1["pii_added"] == [] and regen1["pii_unset_ignored"] == []

    # (b), (d) Nội dung DATA_DICTIONARY.md (Req 17.7).
    cells = _dictionary_cells(docs1["DATA_DICTIONARY.md"].decode("utf-8"), tables)
    assert set(cells) == set(columns)
    for (table, column), (meaning_cell, source_cell) in cells.items():
        key = f"{table}.{column}".lower()
        if key in applied:
            entry = cm.columns[key]
            assert meaning_cell == entry.meaning, (key, meaning_cell)
            assert source_cell.startswith(DE_LABEL), (key, source_cell)
            assert entry.confirmed_by in source_cell and entry.confirmed_at in source_cell
            assert NEEDS_CONFIRMATION_LABEL not in meaning_cell
        else:
            # Cột không có trong file hoặc meaning rỗng: giữ nguyên diễn giải ban đầu.
            assert (meaning_cell, source_cell) == baseline[(table, column)], (key, meaning_cell)
