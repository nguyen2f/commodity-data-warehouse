"""Unit test cho ``dwh_ops.exit_codes``: Exit_Code_Map theo bảng Data Models của design (Req 3.3)."""

from __future__ import annotations

import pytest

from dwh_ops import exit_codes
from dwh_ops.exit_codes import EXIT_CODE_MAP, ops_status

# Bảng Data Models "Exit_Code_Map và mã thoát Phase 5", viết lại độc lập với mã nguồn.
EXPECTED: dict[str, dict[int, str]] = {
    "etl_pipeline": {
        0: "SUCCEEDED",
        1: "FAILED",
        2: "FAILED_INPUT",
        3: "FAILED_GUARD",
        4: "FAILED_HYGIENE",
        5: "FAILED_NOT_IDEMPOTENT",
        6: "CCP_UNAVAILABLE",
        7: "DWH_UNAVAILABLE",
    },
    "dwh_analytics": {
        0: "SUCCEEDED",
        1: "FAILED",
        2: "FAILED_LINT",
        3: "FAILED_REFUSED",
        4: "FAILED_MART_APPLY",
        5: "FAILED_MISMATCHED",
        6: "DWH_UNAVAILABLE",
        7: "FAILED_HYGIENE",
    },
    "dwh_ops": {
        0: "SUCCEEDED",
        1: "FAILED",
        2: "FAILED_INPUT",
        3: "FAILED_GUARD",
        4: "FAILED_HYGIENE",
        5: "FAILED_RECON",
        6: "CCP_UNAVAILABLE",
        7: "DWH_UNAVAILABLE",
        8: "FAILED_HEALTH",
        9: "LOCKED",
        10: "FAILED_CHAIN",
        11: "NOT_READY",
        12: "CHECKPOINT_INCOMPLETE",
        13: "FAILED_TESTS",
    },
}

EXPECTED_CONSTANTS = {
    "EXIT_OK": 0,
    "EXIT_OTHER": 1,
    "EXIT_INPUT": 2,
    "EXIT_GUARD": 3,
    "EXIT_HYGIENE": 4,
    "EXIT_RECON": 5,
    "EXIT_CCP_UNAVAILABLE": 6,
    "EXIT_DWH_UNAVAILABLE": 7,
    "EXIT_HEALTH": 8,
    "EXIT_LOCKED": 9,
    "EXIT_CHAIN": 10,
    "EXIT_NOT_READY": 11,
    "EXIT_CHECKPOINT": 12,
    "EXIT_TESTS": 13,
}

UNKNOWN_CODES = (-1, 14, 42, 127, 255, 3221225786)


def test_map_has_exactly_three_modules() -> None:
    assert set(EXIT_CODE_MAP) == set(EXPECTED)


@pytest.mark.parametrize("module", sorted(EXPECTED))
def test_map_matches_data_models(module: str) -> None:
    assert dict(EXIT_CODE_MAP[module]) == EXPECTED[module]


@pytest.mark.parametrize("module", sorted(EXPECTED))
def test_ops_status_follows_table(module: str) -> None:
    for code, status in EXPECTED[module].items():
        assert ops_status(module, code, timed_out=False) == status


def test_code_six_differs_between_phase3_and_phase4() -> None:
    assert ops_status("etl_pipeline", 6, timed_out=False) == "CCP_UNAVAILABLE"
    assert ops_status("dwh_ops", 6, timed_out=False) == "CCP_UNAVAILABLE"
    assert ops_status("dwh_analytics", 6, timed_out=False) == "DWH_UNAVAILABLE"


@pytest.mark.parametrize("module", sorted(EXPECTED))
def test_unknown_code_is_failed(module: str) -> None:
    unknown = [c for c in (*UNKNOWN_CODES, 8, 9, 10, 11, 12, 13) if c not in EXPECTED[module]]
    assert unknown
    for code in unknown:
        assert ops_status(module, code, timed_out=False) == "FAILED", code


@pytest.mark.parametrize("module", sorted(EXPECTED))
def test_missing_exit_code_without_timeout_is_failed(module: str) -> None:
    assert ops_status(module, None, timed_out=False) == "FAILED"


@pytest.mark.parametrize("module", sorted(EXPECTED))
def test_timed_out_is_timeout_regardless_of_code(module: str) -> None:
    for code in (None, 0, 1, 6, *UNKNOWN_CODES):
        assert ops_status(module, code, timed_out=True) == "TIMEOUT", code


def test_phase5_exit_constants() -> None:
    for name, value in EXPECTED_CONSTANTS.items():
        assert getattr(exit_codes, name) == value, name
    assert sorted(EXPECTED_CONSTANTS.values()) == list(range(14))


def test_map_is_read_only() -> None:
    with pytest.raises(TypeError):
        EXIT_CODE_MAP["dwh_ops"][0] = "X"  # type: ignore[index]
    with pytest.raises(TypeError):
        EXIT_CODE_MAP["other"] = {}  # type: ignore[index]
