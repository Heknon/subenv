"""The in-process runtime, against hand-built realms (no uv involved)."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

from helpers import available_pythons, compile_extension, run_python, write_dist_info, write_map, write_tree

PYTHONS = available_pythons()


DEP_V2 = {
    "dep/__init__.py": """
        VERSION = 2
        from .core import Thing
        from . import sub
    """,
    "dep/core.py": """
        class Thing:
            version = 2
        class DepError(Exception):
            pass
    """,
    "dep/sub/__init__.py": "from .leaf import value\n",
    "dep/sub/leaf.py": "value = 'main-leaf'\n",
    "dep/data.txt": "main data\n",
}

DEP_V1 = {
    "dep/__init__.py": """
        VERSION = 1
        from .core import Thing
        from . import sub
        import logging
        log = logging.getLogger(__name__)
    """,
    "dep/core.py": """
        class Thing:
            version = 1
        class DepError(Exception):
            pass
        def boom():
            raise DepError("x")
    """,
    "dep/sub/__init__.py": "from .leaf import value\n",
    "dep/sub/leaf.py": "value = 'realm-leaf'\n",
    "dep/data.txt": "realm data\n",
}

OLD_SDK = {
    "old_sdk/__init__.py": """
        import dep
        import dep.sub
        from dep.core import Thing
        from dep.sub.leaf import value as leaf_value
        import importlib, importlib.metadata, importlib.resources

        def lazy_version():
            import dep as d
            return d.VERSION

        def by_import_module():
            return importlib.import_module("dep").VERSION

        def by_dunder_import():
            return __import__("dep").VERSION

        def dist_version():
            return importlib.metadata.version("dep")

        def data():
            return importlib.resources.files("dep").joinpath("data.txt").read_text().strip()

        def make():
            return Thing()

        def find_spec_name():
            import importlib.util
            return importlib.util.find_spec("dep").name

        def builtin_added():
            return gettext_like()  # noqa: F821  added to builtins after startup
    """,
    "old_sdk/helper.py": "from . import make\n",
}


@pytest.fixture
def env(tmp_path):
    main = tmp_path / "main-site"
    write_tree(main, DEP_V2)
    write_dist_info(main, "dep", "2.0", list(DEP_V2))
    realm_site = tmp_path / "venv-subenv" / "realms" / "old" / "site"
    write_tree(realm_site, DEP_V1)
    write_dist_info(realm_site, "dep", "1.0", list(DEP_V1))
    write_tree(realm_site, OLD_SDK)
    write_dist_info(realm_site, "old-sdk", "3.0", list(OLD_SDK), ["dep<2"])
    map_path = write_map(tmp_path / "venv-subenv", [{
        "name": "old-sdk", "key": "old_sdk", "tier": "in-process", "site": "realms/old/site",
        "plain": ["old_sdk"], "qualified": ["dep"],
        "plain_dists": ["old-sdk"], "qualified_dists": ["dep"],
    }])
    return map_path, main


@pytest.mark.parametrize("python", PYTHONS)
def test_scoped_imports(env, python):
    map_path, main = env
    proc = run_python(
        """
        import json, sys, builtins, importlib.metadata
        import dep, old_sdk
        builtins.gettext_like = lambda: "added"
        out = {
          "main": dep.VERSION,
          "realm_module": old_sdk.dep.VERSION,
          "realm_name": old_sdk.dep.__name__,
          "submodule": old_sdk.dep.sub.leaf.value,
          "from_import": old_sdk.leaf_value,
          "lazy": old_sdk.lazy_version(),
          "import_module": old_sdk.by_import_module(),
          "dunder": old_sdk.by_dunder_import(),
          "dist_realm": old_sdk.dist_version(),
          "dist_main": importlib.metadata.version("dep"),
          "dist_owner_from_main": importlib.metadata.version("old-sdk"),
          "data": old_sdk.data(),
          "thing": old_sdk.make().version,
          "find_spec": old_sdk.find_spec_name(),
          "main_thing_is_realm_thing": dep.Thing is old_sdk.Thing,
          "logger": old_sdk.dep.log.name,
          "owner_realm": old_sdk.__subenv_realm__,
          "main_has_no_realm": not hasattr(dep, "__subenv_realm__"),
        }
        import subenv_runtime
        subenv_runtime.refresh_builtins()
        out["builtin_added"] = old_sdk.builtin_added()
        out["handle"] = subenv_runtime.realm("old-sdk").import_module("dep").VERSION
        print(json.dumps(out))
        """,
        map_path=map_path, main_site=main, python=python,
    )
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out == {
        "main": 2, "realm_module": 1, "realm_name": "_subenv.old_sdk.dep", "submodule": "realm-leaf",
        "from_import": "realm-leaf", "lazy": 1, "import_module": 1, "dunder": 1,
        "dist_realm": "1.0", "dist_main": "2.0", "dist_owner_from_main": "3.0", "data": "realm data",
        "thing": 1, "find_spec": "_subenv.old_sdk.dep", "main_thing_is_realm_thing": False,
        "logger": "dep", "owner_realm": "old-sdk", "main_has_no_realm": True,
        "builtin_added": "added", "handle": 1,
    }


def test_realm_first_then_main(env):
    map_path, main = env
    proc = run_python(
        """
        import old_sdk, dep, sys
        print(old_sdk.dep.VERSION, dep.VERSION, sorted(k for k in sys.modules if k.startswith(("dep", "_subenv"))))
        """,
        map_path=map_path, main_site=main,
    )
    assert proc.stdout.split()[:2] == ["1", "2"]
    assert "'_subenv.old_sdk.dep'" in proc.stdout and "'dep'" in proc.stdout


def test_pickle_and_tracebacks(env):
    map_path, main = env
    proc = run_python(
        """
        import pickle, traceback, old_sdk
        t = pickle.loads(pickle.dumps(old_sdk.make()))
        print(type(t).__module__, t.version)
        try:
            old_sdk.dep.core.boom()
        except Exception:
            tb = traceback.format_exc()
        print("realms/old/site/dep/core.py" in tb.replace("\\\\", "/"))
        import inspect
        print("class Thing" in inspect.getsource(old_sdk.dep.core))
        """,
        map_path=map_path, main_site=main,
    )
    assert proc.stdout.split() == ["_subenv.old_sdk.dep.core", "1", "True", "True"]


def test_no_cost_without_owner_import(env):
    map_path, main = env
    proc = run_python(
        """
        import dep, importlib, logging, sys
        print(hasattr(importlib.import_module, "__subenv_original__"), hasattr(logging.getLogger, "__subenv_original__"))
        print(type(sys.meta_path[0]).__name__)
        """,
        map_path=map_path, main_site=main,
    )
    assert proc.stdout.split() == ["False", "False", "SubenvFinder"]


def test_unknown_tier_fails_clearly(tmp_path):
    site = tmp_path / "s" / "realms" / "t" / "site"
    write_tree(site, {"heavy/__init__.py": "x = 1\n"})
    map_path = write_map(tmp_path / "s", [{
        "name": "trainer", "key": "trainer", "tier": "process", "site": "realms/t/site",
        "plain": ["heavy"], "qualified": [], "plain_dists": ["heavy"], "qualified_dists": [],
    }])
    proc = run_python("import heavy\n", map_path=map_path, main_site=tmp_path, check=False)
    assert proc.returncode != 0
    assert "needs isolation tier 'process'" in proc.stderr


def test_namespace_portions(tmp_path):
    main = tmp_path / "main"
    write_tree(main, {
        "ns/shared/__init__.py": "who = 'main-shared'\n",
        "ns/api/__init__.py": "who = 'main-api'\n",
    })
    site = tmp_path / "s" / "realms" / "r" / "site"
    write_tree(site, {
        "ns/api/__init__.py": "who = 'realm-api'\n",
        "ns/owned/__init__.py": """
            import ns.api
            import ns.shared
            from ns.api import who as api_who
            who = (ns.api.who, ns.shared.who, api_who)
        """,
    })
    map_path = write_map(tmp_path / "s", [{
        "name": "r", "key": "r", "tier": "in-process", "site": "realms/r/site",
        "plain": ["ns.owned"], "qualified": ["ns.api"], "plain_dists": [], "qualified_dists": [],
    }])
    proc = run_python(
        """
        import ns.owned, ns.api
        print(ns.owned.who, ns.api.who)
        """,
        map_path=map_path, main_site=main,
    )
    assert proc.stdout.strip() == "('realm-api', 'main-shared', 'realm-api') main-api"


def test_owner_namespace_parent_missing_in_main(tmp_path):
    site = tmp_path / "s" / "realms" / "r" / "site"
    write_tree(site, {"corp/tool/__init__.py": "x = 'tool'\n"})
    map_path = write_map(tmp_path / "s", [{
        "name": "r", "key": "r", "tier": "in-process", "site": "realms/r/site",
        "plain": ["corp.tool"], "qualified": [], "plain_dists": [], "qualified_dists": [],
    }])
    proc = run_python("import corp.tool; print(corp.tool.x)\n", map_path=map_path, main_site=tmp_path / "nothing")
    assert proc.stdout.strip() == "tool"


NATIVE = """
#define PY_SSIZE_T_CLEAN
#include <Python.h>
static int counter = 0;
static PyObject *bump(PyObject *self, PyObject *args) {{ counter++; return PyLong_FromLong(counter * {mult}); }}
static PyObject *import_dep(PyObject *self, PyObject *args) {{
    PyObject *m = PyImport_ImportModuleLevel("dep", NULL, NULL, NULL, 0);
    if (!m) return NULL;
    PyObject *v = PyObject_GetAttrString(m, "VERSION");
    Py_DECREF(m);
    return v;
}}
static PyMethodDef methods[] = {{
    {{"bump", bump, METH_NOARGS, NULL}},
    {{"import_dep", import_dep, METH_NOARGS, NULL}},
    {{NULL, NULL, 0, NULL}}
}};
static struct PyModuleDef def = {{PyModuleDef_HEAD_INIT, "_speed", NULL, -1, methods}};
PyMODINIT_FUNC PyInit__speed(void) {{
    PyObject *m = PyModule_Create(&def);
    {extra}
    return m;
}}
"""


@pytest.mark.skipif(not shutil.which("cc"), reason="needs a C compiler")
def test_self_contained_native_extensions_coexist(env, tmp_path):
    map_path, main = env
    compile_extension(NATIVE.format(mult=2, extra=""), "_speed", main / "dep")
    realm_dep = map_path.parent / "realms" / "old" / "site" / "dep"
    compile_extension(NATIVE.format(mult=1, extra=""), "_speed", realm_dep)
    proc = run_python(
        """
        import dep._speed as main_speed, old_sdk
        realm_speed = __import__("_subenv.old_sdk.dep._speed", fromlist=["x"])
        print(main_speed.bump(), main_speed.bump(), realm_speed.bump(), realm_speed.__name__)
        # A C-level import names "dep" bare and so reaches main's copy: the hazard the classifier must catch.
        print(realm_speed.import_dep())
        """,
        map_path=map_path, main_site=main,
    )
    lines = proc.stdout.split("\n")
    assert lines[0] == "2 4 1 _subenv.old_sdk.dep._speed"
    assert lines[1] == "2"


@pytest.mark.skipif(not shutil.which("cc"), reason="needs a C compiler")
def test_smoke_detects_c_level_leak(env, tmp_path):
    map_path, main = env
    realm_dep = map_path.parent / "realms" / "old" / "site" / "dep"
    leaky = 'PyObject *d = PyImport_ImportModuleLevel("dep.core", NULL, NULL, NULL, 0); if (d) { PyModule_AddObject(m, "core", d); }'
    compile_extension(NATIVE.format(mult=1, extra=leaky), "_speed", realm_dep)
    request = tmp_path / "req.json"
    request.write_text(json.dumps({"realm": "old-sdk", "preload": ["dep"]}))
    proc = run_python(
        f"""
        import subenv_runtime._smoke as s, json
        print(json.dumps(s.run(json.load(open({str(request)!r})))))
        """,
        map_path=map_path, main_site=main,
    )
    report = json.loads(proc.stdout.strip().splitlines()[-1])
    assert {"module": "_subenv.old_sdk.dep._speed", "attribute": "core", "refers_to": "dep"} in report["leaks"]


def test_smoke_clean_for_pure_realm(env, tmp_path):
    map_path, main = env
    request = tmp_path / "req.json"
    request.write_text(json.dumps({"realm": "old-sdk", "preload": ["dep"]}))
    proc = run_python(
        f"""
        import subenv_runtime._smoke as s, json
        print(json.dumps(s.run(json.load(open({str(request)!r})))))
        """,
        map_path=map_path, main_site=main,
    )
    report = json.loads(proc.stdout.strip().splitlines()[-1])
    assert report["leaks"] == [] and report["plain_loaded"] == [] and report["errors"] == []
    assert report["imported"] >= 6
