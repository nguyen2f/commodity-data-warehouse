"""Dùng lại module của Discovery_Tool (Phase 1) mà không sửa ``discovery/``.

``load_phase1_modules`` đặt ``sys.dont_write_bytecode = True`` trước khi import để không sinh
``__pycache__`` mới trong ``discovery/`` (Req 1.3), chèn ``<Git_Repo>/discovery`` vào đầu
``sys.path`` rồi import 5 module cần cho hygiene: ``secret_scan``, ``private_ip``, ``git_guard``,
``publication``, ``config``.
"""

from __future__ import annotations

import importlib
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from dwh_warehouse.paths import DISCOVERY_DIR

__all__ = ["PHASE1_MODULES", "PHASE1_PACKAGE", "Phase1Modules", "load_phase1_modules"]

PHASE1_PACKAGE = "dwh_discovery"
PHASE1_MODULES: tuple[str, ...] = ("secret_scan", "private_ip", "git_guard", "publication", "config")


@dataclass(frozen=True)
class Phase1Modules:
    """Các hàm và lớp của Phase 1 mà Warehouse_Tool dùng lại."""

    find_secrets: Callable[..., Any]
    find_private_ips: Callable[[str], list[tuple[int, str]]]
    GitRunner: type
    CHECK_IGNORE: tuple[str, ...]
    parse_nul_list: Callable[[bytes], list[str]]
    parse_status_z: Callable[[bytes], list[Any]]
    parse_env_file: Callable[[str], dict[str, str]]


def load_phase1_modules(discovery_dir: Path = DISCOVERY_DIR) -> Phase1Modules:
    """Import module Phase 1 từ ``discovery_dir`` (mặc định ``<Git_Repo>/discovery``)."""
    sys.dont_write_bytecode = True
    entry = str(Path(discovery_dir))
    if entry not in sys.path:
        sys.path.insert(0, entry)

    mods = {name: importlib.import_module(f"{PHASE1_PACKAGE}.{name}") for name in PHASE1_MODULES}
    return Phase1Modules(
        find_secrets=mods["secret_scan"].find_secrets,
        find_private_ips=mods["private_ip"].find_private_ips,
        GitRunner=mods["git_guard"].GitRunner,
        CHECK_IGNORE=tuple(mods["git_guard"].CHECK_IGNORE),
        parse_nul_list=mods["publication"].parse_nul_list,
        parse_status_z=mods["publication"].parse_status_z,
        parse_env_file=mods["config"].parse_env_file,
    )
