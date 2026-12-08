"""CLI của Analytics_Tool: ``python -B -m dwh_analytics <lệnh>`` (design "Lệnh chạy", mục 12).

Lệnh:

- ``lint``: ``migrations.lint`` (Phase 2) và ``lint_views`` trên View_Migration, ``check_manifest`` trên
  View_Manifest, ``check_templates`` trên mẫu Power BI. Không kết nối database, không ghi file.
- ``mart-apply``: áp dụng Migration_Set (gồm ``007``) lên Persistent_DWH, kiểm Schema_Manifest,
  View_Manifest và số dòng không đổi; ghi ``analytics/local/mart_apply.json``.
- ``reconcile``: phiên read-only, so mọi Analytics_View với KPI_Reference; ghi KPI_Results_File và
  Reconciliation_File.
- ``mockup``: Dashboard_Mockup từ KPI_Results_File (không kết nối database).
- ``dashboard [--open]``: Dashboard_HTML tương tác ``analytics/local/dashboard/index.html`` từ
  KPI_Results_File, Reconciliation_File, Source_Reconciliation_File (tùy chọn) và nhãn Mua/Bán; không
  kết nối database. ``--open`` mở file bằng ứng dụng mặc định sau khi ghi (chỉ lệnh này; ``run`` không mở).
- ``guide``: Local_Power_BI_Guide ``docs/POWER_BI_GUIDE.md`` (endpoint đọc qua phiên read-only).
- ``hygiene [--no-append]``: append ``.gitignore``/``README.md`` còn thiếu rồi quét vệ sinh công bố.
- ``report``: Checkpoint_Report_P4 từ các file local (hygiene quét lại, không append).
- ``run``: lint → mart-apply → reconcile → mockup → dashboard → guide → hygiene → report. Dừng ở bước lỗi, trừ
  đối soát ``MISMATCHED`` và hygiene có finding: các bước sau vẫn chạy để có báo cáo.

Env_Guard (dwh-env-config Req 7.1–7.3) chạy trước mọi lệnh, trước khi đọc đầu vào, kết nối hay ghi
file: từ chối → một dòng ``ENV_REFUSED <mã> ...`` và mã thoát 3, không ghi file nào (kể cả ``run.log``);
đạt → dòng đầu tiên là ``ENVIRONMENT <Env_Label> (branch <Current_Branch>)``. Env_Label được đưa vào
Dashboard_Data (khóa ``environment``), Dashboard_Mockup và Checkpoint_Report_P4.

``refuse_external`` chạy trước mọi lệnh kết nối (Req 1.3). Persistent_DWH không bị dừng sau lệnh
(cùng quy ước Phase 3; chỉ ``dwh-stop`` của Phase 3 dừng server).

Mã thoát: 0 thành công; 1 lỗi không mong đợi; 2 lint finding; 3 bị từ chối (``Refused``, thiếu file
đầu vào, Git guard); 4 ``mart-apply`` thất bại; 5 đối soát ``MISMATCHED``; 6 Persistent_DWH không
khởi chạy được; 7 hygiene có finding.

Mọi dòng in ra console và ``analytics/local/run.log`` đi qua ``local_dwh.safe_message`` (``mask``
của Phase 1, che URI, IP literal, tên host loopback và cổng). ``run.log`` được ghi đè mỗi lệnh (trừ
``lint`` chỉ in console). Không in giá trị nào của Env_File.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import dashboard as dashboard_mod
from . import hygiene_p4, local_dwh, mockup
from . import reconcile as reconcile_mod
from .dashboard_data import build_dashboard_data
from .dashboard_html import load_assets, render_dashboard
from .guide import render_local_guide, summarize_kpis
from .local_dwh import DwhStartFailed, LocalDwhDeps, Refused, mart_apply_to_dict, read_env, refuse_external, safe_message
from .models import HygieneResult
from .paths import (
    ASSETS_DIR,
    CHECKPOINT_P4_PATH,
    CONFIRMED_MEANINGS_PATH,
    DASHBOARD_DIR,
    ENV_PATH,
    ENV_RESOLUTION,
    KPI_RESULTS_PATH,
    LOCAL_GUIDE_PATH,
    MANIFEST_PATH,
    MART_APPLY_PATH,
    MIGRATIONS_DIR,
    MOCKUP_DIR,
    OPS_SOURCE_RECON_PATH,
    POWERBI_DIR,
    RECONCILIATION_PATH,
    REPO_ROOT,
    RUN_LOG_PATH,
    SNAPSHOT_PATH,
    SOURCE_MAPPING_PATH,
    VIEW_MANIFEST_PATH,
    VIEW_MIGRATION_NAME,
    environment,
)
from .report_p4 import (
    DROPPED_KPIS,
    EXIT_DWH_UNAVAILABLE,
    EXIT_HYGIENE,
    EXIT_LINT,
    EXIT_MART_APPLY,
    EXIT_MISMATCHED,
    EXIT_OK,
    EXIT_OTHER,
    EXIT_REFUSED,
    PHASE4_COMMITTABLE,
    build_checkpoint_p4,
    exit_code,
    report_summary,
)
from .reuse import reused as _default_reused
from .template_check import DEFAULT_DAX_FILE, DEFAULT_M_FILE, check_templates
from .view_lint import dwh_tables_from_manifest, lint_views
from .view_manifest import ViewManifest, check_manifest, load_view_manifest

__all__ = [
    "COMMANDS",
    "Deps",
    "MissingInput",
    "RUN_STEPS",
    "build_parser",
    "default_deps",
    "main",
]

#: Thứ tự các bước của lệnh ``run``.
RUN_STEPS: tuple[str, ...] = (
    "lint",
    "mart-apply",
    "reconcile",
    "mockup",
    "dashboard",
    "guide",
    "hygiene",
    "report",
)
COMMANDS: tuple[str, ...] = RUN_STEPS + ("run",)

Out = Callable[[str], object]


class MissingInput(Exception):
    """Thiếu file đầu vào của một lệnh (mã thoát 3). ``detail`` chỉ có đường dẫn tương đối và lệnh cần chạy."""

    def __init__(self, detail: str) -> None:
        self.detail = detail
        super().__init__(detail)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Phụ thuộc (thay được trong test)
# ---------------------------------------------------------------------------


@dataclass
class Deps:
    """Đường dẫn và phụ thuộc I/O của CLI. Mặc định: Git_Repo thật, Persistent_DWH thật.

    Test thay đường dẫn ghi (về ``tmp_path``), ``local`` (``LocalDwhDeps`` với FakeTarget), các hàm
    bước (``open_target``, ``mart_apply``, ``open_read_only``, ``endpoint``, ``reconcile``,
    ``run_hygiene``...) và ``write_text``.
    """

    repo_root: Path = REPO_ROOT
    view_manifest_path: Path = VIEW_MANIFEST_PATH
    manifest_path: Path = MANIFEST_PATH
    migrations_dir: Path = MIGRATIONS_DIR
    view_migration_name: str = VIEW_MIGRATION_NAME
    powerbi_dir: Path = POWERBI_DIR
    kpi_results_path: Path = KPI_RESULTS_PATH
    reconciliation_path: Path = RECONCILIATION_PATH
    mart_apply_path: Path = MART_APPLY_PATH
    checkpoint_path: Path = CHECKPOINT_P4_PATH
    run_log_path: Path | None = RUN_LOG_PATH
    mockup_dir: Path = MOCKUP_DIR
    local_guide_path: Path = LOCAL_GUIDE_PATH
    snapshot_path: Path = SNAPSHOT_PATH
    confirmed_meanings_path: Path = CONFIRMED_MEANINGS_PATH
    source_mapping_path: Path = SOURCE_MAPPING_PATH
    env_path: Path = ENV_PATH
    environ: Mapping[str, str] | None = None
    local: LocalDwhDeps | None = None
    open_target: Callable[[LocalDwhDeps], Any] = local_dwh.open_target
    mart_apply: Callable[[Any, LocalDwhDeps], Any] = local_dwh.mart_apply
    open_read_only: Callable[..., Any] = local_dwh.open_read_only
    endpoint: Callable[[Any], Any] = local_dwh.endpoint
    reconcile: Callable[..., Any] = reconcile_mod.reconcile
    run_hygiene: Callable[..., HygieneResult] = hygiene_p4.run_hygiene
    load_snapshot: Callable[[Path], Any] = hygiene_p4.load_snapshot
    side_labels: Callable[[Any, Any, Any], tuple[str, str]] = mockup.side_labels
    write_mockup: Callable[[str, Path], Path] = mockup.write_mockup
    dashboard_dir: Path = DASHBOARD_DIR
    source_recon_path: Path = OPS_SOURCE_RECON_PATH
    assets_dir: Path = ASSETS_DIR
    write_dashboard: Callable[[str, Path], Path] = dashboard_mod.write_dashboard
    open_file: Callable[[Path], bool] = dashboard_mod.default_open
    git_runner: Any = None
    reused: Callable[[], Any] = _default_reused
    write_text: Callable[[Path, str], None] = reconcile_mod.write_text_file
    now: Callable[[], datetime] = _utc_now
    committable: Sequence[str] = field(default_factory=lambda: PHASE4_COMMITTABLE)
    # Env_Resolution và Env_Guard (dwh-env-config Req 7.1–7.3); test thay bằng bản giả.
    env_resolution: Any = ENV_RESOLUTION
    env_guard: Callable[[Any, Sequence[Path], Sequence[Path]], Any] = environment.run_guard


def default_deps() -> Deps:
    return Deps()


# ---------------------------------------------------------------------------
# Phiên chạy một lệnh
# ---------------------------------------------------------------------------


class _Session:
    """Trạng thái của một lệnh CLI: output đã che, ``run.log``, target và kết quả các bước."""

    def __init__(self, deps: Deps, out: Out) -> None:
        self.deps = deps
        self._out = out
        self.log_lines: list[str] = []
        self.written: dict[str, str] = {}
        self.target: Any = None
        self._vm: ViewManifest | None = None
        self.mart_doc: Mapping[str, Any] | None = None
        self.recon_doc: Mapping[str, Any] | None = None
        self.kpi_doc: Mapping[str, Any] | None = None
        self.hygiene: HygieneResult | None = None
        self.hygiene_ran = False
        self.local = self._local_deps()

    # --- output / log ---

    def _secrets(self) -> tuple[str, ...]:
        local = getattr(self, "local", None)
        return tuple(local.secrets) if local is not None else ()

    def log(self, text: Any) -> None:
        stamp = self.deps.now().isoformat(timespec="seconds")
        self.log_lines.append(f"{stamp} {safe_message(text, self._secrets())}")

    def say(self, text: Any) -> None:
        msg = safe_message(text, self._secrets())
        self._out(msg)
        stamp = self.deps.now().isoformat(timespec="seconds")
        self.log_lines.append(f"{stamp} {msg}")

    def flush_log(self) -> None:
        path = self.deps.run_log_path
        if path is None:
            return
        try:
            self.deps.write_text(Path(path), "\n".join(self.log_lines) + "\n")
        except OSError as exc:
            self._out(f"Không ghi được run.log ({type(exc).__name__})")

    # --- phụ thuộc ---

    def _write_capture(self, path: Path, text: str) -> None:
        self.written[str(Path(path))] = text
        self.deps.write_text(Path(path), text)

    def _local_deps(self) -> LocalDwhDeps:
        d = self.deps
        base = d.local
        if base is None:
            env_path, environ = d.env_path, d.environ
            base = LocalDwhDeps(load_env=lambda: read_env(env_path, environ))
        vm_path = d.view_manifest_path
        return dataclasses.replace(
            base,
            migrations_dir=d.migrations_dir,
            manifest_path=d.manifest_path,
            mart_apply_path=d.mart_apply_path,
            load_view_manifest=lambda: load_view_manifest(vm_path),
            write_text=self._write_capture,
            log=lambda msg: self.log(msg),
            now=d.now,
        )

    @property
    def env_name(self) -> str | None:
        """Active_Environment (``dev``/``stg``/``uat``); ``None`` khi Env_Resolution lỗi."""
        res = self.deps.env_resolution
        return getattr(res, "environment", None) if getattr(res, "error", None) is None else None

    @property
    def env_label(self) -> str | None:
        """Env_Label (``DEV``/``STG``/``UAT``); ``None`` khi Env_Resolution lỗi."""
        return getattr(self.deps.env_resolution, "label", None) if self.env_name else None

    def rel(self, path: Path) -> str:
        p = Path(path)
        with contextlib.suppress(ValueError):
            return p.resolve().relative_to(Path(self.deps.repo_root).resolve()).as_posix()
        return p.name

    def view_manifest(self) -> ViewManifest:
        if self._vm is None:
            try:
                self._vm = load_view_manifest(self.deps.view_manifest_path)
            except (OSError, ValueError) as exc:
                raise MissingInput(
                    f"không đọc được {self.rel(self.deps.view_manifest_path)} ({type(exc).__name__}); chạy lint"
                ) from None
        return self._vm

    def ensure_target(self) -> Any:
        """Từ chối External (Req 1.3) rồi khởi chạy hoặc dùng lại Persistent_DWH; mở một lần mỗi lệnh."""
        if self.target is None:
            refuse_external(self.local.load_env())
            self.log("persistent_dwh: khởi chạy hoặc dùng lại server")
            self.target = self.deps.open_target(self.local)
            self.log("persistent_dwh: sẵn sàng")
        return self.target

    def read_json(self, path: Path) -> Any:
        """Nội dung JSON của ``path``; ``None`` khi thiếu hoặc không đọc được."""
        try:
            return json.loads(Path(path).read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return None

    def require_json(self, path: Path, command: str) -> Mapping[str, Any]:
        data = self.read_json(path)
        if not isinstance(data, Mapping):
            raise MissingInput(f"thiếu hoặc không đọc được {self.rel(path)}; chạy lệnh {command} trước")
        return data


def _close_quietly(conn: Any) -> None:
    with contextlib.suppress(Exception):
        conn.close()


# ---------------------------------------------------------------------------
# Các bước
# ---------------------------------------------------------------------------


def _step_lint(s: _Session) -> int:
    d = s.deps
    findings: list[str] = []
    vm: ViewManifest | None = None
    vm_rel = s.rel(d.view_manifest_path)
    try:
        vm = load_view_manifest(d.view_manifest_path)
    except (OSError, ValueError) as exc:
        findings.append(f"{vm_rel}:0: VM_INVALID {type(exc).__name__}")

    schema_manifest: Mapping[str, Any] | None = None
    try:
        raw = json.loads(Path(d.manifest_path).read_text(encoding="utf-8-sig"))
        schema_manifest = raw if isinstance(raw, Mapping) else None
    except (OSError, ValueError) as exc:
        findings.append(f"{s.rel(d.manifest_path)}:0: SCHEMA_MANIFEST_INVALID {type(exc).__name__}")
    if schema_manifest is None and not any("SCHEMA_MANIFEST_INVALID" in f for f in findings):
        findings.append(f"{s.rel(d.manifest_path)}:0: SCHEMA_MANIFEST_INVALID object")

    migration_path = Path(d.migrations_dir) / d.view_migration_name
    migration_rel = s.rel(migration_path)
    sql: str | None = None
    try:
        sql = migration_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        findings.append(f"{migration_rel}:0: VIEW_MIGRATION_UNREADABLE {type(exc).__name__}")

    if sql is not None:
        for f in d.reused().lint(d.view_migration_name, sql):
            findings.append(f"{migration_rel}:{f.line}: {f.code} {f.detail}")
    if vm is not None and vm.migration != d.view_migration_name:
        findings.append(f"{vm_rel}:0: VM_MIGRATION_NAME {vm.migration}")
    if vm is not None and schema_manifest is not None:
        if sql is not None:
            findings.extend(str(f) for f in lint_views(migration_rel, sql, vm, dwh_tables_from_manifest(schema_manifest)))
        findings.extend(f"{vm_rel}:0: VM_CHECK {msg}" for msg in check_manifest(vm, schema_manifest))
    if vm is not None:
        m_path = Path(d.powerbi_dir) / Path(DEFAULT_M_FILE).name
        dax_path = Path(d.powerbi_dir) / Path(DEFAULT_DAX_FILE).name
        texts: dict[str, str] = {}
        for p in (m_path, dax_path):
            try:
                texts[str(p)] = p.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeDecodeError) as exc:
                findings.append(f"{s.rel(p)}:0: TEMPLATE_UNREADABLE {type(exc).__name__}")
        if len(texts) == 2:
            findings.extend(
                str(f)
                for f in check_templates(
                    texts[str(m_path)], texts[str(dax_path)], vm, m_file=s.rel(m_path), dax_file=s.rel(dax_path)
                )
            )

    for f in findings:
        s.say(f)
    if findings:
        s.say(f"LINT FAILED ({len(findings)} finding)")
        return EXIT_LINT
    s.say("LINT PASSED (View_Migration, View_Manifest, mẫu Power BI)")
    return EXIT_OK


def _step_mart_apply(s: _Session) -> int:
    d = s.deps
    target = s.ensure_target()
    s.written.pop(str(Path(d.mart_apply_path)), None)
    result = d.mart_apply(target, s.local)
    captured = s.written.get(str(Path(d.mart_apply_path)))
    doc: Any = None
    if captured is not None:
        with contextlib.suppress(ValueError):
            doc = json.loads(captured)
    if not isinstance(doc, Mapping):
        doc = mart_apply_to_dict(result, error=None, generated_at=d.now().isoformat(timespec="seconds"))
    s.mart_doc = doc
    for name, status in result.files:
        s.say(f"  {name}: {status}")
    for diff in result.schema_diff:
        s.say(f"  Schema_Manifest: {diff}")
    for diff in result.view_diff:
        s.say(f"  View_Manifest: {diff}")
    for table in result.counts_changed:
        s.say(f"  số dòng đổi: {table}")
    error = doc.get("error") if isinstance(doc, Mapping) else None
    s.say(f"mart-apply: {result.status}" + (f" ({error})" if error else ""))
    return EXIT_OK if result.ok else EXIT_MART_APPLY


def _step_reconcile(s: _Session) -> int:
    d = s.deps
    vm = s.view_manifest()
    target = s.ensure_target()
    conn = d.open_read_only(target, s._secrets())
    try:
        result = d.reconcile(conn, vm, write=False)
    finally:
        _close_quietly(conn)
    stamp = d.now()
    generated = stamp.isoformat(timespec="seconds")
    reconcile_mod.write_outputs(
        result,
        kpi_path=d.kpi_results_path,
        reconciliation_path=d.reconciliation_path,
        writer=d.write_text,
        now=lambda: stamp,
    )
    s.kpi_doc = reconcile_mod.kpi_results_document(result, generated)
    s.recon_doc = reconcile_mod.reconciliation_document(result, generated)
    for diff in result.diffs:
        s.say(
            f"  {vm.schema}.{diff.view}: {diff.status} (view_rows={diff.view_rows} ref_rows={diff.ref_rows}"
            f" missing={diff.missing} extra={diff.extra} mismatched={diff.mismatched})"
        )
    s.say(f"Đã ghi {s.rel(d.kpi_results_path)} và {s.rel(d.reconciliation_path)}")
    s.say("reconcile: " + ("MATCHED" if result.all_matched else "MISMATCHED"))
    return EXIT_OK if result.all_matched else EXIT_MISMATCHED


def _step_mockup(s: _Session) -> int:
    d = s.deps
    kpi = s.kpi_doc if s.kpi_doc is not None else s.require_json(d.kpi_results_path, "reconcile")
    labels = d.side_labels(
        s.read_json(d.confirmed_meanings_path), s.read_json(d.source_mapping_path), s.read_json(d.manifest_path)
    )
    if tuple(labels) == mockup.COLUMN_SIDE_LABELS:
        s.log("mockup: không xác định được mã Mua/Bán; nhãn dùng tên cột")
    path = d.write_mockup(mockup.build_pages(kpi, tuple(labels), env_label=s.env_label), d.mockup_dir)
    s.say(f"Đã ghi Dashboard_Mockup: {s.rel(Path(path))}")
    return EXIT_OK


def _read_source_recon(s: _Session) -> Mapping[str, Any] | None:
    """Source_Reconciliation_File (tùy chọn, PA-HD-10): không có → ``None``; có nhưng không đọc được → ``{}``.

    ``{}`` không có ``tables`` nên ``summarize_source_recon`` trả ``UNREADABLE``. Không import ``dwh_ops`` (D14).
    """
    path = Path(s.deps.source_recon_path)
    if not path.is_file():
        return None
    doc = s.read_json(path)
    return doc if isinstance(doc, Mapping) else {}


def _step_dashboard(s: _Session, open_after: bool = False) -> int:
    """Sinh Dashboard_HTML từ file cục bộ; không kết nối database (Req 1.2, 11). ``open_after`` chỉ cho ``dashboard --open``."""
    d = s.deps
    kpi = s.kpi_doc if s.kpi_doc is not None else s.require_json(d.kpi_results_path, "reconcile")
    recon = s.recon_doc if s.recon_doc is not None else s.read_json(d.reconciliation_path)
    labels = tuple(
        d.side_labels(
            s.read_json(d.confirmed_meanings_path), s.read_json(d.source_mapping_path), s.read_json(d.manifest_path)
        )
    )
    if labels == mockup.COLUMN_SIDE_LABELS:
        s.log("dashboard: không xác định được mã Mua/Bán; nhãn dùng tên cột")
    data = build_dashboard_data(
        kpi,
        labels,
        recon if isinstance(recon, Mapping) else None,
        _read_source_recon(s),
        generated_at=d.now().astimezone(),
        environment=s.env_name,
    )
    html = render_dashboard(data, load_assets(d.assets_dir))
    path = Path(d.write_dashboard(html, d.dashboard_dir))
    size = len(html.replace("\r\n", "\n").encode("utf-8"))
    s.say(f"Đã ghi Dashboard_HTML: {s.rel(path)} ({size} byte)")
    for item in data.get("truncation") or ():
        s.say(
            f"  cảnh báo: dữ liệu đã cắt bớt: {item.get('dataset')} nhúng {item.get('embedded')}/{item.get('total')}"
            " dòng mới nhất"
        )
    for code in data.get("warnings") or ():
        s.say(f"  cảnh báo: {code}")
    if open_after:
        try:
            opened = d.open_file(path)
        except Exception as exc:  # noqa: BLE001 - file đã ghi vẫn giữ; chỉ báo tên lớp lỗi
            s.say(f"Không mở được Dashboard_HTML ({type(exc).__name__}); mở file bằng trình duyệt")
        else:
            if opened:
                s.say("Đã mở Dashboard_HTML bằng ứng dụng mặc định")
            else:
                s.say("Hệ điều hành không hỗ trợ mở tự động; mở file bằng trình duyệt")
    return EXIT_OK


def _step_guide(s: _Session) -> int:
    d = s.deps
    kpi = s.kpi_doc if s.kpi_doc is not None else s.require_json(d.kpi_results_path, "reconcile")
    vm = s.view_manifest()
    target = s.ensure_target()
    conn = d.open_read_only(target, s._secrets())
    try:
        ep = d.endpoint(conn)
    finally:
        _close_quietly(conn)
    try:
        text = render_local_guide(ep, summarize_kpis(kpi), vm)
    except ValueError:
        raise Refused("NOT_LOOPBACK", "endpoint") from None
    d.write_text(Path(d.local_guide_path), text)
    s.say(
        f"Đã ghi Local_Power_BI_Guide: {s.rel(d.local_guide_path)} (Local_Only_Artifact, chứa giá trị kết nối"
        " cục bộ; không commit)"
    )
    return EXIT_OK


def _scan_hygiene(s: _Session, *, apply_append: bool) -> HygieneResult:
    d = s.deps
    result = d.run_hygiene(
        Path(d.repo_root),
        d.load_snapshot(d.snapshot_path),
        Path(d.env_path),
        d.git_runner,
        apply_append=apply_append,
        reused=d.reused(),
        environ=d.environ,
    )
    s.hygiene = result
    s.hygiene_ran = True
    return result


def _step_hygiene(s: _Session, apply_append: bool = True) -> int:
    s.hygiene = None
    s.hygiene_ran = True
    try:
        result = _scan_hygiene(s, apply_append=apply_append)
    except (hygiene_p4.AppendError, OSError) as exc:
        s.say(f"Không chạy được hygiene ({type(exc).__name__})")
        return EXIT_HYGIENE
    for rel in result.appended:
        s.say(f"APPENDED {rel}")
    for f in result.findings:
        s.say(f.render())
    s.say("HYGIENE PASSED" if result.clean else f"HYGIENE FAILED ({len(result.findings)} finding)")
    return EXIT_OK if result.clean else EXIT_HYGIENE


def _step_report(s: _Session) -> int:
    d = s.deps
    mart = s.mart_doc if s.mart_doc is not None else s.read_json(d.mart_apply_path)
    recon = s.recon_doc if s.recon_doc is not None else s.require_json(d.reconciliation_path, "reconcile")
    kpi = s.kpi_doc if s.kpi_doc is not None else s.require_json(d.kpi_results_path, "reconcile")
    if not s.hygiene_ran:
        try:
            result = _scan_hygiene(s, apply_append=False)
            s.log(f"hygiene (không append): {'PASSED' if result.clean else 'FAILED'} {len(result.findings)} finding")
        except Exception as exc:  # noqa: BLE001 - báo cáo vẫn được sinh, mục vệ sinh ghi không quét được
            s.hygiene = None
            s.log(f"hygiene: không quét được ({type(exc).__name__})")
    text = build_checkpoint_p4(
        mart if isinstance(mart, Mapping) else None,
        recon,
        report_summary(kpi),
        s.hygiene,
        tuple(d.committable),
        DROPPED_KPIS,
        generated_at=d.now().isoformat(timespec="seconds"),
        env_label=s.env_label,
    )
    d.write_text(Path(d.checkpoint_path), text)
    s.say(f"Đã ghi Checkpoint_Report_P4: {s.rel(d.checkpoint_path)}")
    code = exit_code(recon, s.hygiene)
    s.say(f"report: mã thoát {code}")
    return code


def _is_git_guard_violation(deps: Deps, exc: BaseException) -> bool:
    try:
        cls = deps.reused().git_guard.GitGuardViolation
    except Exception:  # noqa: BLE001
        return False
    return isinstance(exc, cls)


def _guard(s: _Session, step: str, fn: Callable[[_Session], int]) -> int:
    """Chạy một bước và chuyển ngoại lệ thành mã thoát; mọi thông báo đã qua ``safe_message``."""
    s.log(f"bước {step}: bắt đầu")
    try:
        code = fn(s)
    except Refused as exc:
        s.say(f"{step}: TỪ CHỐI {exc.reason}" + (f" ({exc.detail})" if exc.detail else ""))
        code = EXIT_REFUSED
    except DwhStartFailed as exc:
        s.say(
            f"{step}: Persistent_DWH không khởi chạy được ({exc.cause}"
            + (f": {exc.detail}" if exc.detail else "")
            + "); data dir giữ nguyên"
        )
        for line in exc.log_tail:
            s.log(f"postgres: {line}")
        code = EXIT_DWH_UNAVAILABLE
    except MissingInput as exc:
        s.say(f"{step}: THIẾU ĐẦU VÀO {exc.detail}")
        code = EXIT_REFUSED
    except Exception as exc:  # noqa: BLE001 - không để traceback lộ giá trị
        if _is_git_guard_violation(s.deps, exc):
            s.say(f"{step}: Git guard từ chối lệnh ({type(exc).__name__})")
            code = EXIT_REFUSED
        else:
            s.say(f"{step}: lỗi không mong đợi ({type(exc).__name__})")
            s.log(f"{step}: {exc}")
            code = EXIT_OTHER
    s.log(f"bước {step}: mã thoát {code}")
    return code


_STEP_FUNCS: dict[str, Callable[[_Session], int]] = {
    "lint": _step_lint,
    "mart-apply": _step_mart_apply,
    "reconcile": _step_reconcile,
    "mockup": _step_mockup,
    "dashboard": _step_dashboard,
    "guide": _step_guide,
    "hygiene": _step_hygiene,
    "report": _step_report,
}

# Bước của ``run`` mà mã thoát khác 0 không dừng chuỗi (để vẫn có báo cáo).
_CONTINUE_ON = {"reconcile": EXIT_MISMATCHED, "hygiene": EXIT_HYGIENE}


def _cmd_run(s: _Session) -> int:
    code = EXIT_OK
    for step in RUN_STEPS:
        code = _guard(s, step, _STEP_FUNCS[step])
        if code != EXIT_OK and _CONTINUE_ON.get(step) != code:
            s.say(f"run: dừng tại bước {step} (mã thoát {code})")
            return code
    return code


# ---------------------------------------------------------------------------
# Parser và điểm vào
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m dwh_analytics",
        description=(
            "Analytics_Tool Phase 4: Analytics_View (schema mart), đối soát KPI read-only, mẫu Power BI,"
            " Dashboard_Mockup và Dashboard_HTML. Chỉ kết nối DWH cục bộ (Persistent_DWH, loopback); không kết nối CCP_DB."
        ),
    )
    sub = parser.add_subparsers(dest="command", metavar="<lệnh>")
    sub.required = True
    sub.add_parser("lint", help="lint tĩnh View_Migration, View_Manifest và mẫu Power BI (không cần database)")
    sub.add_parser("mart-apply", help="áp dụng Migration_Set (gồm 007) lên Persistent_DWH; số dòng phải không đổi")
    sub.add_parser("reconcile", help="đối soát read-only mọi Analytics_View với KPI_Reference")
    sub.add_parser("mockup", help="sinh Dashboard_Mockup từ KPI_Results_File (không kết nối database)")
    db = sub.add_parser(
        "dashboard",
        help="sinh Dashboard_HTML analytics/local/dashboard/index.html từ file cục bộ (không kết nối database)",
    )
    db.add_argument(
        "--open", action="store_true", help="mở Dashboard_HTML bằng ứng dụng mặc định sau khi ghi (chỉ lệnh này)"
    )
    sub.add_parser("guide", help="sinh docs/POWER_BI_GUIDE.md (Local_Only_Artifact) với giá trị kết nối cục bộ")
    hy = sub.add_parser("hygiene", help="append .gitignore/README.md còn thiếu rồi quét vệ sinh công bố")
    hy.add_argument("--no-append", action="store_true", help="chỉ quét, không append vào file gốc")
    sub.add_parser("report", help="sinh Checkpoint_Report_P4 từ các file local")
    sub.add_parser(
        "run",
        help="lint, mart-apply, reconcile, mockup, dashboard, guide, hygiene, report (không mở trình duyệt)",
    )
    return parser


def env_guard_roots(resolution: Any, command: str) -> tuple[tuple[Path, ...], tuple[Path, ...]]:
    """(root cần ghi, root chỉ đọc) của Analytics_Tool cho Env_Guard (dwh-env-config design mục 3).

    Ghi: Analytics_Local_Root và Docs_Root (Local_Power_BI_Guide); ``lint`` không ghi file nên không
    có root cần ghi. Chỉ đọc (của phase khác): Discovery_Output, Warehouse_Local, Persistent_DWH_Dir
    (Env_Marker do ETL_Tool ghi) và Ops_Local (Source_Reconciliation_File).
    """
    roots = resolution.roots
    write: tuple[Path, ...] = () if command == "lint" else (Path(roots.analytics_local), Path(roots.docs))
    read = (
        Path(roots.discovery_output),
        Path(roots.warehouse_local),
        Path(roots.persistent_dwh),
        Path(roots.ops_local),
    )
    return write, read


def _run_env_guard(d: Deps, command: str, printer: Out) -> int:
    """Env_Guard trước mọi đọc/kết nối/ghi (Req 7.1–7.3). 0 khi đạt (đã in dòng ``ENVIRONMENT``)."""
    res = d.env_resolution
    guard = None
    if getattr(res, "error", None) is None and getattr(res, "environment", None) is not None:
        write, read = env_guard_roots(res, command)
        try:
            guard = d.env_guard(res, write, read)
        except Exception as exc:  # noqa: BLE001 - Env_Guard không được để lộ chi tiết
            printer(safe_message(f"ENV_REFUSED {environment.ENV_MARKER_INVALID} Env_Guard lỗi ({type(exc).__name__})"))
            return environment.GUARD_EXIT_CODE
    return environment.emit_guard(res, guard, out=lambda line: printer(safe_message(line)))


def _console(text: str) -> None:
    try:
        print(text)
    except UnicodeEncodeError:
        enc = getattr(sys.stdout, "encoding", None) or "ascii"
        print(text.encode(enc, errors="replace").decode(enc, errors="replace"))


def main(argv: Sequence[str] | None = None, *, deps: Deps | None = None, out: Out | None = None) -> int:
    """Điểm vào CLI; trả mã thoát. ``deps``/``out`` chỉ dùng cho test."""
    parser = build_parser()
    try:
        args = parser.parse_args(None if argv is None else list(argv))
    except SystemExit as exc:  # --help (0) hoặc tham số sai (2)
        code = exc.code
        return code if isinstance(code, int) else EXIT_LINT
    printer: Out = out or _console
    d = deps if deps is not None else default_deps()
    command = args.command
    # Env_Guard chạy trước mọi lệnh; từ chối → một dòng ENV_REFUSED, mã 3, không ghi file (kể cả run.log).
    guard_code = _run_env_guard(d, command, printer)
    if guard_code != 0:
        return guard_code
    try:
        s = _Session(d, printer)
    except Exception as exc:  # noqa: BLE001
        printer(f"Lỗi không mong đợi ({type(exc).__name__})")
        return EXIT_OTHER
    s.log(environment.environment_line(d.env_resolution))

    if command == "lint":  # chỉ in console, không ghi run.log
        return _guard(s, "lint", _step_lint)
    try:
        if command == "run":
            code = _cmd_run(s)
        elif command == "hygiene":
            code = _guard(s, "hygiene", lambda sess: _step_hygiene(sess, apply_append=not args.no_append))
        elif command == "dashboard":
            open_after = bool(getattr(args, "open", False))
            code = _guard(s, "dashboard", lambda sess: _step_dashboard(sess, open_after=open_after))
        else:
            code = _guard(s, command, _STEP_FUNCS[command])
        if s.target is not None:
            s.say("Persistent_DWH vẫn chạy; dừng bằng lệnh dwh-stop của Phase 3.")
        return code
    finally:
        s.flush_log()


if __name__ == "__main__":
    sys.exit(main())
