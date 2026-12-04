"""Shared libraries bundled inside installed wheels.

auditwheel, delocate and delvewheel copy a wheel's native dependencies into the wheel
(``numpy.libs/``, ``PIL/.dylibs/``, ``scipy.libs/``) instead of declaring them, so two
packages can each carry their own copy of libgfortran or libarrow. ``vendored_libraries``
reads each dist's ``RECORD`` and groups the copies by library, which lets the graph show
one node per library as if it had been declared as a shared dependency.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from pathlib import Path

#: ``libfoo.so``, ``libfoo.so.1.2``, ``libfoo.1.2.dylib``, ``foo.dll``.
_SHARED = re.compile(r"\.(so(\.\d+)*|dylib|dll)$", re.I)

#: Python extension modules are shared objects too, but they are the package's own code.
_EXTENSION = re.compile(r"\.(cpython-|abi3|pypy|cp\d+-)|\.pyd$", re.I)

#: Directories the repair tools copy libraries into.
_VENDOR_DIRS = re.compile(r"(^|/)([^/]+\.libs|\.dylibs)/")

#: auditwheel appends ``-<8 hex>`` and delvewheel ``-<32 hex>`` to make names unique.
_HASH = re.compile(r"-([0-9a-f]{32}|[0-9a-f]{8})(?=[-.]|$)")


@dataclass
class Copy:
    package: str
    path: str
    version: str = ""
    sha256: str = ""
    size: int | None = None

    def to_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if v not in ("", None)}


@dataclass
class Library:
    name: str
    copies: list[Copy] = field(default_factory=list)

    @property
    def packages(self) -> list[str]:
        return sorted({c.package for c in self.copies})

    @property
    def versions(self) -> list[str]:
        return sorted({c.version for c in self.copies if c.version})

    @property
    def builds(self) -> int:
        """Distinct files across the copies; 1 when every package carries the same binary."""
        return len({c.sha256 or f"{c.package}/{c.path}" for c in self.copies})


def library_name(filename: str) -> tuple[str, str]:
    """``libgfortran-040039e1.so.5.0.0`` -> ``("libgfortran", "5.0.0")``.

    The name drops the repair tool's hash and the platform suffix; the version is the
    soname version (``.so.N``, ``libfoo.N.dylib``), or empty when the file carries none.
    """
    stem = filename
    version = ""
    match = re.search(r"\.so((?:\.\d+)+)$", stem, re.I)
    if match:
        version = match.group(1).lstrip(".")
        stem = stem[: match.start()]
    else:
        stem = re.sub(r"\.(so|dylib|dll)$", "", stem, flags=re.I)
    # The hash comes before any version auditwheel left in the stem
    # (libopenblas64_p-r0-0cf96a72.3.23.dev).
    stem = _HASH.sub("", stem)
    if not version:
        # The name ends at the first dotted number: libz.1.3.1.zlib-ng, libfoo.2.dylib.
        match = re.match(r"(.+?)\.(\d[\d.]*(?:\.dev\d*)?)(?:\.[a-z][\w-]*)?$", stem, re.I)
        if match:
            stem, version = match.group(1), match.group(2)
    # libarrow-1700 / libssl-3-x64 style versions sit after a dash on Windows and in some sonames.
    match = re.match(r"(.+?)-(\d[\w.]*)(?:-x64|-arm64)?$", stem)
    if match and not version:
        stem, version = match.group(1), match.group(2)
    return stem.lower(), version


def is_vendored_library(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    if not _SHARED.search(name) or _EXTENSION.search(name):
        return False
    return bool(_VENDOR_DIRS.search(path)) or name.lower().startswith("lib")


def record_libraries(package: str, record: str) -> list[tuple[str, Copy]]:
    """Library name and copy for every vendored shared library listed in a ``RECORD``."""
    found = []
    for row in csv.reader(io.StringIO(record)):
        if not row:
            continue
        path = row[0]
        if not is_vendored_library(path):
            continue
        name, version = library_name(path.rsplit("/", 1)[-1])
        digest = row[1].split("=", 1)[1] if len(row) > 1 and "=" in row[1] else ""
        size = int(row[2]) if len(row) > 2 and row[2].isdigit() else None
        found.append((name, Copy(package, path, version, digest, size)))
    return found


def vendored_libraries(dists: list[tuple[str, Path]]) -> dict[str, Library]:
    """Group the shared libraries vendored by ``(package, dist-info dir)`` pairs by library."""
    libraries: dict[str, Library] = {}
    for package, dist in dists:
        try:
            record = (dist / "RECORD").read_text(errors="replace")
        except OSError:
            continue
        for name, copy in record_libraries(package, record):
            libraries.setdefault(name, Library(name)).copies.append(copy)
    return dict(sorted(libraries.items()))
