from datetime import date

import pytest

pytest.importorskip("playwright")

import panel as pn
from panel.tests.util import serve_component, wait_until
from playwright.sync_api import expect

from conda_visualizer import app as app_module
from conda_visualizer.app import Explorer
from conda_visualizer.component import CytoscapeGraph
from conda_visualizer.export import export_html
from conda_visualizer.sources import load
from tests.conftest import make_channel

pytestmark = pytest.mark.ui

ELEMENTS = {
    "nodes": [
        {"id": "app", "label": "app", "version": "1.0", "in": 0, "out": 2, "requested": True},
        {"id": "lib", "label": "lib", "version": "1.5", "in": 1, "out": 1},
        {"id": "libextra", "label": "libextra", "in": 1, "out": 0},
        {"id": "base", "label": "base", "in": 1, "out": 0},
        {"id": "other", "label": "other", "in": 0, "out": 0},
    ],
    "edges": [
        {"source": "app", "target": "lib", "spec": "lib >=1"},
        {"source": "lib", "target": "base", "spec": "base"},
        {"source": "app", "target": "libextra", "spec": "libextra"},
    ],
}


@pytest.fixture(autouse=True)
def cleanup():
    yield
    pn.state.kill_all_servers()
    pn.state._indicators.clear()


def cy(page, expr):
    """Evaluate ``expr`` with ``cy`` bound to the Cytoscape instance."""
    script = f"(el) => {{ const cy = el._cy; return {expr}; }}"
    return page.locator(".cy-container").evaluate(script)


def emit(page, event, node=None):
    """Emit a Cytoscape event on ``node`` (or the core).

    The return value is discarded on purpose: ``emit`` returns the Cytoscape
    object, and Playwright serializing that object graph exhausts the page heap.
    """
    target = f"cy.$id('{node}')" if node else "cy"
    cy(page, f"({target}.emit('{event}'), null)")


def wait_for_nodes(page, n):
    wait_until(lambda: cy(page, "cy.nodes().length") == n, page)


def test_renders_elements_and_updates(page):
    graph = CytoscapeGraph(elements=ELEMENTS, height=500, width=800)
    serve_component(page, graph)
    wait_for_nodes(page, 5)
    assert cy(page, "cy.edges().length") == 3
    graph.elements = {"nodes": ELEMENTS["nodes"][:2], "edges": ELEMENTS["edges"][:1]}
    wait_for_nodes(page, 2)


def test_tap_selects_and_highlights(page):
    graph = CytoscapeGraph(elements=ELEMENTS, height=500, width=800, show_details=True)
    serve_component(page, graph)
    wait_for_nodes(page, 5)
    emit(page, "tap", "lib")
    wait_until(lambda: graph.selected == "lib", page)
    assert cy(page, "cy.$('.depends').nodes().map(n => n.id())") == ["base"]
    assert cy(page, "cy.$('.whoneeds').nodes().map(n => n.id())") == ["app"]
    assert sorted(cy(page, "cy.$('node.faded').map(n => n.id())")) == ["libextra", "other"]
    expect(page.locator(".cy-card")).to_contain_text("Depends on (1)")

    graph.highlight = "depends"
    wait_until(lambda: cy(page, "cy.$('.whoneeds').length") == 0, page)

    emit(page, "tap")
    wait_until(lambda: graph.selected is None, page)
    assert cy(page, "cy.$('.faded').length") == 0


def test_python_selection_reaches_js(page):
    graph = CytoscapeGraph(elements=ELEMENTS, height=500, width=800)
    serve_component(page, graph)
    wait_for_nodes(page, 5)
    graph.selected = "base"
    wait_until(lambda: cy(page, "cy.$('.focus').map(n => n.id())") == ["base"], page)


def test_toolbar_search_cycles_matches(page):
    graph = CytoscapeGraph(elements=ELEMENTS, height=500, width=800)
    serve_component(page, graph)
    wait_for_nodes(page, 5)
    search = page.locator(".cy-search")
    search.fill("lib")
    wait_until(lambda: graph.search == "lib", page)
    expect(page.locator(".cy-count")).to_have_text("2 matches")
    # Exact and prefix matches rank first; Enter steps through them.
    search.press("Enter")
    wait_until(lambda: graph.selected == "lib", page)
    search.press("Enter")
    wait_until(lambda: graph.selected == "libextra", page)
    search.press("Shift+Enter")
    wait_until(lambda: graph.selected == "lib", page)
    search.press("Escape")
    wait_until(lambda: graph.search == "" and graph.selected is None, page)


def test_python_search_reaches_js(page):
    graph = CytoscapeGraph(elements=ELEMENTS, height=500, width=800)
    serve_component(page, graph)
    wait_for_nodes(page, 5)
    graph.search = "bas"
    expect(page.locator(".cy-search")).to_have_value("bas")
    wait_until(lambda: cy(page, "cy.$('.match').map(n => n.id())") == ["base"], page)


def test_toolbar_controls_sync(page):
    graph = CytoscapeGraph(elements=ELEMENTS, height=500, width=900)
    serve_component(page, graph)
    wait_for_nodes(page, 5)
    page.locator(".cy-toolbar select").nth(0).select_option("grid")
    wait_until(lambda: graph.layout == "grid", page)
    # Direction only applies to the hierarchical layouts.
    expect(page.locator(".cy-toolbar select").nth(1)).to_be_disabled()
    page.locator(".cy-toolbar select").nth(0).select_option("dagre")
    page.locator(".cy-toolbar select").nth(1).select_option("LR")
    wait_until(lambda: graph.rank_dir == "LR", page)
    graph.toolbar = False
    expect(page.locator(".cy-toolbar")).to_be_hidden()


def test_click_lands_after_graph_moves(page):
    spacer = pn.Spacer(height=0, width=10)
    graph = CytoscapeGraph(elements=ELEMENTS, height=400, width=800, toolbar=False)
    serve_component(page, pn.Column(spacer, graph))
    wait_for_nodes(page, 5)
    box = page.locator(".cy-container").bounding_box()
    # Hovering makes Cytoscape cache the container position.
    page.mouse.move(box["x"] + 50, box["y"] + 50)
    top = box["y"]
    # Moving the graph without a window scroll or resize leaves that cache stale.
    spacer.height = 200
    wait_until(lambda: page.locator(".cy-container").bounding_box()["y"] > top + 150, page)
    x, y = page.locator(".cy-container").evaluate("""(el) => {
      const cy = el._cy, n = cy.$id('base');
      cy.zoom(1); cy.center(n);
      const r = el.getBoundingClientRect(), p = n.renderedPosition();
      return [r.left + p.x, r.top + p.y];
    }""")
    page.mouse.click(x, y)
    wait_until(lambda: graph.selected == "base", page)


def _node_center(page, node):
    return page.locator(".cy-container").evaluate(f"""(el) => {{
      const cy = el._cy, n = cy.$id('{node}');
      cy.zoom(1); cy.center(n);
      const r = el.getBoundingClientRect(), p = n.renderedPosition();
      return [r.left + p.x, r.top + p.y];
    }}""")


def test_hover_tooltip_after_graph_moves(page):
    spacer = pn.Spacer(height=0, width=10)
    graph = CytoscapeGraph(elements=ELEMENTS, height=400, width=800, toolbar=False)
    serve_component(page, pn.Column(spacer, graph))
    wait_for_nodes(page, 5)
    box = page.locator(".cy-container").bounding_box()
    page.mouse.move(box["x"] + 50, box["y"] + 50)
    page.mouse.move(5, 5)
    spacer.height = 200
    wait_until(lambda: page.locator(".cy-container").bounding_box()["y"] > box["y"] + 150, page)
    # The hover target and tooltip must follow the graph to its new position.
    x, y = _node_center(page, "base")
    page.mouse.move(x, y)
    tooltip = page.locator(".cy-tooltip")
    expect(tooltip.locator(".cy-tt-title")).to_have_text("base")
    tip = tooltip.bounding_box()
    assert abs(tip["x"] - (x + 14)) < 3 and abs(tip["y"] - (y + 14)) < 3


def test_tooltip_follows_pointer_and_hides_on_leave(page):
    graph = CytoscapeGraph(elements=ELEMENTS, height=400, width=800, toolbar=False)
    serve_component(page, graph)
    wait_for_nodes(page, 5)
    x, y = _node_center(page, "libextra")
    page.mouse.move(x - 10, y)
    tooltip = page.locator(".cy-tooltip")
    expect(tooltip).to_be_visible()
    start = tooltip.bounding_box()["x"]
    page.mouse.move(x + 10, y)
    wait_until(lambda: abs(tooltip.bounding_box()["x"] - (start + 20)) < 3, page)
    # Leaving in one move skips Cytoscape's mouseout.
    page.mouse.move(2, 2)
    expect(tooltip).to_be_hidden()
    page.mouse.move(x, y)
    expect(tooltip).to_be_visible()


def test_isolate(page):
    graph = CytoscapeGraph(elements=ELEMENTS, height=500, width=900, selected="lib")
    serve_component(page, graph)
    wait_for_nodes(page, 5)
    page.get_by_role("button", name="Isolate").click()
    wait_until(lambda: cy(page, "cy.nodes(':visible').length") == 3, page)
    page.get_by_role("button", name="Show all").click()
    wait_until(lambda: cy(page, "cy.nodes(':visible').length") == 5, page)


def test_dblclick_and_export(page):
    graph = CytoscapeGraph(elements=ELEMENTS, height=500, width=900, filename="deps")
    clicked = []
    graph.on_dblclick(clicked.append)
    serve_component(page, graph)
    wait_for_nodes(page, 5)
    emit(page, "dbltap", "base")
    wait_until(lambda: clicked == ["base"], page)
    with page.expect_download() as download:
        page.get_by_role("button", name="SVG").click()
    assert download.value.suggested_filename == "deps.svg"
    with page.expect_download() as download:
        graph.export("png")
    assert download.value.suggested_filename == "deps.png"


def test_explorer_app(page, prefix, monkeypatch):
    monkeypatch.setattr(app_module, "discovered_environments", lambda: {})
    explorer = Explorer(source=str(prefix))
    serve_component(page, explorer)
    n = len(explorer.view)
    wait_for_nodes(page, n)
    explorer.focus = "base"
    wait_until(lambda: cy(page, "cy.nodes().length") == len(explorer.view) < n, page)
    emit(page, "tap", "lib")
    wait_until(lambda: explorer._details.title.object == "lib", page)
    expect(page.locator(".head", has_text="Depends on")).to_be_visible()
    emit(page, "dbltap", "app")
    wait_until(lambda: explorer.focus == "app", page)


def test_static_export_works_without_server(page, prefix, tmp_path):
    path = export_html(load(prefix), tmp_path / "graph.html")
    page.goto(path.as_uri())
    wait_until(lambda: page.locator(".cy-container").count() == 1, page, timeout=15000)
    wait_for_nodes(page, len(load(prefix)))
    search = page.locator(".cy-search")
    search.fill("lib")
    search.press("Enter")
    wait_until(lambda: cy(page, "cy.$(':selected').map(n => n.id())") == ["lib"], page)
    expect(page.locator(".cy-card")).to_contain_text("Needed by (3)")
    page.get_by_role("button", name="Isolate").click()
    wait_until(lambda: cy(page, "cy.nodes(':visible').length") < len(load(prefix)), page)


def test_explorer_html_download_is_self_contained(page, prefix, monkeypatch, tmp_path):
    monkeypatch.setattr(app_module, "discovered_environments", lambda: {})
    explorer = Explorer(source=str(prefix))
    serve_component(page, explorer)
    wait_for_nodes(page, len(explorer.view))
    page.get_by_role("button", name="Export").click()
    with page.expect_download() as download:
        page.get_by_role("menuitem", name="Interactive HTML").click()
    assert download.value.suggested_filename == "env.html"
    saved = tmp_path / "saved.html"
    download.value.save_as(saved)

    # Saved from a server session, the page must not reference server-relative assets.
    assert "components/conda_visualizer" not in saved.read_text()
    exported = page.context.new_page()
    failed = []
    exported.on("requestfailed", lambda request: failed.append(request.url))
    exported.goto(saved.as_uri())
    wait_until(lambda: exported.locator(".cy-container").count() == 1, exported, timeout=15000)
    expect(exported.locator(".cy-toolbar")).to_have_css("display", "flex")
    assert failed == []


def test_export_menu_downloads_dot(page, prefix, monkeypatch):
    monkeypatch.setattr(app_module, "discovered_environments", lambda: {})
    explorer = Explorer(source=str(prefix))
    serve_component(page, explorer)
    wait_for_nodes(page, len(explorer.view))
    page.get_by_role("button", name="Export").click()
    with page.expect_download() as download:
        page.get_by_role("menuitem", name="DOT (Graphviz)").click()
    assert download.value.suggested_filename == "env.dot"
    assert '"lib" -> "base"' in download.value.path().read_text()


def test_explorer_details_panel_follows_selection(page, prefix, monkeypatch):
    monkeypatch.setattr(app_module, "discovered_environments", lambda: {})
    explorer = Explorer(source=str(prefix))
    serve_component(page, explorer)
    wait_for_nodes(page, len(explorer.view))
    # Nothing selected: the environment summary, and no floating card over the graph.
    expect(page.get_by_text("Most needed")).to_be_visible()
    expect(page.locator(".cy-card")).to_be_hidden()
    emit(page, "tap", "base")
    expect(page.locator(".head", has_text="Needed by")).to_be_visible()
    wait_until(lambda: explorer._details.title.object == "base", page)
    page.get_by_role("button", name="Focus", exact=True).click()
    wait_until(lambda: explorer.focus == "base", page)
    wait_until(lambda: cy(page, "cy.$('.focus').map(n => n.id())") == ["base"], page)
    # Clicking a related package in the list selects it.
    page.get_by_text("lib", exact=True).first.click()
    wait_until(lambda: explorer._graph.selected == "lib", page)
    page.get_by_role("button", name="Isolate").click()
    wait_until(lambda: explorer._graph.isolated, page)
    wait_until(lambda: cy(page, "cy.nodes(':visible').length") < len(explorer.view), page)


def chain(n):
    """A path of ``n`` packages, which dagre lays out as a long line."""
    nodes = [
        {"id": f"p{i}", "label": f"p{i}", "in": int(i > 0), "out": int(i < n - 1)} for i in range(n)
    ]
    edges = [{"source": f"p{i}", "target": f"p{i + 1}"} for i in range(n - 1)]
    return {"nodes": nodes, "edges": edges}


def star(n):
    """One package needed by ``n`` others: a wide, one-rank-deep graph."""
    nodes = [{"id": "core", "label": "core", "in": n, "out": 0}]
    nodes += [{"id": f"user{i}", "label": f"user{i}", "in": 0, "out": 1} for i in range(n)]
    edges = [{"source": f"user{i}", "target": "core"} for i in range(n)]
    return {"nodes": nodes, "edges": edges}


def test_auto_layout_is_elk_in_the_chosen_direction(page):
    graph = CytoscapeGraph(elements=chain(6), height=400, width=1000)
    serve_component(page, graph)
    wait_for_nodes(page, 6)
    root = page.locator(".cy-container").locator("xpath=..")
    wait_until(lambda: root.get_attribute("data-layout") == "elk-NETWORK_SIMPLEX", page)
    # The direction applies to auto, since it is ELK below the size limit.
    expect(page.locator(".cy-toolbar select").nth(1)).to_be_enabled()
    graph.layout = "grid"
    expect(page.locator(".cy-toolbar select").nth(1)).to_be_disabled()


@pytest.mark.parametrize("layout", ["elk", "dagre"])
def test_hierarchies_put_dependents_after_their_dependencies(page, layout):
    # p0 depends on p1, ..., p4 on p5: p0 is the leaf, the package that was installed.
    graph = CytoscapeGraph(elements=chain(6), layout=layout, height=500, width=800)
    serve_component(page, graph)
    wait_for_nodes(page, 6)
    position = "cy.$id('{}').position('{}')"
    wait_until(
        lambda: cy(page, position.format("p0", "y")) > cy(page, position.format("p5", "y")), page
    )
    graph.rank_dir = "LR"
    wait_until(
        lambda: cy(page, position.format("p0", "x")) > cy(page, position.format("p5", "x")), page
    )


def test_auto_layout_uses_fcose_for_large_graphs(page):
    graph = CytoscapeGraph(elements=star(320), height=400, width=600)
    serve_component(page, graph)
    wait_for_nodes(page, 321)
    root = page.locator(".cy-container").locator("xpath=..")
    wait_until(lambda: root.get_attribute("data-layout") == "fcose", page)
    # Chosen from the size alone, without trial layouts.
    assert int(root.get_attribute("data-layout-ms")) < 1500


def test_wide_graphs_switch_to_the_overview_style(page):
    graph = CytoscapeGraph(elements=star(150), height=400, width=600)
    serve_component(page, graph)
    wait_for_nodes(page, 151)
    root = page.locator(".cy-container").locator("xpath=..")
    # 151 packages but 150 edges: small enough for ELK, which is too wide to label here.
    wait_until(lambda: (root.get_attribute("data-layout") or "").startswith("elk"), page)
    # Too far out for labels: the overview style replaces the boxes.
    wait_until(lambda: root.get_attribute("data-overview") == "1", page)
    assert cy(page, "cy.$id('core').hasClass('overview')")
    assert cy(page, "cy.$id('core').style('shape')") == "ellipse"
    # Landmarks (the hub and leaves) keep a label, sized in screen pixels.
    assert cy(page, "cy.$id('core').style('label')") == "core"
    font = cy(page, "parseFloat(cy.$id('core').style('font-size')) * cy.zoom()")
    assert font == pytest.approx(12, rel=0.05)
    # Zooming in restores the labelled boxes.
    cy(page, "(cy.zoom({level: 1, position: cy.$id('core').position()}), null)")
    wait_until(lambda: root.get_attribute("data-overview") == "0", page)
    assert cy(page, "cy.$id('core').style('shape')") == "round-rectangle"


def test_fit_does_not_overzoom_small_graphs(page):
    graph = CytoscapeGraph(elements=chain(2), height=500, width=800)
    serve_component(page, graph)
    wait_for_nodes(page, 2)
    wait_until(lambda: cy(page, "cy.zoom()") == pytest.approx(1.25), page)
    cy(page, "(cy.zoom(3), null)")
    page.get_by_role("button", name="Fit").click()
    wait_until(lambda: cy(page, "cy.zoom()") == pytest.approx(1.25), page)


CHANGED = {
    "nodes": [
        {"id": "app", "version": "1.0", "latest": "2.0", "outdated": True, "in": 0, "out": 1},
        {
            "id": "lib",
            "version": "2.0",
            "old_version": "1.5",
            "change": "upgrade",
            "target": True,
            "in": 1,
            "out": 1,
        },
        {"id": "helper", "version": "1.0", "change": "add", "in": 1, "out": 0},
        {"id": "shim", "version": "1.0", "change": "remove", "in": 0, "out": 0},
        {"id": "other", "version": "3.0", "in": 0, "out": 0},
    ],
    "edges": [
        {"source": "app", "target": "lib", "spec": "lib"},
        {"source": "lib", "target": "helper", "spec": "helper"},
    ],
}


def test_changes_and_newer_versions_are_drawn(page):
    graph = CytoscapeGraph(elements=CHANGED, height=500, width=900)
    serve_component(page, graph)
    wait_for_nodes(page, 5)
    caption = lambda n: cy(page, f"cy.$id('{n}').data('caption')")  # noqa: E731
    assert caption("lib") == "lib\n1.5 → 2.0"
    assert caption("helper") == "helper\n+ 1.0"
    assert caption("shim") == "shim\n1.0 removed"
    assert caption("app") == "app\n1.0 ↑ 2.0"
    assert caption("other") == "other\n3.0"

    # Without a selection everything a change does not touch recedes.
    wait_until(
        lambda: sorted(cy(page, "cy.nodes('.faded').map(n => n.id())")) == ["app", "other"], page
    )
    expect(page.locator(".cy-legend")).to_contain_text("Upgraded")
    expect(page.locator(".cy-legend")).to_contain_text("Added")
    expect(page.locator(".cy-legend")).to_contain_text("Removed")
    expect(page.locator(".cy-legend")).to_contain_text("Newer version available")

    cy(page, "(cy.$id('lib').emit({type: 'mouseover', renderedPosition: {x: 50, y: 50}}), null)")
    expect(page.locator(".cy-tooltip")).to_contain_text("was")

    graph.show_latest = False
    wait_until(lambda: caption("app") == "app\n1.0", page)
    expect(page.locator(".cy-legend")).not_to_contain_text("Newer version available")

    graph.show_versions = False
    wait_until(lambda: caption("lib") == "lib", page)


def test_plain_graph_has_no_legend(page):
    graph = CytoscapeGraph(elements=ELEMENTS, height=500, width=800)
    serve_component(page, graph)
    wait_for_nodes(page, 5)
    expect(page.locator(".cy-legend")).to_be_hidden()
    assert cy(page, "cy.nodes('.faded').length") == 0


def check_latest(page):
    """Open the sidebar's Versions section and look up the newest versions."""
    page.get_by_text("Versions", exact=True).first.click()
    page.get_by_role("button", name="Refresh").first.click()


def preview_in_details(page, explorer, name):
    """Select ``name`` and preview its newest version from the details' Versions tab."""
    explorer._graph.selected = name
    page.get_by_role("tab", name="Versions").click()
    page.get_by_role("button", name="Preview change").click()


def test_explorer_previews_a_version_change(page, prefix, tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "discovered_environments", lambda: {})
    channel = make_channel(
        tmp_path,
        {
            "app": {"1.0": ("py_0", ["lib >=1", "python >=3.10", "__glibc >=2.17"])},
            "tool": {"2.0": ("h0", ["lib", "ghost"])},
            "ghost": {"1.0": ("h", [])},
            "lib": {"1.5": ("h1", ["base"]), "2.0": ("h1", ["base >=1", "helper"])},
            "helper": {"1.0": ("h", [])},
            "base": {"0.1": ("h2", []), "1.0": ("h2", [])},
            "python": {"3.12.0": ("h3", ["base"])},
        },
    )
    explorer = Explorer(source=str(prefix))
    explorer._updates.channels = [channel]
    serve_component(page, explorer)
    wait_for_nodes(page, len(explorer.view))

    check_latest(page)
    wait_until(lambda: explorer._updates.availability is not None, page)
    wait_until(lambda: cy(page, "cy.$id('lib').data('latest')") == "2.0", page)
    assert "outdated" in explorer._stats.object

    expect(page.get_by_role("button", name="Preview all")).to_have_count(0)
    preview_in_details(page, explorer, "lib")
    wait_until(lambda: explorer._updates.plan is not None, page)
    wait_until(lambda: cy(page, "cy.$id('lib').data('change')") == "upgrade", page)
    # The outcome of a single-package preview shows next to its button, in the details.
    expect(page.locator(".MuiAlert-root", has_text="Preview: lib 2.0")).to_be_visible()
    assert cy(page, "cy.$id('helper').data('change')") == "add"
    assert cy(page, "cy.$id('base').data('change')") == "upgrade"
    expect(page.locator(".cy-legend")).to_contain_text("Upgraded")

    explorer._updates.table.value  # noqa: B018 - populated by the preview
    assert set(explorer._updates.table.value["name"]) >= {"lib", "base", "helper"}

    page.get_by_role("button", name="Clear preview").click()
    wait_until(lambda: cy(page, "cy.$id('lib').data('change')") is None, page)
    assert explorer._updates.plan is None


def test_explorer_keeps_selection_centered_across_updates(page, prefix, tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "discovered_environments", lambda: {})
    channel = make_channel(
        tmp_path,
        {
            "app": {"1.0": ("py_0", ["lib >=1", "python >=3.10", "__glibc >=2.17"])},
            "tool": {"2.0": ("h0", ["lib", "ghost"])},
            "ghost": {"1.0": ("h", [])},
            "lib": {"1.5": ("h1", ["base"]), "2.0": ("h1", ["base >=1", "helper"])},
            "helper": {"1.0": ("h", [])},
            "base": {"0.1": ("h2", []), "1.0": ("h2", [])},
            "python": {"3.12.0": ("h3", ["base"])},
        },
    )
    explorer = Explorer(source=str(prefix))
    explorer._updates.channels = [channel]
    # Keep every package visible so the preview is a small edit of the graph.
    explorer.changes_only = False
    serve_component(page, explorer)
    wait_for_nodes(page, len(explorer.view))

    def offset():
        """Distance from the selected node to the middle of the graph area, and the zoom."""
        return cy(
            page,
            """(() => {
              const n = cy.$id('lib').renderedPosition();
              return {
                dx: Math.abs(n.x - cy.width() / 2),
                dy: Math.abs(n.y - cy.height() / 2),
                zoom: cy.zoom(),
              };
            })()""",
        )

    # Select a package, then zoom and pan away from the automatic fit.
    explorer._graph.selected = "lib"
    wait_until(lambda: cy(page, "cy.$id('lib').selected()"), page)
    cy(page, "(cy.zoom({level: 1.2, renderedPosition: {x: 100, y: 100}}), null)")
    cy(page, "(cy.panBy({x: 150, y: 90}), null)")
    before = offset()
    assert before["dx"] > 20 or before["dy"] > 20

    check_latest(page)
    wait_until(lambda: cy(page, "cy.$id('lib').data('latest')") == "2.0", page)
    after = offset()
    assert after["dx"] < 2 and after["dy"] < 2
    assert after["zoom"] == pytest.approx(before["zoom"])

    preview_in_details(page, explorer, "lib")
    wait_until(lambda: cy(page, "cy.$id('lib').data('change')") == "upgrade", page)
    after = offset()
    assert after["dx"] < 2 and after["dy"] < 2
    assert after["zoom"] == pytest.approx(before["zoom"])


def test_preview_shows_only_changed_packages_by_default(page, prefix, tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "discovered_environments", lambda: {})
    channel = make_channel(
        tmp_path,
        {
            "app": {"1.0": ("py_0", ["lib >=1", "python >=3.10", "__glibc >=2.17"])},
            "tool": {"2.0": ("h0", ["lib", "ghost"])},
            "ghost": {"1.0": ("h", [])},
            "lib": {"1.5": ("h1", ["base"]), "2.0": ("h1", ["base >=1", "helper"])},
            "helper": {"1.0": ("h", [])},
            "base": {"0.1": ("h2", []), "1.0": ("h2", [])},
            "python": {"3.12.0": ("h3", ["base"])},
        },
    )
    explorer = Explorer(source=str(prefix))
    explorer._updates.channels = [channel]
    serve_component(page, explorer)
    total = len(explorer.view)
    wait_for_nodes(page, total)
    expect(page.get_by_text("Show only changed packages")).to_be_hidden()

    check_latest(page)
    wait_until(lambda: explorer._updates.availability is not None, page)
    expect(page.get_by_text("open its Versions tab")).to_be_visible()

    preview_in_details(page, explorer, "lib")
    wait_until(lambda: explorer._updates.plan is not None, page)
    # lib, base, helper change; lib's dependencies add no further nodes.
    # Changed: lib and base (upgrade), helper and ghost (now installable), x and y (unneeded).
    expected = ["base", "ghost", "helper", "lib", "x", "y"]
    wait_until(lambda: sorted(cy(page, "cy.nodes().map(n => n.id())")) == expected, page)
    expect(page.get_by_text("Show only changed packages")).to_be_visible()

    explorer.changes_only = False
    wait_for_nodes(page, total + 1)
    assert cy(page, "cy.nodes('[change]').length") >= 3


def test_environment_picker_options_are_not_clipped_by_the_source_card(page, prefix, monkeypatch):
    envs = {f"env{i}": str(prefix) for i in range(8)}
    monkeypatch.setattr(app_module, "discovered_environments", lambda: envs)
    explorer = Explorer(source=str(prefix))
    serve_component(page, explorer)
    wait_for_nodes(page, len(explorer.view))
    card = page.locator(".MuiCard-root").first
    card.locator("button").first.click()
    card.get_by_role("combobox").first.click()
    listbox = page.get_by_role("listbox")
    expect(listbox).to_be_visible()
    card_box, list_box = card.bounding_box(), listbox.bounding_box()
    assert list_box["y"] + list_box["height"] > card_box["y"] + card_box["height"] + 40
    # Whatever is drawn just below the card must belong to the list, not to the sidebar
    # items that follow it. Hit-test through each shadow root down to the real element.
    hit = page.evaluate(
        """([x, y]) => {
          let el = document.elementFromPoint(x, y);
          while (el && el.shadowRoot) {
            const inner = el.shadowRoot.elementFromPoint(x, y);
            if (!inner || inner === el) break;
            el = inner;
          }
          const item = el && el.closest("[role=listbox], [role=option]");
          return item ? item.getAttribute("role") : el && el.outerHTML.slice(0, 120);
        }""",
        [list_box["x"] + 20, card_box["y"] + card_box["height"] + 20],
    )
    assert hit in ("listbox", "option"), hit


def test_served_app_looks_up_versions_on_load(page, prefix, tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "discovered_environments", lambda: {})
    channel = make_channel(
        tmp_path,
        {
            "lib": {"1.5": ("h1", ["base"]), "2.0": ("h1", ["base"])},
            "base": {"0.1": ("h2", []), "1.0": ("h2", [])},
        },
    )

    def build():
        explorer = Explorer(check_latest=True)
        explorer._updates.channels = [channel]
        explorer.source = str(prefix)
        return explorer

    serve_component(page, build)
    wait_until(lambda: cy(page, "cy.$id('lib').data('latest')") == "2.0", page)
    page.locator(".pl-name", has_text="lib").first.click()
    page.get_by_role("tab", name="Versions").click()
    # No button press needed: the versions are already there, with a Refresh beside them.
    expect(page.get_by_role("button", name="Preview change")).to_be_visible()
    expect(page.get_by_role("button", name="Refresh").last).to_be_visible()


def test_vendored_library_is_one_node_with_copies(page, venv, monkeypatch):
    monkeypatch.setattr(app_module, "discovered_environments", lambda: {})
    explorer = Explorer(source=str(venv))
    serve_component(page, explorer)
    wait_for_nodes(page, len(explorer.view))
    assert cy(page, "cy.$('[kind = \"native\"]').length") == 4
    assert cy(page, "cy.$id('libgfortran').incomers('node').map(n => n.id()).sort()") == [
        "numpy",
        "scipy",
    ]
    assert cy(page, "cy.$id('libgfortran').data('duplicated')") == 1
    assert "2 copies" in cy(page, "cy.$id('libgfortran').data('caption')")
    expect(page.get_by_text("Vendored more than once")).to_be_visible()
    # libgfortran is also among the most-needed packages; the duplicates list comes last.
    page.locator(".pl-name", has_text="libgfortran").last.click()
    wait_until(lambda: explorer._graph.selected == "libgfortran", page)
    expect(page.locator(".head", has_text="Bundled by")).to_be_visible()
    expect(page.locator(".cy-legend")).to_contain_text("Vendored library")


def test_stale_packages_turn_red_and_follow_the_threshold(page):
    today = date.today()
    elements = {
        "nodes": [
            {"id": "old", "label": "old", "released": f"{today.year - 5}-01-01", "in": 0, "out": 1},
            {"id": "new", "label": "new", "released": today.isoformat(), "in": 1, "out": 0},
        ],
        "edges": [{"source": "old", "target": "new"}],
    }
    graph = CytoscapeGraph(elements=elements, height=400, width=600, stale_months=24)
    serve_component(page, graph)
    wait_for_nodes(page, 2)
    assert cy(page, "cy.$id('old').data('stale')") == 1
    assert cy(page, "cy.$id('new').data('stale')") == 0
    red = cy(page, "cy.$id('old').style('border-color')")
    assert red != cy(page, "cy.$id('new').style('border-color')")
    expect(page.locator(".cy-legend")).to_contain_text("No release in 24 months")
    graph.stale_months = 0
    wait_until(lambda: cy(page, "cy.$id('old').data('stale')") == 0, page)
    expect(page.locator(".cy-legend")).to_be_hidden()


def test_elk_uses_network_simplex_only_on_small_graphs(page):
    # A chain stays far below the edge limit; a 260-package star (260 edges) is above it.
    graph = CytoscapeGraph(elements=chain(6), layout="elk", height=500, width=800)
    serve_component(page, graph)
    wait_for_nodes(page, 6)
    root = page.locator(".cy-container").locator("xpath=..")
    wait_until(lambda: root.get_attribute("data-layout") == "elk-NETWORK_SIMPLEX", page)

    graph.elements = star(260)
    wait_for_nodes(page, 261)
    wait_until(lambda: root.get_attribute("data-layout") == "elk-BRANDES_KOEPF", page)
    # NETWORK_SIMPLEX took seconds at this size; the default placement stays well under one.
    assert int(root.get_attribute("data-layout-ms")) < 1500


def test_new_data_on_the_same_graph_updates_without_a_relayout(page):
    elements = chain(6)
    graph = CytoscapeGraph(elements=elements, layout="dagre", height=500, width=800)
    serve_component(page, graph)
    wait_for_nodes(page, 6)
    before = cy(page, "cy.nodes().map((n) => [n.id(), n.position()])")
    nodes = [{**n, "released": "2015-01-01"} for n in elements["nodes"]]
    graph.elements = {**elements, "nodes": nodes, "keep_view": True}
    wait_until(lambda: cy(page, "cy.$id('p0').data('stale')") == 1, page)
    assert cy(page, "cy.nodes().map((n) => [n.id(), n.position()])") == before


def test_tab_switch_keeps_the_graph_view(page, prefix, monkeypatch):
    monkeypatch.setattr(app_module, "discovered_environments", lambda: {})
    explorer = Explorer(source=str(prefix))
    serve_component(page, explorer)
    wait_for_nodes(page, len(explorer.view))
    explorer._graph.selected = "lib"
    box = page.locator(".cy-container").bounding_box()
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    for _ in range(3):
        page.mouse.wheel(0, -300)
        page.wait_for_timeout(120)
    wait_until(lambda: (explorer._graph.view_state or {}).get("touched"), page)
    state = "({zoom: cy.zoom(), pan: cy.pan(), lib: cy.$id('lib').position()})"
    before = cy(page, state)
    page.get_by_role("tab", name="Packages").first.click()
    page.get_by_role("tab", name="Graph").click()
    wait_for_nodes(page, len(explorer.view))
    wait_until(lambda: cy(page, "cy.zoom()") == pytest.approx(before["zoom"]), page)
    after = cy(page, state)
    assert after["pan"] == pytest.approx(before["pan"], abs=1)
    assert after["lib"] == pytest.approx(before["lib"], abs=1)
    assert cy(page, "cy.$('.focus').map((n) => n.id())") == ["lib"]


def test_update_button_previews_newest_version_and_chips_fit(page, prefix, tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "discovered_environments", lambda: {})
    channel = make_channel(
        tmp_path,
        {
            "app": {"1.0": ("py_0", ["lib >=1", "python >=3.10", "__glibc >=2.17"])},
            "tool": {"2.0": ("h0", ["lib", "ghost"])},
            "ghost": {"1.0": ("h", [])},
            "lib": {"1.5": ("h1", ["base"]), "2.0": ("h1", ["base >=1", "helper"])},
            "helper": {"1.0": ("h", [])},
            "base": {"0.1": ("h2", []), "1.0": ("h2", [])},
            "python": {"3.12.0": ("h3", ["base"])},
        },
    )
    explorer = Explorer(source=str(prefix))
    explorer._updates.channels = [channel]
    serve_component(page, explorer)
    wait_for_nodes(page, len(explorer.view))
    check_latest(page)
    wait_until(lambda: explorer._updates.availability is not None, page)
    explorer._graph.selected = "lib"
    page.get_by_role("button", name="Update to 2.0").click()
    wait_until(lambda: explorer._updates.plan is not None, page)
    wait_until(lambda: cy(page, "cy.$id('lib').data('change')") == "upgrade", page)
    chip = page.locator(".MuiChip-root", has_text="1.5 → 2.0")
    expect(chip).to_be_visible()
    expect(page.get_by_role("button", name="Update to 2.0")).to_be_hidden()
    panel = page.locator(".MuiPaper-outlined").filter(has_text="Package").last.bounding_box()
    for each in page.locator(".MuiPaper-outlined .MuiChip-root").all():
        if each.is_visible():
            box = each.bounding_box()
            assert box["x"] + box["width"] <= panel["x"] + panel["width"]


def test_details_chips_wrap_inside_the_panel(page, prefix, monkeypatch):
    monkeypatch.setattr(app_module, "discovered_environments", lambda: {})
    explorer = Explorer(source=str(prefix))
    full = explorer.full.copy()
    # A development build's version, a newer release and an old one: four chips in one row.
    full.graph.nodes["lib"].update(
        version="1.23.0b5.post1.dev17+gb9cab0ced.d20260531",
        latest="1.23.2",
        requested=True,
        released="2015-01-01",
    )
    explorer.full = full
    serve_component(page, explorer)
    wait_for_nodes(page, len(explorer.view))
    explorer._graph.selected = "lib"
    panel = page.locator(".MuiPaper-outlined").filter(has_text="Package").last
    expect(panel.locator(".MuiChip-root", has_text="1.23.2 available")).to_be_visible()
    box = panel.bounding_box()
    tops = set()
    for chip in panel.locator(".MuiChip-root").all():
        if chip.is_visible():
            b = chip.bounding_box()
            assert b["x"] + b["width"] <= box["x"] + box["width"]
            tops.add(round(b["y"]))
    assert len(tops) > 1
    for button in panel.locator("button.MuiButton-root").all():
        if button.is_visible():
            b = button.bounding_box()
            assert b["x"] + b["width"] <= box["x"] + box["width"]


def test_versions_tab_lists_outdated_packages_and_selects(page, prefix, monkeypatch):
    from conda_visualizer.updates import Availability, with_availability

    monkeypatch.setattr(app_module, "discovered_environments", lambda: {})
    explorer = Explorer(source=str(prefix))
    explorer.full = with_availability(
        explorer.full, Availability(versions={"lib": ["2.1", "2.0", "1.5"], "base": ["0.1"]})
    )
    serve_component(page, explorer)
    wait_for_nodes(page, len(explorer.view))
    page.get_by_role("tab", name="Freshness (1)").click()
    expect(page.get_by_text("2 behind")).to_be_visible()
    # Up-to-date packages are hidden until the switch is turned off.
    expect(page.locator(".tabulator-cell", has_text="base")).to_have_count(0)
    page.get_by_text("Hide up-to-date").click()
    expect(page.locator(".tabulator-cell[tabulator-field=name]", has_text="base")).to_be_visible()
    page.locator(".tabulator-cell[tabulator-field=name]", has_text="lib").first.click()
    wait_until(lambda: explorer._graph.selected == "lib", page)
    expect(page.get_by_role("tab", name="Graph")).to_have_attribute("aria-selected", "true")
