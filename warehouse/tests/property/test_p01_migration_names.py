"""Property 1: Tên Migration_File và thứ tự áp dụng (Req 16.1, 18.4, 18.7).

Sinh tập tên file ngẫu nhiên: tên khớp ``NNN_<mô_tả>.sql``, tên ``.sql`` sai mẫu (đuôi ``.SQL``/
``.Sql``, số chữ số sai, chữ hoa, dấu phân cách sai, mô tả rỗng, chữ số Unicode ngoài ASCII...),
tên không có đuôi ``.sql``, số thứ tự trùng, thiếu file bắt buộc, tên lặp nguyên văn và thứ tự
đầu vào bị xáo. So kết quả ``discover`` với mô hình tham chiếu viết độc lập (không dùng
``FILENAME_RE``):

- danh sách áp dụng khác rỗng khi và chỉ khi mọi tên ``.sql`` khớp mẫu, không có hai tên cùng
  ``NNN`` và đủ ba file bắt buộc; khi đó danh sách là mọi tên ``.sql`` sắp theo ``NNN`` tăng dần;
- ngược lại danh sách áp dụng rỗng và tập vi phạm bằng đúng tập tên sai mẫu (``BAD_NAME``), tên
  hợp lệ có số trùng (``DUPLICATE_NUMBER``) và tên bắt buộc bị thiếu (``MISSING_REQUIRED``).
"""

from __future__ import annotations

from collections import defaultdict

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_warehouse.migrations import discover

# Ghi lại từ Requirement 16.1 (không lấy từ module được kiểm).
REQUIRED = (
    "001_create_technical_tables.sql",
    "002_create_dimensions.sql",
    "003_create_facts.sql",
)

_LOWER_DIGIT = "abcdefghijklmnopqrstuvwxyz0123456789"
_ASCII_DIGITS = "0123456789"

# ---------------------------------------------------------------------------
# Mô hình tham chiếu
# ---------------------------------------------------------------------------


def _is_sql(name: str) -> bool:
    """File được xét là Migration_File khi đuôi là ``.sql`` không phân biệt hoa thường."""
    return name.lower().endswith(".sql")


def _ref_number(name: str) -> int | None:
    """``NNN`` khi ``name`` đúng dạng ``NNN_<mô_tả>.sql``; ``None`` khi sai mẫu.

    ``NNN``: đúng ba chữ số ASCII. ``<mô_tả>``: một hoặc nhiều đoạn ``[a-z0-9]+`` nối bằng một
    ``_``. Đuôi đúng ``.sql`` chữ thường.
    """
    if not name.endswith(".sql"):
        return None
    stem = name[: -len(".sql")]
    if len(stem) < 5 or stem[3] != "_":
        return None
    digits, desc = stem[:3], stem[4:]
    if not all(c in _ASCII_DIGITS for c in digits):
        return None
    parts = desc.split("_")
    if not all(p and all(c in _LOWER_DIGIT for c in p) for p in parts):
        return None
    return int(digits)


def _expected(names: list[str]) -> tuple[tuple[str, ...], set[tuple[str, str]], dict[str, str]]:
    """``(files, violations, dup_detail)`` theo mô hình; ``files`` rỗng khi có vi phạm."""
    sql = {n for n in names if _is_sql(n)}
    bad = {n for n in sql if _ref_number(n) is None}
    groups: dict[int, list[str]] = defaultdict(list)
    for n in sql - bad:
        groups[_ref_number(n)].append(n)  # type: ignore[index]
    dup_detail = {n: f"{num:03d}" for num, g in groups.items() if len(g) > 1 for n in g}
    missing = {r for r in REQUIRED if r not in sql}
    violations = (
        {("BAD_NAME", n) for n in bad}
        | {("DUPLICATE_NUMBER", n) for n in dup_detail}
        | {("MISSING_REQUIRED", r) for r in missing}
    )
    if violations:
        return (), violations, dup_detail
    files = tuple(sorted(sql, key=lambda n: _ref_number(n)))  # type: ignore[arg-type, return-value]
    return files, set(), {}


# ---------------------------------------------------------------------------
# Generator
# ---------------------------------------------------------------------------

_desc_part = st.text(alphabet=_LOWER_DIGIT, min_size=1, max_size=4)
_desc = st.lists(_desc_part, min_size=1, max_size=3).map("_".join)
# Phần lớn số nhỏ để dễ trùng với nhau và với 001–003; đôi khi số bất kỳ trong 000–999.
_number = st.one_of(st.integers(0, 12), st.integers(0, 999))

_good = st.builds(lambda n, d: f"{n:03d}_{d}.sql", _number, _desc)

# Chữ số Unicode (Arabic-Indic, fullwidth, Devanagari) mà ``\d`` của Python vẫn khớp.
_UNICODE_DIGIT_BASES = (0x0660, 0xFF10, 0x0966)


def _unicode_digits(n: int, base: int) -> str:
    return "".join(chr(base + int(c)) for c in f"{n:03d}")


_bad_sql = st.one_of(
    st.builds(lambda n, d, ext: f"{n:03d}_{d}{ext}", _number, _desc, st.sampled_from([".SQL", ".Sql", ".sQl"])),
    st.builds(lambda n, d: f"{n}_{d}.sql", st.integers(0, 99), _desc),  # thiếu chữ số
    st.builds(lambda n, d: f"{n:04d}_{d}.sql", _number, _desc),  # thừa chữ số
    st.builds(lambda n, d, k: f"{n:03d}_{d[:k]}X{d[k:]}.sql", _number, _desc, st.integers(0, 3)),  # chữ hoa
    st.builds(lambda n, d, sep: f"{n:03d}{sep}{d}.sql", _number, _desc, st.sampled_from(["-", "", " ", "__", "."])),
    st.builds(lambda n: f"{n:03d}_.sql", _number),  # mô tả rỗng
    st.builds(lambda n, d: f"{n:03d}_{d}_.sql", _number, _desc),  # gạch dưới cuối
    st.builds(lambda n, d, s: f"{n:03d}_{d}{s}x.sql", _number, _desc, st.sampled_from(["-", " ", ".", "__", "đ"])),
    st.builds(lambda n, d, b: f"{_unicode_digits(n, b)}_{d}.sql", _number, _desc, st.sampled_from(_UNICODE_DIGIT_BASES)),
    st.builds(lambda d: f"abc_{d}.sql", _desc),
    st.just(".sql"),
    st.text(max_size=10).map(lambda s: s + ".sql"),
)

_non_sql = st.one_of(
    st.builds(lambda n, d, ext: f"{n:03d}_{d}{ext}", _number, _desc, st.sampled_from([".txt", ".sql.bak", ".sq", "sql", ".md", ""])),
    st.sampled_from(["README.md", ".gitkeep", "notes.txt", "001_create_technical_tables"]),
    st.text(max_size=10).filter(lambda s: not _is_sql(s)),
)


@st.composite
def _name_sets(draw: st.DrawFn) -> list[str]:
    # Đa số trường hợp có đủ ba file bắt buộc để nhánh hợp lệ xuất hiện thường xuyên.
    if draw(st.integers(0, 3)) > 0:
        required = list(REQUIRED)
    else:
        required = draw(st.lists(st.sampled_from(REQUIRED), unique=True))
    # Tên hợp lệ thêm vào, số khác nhau và từ 004 (không trùng) ...
    extra_unique = draw(
        st.lists(
            st.builds(lambda n, d: f"{n:03d}_{d}.sql", st.integers(4, 999), _desc),
            unique_by=lambda s: s[:3],
            max_size=5,
        )
    )
    names = required + extra_unique
    # ... và đôi khi có nhiễu: tên hợp lệ bất kỳ (có thể trùng số), tên sai mẫu, tên không phải .sql.
    names += draw(st.lists(_good, max_size=2)) if draw(st.booleans()) else []
    names += draw(st.lists(_bad_sql, max_size=2)) if draw(st.booleans()) else []
    names += draw(st.lists(_non_sql, max_size=3))
    # Tên lặp nguyên văn (tính một lần).
    if names:
        names += draw(st.lists(st.sampled_from(names), max_size=3))
    return draw(st.permutations(names))


# ---------------------------------------------------------------------------
# Property
# ---------------------------------------------------------------------------


# Feature: dwh-phase2-star-schema, Property 1: Tên Migration_File và thứ tự áp dụng
@settings(max_examples=400, deadline=None)
@given(_name_sets())
def test_p01_discover_matches_reference_model(names: list[str]) -> None:
    """**Validates: Requirements 16.1, 18.4, 18.7**"""
    exp_files, exp_violations, dup_detail = _expected(names)
    res = discover(names)

    got = [(v.code, v.name) for v in res.violations]
    assert len(got) == len(set(got)), f"vi phạm lặp: {got}"
    assert set(got) == exp_violations
    assert res.files == exp_files
    assert res.ok == (not exp_violations)

    if exp_violations:
        assert res.files == ()
        for v in res.violations:
            if v.code == "DUPLICATE_NUMBER":
                assert v.detail == dup_detail[v.name]
    else:
        numbers = [_ref_number(n) for n in res.files]
        assert numbers == sorted(numbers) and len(set(numbers)) == len(numbers)
        assert set(res.files) == {n for n in names if _is_sql(n)}
        assert set(REQUIRED) <= set(res.files)
