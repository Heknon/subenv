"""``subenv`` end to end against local wheels: real uv, no network."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import sysconfig
import textwrap
from pathlib import Path

import pytest

from helpers import build_wheel, can_compile_extensions, compile_extension

pytestmark = pytest.mark.skipif(not shutil.which("uv"), reason="needs uv")

PY = f"{sys.version_info.major}.{sys.version_info.minor}"


def clean_env(**extra: str) -> dict[str, str]:
    """The test runner's environment minus anything that points uv at another project."""
    env = {k: v for k, v in os.environ.items() if k not in ("UV_PROJECT_ENVIRONMENT", "VIRTUAL_ENV")}
    return {**env, "UV_NO_PROGRESS": "1", **extra}


def subenv(project: Path, *args: str, check: bool = True, env: dict | None = None) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        [sys.executable, "-m", "subenv", "--project", str(project), *args],
        capture_output=True, text=True, env={**clean_env(), **(env or {})},
    )
    if check and proc.returncode != 0:
        raise AssertionError(f"subenv {' '.join(args)} exited {proc.returncode}\n{proc.stdout}\n{proc.stderr}")
    return proc


def venv_python(project: Path) -> str:
    if sys.platform == "win32":
        return str(project / ".venv" / "Scripts" / "python.exe")
    return str(project / ".venv" / "bin" / "python")


def run(project: Path, code: str, *extra: str) -> str:
    proc = subprocess.run([venv_python(project), *extra, "-c", textwrap.dedent(code)], capture_output=True, text=True, cwd=project)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def pure_wheels(dest: Path) -> None:
    for version in ("1.0", "2.0"):
        build_wheel(dest, "dep", version, {
            "dep/__init__.py": f"VERSION = {version!r}\nfrom .core import Thing\n",
            "dep/core.py": f"class Thing:\n    version = {version!r}\n",
        })
    build_wheel(dest, "helper", "1.0", {"helper/__init__.py": "NAME = 'helper'\n"})
    build_wheel(dest, "uses-dep", "1.0", {
        "uses_dep/__init__.py": "import dep\ndef dep_version():\n    return dep.VERSION\n",
    }, requires=["dep"])
    build_wheel(dest, "realm-only", "1.0", {"realm_only/__init__.py": "import dep\nVERSION = dep.VERSION\n"}, requires=["dep"])
    build_wheel(dest, "old-sdk", "3.0", {
        "old_sdk/__init__.py": """
            import dep, helper, uses_dep, realm_only
            def versions():
                return {"dep": dep.VERSION, "uses_dep": uses_dep.dep_version(), "realm_only": realm_only.VERSION,
                        "dep_module": dep.__name__, "helper_shared": helper.__name__}
        """,
    }, requires=["dep<2", "helper", "uses-dep", "realm-only"])


def make_project(tmp_path: Path, deps: list[str], extra: str = "") -> Path:
    project = tmp_path / "app"
    wheels = project / "wheels"
    pure_wheels(wheels)
    (project / ".python-version").write_text(PY + "\n")
    (project / "pyproject.toml").write_text(textwrap.dedent(f"""
        [project]
        name = "app"
        version = "0"
        requires-python = ">={PY}"
        dependencies = {json.dumps(deps)}

        [tool.uv]
        package = false
        no-index = true
        find-links = ["wheels"]
    """).lstrip() + extra)
    return project


def test_no_realms_is_plain_uv(tmp_path):
    project = make_project(tmp_path, ["dep>=2"])
    subenv(project, "sync")
    assert not list((project / ".venv").glob("lib/*/site-packages/_subenv.pth"))
    assert not (project / ".venv" / "subenv").exists()


def test_add_sync_and_use(tmp_path):
    project = make_project(tmp_path, ["dep>=2", "helper", "uses-dep", "old-sdk"])
    out = subenv(project, "add", "old-sdk").stdout
    assert "moved old-sdk out of [project.dependencies]" in out
    assert "realm old_sdk  tier: in-process" in out

    state = json.loads((project / ".venv" / "subenv" / "state.json").read_text())["realms"]["old_sdk"]
    assert state["owners"] == ["old-sdk"]
    assert state["shared"] == ["helper"]
    assert state["qualified"] == ["dep", "uses-dep"]
    assert state["private"]["uses-dep"] == "depends on private dep"
    assert state["private"]["realm-only"] == "not in main"

    versions = json.loads(run(project, """
        import json, dep, uses_dep, old_sdk
        print(json.dumps({"main": dep.VERSION, "main_uses": uses_dep.dep_version(), "realm": old_sdk.versions()}))
    """))
    assert versions == {
        "main": "2.0", "main_uses": "2.0",
        "realm": {"dep": "1.0", "uses_dep": "1.0", "realm_only": "1.0", "dep_module": "_subenv.old_sdk.dep",
                  "helper_shared": "helper"},
    }
    # Plain uv keeps working: the owner is no longer a project dependency.
    subprocess.run(["uv", "sync", "--project", str(project), "-q"], check=True, env=clean_env())
    assert run(project, "import old_sdk; print(old_sdk.versions()['dep'])") == "1.0"
    assert run(project, "from subenv_realms import old_sdk; print(old_sdk.dep.VERSION)") == "1.0"
    # The generated realm project resolves against the same local wheels.
    generated = (project / ".subenv" / "realms" / "old_sdk" / "pyproject.toml").read_text()
    assert 'find-links = ["../../../wheels"]' in generated
    assert '"helper==1.0"' in generated

    second = subenv(project, "sync").stdout
    assert "(unchanged)" in second
    subenv(project, "sync", "--locked")
    subenv(project, "lock", "--check")

    status = subenv(project, "status").stdout
    assert "dep (version differs (main 2.0, realm 1.0), renamed)" in status

    subenv(project, "remove", "old_sdk")
    assert "[tool.subenv" not in (project / "pyproject.toml").read_text()
    assert not (project / ".subenv" / "realms" / "old_sdk").exists()
    assert not (project / ".venv" / "subenv").exists()


def test_disabled_runtime_by_env(tmp_path):
    project = make_project(tmp_path, ["dep>=2"], '\n[tool.subenv.realms.old]\nrequires = ["old-sdk"]\n')
    subenv(project, "sync")
    proc = subprocess.run([venv_python(project), "-c", "import old_sdk"], capture_output=True, text=True,
                          env=clean_env(SUBENV_DISABLE="1"))
    assert proc.returncode != 0 and "No module named 'old_sdk'" in proc.stderr


def test_owner_still_in_dependencies(tmp_path):
    project = make_project(tmp_path, ["dep>=2", "old-sdk"], '\n[tool.subenv.realms.old]\nrequires = ["old-sdk"]\n')
    proc = subenv(project, "sync", check=False)
    assert proc.returncode == 1
    assert "old-sdk is in [project.dependencies] and in realm 'old'" in proc.stderr


@pytest.mark.parametrize("isolation, message", [
    ("process", "is not available in subenv"),
    ("bogus", "unknown isolation 'bogus'"),
])
def test_isolation_values(tmp_path, isolation, message):
    project = make_project(tmp_path, ["dep>=2"], f'\n[tool.subenv.realms.old]\nrequires = ["old-sdk"]\nisolation = "{isolation}"\n')
    proc = subenv(project, "sync", check=False)
    assert proc.returncode == 1 and message in proc.stderr


LEAKY = """
#define PY_SSIZE_T_CLEAN
#include <Python.h>
static struct PyModuleDef def = {PyModuleDef_HEAD_INIT, "_core", NULL, -1, NULL};
PyMODINIT_FUNC PyInit__core(void) {
    PyObject *m = PyModule_Create(&def);
    if (!m) return NULL;
    /* Imports its own package by absolute name from C, like many compiled packages do. */
    PyObject *pkg = PyImport_ImportModuleLevel("fastdep", NULL, NULL, NULL, 0);
    if (!pkg) { Py_DECREF(m); return NULL; }
    PyModule_AddObject(m, "package", pkg);
    return m;
}
"""


def native_project(tmp_path, source=LEAKY):
    project = make_project(tmp_path, ["fastdep>=2"], '\n[tool.subenv.realms.native]\nrequires = ["old-native"]\n')
    wheels = project / "wheels"
    so = compile_extension(source, "_core", tmp_path / "build")
    tag = f"cp{sys.version_info.major}{sys.version_info.minor}"
    for version in ("1.0", "2.0"):
        build_wheel(wheels, "fastdep", version, {"fastdep/__init__.py": f"VERSION = {version!r}\nfrom . import _core\n"},
                    tag=f"{tag}-{tag}-{sysconfig.get_platform().replace('-', '_').replace('.', '_')}", binary_files={f"fastdep/{so.name}": so.read_bytes()})
    build_wheel(wheels, "old-native", "1.0", {"old_native/__init__.py": "import fastdep\nVERSION = fastdep.VERSION\n"},
                requires=["fastdep<2"])
    return project


native_cc = pytest.mark.skipif(not can_compile_extensions(), reason="needs a C compiler (cc, or MSVC on Windows)")


@native_cc
def test_c_level_import_resolves_through_realm(tmp_path):
    project = native_project(tmp_path)
    proc = subenv(project, "sync")
    assert "realm native  tier: in-process" in proc.stdout
    assert "blocked" not in proc.stdout
    out = run(project, """
        import fastdep, old_native, sys
        realm = sys.modules["_subenv.native.fastdep"]
        print(fastdep.VERSION, old_native.VERSION, realm._core.package is realm, fastdep._core.package is fastdep)
    """)
    assert out == "2.0 1.0 True True"


@native_cc
def test_unsupported_c_api_blocks_in_process(tmp_path):
    # Holds the address of a function that edits the process-wide built-in module table.
    # Used, so no linker drops it (MSVC removes unreferenced data).
    source = LEAKY.replace('PyModule_AddObject(m, "package", pkg);', 'PyModule_AddObject(m, "package", pkg);\n'
                           '    PyModule_AddObject(m, "keep", PyLong_FromVoidPtr((void *)PyImport_AppendInittab));', 1)
    project = native_project(tmp_path, source)
    proc = subenv(project, "sync", check=False)
    assert proc.returncode == 1, proc.stdout
    assert "blocked  fastdep (_core" in proc.stdout
    assert "uses PyImport_AppendInittab: the built-in module table is process-wide" in proc.stdout


@native_cc
def test_c_level_import_blocks_without_hooks(tmp_path):
    project = native_project(tmp_path)
    off = {"SUBENV_NO_C_HOOKS": "1"}
    proc = subenv(project, "sync", check=False, env=off)
    assert proc.returncode == 1, proc.stdout
    assert "need the C import hooks; they are unavailable: turned off by SUBENV_NO_C_HOOKS" in proc.stdout
    assert "blocked  realm code bound to main's copy of a renamed package: _subenv.native.fastdep._core.package is main's fastdep" in proc.stdout
    assert "cannot run in-process" in proc.stdout
    assert not (project / ".venv" / "subenv" / "importmap.json").read_text().count('"native"')

    pyproject = project / "pyproject.toml"
    pyproject.write_text(pyproject.read_text() + 'isolation = "in-process"\n')
    forced = subenv(project, "sync", env=off)
    assert "realm native  tier: in-process" in forced.stdout
    assert "blocked" in forced.stdout  # the risk is still reported


def test_declared_singleton_blocks(tmp_path):
    project = make_project(tmp_path, ["dep>=2"], '\n[tool.subenv]\nsingletons = ["dep"]\n\n[tool.subenv.realms.old]\nrequires = ["old-sdk"]\n')
    proc = subenv(project, "sync", check=False)
    assert proc.returncode == 1
    assert "dep is listed in [tool.subenv] singletons" in proc.stdout


@native_cc
def test_process_wide_changes_reported_and_blockable(tmp_path):
    # The realm's extension reseeds the C library's generator when it loads: main shares that.
    source = LEAKY.replace("#include <Python.h>", "#include <Python.h>\n#include <stdlib.h>", 1)
    source = source.replace("PyObject *m = PyModule_Create(&def);", "srand(1);\n    PyObject *m = PyModule_Create(&def);", 1)
    project = native_project(tmp_path, source)
    proc = subenv(project, "sync")
    assert "realm native  tier: in-process" in proc.stdout
    assert "code that can change the C library's random state: fastdep (_core" in proc.stdout
    assert "importing the realm changes the C library's random state, for main too: calls srand() (C library)" in proc.stdout

    pyproject = project / "pyproject.toml"
    pyproject.write_text(pyproject.read_text().replace("[tool.subenv.realms.native]", '[tool.subenv]\nprocess-state = "block"\n\n[tool.subenv.realms.native]', 1))
    proc = subenv(project, "sync", check=False)
    assert proc.returncode == 1, proc.stdout
    assert 'calls srand() (C library) ([tool.subenv] process-state = "block")' in proc.stdout
