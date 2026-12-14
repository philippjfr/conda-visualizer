import asyncio
import gzip
import io
import json
from datetime import date

import pytest

pytest.importorskip("rattler")

from conda_visualizer import cli as cli_module
from conda_visualizer import updates
from conda_visualizer.cli import main
from conda_visualizer.graph import DependencyGraph
from conda_visualizer.sources import load
from conda_visualizer.updates import (
    Availability,
    UpdateError,
    _is_prerelease,
    _version,
    apply_plan,
    fetch_availability,
    graph_channels,
    graph_platform,
    has_requested,
    is_stale,
    newer_available,
    outdated,
    plan_change,
    relax_spec,
    stale,
    with_availability,
)
from conda_visualizer.updates_panel import UpdatesPanel
from tests.conftest import make_channel

#: name -> {version: depends}. ``lib`` 2.0 needs base >=1 and a new ``helper`` and no
#: longer needs ``shim``; ``app`` 2.0 needs ``lib >=2``.
CHANNEL = {
    "base": {"0.1": [], "0.2": [], "1.0": [], "2.0rc1": []},
    "shim": {"1.0": []},
    "helper": {"1.0": []},
    "lib": {
        "1.0": ["base >=0.1,<1", "shim"],
        "1.5": ["base >=0.1,<1", "shim"],
        "2.0": ["base >=1,<1.5", "helper"],
    },
    "app": {"1.0": ["lib"], "2.0": ["lib >=2"]},
    "pinned": {"1.0": ["lib <2"]},
}


@pytest.fixture
def channel(tmp_path):
    return make_channel(
        tmp_path,
        {
            name: {version: ("0", depends) for version, depends in versions.items()}
            for name, versions in CHANNEL.items()
        },
    )


def installed(channel, packages, requested=("app",)):
    """The environment ``packages`` (name -> version) as a graph."""
    g = DependencyGraph(source="test", platform="linux-64")
    for name, version in packages.items():
        g.add_package(
            name,
            version=version,
            build="0",
            subdir="linux-64",
            url=f"{channel}/linux-64/{name}-{version}-0.conda",
            requested=name in requested,
        )
        for dep in CHANNEL[name][version]:
            g.add_dependency(name, dep.split()[0], dep)
    return g.finalize()


@pytest.fixture
def old(channel):
    return installed(channel, {"app": "1.0", "lib": "1.5", "base": "0.2", "shim": "1.0"})


def test_prerelease_detection():
    assert _is_prerelease(_version("3.15.0rc2"))
    assert _is_prerelease(_version("1.0b2"))
    assert _is_prerelease(_version("1.0.dev3"))
    assert not _is_prerelease(_version("1.1.1w"))
    assert not _is_prerelease(_version("2.0.post1"))


def test_channels_and_platform_come_from_the_graph(channel, old):
    assert graph_channels(old) == [channel]
    assert graph_platform(old) == "linux-64"


def test_availability_lists_stable_versions_newest_first(channel, old):
    found = fetch_availability(old)
    assert found.versions["base"] == ["1.0", "0.2", "0.1"]
    assert found.latest("lib") == "2.0"
    assert found.choices("base", "0.2") == ["1.0", "0.2", "0.1"]
    assert found.choices("base", "0.0.9")[-1] == "0.0.9"


def test_requested_only_marks_requested_packages(channel, old):
    found = fetch_availability(old)
    annotated = with_availability(old, found, requested_only=True)
    assert [row["name"] for row in outdated(annotated)] == ["app"]
    assert annotated.node("base")["latest"] == "1.0"


def test_versions_come_from_the_installed_channel(tmp_path, channel):
    other = make_channel(tmp_path / "other", {"lib": {"9.0": ("0", [])}})
    g = installed(channel, {"app": "1.0", "lib": "1.5", "base": "0.2", "shim": "1.0"})
    found = fetch_availability(g, channels=[channel, other])
    # lib 9.0 exists, but only in a channel lib was not installed from.
    assert found.latest("lib") == "2.0"


def test_with_availability_marks_outdated(channel, old):
    annotated = with_availability(old, fetch_availability(old))
    assert annotated.node("lib")["latest"] == "2.0"
    assert annotated.node("lib")["outdated"] is True
    assert annotated.node("shim")["outdated"] is False
    assert [row["name"] for row in outdated(annotated)] == ["app", "base", "lib"]
    assert "latest" not in old.node("lib")


def test_plan_moves_only_what_the_new_version_needs(channel, old):
    plan = plan_change(old, {"lib": "2.0"})
    kinds = {name: change.kind for name, change in plan.changes.items()}
    assert kinds == {"lib": "upgrade", "base": "upgrade", "helper": "add", "shim": "remove"}
    assert plan.changes["base"].describe() == "base 0.2 -> 1.0"
    assert "app" not in plan.changes
    assert plan.counts()["upgrade"] == 2
    assert [row["name"] for row in plan.rows()][:2] == ["base", "lib"]


def test_plan_downgrade(channel, old):
    plan = plan_change(old, {"base": "0.1"})
    assert {n: c.kind for n, c in plan.changes.items()} == {"base": "downgrade"}


def test_update_all_ignores_the_installed_versions(channel, old):
    plan = plan_change(old, update_all=True)
    assert plan.changes["app"].new_version == "2.0"
    assert plan.changes["lib"].new_version == "2.0"
    assert plan.changes["base"].new_version == "1.0"


def test_unsolvable_change_is_reported(channel):
    g = installed(
        channel,
        {"app": "1.0", "pinned": "1.0", "lib": "1.5", "base": "0.2", "shim": "1.0"},
        requested=("app", "pinned"),
    )
    with pytest.raises(UpdateError, match=r"No solution for lib 2\.0"):
        plan_change(g, {"lib": "2.0"})


def test_unknown_target(channel, old):
    with pytest.raises(UpdateError, match="nope"):
        plan_change(old, {"nope": "1"})


def test_apply_plan_marks_nodes_and_rewires_edges(channel, old):
    annotated = with_availability(old, fetch_availability(old))
    merged = apply_plan(annotated, plan_change(annotated, {"lib": "2.0"}))
    nodes = dict(merged.graph.nodes(data=True))
    assert nodes["lib"]["change"] == "upgrade"
    assert nodes["lib"]["old_version"] == "1.5"
    assert nodes["lib"]["target"] is True
    assert nodes["lib"]["outdated"] is False
    assert nodes["base"]["version"] == "1.0"
    assert nodes["helper"]["change"] == "add"
    assert nodes["shim"]["change"] == "remove"
    assert "change" not in nodes["app"]
    assert set(merged.graph.successors("lib")) == {"base", "helper"}
    # The graph the plan was applied to is untouched.
    assert annotated.node("lib")["version"] == "1.5"
    assert "change" not in annotated.node("lib")
    elements = {n["id"]: n for n in merged.to_elements()["nodes"]}
    assert elements["lib"]["change"] == "upgrade"
    assert elements["lib"]["old_version"] == "1.5"


def test_requested_spec_is_kept_for_unchanged_packages(channel):
    g = installed(channel, {"app": "1.0", "lib": "1.5", "base": "0.2", "shim": "1.0"})
    g.graph.nodes["app"]["requested_spec"] = "app <2"
    plan = plan_change(g, {"base": "0.1"})
    assert "app" not in plan.changes
    plan = plan_change(g, update_all=True)
    assert "app" not in plan.changes


def test_panel_flow(channel, old):
    panel = UpdatesPanel(channels=[channel])
    panel.reset(old)
    assert [n for n in panel.param.package.objects if n] == ["app", "base", "lib", "shim"]
    assert panel.current is old

    panel.selected = "lib"
    assert panel.package == "lib"
    assert panel.param.version.objects == {"1.5 (installed)": "1.5"}

    panel.check_latest()
    assert panel.current.node("lib")["latest"] == "2.0"
    assert panel.version == "2.0"
    assert list(panel.param.version.objects.items())[:2] == [
        ("2.0 (latest)", "2.0"),
        ("1.5 (installed)", "1.5"),
    ]
    # app was asked for, so the marker can be limited to it, but every package is marked
    # by default and the count always covers all of them.
    assert panel._scope.visible
    assert panel.scope == "all"
    assert "3 of 4 packages" in panel._summary.object
    assert panel.current.node("base")["outdated"] is True
    panel.scope = "requested"
    assert "3 of 4 packages" in panel._summary.object
    assert "1 of the 1 packages you asked for" in panel._summary.object
    assert panel.current.node("app")["outdated"] is True
    assert panel.current.node("base")["outdated"] is False
    assert newer_available(panel.current.node("base"))

    panel.preview()
    assert panel.plan is not None
    assert panel.current.node("helper")["change"] == "add"
    assert list(panel.table.value["name"]) == ["base", "lib", "helper", "shim"]
    assert "2 upgraded, 1 added, 1 removed" in panel._summary.object

    panel.clear()
    assert panel.plan is None
    assert "change" not in panel.current.node("lib")
    assert panel.current.node("lib")["latest"] == "2.0"
    assert panel.table.value.empty

    panel.package = "base"
    panel.version = "0.2"
    panel.preview()
    assert panel.plan is None
    assert "changes nothing" in panel._package_status.object


def test_panel_marks_everything_without_a_record_of_requested_packages(channel):
    # A DOT export or lockfile records no requests; "requested" would mean the leaves.
    graph = installed(channel, {"app": "1.0", "lib": "1.5", "base": "0.2", "shim": "1.0"}, ())
    assert not has_requested(graph)
    panel = UpdatesPanel(channels=[channel], scope="requested")
    panel.reset(graph)
    assert panel.scope == "all" and not panel._scope.visible
    panel.check_latest()
    assert panel.current.node("base")["outdated"] is True
    assert "3 of 4 packages" in panel._summary.object


def test_panel_has_no_preview_all():
    panel = UpdatesPanel()
    assert not hasattr(panel, "_update_all")
    assert not hasattr(panel, "preview_update_all")


def test_background_check_spins_both_refresh_buttons(channel, old):
    panel = UpdatesPanel(channels=[channel])
    panel.reset(old)
    seen = []
    fetch = panel._fetch

    def watch():
        seen.append((panel._check.loading, panel._package_check.loading, panel._summary.object))
        return fetch()

    panel._fetch = watch
    asyncio.run(panel.check_latest_async())
    assert seen == [(True, True, "Looking up the newest versions on the channels…")]
    assert not panel._check.loading and not panel._package_check.loading
    assert panel.availability is not None


def test_background_check_reports_failures_without_raising(old):
    panel = UpdatesPanel(channels=["file:///does/not/exist"])
    panel.reset(old)
    asyncio.run(panel.check_latest_async())
    assert panel._status.visible and "Could not read the channels" in panel._status.object
    assert "Could not reach the channels" in panel._package_hint.object


def test_panel_reports_unreachable_channels(old):
    panel = UpdatesPanel(channels=["file:///does/not/exist"])
    panel.reset(old)
    with pytest.raises(UpdateError, match="Could not read the channels"):
        panel.check_latest()


@pytest.fixture
def prefix(tmp_path, channel):
    meta = tmp_path / "env" / "conda-meta"
    meta.mkdir(parents=True)
    for name, version in {"app": "1.0", "lib": "1.5", "base": "0.2", "shim": "1.0"}.items():
        record = {
            "name": name,
            "version": version,
            "build": "0",
            "depends": CHANNEL[name][version],
            "channel": f"{channel}/linux-64",
            "subdir": "linux-64",
            "url": f"{channel}/linux-64/{name}-{version}-0.conda",
        }
        (meta / f"{name}-{version}-0.json").write_text(json.dumps(record))
    (meta / "history").write_text("# update specs: ['app']\n")
    return tmp_path / "env"


def test_cli_outdated(prefix, capsys):
    main(["outdated", "-p", str(prefix), "--json"])
    rows = json.loads(capsys.readouterr().out)
    assert rows == [
        {"name": "app", "version": "1.0", "latest": "2.0"},
        {"name": "base", "version": "0.2", "latest": "1.0"},
        {"name": "lib", "version": "1.5", "latest": "2.0"},
    ]


def test_cli_plan(prefix, capsys):
    main(["plan", "-p", str(prefix), "lib==2.0"])
    out = capsys.readouterr().out.splitlines()
    assert out[0].split() == ["upgrade", "base", "0.2", "->", "1.0"]
    assert any(line.startswith("add") and "helper" in line for line in out)
    assert any(line.startswith("remove") and "shim" in line for line in out)


def test_cli_plan_rejects_malformed_pins(prefix):
    with pytest.raises(SystemExit):
        main(["plan", "-p", str(prefix), "lib"])


def test_cli_convert_marks_changes(prefix, tmp_path):
    out = tmp_path / "plan.json"
    main(["convert", str(prefix), "--set", "lib=2.0", "--latest", "-o", str(out)])
    nodes = {n["id"]: n for n in json.loads(out.read_text())["nodes"]}
    assert nodes["lib"]["change"] == "upgrade"
    assert nodes["lib"]["old_version"] == "1.5"
    assert nodes["helper"]["change"] == "add"
    assert nodes["app"]["latest"] == "2.0"


def test_build_pins_in_requested_specs_do_not_block_changes(channel):
    g = installed(channel, {"app": "1.0", "lib": "1.5", "base": "0.2", "shim": "1.0"})
    # conda records exact installs like these; the double == form even parses to a build of "=0".
    g.graph.nodes["app"]["requested_spec"] = "app==1.0==0"
    g.graph.nodes["lib"].update(requested=True, requested_spec="lib==1.5=0")
    plan = plan_change(g, {"lib": "2.0"})
    assert plan.changes["lib"].new_version == "2.0"
    assert "app" not in plan.changes
    assert plan_change(g, {"base": "0.1"}).changes["base"].kind == "downgrade"


def test_relax_spec():
    assert relax_spec("numpy") == "numpy"
    assert relax_spec("numpy >=1.2,<2") == "numpy >=1.2,<2"
    assert relax_spec("numpy==1.2=py313_0") == "numpy"
    assert relax_spec("numpy==1.2==py313_0") == "numpy"
    assert relax_spec("python=3.13=*_cp313") == "python"
    assert relax_spec("pkg[version='>=2']") == "pkg[version='>=2']"
    assert relax_spec("not a [ spec") == "not"


# Recency --------------------------------------------------------------------


@pytest.fixture
def dated_channel(tmp_path):
    """``lib`` 2.0 was rebuilt in 2026 and last released long ago otherwise."""
    return make_channel(
        tmp_path,
        {
            name: {version: ("0", depends) for version, depends in versions.items()}
            for name, versions in CHANNEL.items()
        },
        timestamps={
            ("lib", "1.5"): "2019-01-01",
            ("lib", "2.0"): "2026-05-01",
            ("base", "1.0"): "2020-06-15",
            ("app", "2.0"): "2021-02-01",
        },
    )


def test_released_is_the_newest_version_date(dated_channel, monkeypatch):
    monkeypatch.setattr(updates, "fetch_pypi", lambda names: {})
    graph = installed(dated_channel, {"app": "1.0", "lib": "1.5", "base": "0.2", "shim": "1.0"})
    availability = fetch_availability(graph)
    assert availability.released == {"lib": "2026-05-01", "base": "2020-06-15", "app": "2021-02-01"}
    annotated = with_availability(graph, availability)
    # The installed lib is from 2019, but the project released 2.0 recently, so it is not stale.
    assert annotated.node("lib")["released"] == "2026-05-01"
    assert stale(annotated, 24, today=date(2026, 12, 3)) == ["app", "base"]
    assert stale(annotated, 72, today=date(2026, 12, 3)) == ["base"]
    assert stale(annotated, 0, today=date(2026, 12, 3)) == []


@pytest.mark.parametrize(
    ("released", "months", "expected"),
    [
        ("2024-12-03", 24, True),
        ("2024-12-04", 24, False),
        ("2026-11-30", 1, False),
        ("2026-11-03", 1, True),
        (None, 24, False),
        ("not a date", 24, False),
    ],
)
def test_is_stale_counts_whole_months(released, months, expected):
    assert is_stale(released, months, today=date(2026, 12, 3)) is expected


def test_pypi_packages_get_release_dates_and_newer_versions(venv, monkeypatch):
    calls = []

    def fake(names):
        calls.append(names)
        return {"pyarrow": {"version": "18.0.0", "released": "2022-03-01"}}

    monkeypatch.setattr(updates, "fetch_pypi", fake)
    graph = load(venv)
    annotated = with_availability(graph, fetch_availability(graph, channels=["conda-forge"]))
    assert calls == [["numpy", "pip", "pyarrow", "scipy"]]
    node = annotated.node("pyarrow")
    assert node["released"] == "2022-03-01"
    assert node["latest"] == "18.0.0" and node["outdated"]
    assert outdated(annotated) == [{"name": "pyarrow", "version": "17.0.0", "latest": "18.0.0"}]
    # Vendored libraries are not packages and get no lookups.
    assert "released" not in annotated.node("libgfortran")


def test_pypi_lookup_reads_the_json_api(monkeypatch):
    payload = {
        "info": {"version": "2.0"},
        "urls": [
            {"upload_time_iso_8601": "2024-04-02T10:00:00Z"},
            {"upload_time_iso_8601": "2024-04-01T09:00:00Z"},
        ],
    }

    class Response(io.BytesIO):
        def __init__(self, body, encoding=None):
            super().__init__(body)
            self.headers = {"Content-Encoding": encoding} if encoding else {}

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    seen = []

    def urlopen(request, timeout):
        seen.append((request.full_url, request.get_header("Accept-encoding")))
        if "missing" in request.full_url:
            raise OSError("404")
        body = json.dumps(payload).encode()
        # PyPI compresses when asked; one plain answer checks that both are read.
        if "plain" in request.full_url:
            return Response(body)
        return Response(gzip.compress(body), "gzip")

    monkeypatch.setattr(updates.urllib.request, "urlopen", urlopen)
    found = updates.fetch_pypi(["requests", "plain", "missing"])
    expected = {"version": "2.0", "released": "2024-04-01", "versions": ["2.0"]}
    assert found == {"requests": expected, "plain": expected}
    assert ("https://pypi.org/pypi/requests/json", "gzip") in seen


def test_released_survives_dot_round_trip(dated_channel, monkeypatch):
    monkeypatch.setattr(updates, "fetch_pypi", lambda names: {})
    graph = installed(dated_channel, {"app": "1.0", "lib": "1.5", "base": "0.2", "shim": "1.0"})
    annotated = with_availability(graph, fetch_availability(graph))
    reloaded = load(annotated.to_dot().encode(), filename="graph.dot")
    assert reloaded.node("base")["released"] == "2020-06-15"


def test_cli_stale(prefix, monkeypatch, capsys):
    def fake(graph, channels=None, platform=None):
        return Availability(released={"app": "2020-01-01", "lib": "2026-01-01"})

    monkeypatch.setattr(cli_module, "fetch_availability", fake)
    main(["stale", "-p", str(prefix), "--months", "24", "--json"])
    assert json.loads(capsys.readouterr().out) == [{"name": "app", "released": "2020-01-01"}]
