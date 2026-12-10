"""Sidebar controls for looking up newer versions and previewing version changes."""

from __future__ import annotations

import asyncio

import pandas as pd
import panel as pn
import panel_material_ui as pmui
import param

from conda_visualizer.graph import DependencyGraph
from conda_visualizer.updates import (
    Availability,
    Plan,
    UpdateError,
    apply_plan,
    fetch_availability,
    has_requested,
    newer_available,
    outdated,
    plan_change,
    requested_specs,
    with_availability,
)

HINT_CHECK = "Press *Refresh* to look up the newest versions on the channels."
HINT_CHECKING = "Looking up the newest versions on the channels…"
HINT_SELECT = (
    "To see what a different version would change, click a package in the graph and open "
    "its *Versions* tab."
)
HINT_PACKAGE = "Press *Refresh* to list the versions on the channels."

PLAN_KINDS = (
    ("upgrade", "upgraded"),
    ("downgrade", "downgraded"),
    ("add", "added"),
    ("remove", "removed"),
    ("rebuild", "rebuilt"),
)


def describe_counts(plan: Plan) -> str:
    counts = plan.counts()
    parts = [f"{counts[kind]} {label}" for kind, label in PLAN_KINDS if counts[kind]]
    return ", ".join(parts) or "no changes"


class UpdatesPanel(pn.viewable.Viewer):
    """Check the channels for newer versions and preview switching a package's version.

    ``graph`` is the installed environment. ``current`` is what to display: that
    graph with newest versions attached and, while a preview is active, the
    changes the preview makes.
    """

    graph = param.Parameter(default=None, doc="The environment as installed.")

    current = param.Parameter(default=None, doc="Graph to display.")

    plan = param.Parameter(default=None, doc="The active preview, if any.")

    availability = param.Parameter(default=None, doc="Versions offered by the channels.")

    package = param.Selector(default=None, objects=[], allow_None=True, label="Package")

    version = param.Selector(default=None, objects=[], allow_None=True, label="Version")

    selected = param.String(default=None, allow_None=True, doc="Package selected in the graph.")

    scope = param.Selector(
        default="all",
        objects={"All packages": "all", "Packages you asked for": "requested"},
        label="Mark newer versions on",
        doc="""Which packages get the double border. Every package's newest version is looked
        up either way; this only limits the marker, since dependencies follow from what was
        asked for.""",
    )

    channels = param.List(default=None, allow_None=True, doc="Override the graph's channels.")

    def __init__(self, **params):
        super().__init__(**params)
        self.table = pn.widgets.Tabulator(
            pd.DataFrame(columns=["name", "change", "from", "to"]),
            sizing_mode="stretch_width",
            height=420,
            theme="materialize",
            show_index=False,
            disabled=True,
            pagination=None,
            header_filters=True,
        )
        self._installed: DependencyGraph | None = None  # as loaded, without lookups
        self._base: DependencyGraph | None = None  # with newest versions attached
        self._status = pmui.Alert(
            visible=False, severity="info", margin=(5, 10), sizing_mode="stretch_width"
        )
        self._package_status = pmui.Alert(
            visible=False, severity="info", margin=(5, 0), sizing_mode="stretch_width"
        )
        self._summary = pn.pane.Markdown(margin=(0, 10), sizing_mode="stretch_width")
        self._package_hint = pn.pane.Markdown(
            HINT_PACKAGE, margin=(0, 0), sizing_mode="stretch_width"
        )
        self._check = pmui.Button(
            label="Refresh",
            icon="refresh",
            variant="text",
            size="small",
        )
        self._package_check = pmui.Button(
            label="Refresh",
            icon="refresh",
            variant="text",
            size="small",
            margin=(0, 0),
        )
        self._scope = pmui.Select.from_param(self.param.scope, sizing_mode="stretch_width")
        self._package = pmui.AutocompleteInput.from_param(
            self.param.package,
            placeholder="Type to search…",
            search_strategy="includes",
            min_characters=0,
            restrict=True,
            sizing_mode="stretch_width",
        )
        self._version = pmui.Select.from_param(
            self.param.version, sizing_mode="stretch_width", margin=(10, 0)
        )
        self._preview = pmui.Button(
            label="Preview change",
            icon="visibility",
            variant="contained",
            size="small",
            sizing_mode="stretch_width",
            disabled=True,
            margin=(5, 0),
        )
        self._clear = pmui.Button(
            label="Clear preview",
            icon="close",
            variant="text",
            size="small",
            sizing_mode="stretch_width",
            disabled=True,
        )
        self._check.on_click(self._on_check)
        self._package_check.on_click(self._on_check)
        self._preview.on_click(self._on_preview)
        self._clear.on_click(lambda event: self.clear())

        self.environment_controls = pmui.Column(
            self._summary,
            self._scope,
            self._check,
            self._status,
            self._clear,
            sizing_mode="stretch_width",
        )
        # Shown in the selected package's details, so the package itself needs no picker.
        # Toggled through a wrapper: Panel's HTML pane fails when its own ``visible``
        # changes before it has rendered, as in a tab that was never opened.
        self._package_hint_box = pmui.Column(self._package_hint, margin=0)
        self.package_controls = pmui.Column(
            self._package_hint_box,
            self._version,
            self._preview,
            self._package_status,
            self._package_check,
            sizing_mode="stretch_width",
        )

    def __panel__(self):
        return self.environment_controls

    # State ------------------------------------------------------------------

    def reset(self, graph: DependencyGraph | None) -> None:
        """Start over with a freshly loaded environment."""
        self._installed = self._base = graph
        names = (
            sorted(n for n, d in graph.graph.nodes(data=True) if d.get("kind") == "conda")
            if graph
            else []
        )
        asked = graph is not None and has_requested(graph)
        with param.parameterized.batch_call_watchers(self):
            self.param.package.objects = names
            self.param.update(availability=None, plan=None, package=None, current=graph)
            # Without a record of what was asked for, "requested" would mean the leaves,
            # which nobody chose; marking every package is what a reader expects then.
            self.scope = self.scope if asked else "all"
        self._scope.visible = asked
        self._set_versions()
        self.table.value = pd.DataFrame(columns=["name", "change", "from", "to"])
        self._status.visible = False
        self._summary.object = HINT_CHECK if graph is not None else ""
        self._package_hint.object = HINT_PACKAGE
        self._sync_buttons()

    def _installed_version(self) -> str | None:
        node = self._base.graph.nodes.get(self.package) if self._base and self.package else None
        return node["version"] if node else None

    def _sync_buttons(self) -> None:
        ready = self._base is not None and self.availability is not None
        different = self.version is not None and self.version != self._installed_version()
        self._preview.disabled = not (ready and self.package and different)
        self._clear.disabled = self.plan is None
        self._package_hint_box.visible = not ready
        self._preview.visible = self._version.visible = ready

    def _say(self, text: str, severity: str = "info", alert=None) -> None:
        # Messages about one package's preview appear in its details, next to the button.
        # An empty Alert is falsy, so ``alert or self._status`` would always pick the sidebar.
        target = self._status if alert is None else alert
        for widget in (self._status, self._package_status):
            if widget is target:
                widget.param.update(object=text, severity=severity, visible=bool(text))
            elif text:
                widget.visible = False

    def _compose(self) -> None:
        if self._base is None:
            return
        self.current = apply_plan(self._base, self.plan) if self.plan else self._base

    def _set_versions(self) -> None:
        """Offer the package's versions, newest first, preselecting the newest."""
        node = self._base.graph.nodes.get(self.package) if self._base and self.package else None
        if node is None:
            self.param.version.objects = []
            self.version = None
            return
        installed = node["version"]
        if self.availability is None:
            self.param.version.objects = {f"{installed} (installed)": installed}
            self.version = installed
            return
        found = self.availability.choices(self.package, installed)
        options = {}
        for i, version in enumerate(found):
            tags = [
                t for t, hit in (("installed", version == installed), ("latest", i == 0)) if hit
            ]
            options[f"{version} ({', '.join(tags)})" if tags else version] = version
        self.param.version.objects = options
        self.version = found[0]

    @param.depends("package", watch=True)
    def _on_package(self):
        self._set_versions()
        self._sync_buttons()

    @param.depends("version", watch=True)
    def _on_version(self):
        self._sync_buttons()

    @param.depends("selected", watch=True)
    def _on_selected(self):
        if self.selected and self.selected in self.param.package.objects:
            self.package = self.selected

    # Lookups ----------------------------------------------------------------

    def check_latest(self) -> None:
        self._apply_availability(self._fetch())

    def _fetch(self) -> Availability:
        return fetch_availability(self._base, channels=self.channels)

    def _apply_availability(self, availability: Availability) -> None:
        # Annotating copies the graph, so keep the plan (if any) on top of the new copy.
        self.availability = availability
        self._annotate()
        self._set_versions()
        self._sync_buttons()
        self._say("")
        self._summary.object = self._availability_text() + self._plan_text() + self._next_step()

    def _annotate(self) -> None:
        self._base = with_availability(
            self._installed, self.availability, requested_only=self.scope == "requested"
        )
        self._compose()

    @param.depends("scope", watch=True)
    def _on_scope(self):
        if self.availability is not None:
            self._annotate()
            self._summary.object = self._availability_text() + self._plan_text() + self._next_step()

    def _next_step(self) -> str:
        if self.plan is not None or self.package:
            return ""
        return "\n\n" + HINT_SELECT

    # Previews ---------------------------------------------------------------

    def preview(self, package: str | None = None, version: str | None = None) -> None:
        package, version = package or self.package, version or self.version
        self._apply_plan(self._solve({package: version}), f"{package} {version}")

    def _solve(self, targets: dict[str, str]) -> Plan:
        return plan_change(self._base, targets, channels=self.channels)

    def _apply_plan(self, plan: Plan, label: str) -> None:
        alert = self._package_status
        if not plan:
            self.plan = None
            self.table.value = pd.DataFrame(columns=["name", "change", "from", "to"])
            self._compose()
            self._sync_buttons()
            self._say(f"Switching {label} changes nothing.", "info", alert)
            self._summary.object = ""
            return
        self.plan = plan
        self.table.value = pd.DataFrame(plan.rows())
        self._compose()
        self._sync_buttons()
        text = (
            f"**Preview: {label}** changes {len(plan.changes)} packages: {describe_counts(plan)}."
        )
        self._say(text, "success", alert)
        self._summary.object = text + "\n\nThe full list is in the *Changes* tab."

    def _availability_text(self) -> str:
        if self.availability is None:
            return ""
        newer = sum(1 for _, d in self._base.graph.nodes(data=True) if newer_available(d))
        total = len(self.availability.versions)
        text = f"**{newer} of {total} packages** have a newer version"
        if self.scope == "requested":
            marked = len(outdated(self._base))
            asked = len(requested_specs(self._base))
            return (
                f"{text}. {marked} of the {asked} packages you asked for are among them and "
                "have a double border in the graph."
            )
        return f"{text} (double border in the graph)." if newer else f"{text}."

    def _plan_text(self) -> str:
        return f"\n\nPreview active: {describe_counts(self.plan)}." if self.plan else ""

    def clear(self) -> None:
        self.plan = None
        self.table.value = pd.DataFrame(columns=["name", "change", "from", "to"])
        self._compose()
        self._sync_buttons()
        self._say("")
        self._summary.object = self._availability_text()

    # Handlers ---------------------------------------------------------------
    # The channel and solver calls block, so they run in a worker thread and
    # the button shows a spinner meanwhile.

    async def _run(self, button, work, apply):
        if self._base is None:
            return
        alert = self._package_status if button is self._preview else self._status
        # Both Refresh buttons start the same lookup; spin whichever was not pressed too.
        buttons = [self._check, self._package_check] if button is self._check else [button]
        for b in buttons:
            b.loading = True
        if button is self._check and self.availability is None:
            self._summary.object = HINT_CHECKING
            self._package_hint.object = HINT_CHECKING
        try:
            result = await asyncio.to_thread(work)
        except Exception as exc:
            text = str(exc) if isinstance(exc, UpdateError) else f"{type(exc).__name__}: {exc}"
            self._say(text, "error", alert)
            if button is self._check and self.availability is None:
                self._summary.object = HINT_CHECK
                self._package_hint.object = (
                    "Could not reach the channels; see *Versions* in the sidebar."
                )
            return
        finally:
            for b in buttons:
                b.loading = False
        apply(result)

    async def _on_check(self, event):
        await self.check_latest_async()

    async def check_latest_async(self) -> None:
        """Look up the newest versions without blocking the session; used on load."""
        await self._run(self._check, self._fetch, self._apply_availability)

    async def preview_async(self) -> None:
        """Preview the selected package's chosen version without blocking the session."""
        await self._on_preview(None)

    async def _on_preview(self, event):
        package, version = self.package, self.version
        await self._run(
            self._preview,
            lambda: self._solve({package: version}),
            lambda plan: self._apply_plan(plan, f"{package} {version}"),
        )
