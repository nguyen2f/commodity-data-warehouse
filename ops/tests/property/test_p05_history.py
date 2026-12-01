# Feature: dwh-phase5-operations, Property 5: Run_History append-only và round trip
"""Property 5: Run_History append-only và round trip.

Với mọi dãy ChainResult (gồm Attempt timeout, ``exit_code`` null, chuỗi Unicode) và mọi vị trí chèn
dòng hỏng: mỗi ``history_line`` là đúng một dòng JSON; nội dung Run_History trước khi append là tiền
tố của nội dung sau; ``parse_history`` trả lại đúng các bản ghi tương đương ChainResult đã ghi theo
thứ tự và số dòng bỏ qua bằng số dòng hỏng đã chèn.

**Validates: Requirements 4.5, 6.1, 6.2, 6.3**
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_ops.history import (
    append_history,
    chain_from_record,
    history_line,
    is_valid_record,
    parse_history,
    read_history,
)
from tests.property.strategies_p5 import chain_results


def _is_broken(text: str) -> bool:
    """Dòng không trống và không phải bản ghi Run_History hợp lệ."""
    if not text.strip():
        return False
    try:
        return not is_valid_record(json.loads(text))
    except (ValueError, RecursionError):
        return True


# Dòng hỏng: văn bản Unicode bất kỳ (không xuống dòng, không surrogate, không BOM) hoặc một dòng
# Run_History thật bị cắt cụt (mô phỏng lần ghi bị ngắt).
_raw_broken = st.text(
    st.characters(exclude_categories=("Cs",), exclude_characters="\n\r\ufeff"),
    min_size=1,
    max_size=60,
)


@st.composite
def _truncated_line(draw: Any) -> str:
    line = history_line(draw(chain_results()))
    cut = draw(st.integers(min_value=1, max_value=len(line) - 1))
    return line[:cut]


_broken_lines = st.one_of(_raw_broken, _truncated_line()).filter(_is_broken)

# Thao tác: ("rec", ChainResult) hoặc ("bad", dòng hỏng, có thiếu ký tự xuống dòng cuối không).
_operations = st.lists(
    st.one_of(
        st.tuples(st.just("rec"), chain_results()),
        st.tuples(st.just("bad"), _broken_lines, st.booleans()),
    ),
    max_size=8,
)


@settings(max_examples=100, deadline=None)
@given(ops=_operations)
def test_run_history_append_only_and_round_trip(ops: list[tuple]) -> None:
    expected: list = []
    broken_count = 0
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "local" / "run_history.jsonl"
        for index, op in enumerate(ops):
            before = path.read_bytes() if path.exists() else b""
            if op[0] == "rec":
                result = op[1]
                line = append_history(path, result)
                # Đúng một dòng JSON, trùng với history_line thuần.
                assert line == history_line(result)
                assert "\n" not in line and "\r" not in line
                assert len(line.splitlines()) == 1
                assert json.loads(line) is not None
                expected.append(result)
            else:
                _, text, no_newline = op
                next_is_bad = index + 1 < len(ops) and ops[index + 1][0] == "bad"
                # Dòng hỏng thiếu "\n" chỉ đứng trước một bản ghi hoặc ở cuối file; hai dòng hỏng
                # liền nhau không có "\n" sẽ dính thành một dòng.
                ending = b"" if (no_newline and not next_is_bad) else b"\n"
                path.parent.mkdir(parents=True, exist_ok=True)
                with open(path, "ab") as fh:
                    fh.write(text.encode("utf-8") + ending)
                broken_count += 1
            after = path.read_bytes()
            # Append-only: nội dung cũ là tiền tố của nội dung mới.
            assert after.startswith(before)
            assert len(after) > len(before)

        records, skipped = read_history(path)
        if path.exists():
            assert parse_history(path.read_bytes().decode("utf-8")) == (records, skipped)

    assert skipped == broken_count
    assert [chain_from_record(r) for r in records] == expected
