import json

import pytest

from conda_visualizer.graph import DependencyGraph
from conda_visualizer.sources import load, open_source
from conda_visualizer.vendored import is_vendored_library, library_name, record_libraries
from tests.conftest import write_dist


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("libgfortran-040039e1.so.5.0.0", ("libgfortran", "5.0.0")),
        ("libgfortran.5.dylib", ("libgfortran", "5")),
        ("libarrow.so.1700", ("libarrow", "1700")),
        ("libarrow.1700.dylib", ("libarrow", "1700")),
        ("libopenblas64_p-r0-0cf96a72.3.23.dev.so", ("libopenblas64_p-r0", "3.23.dev")),
        ("libscipy_openblas64_-ff651d7f.so", ("libscipy_openblas64_", "")),
        ("msvcp140-0f2ea95580b32bcfc81c235d5751ce78.dll", ("msvcp140", "")),
        ("libcrypto-3-x64.dll", ("libcrypto", "3")),
        ("libstdc++.so.6.0.33", ("libstdc++", "6.0.33")),
    ],
)
def test_library_name_drops_repair_hashes_and_splits_soname_version(filename, expected):
    assert library_name(filename) == expected


@pytest.mark.parametrize(
    ("path", "vendored"),
    [
        ("numpy.libs/libgfortran-040039e1.so.5.0.0", True),
        ("PIL/.dylibs/libjpeg.62.dylib", True),
        ("pyarrow/libarrow.so.1700", True),
        ("torch/lib/libc10.so", True),
        ("numpy/_core/_umath.cpython-312-x86_64-linux-gnu.so", False),
        ("scipy/special/cython_special.abi3.so", False),
        ("pkg/_ext.pyd", False),
        ("pkg/module.py", False),
    ],
)
def test_extension_modules_are_not_vendored_libraries(path, vendored):
    assert is_vendored_library(path) is vendored


def test_record_libraries_reads_hash_and_size():
    record = "numpy.libs/libgfortran-040039e1.so.5.0.0,sha256=abc,100\nnumpy/__init__.py,,\n"
    [(name, copy)] = record_libraries("numpy", record)
    assert name == "libgfortran"
    assert copy.to_dict() == {
        "package": "numpy",
        "path": "numpy.libs/libgfortran-040039e1.so.5.0.0",
        "version": "5.0.0",
        "sha256": "abc",
        "size": 100,
    }


def test_venv_opens_without_conda_meta(venv):
    source = open_source(venv)
    assert source.kind == "venv"
    g = source.graph()
    pypi = {n for n, d in g.graph.nodes(data=True) if d["kind"] == "pypi"}
    assert pypi == {"numpy", "scipy", "pyarrow", "pip"}
    assert g.graph.has_edge("scipy", "numpy")
    assert g.node("pyarrow")["requested"]


def test_copies_of_one_library_share_a_node(venv):
    g = load(venv)
    gfortran = g.node("libgfortran")
    assert gfortran["kind"] == "native"
    assert gfortran["vendored_by"] == 2
    # Different hashes: two separate binaries, not one file shipped twice.
    assert gfortran["builds"] == 2
    assert gfortran["version"] == "5.0.0"
    assert sorted(c["package"] for c in gfortran["copies"]) == ["numpy", "scipy"]
    assert set(g.graph.predecessors("libgfortran")) == {"numpy", "scipy"}
    assert g.graph.edges["numpy", "libgfortran"]["spec"] == "vendored"
    assert g.node("libarrow")["vendored_by"] == 1
    # Extension modules and pure-Python files never become libraries.
    natives = {n for n, d in g.graph.nodes(data=True) if d["kind"] == "native"}
    assert natives == {"libgfortran", "libscipy_openblas64_", "libquadmath", "libarrow"}


def test_identical_copies_count_as_one_build(venv):
    site = venv / "lib" / "python3.12" / "site-packages"
    write_dist(site, "other", "1.0", [("other.libs/libgfortran-040039e1.so.5.0.0", "aaa", "100")])
    gfortran = load(venv).node("libgfortran")
    assert gfortran["vendored_by"] == 3
    assert gfortran["builds"] == 2


def test_vendored_library_named_like_a_conda_package_gets_its_own_node(prefix):
    site = prefix / "lib" / "python3.12" / "site-packages"
    write_dist(site, "wheel_pkg", "1.0", [("wheel_pkg.libs/base-0123abcd.so.1", "h", "1")])
    g = load(prefix)
    assert g.node("base")["kind"] == "conda"
    assert g.node("base [vendored]")["kind"] == "native"
    assert g.graph.has_edge("wheel_pkg", "base [vendored]")


def test_conda_installed_dists_are_not_scanned_for_libraries(prefix):
    site = prefix / "lib" / "python3.12" / "site-packages"
    write_dist(site, "lib", "1.5", [("lib/libfoo.so.1", "h", "1")], installer="conda")
    g = load(prefix)
    assert "libfoo" not in g


def test_native_nodes_export_their_copies(venv):
    g: DependencyGraph = load(venv)
    node = next(n for n in json.loads(g.to_json())["nodes"] if n["id"] == "libgfortran")
    assert len(node["copies"]) == 2
    # DOT cannot carry the list, but keeps the counts.
    line = next(line for line in g.to_dot().splitlines() if line.startswith('  "libgfortran"'))
    assert 'vendored_by="2"' in line and "copies" not in line
    assert g.records()[0]["kind"]
