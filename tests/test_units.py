"""Pure logic: import names, prefixes, TOML writing, private sets and naming."""

from __future__ import annotations

import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from helpers import can_compile_extensions, compile_extension, write_dist_info, write_tree
from subenv.errors import SubenvError
from subenv.lockfile import Lock, LockedPackage
from subenv.names import import_prefixes, minimal_prefixes, normalize, overlaps, requirement_name, scan_site
from subenv.plan import assign_names, check_collisions, make_plan
from subenv.sources import RealmSpec
from subenv.tomlw import dumps
from subenv_runtime._registry import PrefixIndex


def test_names():
    assert normalize("Foo_Bar.baz") == "foo-bar-baz"
    assert requirement_name("Legacy_SDK[extra]>=3 ; python_version>'3'") == "legacy-sdk"
    assert overlaps("a", "a.b") and overlaps("a.b", "a") and not overlaps("a.b", "a.c") and not overlaps("ab", "a")
    assert minimal_prefixes({"a", "a.b", "c.d", "c.d.e"}) == {"a", "c.d"}


def test_import_prefixes(tmp_path):
    write_tree(tmp_path, {
        "pkg/__init__.py": "", "pkg/sub.py": "", "mod.py": "",
        "ns/portion/__init__.py": "", "ns/flat.py": "",
        "_ext.cpython-313-x86_64-linux-gnu.so": "", "README.txt": "", "x.pth": "",
    })
    files = ["pkg/__init__.py", "pkg/sub.py", "mod.py", "ns/portion/__init__.py", "ns/flat.py",
             "_ext.cpython-313-x86_64-linux-gnu.so", "README.txt", "x.pth", "../../bin/tool", "pkg-1.dist-info/RECORD"]
    assert import_prefixes(tmp_path, files) == {"pkg", "mod", "ns.portion", "ns.flat", "_ext"}


def test_scan_site(tmp_path):
    write_tree(tmp_path, {"a/__init__.py": "", "a.pth": ""})
    write_dist_info(tmp_path, "A-Pkg", "1.2", ["a/__init__.py", "a.pth"])
    d = scan_site(tmp_path)["a-pkg"]
    assert (d.version, d.prefixes, d.pth_files) == ("1.2", {"a"}, ["a.pth"])


def test_prefix_index():
    idx = PrefixIndex(["urllib3", "google.api_core"])
    assert idx.match("urllib3") == "urllib3"
    assert idx.match("urllib3.util.retry") == "urllib3"
    assert idx.match("google.api_core.x") == "google.api_core"
    assert idx.match("google") == ""
    assert idx.match("google.protobuf") is None
    assert idx.match("urllib") is None


def test_tomlw_roundtrip():
    doc = {
        "project": {"name": "x", "dependencies": ["a>=1", "b", "c"]},
        "tool": {"uv": {"package": False, "index": [{"name": "corp", "url": "../idx"}], "sources": {"p": {"path": "../p"}}},
                 "subenv": {"realm": "r", "released": []}},
    }
    assert tomllib.loads(dumps(doc, "# header\n")) == doc


def _dist(tmp_path, name, version, prefixes):
    from subenv.names import InstalledDist

    return InstalledDist(normalize(name), version, tmp_path / f"{name}.dist-info", prefixes=set(prefixes))


def _lock(edges: dict[str, list[str]]) -> Lock:
    return Lock([LockedPackage(n, "0", {"registry": "x"}, [(d, None) for d in deps]) for n, deps in edges.items()])


def test_private_closure_and_naming(tmp_path):
    spec = RealmSpec("old", ("old-sdk",))
    lock = _lock({
        "subenv-realm-old": ["old-sdk"],
        "old-sdk": ["requests", "six", "extra-lib"],
        "requests": ["urllib3", "idna"],
        "urllib3": [], "idna": [], "six": [], "extra-lib": [],
    })
    staged = {n: _dist(tmp_path, n, v, [n.replace("-", "_")]) for n, v in {
        "old-sdk": "3", "requests": "2.28", "urllib3": "1.26", "idna": "3.4", "six": "1.16", "extra-lib": "1",
    }.items()}
    main = {n: _dist(tmp_path, n, v, [n]) for n, v in {"requests": "2.28", "urllib3": "2.2", "idna": "3.4", "six": "1.16"}.items()}
    plan = make_plan(spec, lock, staged, main)
    assert plan.owners == ["old-sdk"]
    assert plan.private == ["extra-lib", "old-sdk", "requests", "urllib3"]
    assert plan.reasons["requests"] == "depends on private urllib3"
    assert plan.shared == ["idna", "six"]
    assign_names([plan], main)
    assert plan.qualified == {"requests", "urllib3"}
    assert plan.plain == ["extra-lib", "old-sdk"]
    check_collisions([plan], main)


def test_shared_realm_only_package_is_renamed_in_both(tmp_path):
    plans = []
    for realm in ("a", "b"):
        spec = RealmSpec(realm, (f"own-{realm}",))
        lock = _lock({f"subenv-realm-{realm}": [f"own-{realm}"], f"own-{realm}": ["common"], "common": []})
        staged = {f"own-{realm}": _dist(tmp_path, f"own-{realm}", "1", [f"own_{realm}"]),
                  "common": _dist(tmp_path, "common", "1", ["common"])}
        plans.append(make_plan(spec, lock, staged, {}))
    assign_names(plans, {})
    assert [p.qualified for p in plans] == [{"common"}, {"common"}]


def test_owner_collision(tmp_path):
    spec = RealmSpec("r", ("thing",))
    lock = _lock({"subenv-realm-r": ["thing"], "thing": []})
    plan = make_plan(spec, lock, {"thing": _dist(tmp_path, "thing", "1", ["yaml"])}, {})
    main = {"pyyaml": _dist(tmp_path, "pyyaml", "6", ["yaml"])}
    assign_names([plan], main)
    with pytest.raises(SubenvError, match="which main package pyyaml also provides"):
        check_collisions([plan], main)


def test_owner_installed_in_main(tmp_path):
    spec = RealmSpec("r", ("thing",))
    lock = _lock({"subenv-realm-r": ["thing"], "thing": []})
    with pytest.raises(SubenvError, match="thing is installed in the main environment"):
        make_plan(spec, lock, {"thing": _dist(tmp_path, "thing", "2", ["thing"])}, {"thing": _dist(tmp_path, "thing", "1", ["thing"])})


@pytest.mark.parametrize("name", ["legacy-sdk", "Legacy", "3d", "class", "bad name", ""])
def test_realm_names_are_identifiers(name):
    with pytest.raises(SubenvError, match="not a lower-case Python identifier"):
        RealmSpec(name, ("x",)).validate()


def test_realm_spec_key():
    from subenv.sources import suggest_realm_name

    RealmSpec("legacy_sdk2", ("x",)).validate()
    assert RealmSpec("legacy_sdk2", ("x",)).key == "legacy_sdk2"
    assert [suggest_realm_name(n) for n in ("legacy-sdk", "3d.lib", "class", "Zope.Interface")] == [
        "legacy_sdk", "r_3d_lib", "class_", "zope_interface"]


@pytest.mark.skipif(sys.platform != "linux" or not shutil.which("cc"), reason="builds ELF files")
def test_shared_library_clash(tmp_path):
    from types import SimpleNamespace

    from subenv.checks.native import SharedLibraryCheck
    from subenv.binary import read

    def lib(site: Path, rel: str, soname: str, body: str, needed: str | None = None) -> None:
        out = site / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        src = tmp_path / (out.name + ".c")
        src.write_text(body)
        cmd = ["cc", "-shared", "-fPIC", str(src), "-o", str(out), f"-Wl,-soname,{soname}"]
        if needed:
            cmd += [f"-L{site / 'gpu_libs'}", f"-l:{needed}"]
        subprocess.check_call(cmd)

    def dist(site: Path, name: str, files: list[str]):
        from subenv.names import InstalledDist

        return InstalledDist(name, "1", site / f"{name}.dist-info", files=files)

    realm, main = tmp_path / "realm", tmp_path / "main"
    lib(realm, "gpu_libs/libcore.so.1", "libcore.so.1", "int core(void){return 1;}")
    lib(realm, "pkg/_ext.so", "_ext.so", "int core(void); int ext(void){return core();}", needed="libcore.so.1")
    lib(main, "gpu_libs/libcore.so.1", "libcore.so.1", "int core(void){return 2;} int more(void){return 3;}")
    assert read(realm / "pkg/_ext.so").needed[0] == "libcore.so.1"
    assert read(realm / "gpu_libs/libcore.so.1").name == "libcore.so.1"

    staged = {"pkg": dist(realm, "pkg", ["pkg/_ext.so"]), "gpu-libs": dist(realm, "gpu-libs", ["gpu_libs/libcore.so.1"])}
    plan = SimpleNamespace(private=["gpu-libs", "pkg"], staged=staged)
    ctx = SimpleNamespace(plan=plan, main_installed={"gpu-libs": dist(main, "gpu-libs", ["gpu_libs/libcore.so.1"])})
    findings = SharedLibraryCheck().run(ctx)
    assert len(findings) == 1 and "ship different libcore.so.1" in findings[0].message
    assert findings[0].rules_out == ("in-process",)

    shutil.copy(realm / "gpu_libs/libcore.so.1", main / "gpu_libs/libcore.so.1")
    assert SharedLibraryCheck().run(ctx) == []  # the same file loaded once is fine


def test_rtld_global_and_singletons(tmp_path):
    from types import SimpleNamespace

    from subenv.checks.builtin import SingletonCheck
    from subenv.checks.native import GlobalSymbolsCheck
    from subenv.names import InstalledDist

    write_tree(tmp_path, {"torchish/__init__.py": "import ctypes\nctypes.CDLL('x', mode=ctypes.RTLD_GLOBAL)\n"})
    staged = {"torchish": InstalledDist("torchish", "1", tmp_path / "t.dist-info", files=["torchish/__init__.py"])}
    plan = SimpleNamespace(qualified={"torchish", "gevent"}, staged=staged)
    ctx = SimpleNamespace(plan=plan, project=SimpleNamespace(tool={"singletons": ["TorchIsh"]}))
    staged["gevent"] = InstalledDist("gevent", "1", tmp_path / "g.dist-info", files=[])
    assert GlobalSymbolsCheck().run(ctx) == []  # no native code for either copy to bind
    messages = [f.message for f in SingletonCheck().run(ctx)]
    assert any("gevent: it patches the standard library" in m for m in messages)
    assert any("torchish is listed in [tool.subenv] singletons" in m for m in messages)


@pytest.mark.skipif(not can_compile_extensions(), reason="needs a C compiler (cc, or MSVC on Windows)")
def test_binary_reads_this_platforms_extensions(tmp_path):
    from subenv import binary

    src = """
    #include <Python.h>
    #include <stdlib.h>
    static struct PyModuleDef def = {PyModuleDef_HEAD_INIT, "_probe", NULL, -1, NULL};
    PyMODINIT_FUNC PyInit__probe(void) { srand(3); return PyModule_Create(&def); }
    """
    ext = compile_extension(src, "_probe", tmp_path)
    b = binary.read(ext)
    assert b is not None and b.format == binary.platform_format()
    assert binary.is_library_name(ext.name)
    assert "PyInit__probe" in b.exported
    assert "srand" in b.imported
    assert any(s.startswith("PyModule_Create") for s in b.imported)
    if b.format == "pe":  # imports are grouped by the DLL that provides them
        python_dll = next(d for d in b.imported_from if d.startswith("python3"))
        assert any(s.startswith("PyModule_Create") for s in b.imported_from[python_dll])
    assert binary.read(tmp_path / "_probe.c") is None


@pytest.mark.parametrize(("filename", "native"), [
    ("x.so", True), ("libz.so.1", True), ("x.dylib", True), ("X.DLL", True), ("x.cp313-win_amd64.pyd", True),
    ("x.py", False), ("so.txt", False),
])
def test_library_names(filename, native):
    from subenv import binary

    assert binary.is_library_name(filename) is native


@pytest.mark.parametrize(("name", "hashed"), [
    ("libXau-154567c4.so.6.0.0", True),                                       # auditwheel
    ("libscipy_openblas64_-13e2df515630b4a41f92893938845698.dll", True),     # delvewheel
    ("libcore.so.1", False), ("libfoo-1.2.so", False), ("libjpeg-deadbeefcafe.so", False),
])
def test_wheel_repair_hashed_names(name, hashed, tmp_path):
    from subenv.checks.native import _same_library

    a, b = tmp_path / "a", tmp_path / "b"
    a.write_bytes(b"one")
    b.write_bytes(b"two, patched differently")
    assert _same_library(name, a, b) is hashed


@pytest.mark.parametrize(("fmt", "name", "key"), [
    ("elf", "libcore.so.1", "libcore.so.1"),
    ("pe", "C:/x/LIBCORE.DLL", "libcore.dll"),
    ("macho", "@rpath/libomp.dylib", "@rpath/libomp.dylib"),                # dyld reuses any image with this id
    ("macho", "@loader_path/.dylibs/libtiff.6.dylib", None),                # delocate: inside the caller's package
    ("macho", "@executable_path/../lib/libx.dylib", None),
    ("macho", "/usr/lib/libSystem.B.dylib", "/usr/lib/libSystem.B.dylib"),
])
def test_loader_library_keys(fmt, name, key):
    from subenv.binary import Binary
    from subenv.checks.native import _key

    assert _key(Binary(fmt), name) == key


@pytest.mark.skipif(sys.platform != "linux" or not shutil.which("cc"), reason="builds ELF files")
def test_rtld_global_overlap(tmp_path):
    from types import SimpleNamespace

    from subenv.checks.native import GlobalSymbolsCheck
    from subenv.names import InstalledDist

    def copy(site: Path, loader: str, body: str):
        write_tree(site, {"glob/__init__.py": loader})
        src = site / "core.c"
        src.write_text(body)
        subprocess.check_call(["cc", "-shared", "-fPIC", str(src), "-o", str(site / "glob/_core.so")])
        return InstalledDist("glob", "1", site / "glob.dist-info", files=["glob/__init__.py", "glob/_core.so"])

    uses = "import ctypes, os\nctypes.CDLL(os.path.join(os.path.dirname(__file__), '_core.so'), mode=ctypes.RTLD_GLOBAL)\n"
    realm = copy(tmp_path / "realm", uses, "int glob_core(void){return 1;} int PyInit__core(void){return 0;}")
    main = copy(tmp_path / "main", "# RTLD_GLOBAL in a comment\nX = 'RTLD_GLOBAL'\n",
                "int glob_core(void); int glob_ext(void){return glob_core();}")
    plan = SimpleNamespace(qualified={"glob"}, staged={"glob": realm})
    findings = GlobalSymbolsCheck().run(SimpleNamespace(plan=plan, main_installed={"glob": main}))
    assert len(findings) == 1 and "the realm's glob loads native code with RTLD_GLOBAL" in findings[0].message
    assert "(glob_core)" in findings[0].message  # PyInit__core is Python's name space, never counted

    swapped = SimpleNamespace(qualified={"glob"}, staged={"glob": main})
    findings = GlobalSymbolsCheck().run(SimpleNamespace(plan=swapped, main_installed={"glob": realm}))
    assert len(findings) == 1 and findings[0].message.startswith("main's glob")

    apart = copy(tmp_path / "apart", "", "int other_ext(void){return 2;}")  # imports nothing of the global copy
    assert GlobalSymbolsCheck().run(SimpleNamespace(plan=plan, main_installed={"glob": apart})) == []


def test_smoke_tells_own_failures_from_clashes(monkeypatch):
    from types import SimpleNamespace

    from subenv.checks.smoke import SmokeCheck

    def report(errors):
        return {"leaks": [], "plain_loaded": [], "errors": errors, "imported": 3}

    root = "_subenv.r.lib"
    with_main = report([{"module": root, "error": "ImportError: x"}, {"module": "_subenv.r.cli", "error": "ImportError: y"}])
    calls = []

    def fake(self, ctx, preload):
        calls.append(preload)
        return with_main if preload else report(alone)

    monkeypatch.setattr(SmokeCheck, "_report", fake)
    plan = SimpleNamespace(spec=SimpleNamespace(name="r", key="r"), owner_prefixes=set(), qualified_prefixes={"lib", "cli"})
    ctx = SimpleNamespace(plan=plan, main_installed={"lib": SimpleNamespace(prefixes={"lib", "cli"})},
                          project=SimpleNamespace(tool={}))

    alone = [{"module": "_subenv.r.cli", "error": "ImportError: y"}]
    levels = {f.message.split(":")[0]: f.level for f in SmokeCheck().run(ctx)}
    assert calls == [["cli", "lib"], []]
    assert levels["realm packages fail to import next to main"] == "blocker"
    assert levels["realm packages fail to import even without main's copies loaded (a missing dependency or an unsupported platform)"] == "warning"

    alone = [{"module": root, "error": "ImportError: x"}, {"module": "_subenv.r.cli", "error": "ImportError: y"}]
    assert all(f.level != "blocker" for f in SmokeCheck().run(ctx))


def test_c_api_through_ctypes(tmp_path):
    from types import SimpleNamespace

    from subenv.checks.native import CApiCheck
    from subenv.names import InstalledDist

    write_tree(tmp_path, {"cty/__init__.py": (
        "import ctypes\n"
        "imp = ctypes.pythonapi.PyImport_ImportModule\n"
        "cap = getattr(ctypes.pythonapi, 'PyCapsule_Import')\n"
        "lib = ctypes.PyDLL(None)  # ctypes.pythonapi.Py_Finalize in a comment\n"
        "n = ctypes.pythonapi.PyLong_FromLong\n"
    ), "plain/__init__.py": "x = obj.PyImport_ImportModule\n"})
    staged = {
        "cty": InstalledDist("cty", "1", tmp_path / "cty.dist-info", files=["cty/__init__.py"]),
        "plain": InstalledDist("plain", "1", tmp_path / "plain.dist-info", files=["plain/__init__.py"]),
    }
    ctx = SimpleNamespace(plan=SimpleNamespace(private=["cty", "plain"], staged=staged))
    blockers = [f.message for f in CApiCheck().run(ctx) if f.level == "blocker"]
    assert len(blockers) == 2, blockers
    assert any("calls PyImport_ImportModule through ctypes (cty/__init__.py:2)" in m for m in blockers)
    assert any("calls PyCapsule_Import through ctypes (cty/__init__.py:3)" in m for m in blockers)
    assert not any("Py_Finalize" in m or "PyLong_FromLong" in m or "plain" in m for m in blockers)
