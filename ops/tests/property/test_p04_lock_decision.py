# Feature: dwh-phase5-operations, Property 4: Quyết định Run_Lock
"""Property test cho ``dwh_ops.lock.decide_lock``.

Với mọi trạng thái file khóa (không có, không đọc được, hoặc ``LockInfo`` bất kỳ) và mọi hàm
``alive``, ``decide_lock`` trả ``ACQUIRE`` khi và chỉ khi không có file, ``BUSY`` khi và chỉ khi có
``LockInfo`` đọc được và ``alive(pid, create_time)`` đúng, ``STALE`` trong mọi trường hợp còn lại; kết
quả không bao giờ là ``ACQUIRE`` khi file tồn tại.

Trạng thái "đọc được" đi qua ``encode_lock``/``decode_lock`` như khi đọc file thật; trạng thái
"không đọc được" gồm hằng ``UNREADABLE`` và kết quả ``decode_lock`` của byte rác. Hàm ``alive`` là
hàm tùy ý (trả giá trị Hypothesis chọn) hoặc ``psutil_alive`` trên ``FakeProcesses`` (tiến trình
không tồn tại, ``create_time`` lệch trong/ngoài 1 giây, ``AccessDenied``).

**Validates: Requirements 5.2, 5.3**
"""

from __future__ import annotations

from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_ops.lock import UNREADABLE, decide_lock, decode_lock, encode_lock, psutil_alive
from dwh_ops.models import LockInfo
from tests.conftest import FakeProcesses

_TEXT = st.text(min_size=0, max_size=40)

lock_infos = st.builds(
    LockInfo,
    pid=st.integers(min_value=1, max_value=2**22),
    create_time=st.floats(min_value=0.0, max_value=4.0e9, allow_nan=False, allow_infinity=False),
    run_id=st.text(min_size=1, max_size=40),
    started_at=_TEXT,
)

# Byte rác mà decode_lock không phân tích thành LockInfo (JSON sai, UTF-8 hỏng, sai kiểu trường).
_garbage = st.one_of(
    st.binary(max_size=64),
    st.sampled_from((
        b"",
        b"\xff\xfe\x00",
        b"[]",
        b"null",
        b'{"pid": "1", "create_time": 1.0, "run_id": "r", "started_at": ""}',
        b'{"pid": true, "create_time": 1.0, "run_id": "r", "started_at": ""}',
        b'{"pid": 0, "create_time": 1.0, "run_id": "r", "started_at": ""}',
        b'{"pid": 5, "create_time": NaN, "run_id": "r", "started_at": ""}',
        b'{"pid": 5, "create_time": 1.0, "run_id": "", "started_at": ""}',
        b'{"pid": 5, "create_time": 1.0, "run_id": "r"}',
    )),
).map(decode_lock).filter(lambda r: r == UNREADABLE)

# Độ lệch create_time của tiến trình thật so với giá trị trong khóa; tránh đúng biên 1 giây để
# phép cộng dấu phẩy động không làm mơ hồ kỳ vọng.
_within = st.floats(min_value=-0.99, max_value=0.99, allow_nan=False)
_outside = st.one_of(st.floats(min_value=1.01, max_value=1.0e6), st.floats(min_value=-1.0e6, max_value=-1.01))


@st.composite
def lock_states(draw: Any) -> tuple[str, Any]:
    """(loại, giá trị truyền cho decide_lock): ``missing`` → None, ``unreadable``, ``info``."""
    kind = draw(st.sampled_from(("missing", "unreadable", "info")))
    if kind == "missing":
        return kind, None
    if kind == "unreadable":
        return kind, draw(st.one_of(st.just(UNREADABLE), _garbage))
    info = draw(lock_infos)
    decoded = decode_lock(encode_lock(info))
    assert decoded == info  # đọc lại từ nội dung file cho đúng LockInfo đã ghi
    return kind, decoded


@st.composite
def alive_models(draw: Any, state: tuple[str, Any]) -> tuple[Any, bool | None]:
    """(hàm alive ghi lời gọi, kết quả alive kỳ vọng cho LockInfo hoặc None khi không áp dụng)."""
    calls: list[tuple[int, float]] = []
    kind, existing = state
    mode = draw(st.sampled_from(("arbitrary", "psutil")))

    if mode == "arbitrary" or kind != "info":
        answer = draw(st.booleans())

        def arbitrary(pid: int, create_time: float) -> bool:
            calls.append((pid, create_time))
            return answer

        arbitrary.calls = calls  # type: ignore[attr-defined]
        return arbitrary, (answer if kind == "info" else None)

    processes = FakeProcesses()
    scenario = draw(st.sampled_from(("absent", "within", "outside", "access_denied", "other_pid_only")))
    if scenario == "within":
        processes.add(existing.pid, create_time=existing.create_time + draw(_within))
        expected = True
    elif scenario == "outside":
        processes.add(existing.pid, create_time=existing.create_time + draw(_outside))
        expected = False
    elif scenario == "access_denied":
        processes.access_denied.add(existing.pid)
        expected = True
    elif scenario == "other_pid_only":
        processes.add(existing.pid + 1, create_time=existing.create_time)
        expected = False
    else:
        expected = False

    def via_psutil(pid: int, create_time: float) -> bool:
        calls.append((pid, create_time))
        return psutil_alive(pid, create_time, processes=processes)

    via_psutil.calls = calls  # type: ignore[attr-defined]
    return via_psutil, expected


@settings(max_examples=100, deadline=None)
@given(data=st.data())
def test_decide_lock_matches_model(data: st.DataObject) -> None:
    state = data.draw(lock_states(), label="state")
    alive, expected_alive = data.draw(alive_models(state), label="alive")
    kind, existing = state

    decision = decide_lock(existing, alive)

    assert decision in ("ACQUIRE", "BUSY", "STALE")
    # ACQUIRE khi và chỉ khi không có file.
    assert (decision == "ACQUIRE") == (kind == "missing")
    if kind == "missing":
        assert alive.calls == []
    elif kind == "unreadable":
        # Nội dung không đọc được: khóa cũ, không hỏi liveness.
        assert decision == "STALE"
        assert alive.calls == []
    else:
        assert alive.calls == [(existing.pid, existing.create_time)]
        # BUSY khi và chỉ khi chủ khóa còn sống; ngược lại STALE.
        assert decision == ("BUSY" if expected_alive else "STALE")

    # Hàm thuần: cùng đầu vào cho cùng kết quả.
    assert decide_lock(existing, alive) == decision
