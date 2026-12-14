"""Version usage table: what each package runs, what it could run, and how far behind it is."""

from __future__ import annotations

from collections.abc import Callable

import pandas as pd
import panel as pn
import panel_material_ui as pmui
import param
from bokeh.models.widgets.tables import HTMLTemplateFormatter

from .graph import DependencyGraph
from .updates import is_stale, requested_specs

COLUMNS = [
    "name",
    "ecosystem",
    "version",
    "latest",
    "behind",
    "released",
    "abandoned",
    "scope",
    "channel",
]

TITLES = {
    "name": "Package",
    "ecosystem": "Type",
    "version": "Version",
    "latest": "Latest",
    "behind": "Freshness",
    "released": "Released",
    "abandoned": "Stale",
    "scope": "Scope",
    "channel": "Channel",
}

# Freshness reads like a status pill; the number stays sortable underneath.
FRESHNESS = HTMLTemplateFormatter(
    template=(
        "<% if (behind === null || behind === undefined || isNaN(behind)) { %>"
        '<span class="vv-unknown">unknown</span>'
        "<% } else if (behind == 0) { %>"
        '<span class="vv-pill vv-ok">up to date</span>'
        '<% } else { %><span class="vv-pill vv-behind"><%= behind %> behind</span><% } %>'
    )
)

ABANDONED = HTMLTemplateFormatter(
    template=(
        '<% if (abandoned) { %><span class="vv-pill vv-stale">Yes</span><% } else { %>No<% } %>'
    )
)

CSS = """
.vv-pill {
  display: inline-block; padding: 1px 9px; border-radius: 10px; font-size: 12px; line-height: 18px;
}
.vv-behind { background: #FDE2E1; color: #B42318; }
.vv-ok { background: #DCF5E3; color: #056B29; }
.vv-stale { background: #FDE2E1; color: #B42318; font-weight: 600; }
.vv-unknown { opacity: 0.55; font-size: 12px; }
"""


def versions_table(graph: DependencyGraph, stale_months: int = 0) -> pd.DataFrame:
    """One row per conda or pip package, with how far behind its newest release it is.

    ``behind`` and ``latest`` are only filled once versions were looked up; until then
    they stay empty rather than claiming a package is current.
    """
    direct = set(requested_specs(graph))
    rows = []
    for name, data in sorted(graph.graph.nodes(data=True)):
        kind = data.get("kind")
        if kind not in ("conda", "pypi"):
            continue
        asked = data.get("requested") or name in direct
        behind = data.get("behind")
        rows.append(
            {
                "name": name,
                "ecosystem": "pip" if kind == "pypi" else "conda",
                "version": data.get("version") or "",
                "latest": data.get("latest") or "",
                "behind": behind if isinstance(behind, int) else None,
                "released": data.get("released") or "",
                "abandoned": is_stale(data.get("released"), stale_months),
                "scope": "Direct" if asked else "Transitive",
                "channel": data.get("channel") or ("PyPI" if kind == "pypi" else ""),
            }
        )
    frame = pd.DataFrame(rows, columns=COLUMNS)
    frame["behind"] = frame["behind"].astype("Int64")
    # Most outdated first, then the unknowns, then the current ones.
    order = frame["behind"].fillna(-1).where(frame["behind"].fillna(-1) != 0, -2)
    return frame.iloc[order.sort_values(ascending=False, kind="stable").index].reset_index(
        drop=True
    )


class VersionsView(pn.viewable.Viewer):
    """Filterable table of package versions; clicking a name calls ``on_select``."""

    hide_current = param.Boolean(default=True, label="Hide up-to-date")

    hide_transitive = param.Boolean(default=False, label="Hide transitive")

    hide_conda = param.Boolean(default=False, label="Hide conda")

    hide_pip = param.Boolean(default=False, label="Hide pip")

    abandoned_only = param.Boolean(default=False, label="Stale only")

    def __init__(self, **params):
        super().__init__(**params)
        self.on_select: Callable[[str], None] = lambda name: None
        self._frame = pd.DataFrame(columns=COLUMNS)
        self._summary = pn.pane.HTML(margin=(0, 10), styles={"font-size": "14px"})
        self._hint = pn.pane.HTML(margin=(0, 10), styles={"font-size": "13px", "opacity": "0.75"})
        # Toggled through a wrapper: Panel's HTML pane fails when its own ``visible``
        # changes before it has rendered.
        self._hint_box = pmui.Column(self._hint, margin=0, visible=False)
        self._table = pn.widgets.Tabulator(
            self._frame,
            titles=TITLES,
            formatters={"behind": FRESHNESS, "abandoned": ABANDONED},
            text_align={"behind": "left"},
            # Fixed widths for the short columns; the name takes what is left, so the
            # table fits the tab instead of scrolling sideways.
            widths={
                "ecosystem": 90,
                "version": 120,
                "latest": 110,
                "behind": 130,
                "released": 120,
                "abandoned": 90,
                "scope": 115,
                "channel": 130,
            },
            layout="fit_columns",
            sizing_mode="stretch_width",
            styles={"height": "calc(100vh - 250px)"},
            theme="materialize",
            show_index=False,
            disabled=True,
            pagination=None,
            header_filters={"name": {"type": "input", "func": "like", "placeholder": "Filter"}},
            stylesheets=[CSS],
        )
        self._table.on_click(self._on_click)
        switches = [
            pmui.Switch.from_param(getattr(self.param, name), margin=(5, 12))
            for name in (
                "hide_current",
                "hide_transitive",
                "hide_conda",
                "hide_pip",
                "abandoned_only",
            )
        ]
        self._layout = pmui.Column(
            pmui.Row(self._summary, sizing_mode="stretch_width", margin=(10, 0, 0, 0)),
            pmui.Row(*switches, sizing_mode="stretch_width", styles={"flex-wrap": "wrap"}),
            self._hint_box,
            self._table,
            sizing_mode="stretch_width",
        )

    def __panel__(self):
        return self._layout

    def update(self, graph: DependencyGraph | None, stale_months: int = 0) -> None:
        self._frame = (
            versions_table(graph, stale_months)
            if graph is not None
            else pd.DataFrame(columns=COLUMNS)
        )
        self._refresh()

    @param.depends(
        "hide_current", "hide_transitive", "hide_conda", "hide_pip", "abandoned_only", watch=True
    )
    def _refresh(self) -> None:
        frame = self._frame
        looked_up = frame["behind"].notna().any() if len(frame) else False
        shown = frame
        if self.hide_current and looked_up:
            # Unknowns (no release found) say nothing about being current, so they go too.
            shown = shown[shown["behind"].fillna(0) > 0]
        if self.hide_transitive:
            shown = shown[shown["scope"] == "Direct"]
        if self.hide_conda:
            shown = shown[shown["ecosystem"] != "conda"]
        if self.hide_pip:
            shown = shown[shown["ecosystem"] != "pip"]
        if self.abandoned_only:
            shown = shown[shown["abandoned"]]
        self._table.value = shown.reset_index(drop=True)
        behind = int((frame["behind"].fillna(0) > 0).sum()) if looked_up else 0
        abandoned = int(frame["abandoned"].sum()) if len(frame) else 0
        parts = [f"<b>{len(frame)}</b> packages"]
        if looked_up:
            parts.append(f"<b>{behind}</b> behind their newest release")
        if abandoned:
            parts.append(f"<b>{abandoned}</b> stale")
        self._summary.object = " · ".join(parts) + f" · showing <b>{len(shown)}</b>"
        self._hint.object = (
            ""
            if looked_up or not len(frame)
            else "Looking up the newest versions; freshness appears once they arrive."
        )
        self._hint_box.visible = bool(self._hint.object)

    def _on_click(self, event) -> None:
        if event.column == "name" and event.value:
            self.on_select(event.value)
