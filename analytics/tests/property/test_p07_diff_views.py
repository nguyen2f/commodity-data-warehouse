"""Property test cho ``view_catalog.diff_views`` (design Property 7, Req 9.2).

Generator riêng của file: View_Manifest nhỏ (tên view và tên cột duy nhất, kiểu dạng ``format_type``),
catalog khớp dựng từ manifest, catalog bị một đột biến đơn, và catalog ngẫu nhiên độc lập với
manifest để kiểm chiều "rỗng khi và chỉ khi khớp".
"""

from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_analytics.view_catalog import diff_views
from dwh_analytics.view_manifest import ViewColumn, ViewManifest, ViewSpec

# Tên ngắn để catalog ngẫu nhiên đôi khi trùng manifest (kiểm cả chiều ngược của "khi và chỉ khi").
_VIEW_NAMES = ("v_a", "v_b", "v_c", "v_ab", "v_calendar", "v_x")
_COLUMN_NAMES = ("date_key", "member_code", "exec_qty", "a", "b", "c", "order_count", "full_date")
_TYPES = (
    "integer",
    "bigint",
    "smallint",
    "numeric",
    "numeric(20,6)",
    "boolean",
    "date",
    "character varying(10)",
    "character varying(20)",
    "timestamp(6) without time zone",
)
_MUTATIONS = ("drop_view", "add_view", "rename_column", "change_type", "swap_columns", "drop_last_column")

Catalog = dict[str, tuple[tuple[str, str], ...]]


@st.composite
def view_manifests(draw: st.DrawFn) -> ViewManifest:
    schema = draw(st.sampled_from(("mart", "mart_p4")))
    names = draw(st.lists(st.sampled_from(_VIEW_NAMES), min_size=1, max_size=4, unique=True))
    views = []
    for name in names:
        cols = draw(st.lists(st.sampled_from(_COLUMN_NAMES), min_size=1, max_size=6, unique=True))
        columns = tuple(ViewColumn(c, draw(st.sampled_from(_TYPES)), "mô tả") for c in cols)
        views.append(ViewSpec(name, (cols[0],), "ORDER", "mô tả", columns))
    return ViewManifest(schema=schema, migration="007_create_analytics_views.sql", views=tuple(views))


def expected_catalog(vm: ViewManifest) -> Catalog:
    return {v.name: tuple((c.name, c.type) for c in v.columns) for v in vm.views}


@st.composite
def mutated(draw: st.DrawFn, vm: ViewManifest) -> tuple[Catalog, str, str]:
    """Catalog khớp với đúng một đột biến; trả (catalog, loại đột biến, tên view bị ảnh hưởng)."""
    catalog = expected_catalog(vm)
    kinds = list(_MUTATIONS)
    if all(len(cols) < 2 for cols in catalog.values()):
        kinds.remove("swap_columns")
    if set(_VIEW_NAMES) <= set(catalog):
        kinds.remove("add_view")
    kind = draw(st.sampled_from(kinds))

    if kind == "add_view":
        name = draw(st.sampled_from([n for n in _VIEW_NAMES if n not in catalog]))
        cols = draw(st.lists(st.sampled_from(_COLUMN_NAMES), min_size=1, max_size=3, unique=True))
        catalog[name] = tuple((c, draw(st.sampled_from(_TYPES))) for c in cols)
        return catalog, kind, name

    if kind == "swap_columns":
        name = draw(st.sampled_from([n for n, cols in catalog.items() if len(cols) >= 2]))
    else:
        name = draw(st.sampled_from(sorted(catalog)))
    cols = list(catalog[name])

    if kind == "drop_view":
        del catalog[name]
        return catalog, kind, name
    if kind == "drop_last_column":
        cols.pop()
    elif kind == "rename_column":
        i = draw(st.integers(0, len(cols) - 1))
        new = draw(st.sampled_from([c for c in _COLUMN_NAMES if c != cols[i][0]] + [cols[i][0] + "_x"]))
        cols[i] = (new, cols[i][1])
    elif kind == "change_type":
        i = draw(st.integers(0, len(cols) - 1))
        new = draw(st.sampled_from([t for t in _TYPES if t != cols[i][1]]))
        cols[i] = (cols[i][0], new)
    else:  # swap_columns: tên cột duy nhất nên hoán đổi hai vị trí khác nhau luôn tạo khác biệt
        i, j = draw(st.lists(st.integers(0, len(cols) - 1), min_size=2, max_size=2, unique=True))
        cols[i], cols[j] = cols[j], cols[i]
    catalog[name] = tuple(cols)
    return catalog, kind, name


random_catalogs = st.dictionaries(
    st.sampled_from(_VIEW_NAMES),
    st.lists(
        st.tuples(st.sampled_from(_COLUMN_NAMES), st.sampled_from(_TYPES)), min_size=0, max_size=4
    ).map(tuple),
    max_size=4,
)


@st.composite
def scenarios(draw: st.DrawFn) -> tuple[ViewManifest, Catalog, str | None, str | None]:
    vm = draw(view_manifests())
    choice = draw(st.sampled_from(("match", "mutated", "random")))
    if choice == "match":
        return vm, expected_catalog(vm), None, None
    if choice == "mutated":
        catalog, kind, view = draw(mutated(vm))
        return vm, catalog, kind, view
    return vm, draw(random_catalogs), None, None


# Feature: dwh-phase4-analytics, Property 7: So catalog view với View_Manifest
@settings(max_examples=100, deadline=None)
@given(scenarios())
def test_diff_views_empty_iff_catalog_matches_and_names_mutated_view(scenario) -> None:
    """**Validates: Requirements 9.2**"""
    vm, catalog, kind, view = scenario
    diffs = diff_views(vm, catalog)

    matches = {k: tuple(v) for k, v in catalog.items()} == expected_catalog(vm)
    assert (diffs == []) == matches, (kind, view, diffs)

    # Mọi khác biệt nêu tên view dạng ``<schema>.<view>:`` của một view có ở manifest hoặc catalog.
    known = set(vm.names) | set(catalog)
    for d in diffs:
        assert any(d.startswith(f"{vm.schema}.{n}:") for n in known), d

    if kind is not None:
        assert not matches, (kind, view)
        assert any(d.startswith(f"{vm.schema}.{view}:") for d in diffs), (kind, view, diffs)

    # Hàm thuần: không đổi đầu vào, gọi lại cho cùng kết quả.
    assert diff_views(vm, catalog) == diffs
