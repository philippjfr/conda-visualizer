"""Latest available versions and what-if version changes, solved with py-rattler.

``fetch_availability`` asks the graph's channels for every version of every
conda package in it. ``plan_change`` solves the environment again with some
packages pinned to other versions, keeping every other package where it is
unless the solver has to move it. ``apply_plan`` overlays the result on the
current graph so the differences can be drawn.
"""

from __future__ import annotations

import functools
import gzip
import json
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime

from packaging.version import InvalidVersion, Version

from .graph import DependencyGraph, spec_name
from .sources import SourceError, _virtual_packages, current_platform, rattler, run_sync


class UpdateError(SourceError):
    """The channels could not be queried or no solution exists."""


#: How a package differs between the current environment and a plan.
CHANGES = ("upgrade", "downgrade", "rebuild", "add", "remove")

#: Packages the solver may not know about when the graph has no channel information.
DEFAULT_CHANNELS = ["conda-forge"]


def _require_rattler():
    if rattler is None:
        raise UpdateError("Version lookups and what-if changes require py-rattler")


@functools.cache
def _gateway():
    # One gateway keeps the repodata in memory between lookups and solves.
    return rattler.Gateway()


def _version(text: str):
    try:
        return rattler.Version(text)
    except Exception:
        return None


_PRE_TAGS = {"alpha", "beta", "pre", "preview", "rc", "c", "dev"}


def _is_prerelease(version) -> bool:
    """``3.15.0rc2`` and ``1.0b1``; not ``1.1.1w``, where a letter is a patch level."""
    if version.is_dev:
        return True
    for segment in version.segments():
        for i, part in enumerate(segment):
            if not isinstance(part, str):
                continue
            followed_by_number = i + 1 < len(segment) and isinstance(segment[i + 1], int)
            if part in _PRE_TAGS or (part in {"a", "b"} and followed_by_number):
                return True
    return False


def _conda_nodes(graph: DependencyGraph) -> dict[str, dict]:
    return {
        name: data
        for name, data in graph.graph.nodes(data=True)
        if data.get("kind") == "conda" and data.get("version")
    }


def _channel_base(data: dict) -> str:
    """Channel URL of an installed package; a package URL is <channel>/<subdir>/<filename>."""
    url = data.get("url") or ""
    return url.rsplit("/", 2)[0].rstrip("/") if "://" in url else ""


def graph_channels(graph: DependencyGraph) -> list[str]:
    """Channel URLs the installed packages came from, most used first."""
    counts: dict[str, int] = {}
    for data in _conda_nodes(graph).values():
        base = _channel_base(data) or data.get("channel") or ""
        if base:
            counts[base] = counts.get(base, 0) + 1
    return sorted(counts, key=lambda c: -counts[c]) or list(DEFAULT_CHANNELS)


def graph_platform(graph: DependencyGraph) -> str:
    if graph.platform and graph.platform != "noarch":
        return graph.platform
    subdirs = [d.get("subdir") for d in _conda_nodes(graph).values()]
    subdirs = [s for s in subdirs if s and s != "noarch"]
    return max(set(subdirs), key=subdirs.count) if subdirs else current_platform()


# Availability ---------------------------------------------------------------


@dataclass
class Availability:
    """Versions offered by the channels, newest first, per package."""

    versions: dict[str, list[str]] = field(default_factory=dict)
    channels: list[str] = field(default_factory=list)
    platform: str = ""
    #: ISO date of each package's newest release, conda and pip alike.
    released: dict[str, str] = field(default_factory=dict)

    def latest(self, name: str) -> str | None:
        found = self.versions.get(name)
        return found[0] if found else None

    def behind(self, name: str, current: str | None, newer=None) -> int | None:
        """How many releases are newer than ``current``; None when unknown.

        ``newer(a, b)`` says whether ``a`` is newer than ``b``, for versions that are no
        longer listed (yanked, or from another channel).
        """
        found = self.versions.get(name)
        if not found or not current:
            return None
        if current in found:
            return found.index(current)
        if newer is None:
            return None
        return sum(1 for version in found if newer(version, current))

    def choices(self, name: str, current: str | None = None) -> list[str]:
        """Versions to offer for ``name``, always including the installed one."""
        found = list(self.versions.get(name, []))
        if current and current not in found:
            found.append(current)
            found.sort(key=lambda v: _version(v) or _version("0"), reverse=True)
        return found


def fetch_availability(
    graph: DependencyGraph,
    channels: list[str] | None = None,
    platform: str | None = None,
) -> Availability:
    """Look up every available version of the graph's packages and when the newest came out."""
    _require_rattler()
    channels = channels or graph_channels(graph)
    platform = platform or graph_platform(graph)
    # PyPI answers one package per request, so its lookups run alongside the channel query.
    pool = ThreadPoolExecutor(1)
    pending = pool.submit(fetch_pypi, sorted(_pypi_nodes(graph)))
    pool.shutdown(wait=False)
    names = sorted(_conda_nodes(graph))
    if not names:
        pypi = pending.result()
        return Availability(
            versions={n: i.get("versions") or [i["version"]] for n, i in pypi.items()},
            released={n: i["released"] for n, i in pypi.items() if i["released"]},
            channels=channels,
            platform=platform,
        )

    async def query():
        # Not recursive: only the named packages, not everything they depend on.
        return await _gateway().query(
            sources=channels, platforms=[platform, "noarch"], specs=names, recursive=False
        )

    try:
        result = run_sync(query())
    except Exception as exc:
        raise UpdateError(f"Could not read the channels {', '.join(channels)}: {exc}") from exc
    # Strict channel priority means the solver only considers one channel per package,
    # so offer (and compare against) the versions of the channel it was installed from.
    home = {name: _channel_base(data) for name, data in _conda_nodes(graph).items()}
    found: dict[str, dict[str, dict[str, object]]] = {}
    # Newest build date per (name, channel, version): builds of one version span years.
    stamps: dict[tuple[str, str, str], datetime] = {}
    for records in result:
        for rec in records:
            if not _is_prerelease(rec.version):
                name, channel = rec.name.normalized, str(rec.channel or "").rstrip("/")
                version = str(rec.version)
                found.setdefault(name, {}).setdefault(channel, {})[version] = rec.version
                key = (name, channel, version)
                if rec.timestamp and (key not in stamps or rec.timestamp > stamps[key]):
                    stamps[key] = rec.timestamp
    versions, released = {}, {}
    for name, by_channel in found.items():
        channel = home.get(name, "")
        seen = by_channel.get(channel)
        if seen is None:
            seen = {v: ver for chan in by_channel.values() for v, ver in chan.items()}
        ordered = [v for v, _ in sorted(seen.items(), key=lambda kv: kv[1], reverse=True)]
        versions[name] = ordered
        stamp = stamps.get((name, channel, ordered[0])) or max(
            (s for (n, _, v), s in stamps.items() if n == name and v == ordered[0]), default=None
        )
        if stamp:
            released[name] = stamp.date().isoformat()
    for name, info in pending.result().items():
        versions[name] = info.get("versions") or [info["version"]]
        if info["released"]:
            released[name] = info["released"]
    return Availability(versions=versions, channels=channels, platform=platform, released=released)


PYPI_JSON = "https://pypi.org/pypi/{name}/json"


def _pypi_nodes(graph: DependencyGraph) -> dict[str, dict]:
    return {n: d for n, d in graph.graph.nodes(data=True) if d.get("kind") == "pypi"}


def _pypi_latest(name: str, timeout: float = 15) -> dict | None:
    """Newest release of ``name`` on PyPI and the date its first file was uploaded."""
    url = PYPI_JSON.format(name=urllib.parse.quote(name))
    # The project JSON lists every release, several MB for long-lived projects; gzip cuts
    # that about sixfold.
    request = urllib.request.Request(url, headers={"Accept-Encoding": "gzip"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
            if response.headers.get("Content-Encoding") == "gzip":
                body = gzip.decompress(body)
            data = json.loads(body)
    except (OSError, ValueError):
        return None
    version = data.get("info", {}).get("version")
    uploads = [f.get("upload_time_iso_8601") or f.get("upload_time") for f in data.get("urls", [])]
    uploads = [u for u in uploads if u]
    return {
        "version": version,
        "released": min(uploads)[:10] if uploads else None,
        "versions": _pypi_releases(data.get("releases") or {}, version),
    }


def _pypi_releases(releases: dict, latest: str | None) -> list[str]:
    """Final releases, newest first: the count before a version is how far behind it is."""
    found = []
    for name, files in releases.items():
        try:
            parsed = Version(name)
        except InvalidVersion:
            continue
        if parsed.is_prerelease or parsed.is_devrelease:
            continue
        # Fully yanked releases are not ones anybody could upgrade to.
        if files and all(f.get("yanked") for f in files):
            continue
        found.append((parsed, name))
    ordered = [name for _, name in sorted(found, reverse=True)]
    return ordered or ([latest] if latest else [])


def fetch_pypi(names: list[str]) -> dict[str, dict]:
    """``name -> {"version", "released"}`` from the PyPI JSON API, skipping unreachable names."""
    if not names:
        return {}
    # Each lookup is one small request that mostly waits on the network.
    with ThreadPoolExecutor(max_workers=32) as pool:
        found = dict(zip(names, pool.map(_pypi_latest, names), strict=True))
    return {n: info for n, info in found.items() if info and info.get("version")}


def with_availability(
    graph: DependencyGraph, availability: Availability, requested_only: bool = False
) -> DependencyGraph:
    """Copy of ``graph`` whose conda packages know their newest version.

    ``outdated`` marks the packages worth drawing attention to: all of them, or with
    ``requested_only`` just the ones that were asked for (the rest follow from those).
    """
    out = graph.copy()
    wanted = set(requested_specs(out)) if requested_only else None
    nodes = {**_conda_nodes(out), **_pypi_nodes(out)}
    for name, data in nodes.items():
        for key in ("latest", "outdated", "released", "behind"):
            data.pop(key, None)
        if name in availability.released:
            data["released"] = availability.released[name]
        latest = availability.latest(name)
        if not latest:
            continue
        data["latest"] = latest
        pypi = data["kind"] == "pypi"
        data["behind"] = availability.behind(
            name,
            data.get("version"),
            (lambda a, b: _pep440_newer(b, a)) if pypi else _conda_newer,
        )
        # requested_specs only covers conda packages; a pip package counts when it was asked for.
        asked = data.get("requested") if data["kind"] == "pypi" else name in (wanted or ())
        data["outdated"] = newer_available(data) and (wanted is None or bool(asked))
    return out


def _conda_newer(a: str, b: str) -> bool:
    va, vb = _version(a), _version(b)
    return bool(va is not None and vb is not None and va > vb)


def _pep440_newer(current: str | None, latest: str) -> bool:
    try:
        return current is not None and Version(current) < Version(latest)
    except InvalidVersion:
        return False


def newer_available(data: dict) -> bool:
    """Whether a node's newest version is newer than the installed one, marked or not."""
    if not data.get("latest"):
        return False
    if data.get("kind") == "pypi":
        return _pep440_newer(data.get("version"), data["latest"])
    if rattler is None:
        return False
    current, newest = _version(data.get("version") or ""), _version(data["latest"])
    return bool(current is not None and newest is not None and current < newest)


def has_requested(graph: DependencyGraph) -> bool:
    """Whether the source recorded which packages were asked for (history, spec file)."""
    return any(d.get("requested") for _, d in _conda_nodes(graph).items())


def outdated(graph: DependencyGraph) -> list[dict]:
    """Rows ``name, version, latest`` for packages with a newer version, from annotated graphs."""
    nodes = {**_conda_nodes(graph), **_pypi_nodes(graph)}
    return [
        {"name": name, "version": data.get("version", ""), "latest": data["latest"]}
        for name, data in sorted(nodes.items())
        if data.get("outdated")
    ]


def stale(graph: DependencyGraph, months: int, today: date | None = None) -> list[str]:
    """Packages whose newest release is more than ``months`` old."""
    return sorted(
        n for n, d in graph.graph.nodes(data=True) if is_stale(d.get("released"), months, today)
    )


def is_stale(released: str | None, months: int, today: date | None = None) -> bool:
    if not released or months <= 0:
        return False
    today = today or date.today()
    try:
        when = date.fromisoformat(released[:10])
    except ValueError:
        return False
    return (today.year - when.year) * 12 + today.month - when.month - (
        today.day < when.day
    ) >= months


# Plans ----------------------------------------------------------------------


@dataclass
class Change:
    name: str
    kind: str
    old_version: str = ""
    new_version: str = ""
    old_build: str = ""
    new_build: str = ""

    def describe(self) -> str:
        if self.kind == "add":
            return f"{self.name} {self.new_version} (new)"
        if self.kind == "remove":
            return f"{self.name} {self.old_version} (removed)"
        if self.kind == "rebuild":
            return f"{self.name} {self.old_version}: {self.old_build} -> {self.new_build}"
        return f"{self.name} {self.old_version} -> {self.new_version}"


@dataclass
class Plan:
    """The environment after changing some packages, relative to the current one."""

    targets: dict[str, str]
    update_all: bool
    changes: dict[str, Change]
    records: dict[str, dict]

    def __bool__(self) -> bool:
        return bool(self.changes)

    def counts(self) -> dict[str, int]:
        counts = dict.fromkeys(CHANGES, 0)
        for change in self.changes.values():
            counts[change.kind] += 1
        return counts

    def rows(self) -> list[dict]:
        order = {kind: i for i, kind in enumerate(("upgrade", "downgrade", "add", "remove"))}
        rows = [
            {
                "name": c.name,
                "change": c.kind,
                "from": c.old_version + (f" ({c.old_build})" if c.kind == "rebuild" else ""),
                "to": c.new_version + (f" ({c.new_build})" if c.kind == "rebuild" else ""),
                "target": c.name in self.targets,
            }
            for c in self.changes.values()
        ]
        return sorted(rows, key=lambda r: (order.get(r["change"], 9), r["name"]))


def relax_spec(spec: str) -> str:
    """Reduce a spec that names a build to just the package name.

    Histories record ``pkg==1.2=py313_0`` (sometimes ``pkg==1.2==py313_0``) when a package was
    installed from an exact record. That pins one build of one version, which would make any
    change to the package or to what it depends on unsolvable, so only the name is kept.
    """
    try:
        parsed = rattler.MatchSpec(spec)
    except Exception:
        return spec_name(spec)
    return spec_name(spec) if parsed.build else spec


def requested_specs(graph: DependencyGraph) -> dict[str, str]:
    nodes = _conda_nodes(graph)
    names = [n for n, d in nodes.items() if d.get("requested")]
    if not names:
        names = [n for n in graph.roots() if n in nodes]
    return {n: relax_spec(nodes[n].get("requested_spec") or n) for n in names}


def _locked(graph: DependencyGraph, skip: set[str], channels, platform) -> list:
    """Records of the installed packages, so the solver prefers to keep them."""
    nodes = {n: d for n, d in _conda_nodes(graph).items() if n not in skip}
    if not nodes:
        return []

    async def query():
        specs = [f"{name}=={data['version']}" for name, data in nodes.items()]
        return await _gateway().query(
            sources=channels, platforms=[platform, "noarch"], specs=specs, recursive=False
        )

    result = run_sync(query())
    locked = {}
    for records in result:
        for rec in records:
            data = nodes.get(rec.name.normalized)
            if data and str(rec.version) == data["version"] and rec.build == data.get("build"):
                locked[rec.name.normalized] = rec
    return list(locked.values())


def _plain(rec) -> dict:
    return {
        "version": str(rec.version),
        "build": rec.build,
        "channel": str(rec.channel or ""),
        "subdir": rec.subdir,
        "size": rec.size,
        "license": rec.license,
        "url": str(rec.url),
        "depends": list(rec.depends),
    }


def _classify(old: dict, new: dict) -> str | None:
    old_v, new_v = _version(old["version"]), _version(new["version"])
    if old_v is not None and new_v is not None and old_v != new_v:
        return "upgrade" if new_v > old_v else "downgrade"
    if old["version"] != new["version"]:
        return "upgrade"
    if old.get("build") != new["build"]:
        return "rebuild"
    return None


def plan_change(
    graph: DependencyGraph,
    targets: dict[str, str] | None = None,
    *,
    update_all: bool = False,
    channels: list[str] | None = None,
    platform: str | None = None,
) -> Plan:
    """Solve ``graph`` again with ``targets`` (name -> version) pinned.

    Requested packages keep their original spec; everything else stays at its
    installed version unless the new pins force it to move. With
    ``update_all`` nothing is kept, which gives the newest consistent set.
    """
    _require_rattler()
    targets = dict(targets or {})
    nodes = _conda_nodes(graph)
    unknown = sorted(set(targets) - set(nodes))
    if unknown:
        raise UpdateError(f"Not conda packages of this environment: {', '.join(unknown)}")
    channels = channels or graph_channels(graph)
    platform = platform or graph_platform(graph)

    specs = requested_specs(graph)
    for name, version in targets.items():
        specs[name] = f"{name}=={version}"
    try:
        locked = [] if update_all else _locked(graph, set(targets), channels, platform)
        solved = run_sync(
            rattler.solve(
                sources=channels,
                specs=list(specs.values()),
                platforms=[platform, "noarch"],
                locked_packages=locked,
                virtual_packages=_virtual_packages(platform),
                gateway=_gateway(),
            )
        )
    except UpdateError:
        raise
    except Exception as exc:
        wanted = ", ".join(f"{n} {v}" for n, v in targets.items()) or "the requested packages"
        raise UpdateError(f"No solution for {wanted}: {exc}") from exc

    records = {rec.name.normalized: _plain(rec) for rec in solved}
    changes: dict[str, Change] = {}
    for name, new in records.items():
        old = nodes.get(name)
        if old is None:
            changes[name] = Change(name, "add", new_version=new["version"], new_build=new["build"])
        elif kind := _classify(old, new):
            changes[name] = Change(
                name, kind, old["version"], new["version"], old.get("build", ""), new["build"]
            )
    for name, old in nodes.items():
        if name not in records:
            changes[name] = Change(name, "remove", old["version"], old_build=old.get("build", ""))
    return Plan(targets=targets, update_all=update_all, changes=changes, records=records)


def apply_plan(graph: DependencyGraph, plan: Plan) -> DependencyGraph:
    """Overlay ``plan`` on ``graph``: new versions, new edges and a ``change`` per node.

    Nodes the plan removes stay in the graph, marked ``change="remove"``, so the
    removal is visible. Nothing is marked on packages the plan leaves alone.
    """
    out = graph.copy()
    g = out.graph
    for name, change in plan.changes.items():
        if change.kind == "remove":
            g.nodes[name]["change"] = "remove"
            continue
        new = plan.records[name]
        if name not in g:
            g.add_node(name)
        data = g.nodes[name]
        data.pop("outdated", None)
        old_version = data.get("version")
        data.update(
            kind="conda",
            version=new["version"],
            build=new["build"],
            subdir=new["subdir"],
            size=new["size"],
            license=new["license"],
            url=new["url"],
            change=change.kind,
        )
        if change.kind != "add":
            data["old_version"] = old_version
            data["old_build"] = change.old_build
        latest, current = data.get("latest"), _version(new["version"])
        if latest and current is not None and (newest := _version(latest)) is not None:
            data["outdated"] = current < newest
    for name in plan.targets:
        if name in g:
            g.nodes[name]["target"] = True
    for name, change in plan.changes.items():
        if change.kind == "remove":
            continue
        new = plan.records[name]
        g.remove_edges_from(list(g.out_edges(name)))
        for dep in new["depends"]:
            target = spec_name(dep)
            if target not in g:
                g.add_node(target, kind="virtual" if target.startswith("__") else "missing")
            out.add_dependency(name, target, dep)
    return out
