"""Property test cho ``reconcile.compare_rows`` (design Property 8, Req 10.4, 10.5).

Generator riêng của file dựng kịch bản có đáp án biết trước: một tập khóa grain không trùng
(giá trị khóa gồm số nguyên, chuỗi, NULL), mỗi khóa được gán một loại:

- ``equal``: dòng view và dòng tham chiếu bằng nhau nhưng có thể khác cách biểu diễn
  (``1`` và ``Decimal("1.00")``, ``Decimal("1.5")`` và ``Decimal("1.500")``, cột tỷ số lệch
  tới đúng dung sai ``0.000001``);
- ``diff``: đúng một cột so sánh bị lệch (số lệch, NULL với giá trị, bool với số, chuỗi khác,
  tỷ số lệch quá dung sai, hoặc thiếu cột ở một phía);
- ``ref_only`` / ``view_only`` (có thể kèm dòng trùng): khóa chỉ có ở một phía;
- ``dup_view`` / ``dup_ref`` / ``dup_both``: khóa chung bị trùng ở ít nhất một phía.

Cột ``note`` có mặt trong mọi dòng nhưng không nằm trong ``columns`` nên giá trị của nó không được
ảnh hưởng tới kết quả. Giá trị chuỗi của cột so sánh mang tiền tố ``VAL_`` để kiểm ``samples``
không chứa giá trị dòng.
"""

from __future__ import annotations

import copy
from decimal import Decimal

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_analytics.reconcile import DEFAULT_TOL, MAX_SAMPLES, compare_rows

TOL = DEFAULT_TOL  # 0.000001
_STEP = Decimal("0.0000001")  # 1/10 dung sai

_GRAIN_NAMES = ("date_key", "member_code")
# Cột giá trị được so sánh -> loại giá trị.
_VALUE_COLUMNS = {
    "order_count": "int",
    "exec_qty": "dec",
    "share_ratio": "ratio",
    "member_name": "str",
    "is_top10": "bool",
}
_RATIO_COLUMNS = ("share_ratio",)
_IGNORED_COLUMN = "note"
_VALUE_MARKER = "VAL_"

_CATEGORIES = (
    "equal",
    "equal",
    "diff",
    "diff",
    "ref_only",
    "view_only",
    "ref_only_dup",
    "view_only_dup",
    "dup_view",
    "dup_ref",
    "dup_both",
)

_key_parts = st.one_of(
    st.none(),
    st.integers(min_value=-5, max_value=60),
    st.text(alphabet="kxyzé-", max_size=3),
)

_values = {
    "int": st.one_of(st.none(), st.integers(min_value=0, max_value=10**6)),
    "dec": st.one_of(
        st.none(),
        st.decimals(min_value=0, max_value=10**6, places=3, allow_nan=False, allow_infinity=False),
    ),
    "ratio": st.one_of(
        st.none(),
        st.decimals(min_value=0, max_value=10, places=6, allow_nan=False, allow_infinity=False),
    ),
    "str": st.one_of(st.none(), st.text(alphabet="abcđ", max_size=4).map(lambda s: _VALUE_MARKER + s)),
    "bool": st.one_of(st.none(), st.booleans()),
}


def _norm_key_part(value: object) -> tuple:
    """Dạng chuẩn để sinh khóa không trùng (khóa chỉ gồm NULL, int, str)."""
    if value is None:
        return ("z",)
    if isinstance(value, int):
        return ("n", value)
    return ("s", value)


def _equivalent_key_part(draw: st.DrawFn, value: object) -> object:
    """Cách biểu diễn khác của cùng một phần khóa (``1`` và ``Decimal('1.00')`` là cùng khóa)."""
    if isinstance(value, int):
        return draw(st.sampled_from((value, Decimal(value).quantize(Decimal("0.01")))))
    return value


def _equivalent_value(draw: st.DrawFn, kind: str, value: object) -> object:
    """Giá trị bằng ``value`` theo quy tắc so sánh (số theo ``Decimal``, tỷ số trong dung sai)."""
    if value is None:
        return None
    if kind == "int":
        return draw(st.sampled_from((value, Decimal(value), Decimal(value).quantize(Decimal("0.001")))))
    if kind == "dec":
        options = [value, value + Decimal("0.000")]
        if value == value.to_integral_value():
            options.append(int(value))
        return draw(st.sampled_from(options))
    if kind == "ratio":
        return value + draw(st.integers(min_value=-10, max_value=10)) * _STEP  # |lệch| <= TOL
    return value  # str, bool


def _different_value(draw: st.DrawFn, kind: str, value: object) -> object:
    """Giá trị chắc chắn khác ``value`` theo quy tắc so sánh."""
    if value is None:
        return {
            "int": 0,
            "dec": Decimal("1"),
            "ratio": Decimal("0.5"),
            "str": _VALUE_MARKER + "y",
            "bool": False,
        }[kind]
    if kind == "int":
        options = [value + 1, Decimal(value) + Decimal("0.001"), None, str(value)]
        if value in (0, 1):
            options.append(bool(value))  # bool chỉ bằng bool
        return draw(st.sampled_from(options))
    if kind == "dec":
        return draw(st.sampled_from((value + Decimal("0.001"), value - 1, None, str(value))))
    if kind == "ratio":
        sign = draw(st.sampled_from((1, -1)))
        over = TOL + draw(st.integers(min_value=1, max_value=1000)) * _STEP  # > TOL
        return draw(st.sampled_from((value + sign * over, None)))
    if kind == "str":
        return draw(st.sampled_from((value + "_x", None)))
    return draw(st.sampled_from((not value, int(value), None)))  # bool


@st.composite
def scenarios(draw: st.DrawFn):
    grain = tuple(draw(st.lists(st.sampled_from(_GRAIN_NAMES), min_size=1, max_size=2, unique=True)))
    value_cols = draw(
        st.lists(st.sampled_from(tuple(_VALUE_COLUMNS)), min_size=0, max_size=len(_VALUE_COLUMNS), unique=True)
    )
    columns = tuple(draw(st.permutations(list(grain) + value_cols)))

    keys = draw(
        st.lists(
            st.tuples(*([_key_parts] * len(grain))),
            max_size=12,
            unique_by=lambda k: tuple(_norm_key_part(p) for p in k),
        )
    )
    all_equal = draw(st.booleans())

    view_rows: list[dict] = []
    ref_rows: list[dict] = []
    expected = {"missing": 0, "extra": 0, "mismatched": 0}
    markers: set[str] = set()

    def ref_row(key: tuple) -> dict:
        row = dict(zip(grain, key))
        for col, kind in _VALUE_COLUMNS.items():
            row[col] = draw(_values[kind])
            if kind == "str" and row[col] is not None:
                markers.add(row[col])
        row[_IGNORED_COLUMN] = draw(st.integers())
        return row

    def view_copy(row: dict, key: tuple) -> dict:
        out = {g: _equivalent_key_part(draw, p) for g, p in zip(grain, key)}
        for col, kind in _VALUE_COLUMNS.items():
            out[col] = _equivalent_value(draw, kind, row[col])
        out[_IGNORED_COLUMN] = draw(st.integers())  # không nằm trong ``columns``
        return out

    for key in keys:
        category = "equal" if all_equal else draw(st.sampled_from(_CATEGORIES))
        ref = ref_row(key)
        if category == "equal":
            ref_rows.append(ref)
            view_rows.append(view_copy(ref, key))
        elif category == "diff":
            view = view_copy(ref, key)
            mutable = [c for c in columns if c not in grain]
            if mutable:
                col = draw(st.sampled_from(mutable))
                how = draw(st.sampled_from(("value", "drop_view", "drop_ref")))
                if how == "value":
                    view[col] = _different_value(draw, _VALUE_COLUMNS[col], ref[col])
                elif how == "drop_view":
                    del view[col]
                else:
                    del ref[col]
                expected["mismatched"] += 1
            # Không có cột giá trị nào được so: dòng vẫn bằng nhau.
            ref_rows.append(ref)
            view_rows.append(view)
        elif category in ("ref_only", "ref_only_dup"):
            ref_rows.append(ref)
            if category == "ref_only_dup":
                ref_rows.append(view_copy(ref, key))
            expected["missing"] += 1
        elif category in ("view_only", "view_only_dup"):
            view_rows.append(view_copy(ref, key))
            if category == "view_only_dup":
                view_rows.append(view_copy(ref, key))
            expected["extra"] += 1
        else:  # dup_view, dup_ref, dup_both: dòng bằng nhau, chỉ khóa trùng gây lệch
            ref_rows.append(ref)
            view_rows.append(view_copy(ref, key))
            if category in ("dup_view", "dup_both"):
                view_rows.append(view_copy(ref, key))
            if category in ("dup_ref", "dup_both"):
                ref_rows.append(view_copy(ref, key))
            expected["mismatched"] += 1

    view_rows = draw(st.permutations(view_rows))
    ref_rows = draw(st.permutations(ref_rows))
    return view_rows, ref_rows, grain, columns, expected, markers


# Feature: dwh-phase4-analytics, Property 8: So dòng view với tham chiếu
@settings(max_examples=100, deadline=None)
@given(scenarios())
def test_compare_rows_counts_missing_extra_mismatched(scenario) -> None:
    """**Validates: Requirements 10.4, 10.5**"""
    view_rows, ref_rows, grain, columns, expected, markers = scenario
    view_before, ref_before = copy.deepcopy(view_rows), copy.deepcopy(ref_rows)

    diff = compare_rows(view_rows, ref_rows, grain, columns, _RATIO_COLUMNS, TOL, view="v_test")

    assert diff.view == "v_test"
    assert diff.view_rows == len(view_rows)
    assert diff.ref_rows == len(ref_rows)
    assert (diff.missing, diff.extra, diff.mismatched) == (
        expected["missing"],
        expected["extra"],
        expected["mismatched"],
    ), (diff, expected)

    # MATCHED khi và chỉ khi không có khóa thiếu, thừa, trùng hay giá trị lệch.
    problems = expected["missing"] + expected["extra"] + expected["mismatched"]
    assert (diff.status == "MATCHED") == (problems == 0)

    # samples: tối đa 5 mục, chỉ khóa grain và tên cột lệch; không chứa giá trị dòng.
    assert len(diff.samples) == min(MAX_SAMPLES, problems)
    for sample in diff.samples:
        assert sample.split(" ", 1)[0] in ("missing", "extra", "duplicate", "mismatched"), sample
        assert _VALUE_MARKER not in sample, sample
        assert not any(m in sample for m in markers), sample
        if sample.startswith("mismatched "):
            names = sample.rsplit(": ", 1)[1].split(", ")
            assert names and set(names) <= set(columns) - set(grain), sample

    # Hàm thuần: không đổi đầu vào, gọi lại cho cùng kết quả.
    assert view_rows == view_before and ref_rows == ref_before
    assert compare_rows(view_rows, ref_rows, grain, columns, _RATIO_COLUMNS, TOL, view="v_test") == diff
