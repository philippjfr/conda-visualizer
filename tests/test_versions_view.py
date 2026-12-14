import pytest

from conda_visualizer.graph import DependencyGraph
from conda_visualizer.updates import Availability, _pypi_releases, with_availability
from conda_visualizer.versions_view import VersionsView, versions_table


def env() -> DependencyGraph:
    g = DependencyGraph(source="test")
    g.add_package("app", version="1.0", kind="conda", channel="conda-forge", requested=True)
    g.add_package("lib", version="1.5", kind="conda", channel="conda-forge")
    g.add_package("base", version="1.0", kind="conda", channel="conda-forge")
    g.add_package("boto3", version="1.28.54", kind="pypi", requested=True)
    g.add_dependency("app", "lib")
    g.add_dependency("lib", "base")
    g.add_dependency("boto3", "lib")
    return g.finalize()


AVAILABLE = Availability(
    versions={
        "app": ["1.0"],
        "lib": ["2.1", "2.0", "1.6", "1.5"],
        "base": ["1.0"],
        "boto3": ["1.44.23", "1.44.22", "1.28.55", "1.28.54"],
    },
    released={"app": "2026-11-01", "lib": "2026-10-01", "base": "2015-03-01"},
)


def test_behind_counts_newer_releases():
    graph = with_availability(env(), AVAILABLE)
    assert graph.node("lib")["behind"] == 3
    assert graph.node("app")["behind"] == 0
    assert graph.node("boto3")["behind"] == 3


def test_behind_counts_unlisted_versions_by_comparison():
    # The installed version was yanked, so it is not in the list.
    available = Availability(versions={**AVAILABLE.versions, "lib": ["2.1", "2.0", "1.4"]})
    graph = with_availability(env(), available)
    assert graph.node("lib")["behind"] == 2


def test_table_lists_packages_most_behind_first():
    frame = versions_table(with_availability(env(), AVAILABLE), stale_months=24)
    assert list(frame["name"]) == ["boto3", "lib", "app", "base"]
    rows = frame.set_index("name")
    assert rows.loc["boto3", "ecosystem"] == "pip"
    assert rows.loc["boto3", "channel"] == "PyPI"
    assert rows.loc["lib", "latest"] == "2.1"
    assert rows.loc["app", "scope"] == "Direct"
    assert rows.loc["lib", "scope"] == "Transitive"
    assert rows.loc["base", "abandoned"] and not rows.loc["lib", "abandoned"]


def test_table_before_lookup_leaves_freshness_unknown():
    frame = versions_table(env())
    assert frame["behind"].isna().all()
    assert (frame["latest"] == "").all()


@pytest.mark.parametrize(
    ("toggle", "expected"),
    [
        ({}, ["boto3", "lib"]),
        ({"hide_current": False}, ["boto3", "lib", "app", "base"]),
        ({"hide_current": False, "hide_transitive": True}, ["boto3", "app"]),
        ({"hide_current": False, "hide_pip": True}, ["lib", "app", "base"]),
        ({"hide_current": False, "hide_conda": True}, ["boto3"]),
        ({"hide_current": False, "abandoned_only": True}, ["base"]),
    ],
)
def test_view_toggles_filter_rows(toggle, expected):
    view = VersionsView(**toggle)
    view.update(with_availability(env(), AVAILABLE), stale_months=24)
    assert list(view._table.value["name"]) == expected


def test_view_keeps_rows_until_versions_are_known():
    view = VersionsView()
    view.update(env())
    # Hiding up-to-date packages would hide everything before the lookup lands.
    assert len(view._table.value) == 4
    assert view._hint_box.visible


def test_view_summary_counts():
    view = VersionsView()
    view.update(with_availability(env(), AVAILABLE), stale_months=24)
    assert "<b>4</b> packages" in view._summary.object
    assert "<b>2</b> behind" in view._summary.object
    assert "<b>1</b> stale" in view._summary.object


def test_pypi_releases_skip_prereleases_and_yanked():
    releases = {
        "2.0": [{"yanked": False}],
        "2.1rc1": [{"yanked": False}],
        "1.9": [{"yanked": True}],
        "1.8": [{"yanked": False}],
        "not-a-version": [],
    }
    assert _pypi_releases(releases, "2.0") == ["2.0", "1.8"]
    assert _pypi_releases({}, "2.0") == ["2.0"]
