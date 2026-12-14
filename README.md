# conda-visualizer

Interactive dependency graphs for conda environments, built with [Panel](https://panel.holoviz.org) and [Cytoscape.js](https://js.cytoscape.org).

It reads an installed conda prefix, a plain pip virtualenv, a `pixi.lock`, a `conda-lock.yml`, an explicit lockfile, an `environment.yml` or `conda env export` file (solved with py-rattler) or a DOT file, and renders a graph you can search, highlight, isolate and export.

Graphs up to 300 packages and 800 dependencies are laid out with ELK, with the installed packages at the bottom and their dependencies above them; larger ones use an organic (fcose) layout that stays readable at that size. Selecting a package opens its details next to the graph: version, channel, build, what it depends on and what needs it, its dependency tree and the versions it could switch to.

## Usage

```bash
conda-visualizer serve [SOURCE]                    # interactive app
conda-visualizer convert SOURCE -o graph.html      # standalone interactive HTML
conda-visualizer convert SOURCE -o graph.dot       # DOT (or .json)
conda-visualizer leaves|cycles|depends|whoneeds -p PREFIX   # conda-tree style queries
```

## Vendored libraries

Wheels bundle the shared libraries they need instead of declaring them, so two packages can each carry their own libgfortran or libxcb. For packages installed with pip, in a conda prefix or a virtualenv, each bundled library becomes one node linked from every package that bundles it, as if it had been declared. Its details list each copy with the package, version and path, and libraries bundled more than once get a double border and appear in the environment summary. Lockfiles carry no file lists, so this needs an installed environment.

## Newer versions and version changes

When the app loads an environment it looks up every available version in the background: conda packages on the environment's channels (read from the installed package URLs, so it works for prefixes and lockfiles), pip packages on PyPI. Packages with a newer version get a double border and `1.2 ↑ 1.5` under their name; pre-releases are ignored. Refresh in the sidebar's Versions section, or in a package's Versions tab, looks them up again.

Packages whose newest release is older than a threshold (24 months by default, set under Display) turn red, as projects that may no longer be maintained.

The Freshness tab lists every conda and pip package with its installed and newest version, how many releases it is behind, when the newest one came out, whether it is stale, and whether it was asked for directly or pulled in. It starts with the most outdated packages and hides the up-to-date ones; switches hide transitive, conda or pip packages, or show only stale ones. Clicking a name selects the package in the graph.

Select a package and press Update to its newest version, or pick a version in its Versions tab and press Preview change, to re-solve the environment with that package pinned. Every other package stays where it is unless the solver has to move it. The graph then fills upgraded packages green, downgraded ones lilac, new ones bright green, rebuilds grey and shows removed ones dashed, fading everything the change does not touch. Select a package to see its normal relations again. The Changes tab lists them. Requested packages keep their original spec (for example `python=3.12`), except the one you pin.

The same is available from the command line:

```bash
conda-visualizer outdated -p PREFIX                  # newer versions
conda-visualizer stale -p PREFIX --months 24         # no release in two years
conda-visualizer plan -p PREFIX lib=2.0              # what switching lib to 2.0 changes
conda-visualizer plan -p PREFIX --update-all
conda-visualizer convert PREFIX --latest --set lib=2.0 -o graph.html
```

Lookups use py-rattler for conda packages and the PyPI JSON API for pip packages, and need network access. "Newest" means the newest version in the channel for the platform, or on PyPI; the solver decides whether it is compatible with the rest of the environment. Previews only re-solve conda packages.

The exported HTML needs no Python server. Search, highlighting, isolation, layout switching and PNG/SVG export run in the browser. Cytoscape is embedded from the compiled bundle in the wheel. Bokeh and Panel load from their CDNs unless `--inline` is passed, which leaves only the brand fonts (Inter, Space Grotesk, Space Mono) on Google Fonts, with Arial as the offline fallback.

## In the browser

A Pyodide build runs the whole app client-side: https://assets.holoviz.org/panel-conda-visualizer/index.html (the `v0.1.0a1` build on Panel 1.10.0b2 and Bokeh 3.10, also at https://cdn.holoviz.org/panel-conda-visualizer/v0.1.0a1/app/index.html). It takes about 30 seconds to start.

There is no filesystem or conda install to read there, so it starts empty and takes uploads: DOT files (from `conda tree deptree --dot` or `conda-visualizer convert -o graph.dot`), `pixi.lock`, `conda-lock.yml` and explicit lockfiles. `environment.yml` and the Versions tools need py-rattler, which has no Pyodide build, so they are unavailable.

The build installs the wheel from the URL it will be served at, since browsers cannot fetch the `file:` URLs `panel convert` writes for local wheels:

```bash
pixi run -e build build-browser --base-url http://localhost:8123     # local testing
python -m http.server 8123 --directory build/browser
```

The browser loads the Panel and Bokeh versions installed where the convert runs. To use a different Panel, build the wheel in the pixi build environment and convert from an environment with that Panel:

```bash
pixi run -e build python -m build --wheel --outdir build/wheel
python scripts/build_browser.py --wheel build/wheel/conda_visualizer-*.whl --base-url URL
```

`--runtime pyodide --standalone` instead writes a single `index.html` that runs Python on the page's main thread and loads the wheel from `--base-url`, with no service worker or other files, so it can be opened straight from disk.

With a Panel that supports bundling, `--bundle` copies Pyodide and every wheel, including the local conda-visualizer wheel, into `pyodide/` next to the app, so no Python package or Pyodide file comes from a CDN or PyPI. `--panel-version local` uses the Panel and Bokeh wheels built in a Panel checkout (`pixi run -e build build-pyodide`). Run it from an environment with that Panel installed and node and npm on the `PATH`:

```bash
python scripts/build_browser.py --bundle --panel-version local --wheel build/wheel/conda_visualizer-*.whl --out build/bundle
```

The graph is also available as a component:

```python
from conda_visualizer.component import CytoscapeGraph
from conda_visualizer.sources import load

CytoscapeGraph(load("pixi.lock")).servable()
```

## Development

The wheel ships a bundle compiled with `panel compile`. In a source checkout run `pixi run compile` first, otherwise Cytoscape is loaded from esm.sh.

```bash
pixi install
pixi run compile
pixi run install-browser
pixi run test
pixi run test-ui
```

Pushing a `vX.Y.Z` tag publishes to PyPI (trusted publishing, `pypi` environment) and syncs the bundle to `s3://cdn.holoviz.org/panel-conda-visualizer/vX.Y.Z/`, which needs the `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` repository secrets.
