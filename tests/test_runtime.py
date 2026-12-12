"""The in-process runtime, against hand-built realms (no uv involved)."""

from __future__ import annotations

import errno
import json
import shutil
import sys
import textwrap
from pathlib import Path

import pytest

from helpers import (available_pythons, can_compile_extensions, compile_extension, run_python, write_dist_info,
                     write_map, write_tree)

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
        def only_in_v2():
            pass
        def moved():
            pass
        moved.__module__ = "dep"  # set by hand, the way numpy does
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
        def moved():
            return 1
        moved.__module__ = "dep"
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

        def by_relative_anchor():
            return importlib.import_module(".", package="dep").VERSION, importlib.import_module(".core", package="dep").Thing.version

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
          "relative_anchor": list(old_sdk.by_relative_anchor()),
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
        "from_import": "realm-leaf", "lazy": 1, "import_module": 1, "relative_anchor": [1, 1], "dunder": 1,
        "dist_realm": "1.0", "dist_main": "2.0", "dist_owner_from_main": "3.0", "data": "realm data",
        "thing": 1, "find_spec": "_subenv.old_sdk.dep", "main_thing_is_realm_thing": False,
        "logger": "dep", "owner_realm": "old-sdk", "main_has_no_realm": True,
        "builtin_added": "added", "handle": 1,
    }


def test_get_and_everywhere(env):
    map_path, main = env
    proc = run_python(
        """
        import json, dep, dep.core, old_sdk
        from subenv_runtime import RealmError, everywhere, realm
        r = realm("old-sdk")
        out = {
          "module": r.get(dep) is old_sdk.dep,
          "class": r.get(dep.core.Thing).version,
          "from_realm_copy": r.get(old_sdk.dep.core.DepError) is old_sdk.dep.core.DepError,
          "hand_set_module": r.get(dep.core.moved)(),
          "shared": r.get(json.dumps) is json.dumps,
          "copies": [c.__module__ for c in everywhere(dep.core.DepError)],
          "copies_from_realm": [c.__module__ for c in everywhere(old_sdk.dep.core.DepError)],
          "single": len(everywhere(json.dumps)),
        }
        try:
            old_sdk.dep.core.boom()
        except everywhere(dep.core.DepError):
            out["caught"] = True
        for bad in (dep.core.only_in_v2, lambda: 0, 3):
            try:
                r.get(bad)
            except RealmError as exc:
                out.setdefault("errors", []).append(str(exc))
        print(json.dumps(out))
        """,
        map_path=map_path, main_site=main,
    )
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    errors = out.pop("errors")
    assert out == {
        "module": True, "class": 1, "from_realm_copy": True, "hand_set_module": 1, "shared": True,
        "copies": ["dep.core", "_subenv.old_sdk.dep.core"],
        "copies_from_realm": ["_subenv.old_sdk.dep.core", "dep.core"],
        "single": 1, "caught": True,
    }
    assert errors[0] == "subenv realm 'old-sdk' has no dep.core.only_in_v2; its version of dep lacks it"
    assert all("has no importable name" in e for e in errors[1:]), errors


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
#ifdef _WIN32
#include <windows.h>
#else
#include <dlfcn.h>
#endif
static int counter = 0;
static PyObject *bump(PyObject *self, PyObject *args) {{ counter++; return PyLong_FromLong(counter * {mult}); }}
static PyObject *version_of(PyObject *m) {{
    if (!m) return NULL;
    PyObject *v = PyObject_GetAttrString(m, "VERSION");
    Py_DECREF(m);
    return v;
}}
static PyObject *import_dep(PyObject *self, PyObject *args) {{
    return version_of(PyImport_ImportModuleLevel("dep", NULL, NULL, NULL, 0));
}}
static PyObject *import_leaf(PyObject *self, PyObject *args) {{
    return version_of(PyImport_ImportModule("dep"));
}}
static int api_value = {mult};
static PyObject *capsule_value(PyObject *self, PyObject *args) {{
    /* how numpy's and pandas' C APIs are fetched: by dotted name, imported inside libpython */
    int *p = (int *)PyCapsule_Import("dep._speed._C_API", 0);
    return p ? PyLong_FromLong(*p) : NULL;
}}
static PyObject *thread_cache(PyObject *self, PyObject *args) {{
    /* lxml-style per-thread cache under a fixed key in the thread state dict */
    PyObject *d = PyThreadState_GetDict();
    PyObject *v = PyDict_GetItemString(d, "_cache");
    if (!v) {{
        v = PyLong_FromLong({mult});
        PyDict_SetItemString(d, "_cache", v);
        Py_DECREF(v);
    }}
    Py_INCREF(v);
    return v;
}}
static PyObject *interp_cache(PyObject *self, PyObject *args) {{
    PyObject *d = PyInterpreterState_GetDict(PyInterpreterState_Get());
    PyObject *v = PyDict_GetItemString(d, "_icache");
    if (!v) {{
        v = PyLong_FromLong({mult});
        PyDict_SetItemString(d, "_icache", v);
        Py_DECREF(v);
    }}
    Py_INCREF(v);
    return v;
}}
static PyObject *add_module(PyObject *self, PyObject *args) {{
    PyObject *m = PyImport_AddModule("dep.added");  /* borrowed */
    return m ? PyObject_GetAttrString(m, "__name__") : NULL;
}}
static PyObject *exec_code(PyObject *self, PyObject *code) {{
    PyObject *m = PyImport_ExecCodeModule("dep.execd", code);
    if (!m) return NULL;
    PyObject *name = PyObject_GetAttrString(m, "__name__");
    Py_DECREF(m);
    return name;
}}
static PyObject *get_dep(PyObject *self, PyObject *args) {{
    PyObject *name = PyUnicode_FromString("dep");
    PyObject *m = PyImport_GetModule(name);
    Py_DECREF(name);
    if (!m && !PyErr_Occurred()) Py_RETURN_NONE;
    return version_of(m);
}}
typedef PyObject *(*import_fn)(const char *);
static PyObject *lookup_dep(PyObject *self, PyObject *args) {{
    /* the import table skipped: the function fetched by name at run time */
#ifdef _WIN32
    HMODULE py = NULL;
    GetModuleHandleExW(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS | GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
                       (LPCWSTR)(void *)&PyLong_FromLong, &py);
    import_fn f = (import_fn)(void *)GetProcAddress(py, "PyImport_ImportModule");
#else
    import_fn f = (import_fn)dlsym(RTLD_DEFAULT, "PyImport_ImportModule");
#endif
    if (!f) return PyErr_Format(PyExc_RuntimeError, "PyImport_ImportModule not found");
    return version_of(f("dep"));
}}
static PyTypeObject Thing = {{
    PyVarObject_HEAD_INIT(NULL, 0)
    .tp_name = "dep._speed.Thing",
    .tp_basicsize = sizeof(PyObject),
    .tp_flags = Py_TPFLAGS_DEFAULT,
}};
static PyMethodDef methods[] = {{
    {{"bump", bump, METH_NOARGS, NULL}},
    {{"import_dep", import_dep, METH_NOARGS, NULL}},
    {{"import_leaf", import_leaf, METH_NOARGS, NULL}},
    {{"get_dep", get_dep, METH_NOARGS, NULL}},
    {{"thread_cache", thread_cache, METH_NOARGS, NULL}},
    {{"capsule_value", capsule_value, METH_NOARGS, NULL}},
    {{"interp_cache", interp_cache, METH_NOARGS, NULL}},
    {{"add_module", add_module, METH_NOARGS, NULL}},
    {{"exec_code", exec_code, METH_O, NULL}},
    {{"lookup_dep", lookup_dep, METH_NOARGS, NULL}},
    {{NULL, NULL, 0, NULL}}
}};
static struct PyModuleDef def = {{PyModuleDef_HEAD_INIT, "_speed", NULL, -1, methods}};
PyMODINIT_FUNC PyInit__speed(void) {{
    PyObject *m = PyModule_Create(&def);
    Thing.tp_new = PyType_GenericNew;  /* MSVC: an imported function's address is not a constant */
    if (!m || PyType_Ready(&Thing) < 0) return NULL;
    Py_INCREF(&Thing);
    PyModule_AddObject(m, "Thing", (PyObject *)&Thing);
    PyModule_AddObject(m, "_C_API", PyCapsule_New(&api_value, "dep._speed._C_API", NULL));
    {extra}
    return m;
}}
"""

needs_cc = pytest.mark.skipif(not can_compile_extensions(), reason="needs a C compiler (cc, or MSVC on Windows)")
needs_hooks = pytest.mark.skipif(sys.platform not in ("linux", "darwin", "win32"),
                                 reason="C import hooks run on Linux, macOS and Windows")


@needs_cc
@needs_hooks
@pytest.mark.parametrize("hooks", [True, False], ids=["hooks", "no-hooks"])
def test_self_contained_native_extensions_coexist(env, tmp_path, hooks):
    map_path, main = env
    compile_extension(NATIVE.format(mult=2, extra=""), "_speed", main / "dep")
    realm_dep = map_path.parent / "realms" / "old" / "site" / "dep"
    compile_extension(NATIVE.format(mult=1, extra=""), "_speed", realm_dep)
    proc = run_python(
        """
        import sys, dep._speed as main_speed, old_sdk
        realm_speed = __import__("_subenv.old_sdk.dep._speed", fromlist=["x"])
        print(main_speed.bump(), main_speed.bump(), realm_speed.bump(), realm_speed.__name__)
        # C-level imports name "dep" bare; the hooks resolve them through the calling file's realm.
        print(realm_speed.import_dep(), realm_speed.import_leaf(), realm_speed.get_dep())
        print(main_speed.import_dep(), main_speed.import_leaf(), main_speed.get_dep())
        print(main_speed.thread_cache(), realm_speed.thread_cache(), main_speed.thread_cache())
        print(realm_speed.capsule_value(), main_speed.capsule_value())
        print(main_speed.interp_cache(), realm_speed.interp_cache(), main_speed.interp_cache())
        print(realm_speed.add_module(), main_speed.add_module(), "dep.added" in sys.modules)
        code = compile("X = 1", "<execd>", "exec")
        print(realm_speed.exec_code(code), "dep.execd" in sys.modules)
        print(realm_speed.lookup_dep(), main_speed.lookup_dep())
        """,
        map_path=map_path, main_site=main, env={} if hooks else {"SUBENV_NO_C_HOOKS": "1"},
    )
    lines = proc.stdout.split("\n")
    assert lines[0] == "2 4 1 _subenv.old_sdk.dep._speed"
    assert lines[1] == ("1 1 1" if hooks else "2 2 2")
    assert lines[2] == "2 2 2"
    assert lines[3] == ("2 1 2" if hooks else "2 2 2")  # per-realm thread state dict
    assert lines[4] == ("1 2" if hooks else "2 2")  # PyCapsule_Import through the caller's realm
    assert lines[5] == ("2 1 2" if hooks else "2 2 2")  # per-realm interpreter dict
    assert lines[6] == ("_subenv.old_sdk.dep.added dep.added True" if hooks else "dep.added dep.added True")
    assert lines[7] == ("_subenv.old_sdk.dep.execd False" if hooks else "dep.execd True")
    assert lines[8] == ("1 2" if hooks else "2 2")  # dlsym / GetProcAddress hand out the wrapper


@needs_cc
@needs_hooks
def test_realm_objects_pickle_under_qualified_names(env, tmp_path):
    map_path, main = env
    compile_extension(NATIVE.format(mult=2, extra=""), "_speed", main / "dep")
    realm_dep = map_path.parent / "realms" / "old" / "site" / "dep"
    compile_extension(NATIVE.format(mult=1, extra=""), "_speed", realm_dep)
    # A hand-set public module name, as numpy's set_module does.
    (realm_dep / "public.py").write_text("def helper():\n    return 1\nhelper.__module__ = 'dep'\n")
    (realm_dep / "__init__.py").write_text((realm_dep / "__init__.py").read_text() + "from .public import helper\n")
    proc = run_python(
        """
        import pickle, dep._speed as main_speed, old_sdk
        r = __import__("_subenv.old_sdk.dep._speed", fromlist=["x"])
        rdep = __import__("_subenv.old_sdk.dep", fromlist=["x"])
        print(r.Thing.__module__, main_speed.Thing.__module__, r.Thing.__name__)
        print(type(pickle.loads(pickle.dumps(r.Thing()))) is r.Thing)
        print(type(pickle.loads(pickle.dumps(main_speed.Thing()))) is main_speed.Thing)
        print(pickle.loads(pickle.dumps(rdep.helper)) is rdep.helper, rdep.helper.__module__)
        """,
        map_path=map_path, main_site=main,
    )
    assert proc.stdout.split("\n")[:4] == [
        "_subenv.old_sdk.dep._speed dep._speed Thing",
        "True",
        "True",
        "True _subenv.old_sdk.dep",
    ]


@needs_cc
@pytest.mark.parametrize("hooks", [True, False], ids=["hooks", "no-hooks"])
def test_smoke_reports_c_level_leak_only_without_hooks(env, tmp_path, hooks):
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
        map_path=map_path, main_site=main, env={} if hooks else {"SUBENV_NO_C_HOOKS": "1"},
    )
    report = json.loads(proc.stdout.strip().splitlines()[-1])
    leak = {"module": "_subenv.old_sdk.dep._speed", "attribute": "core", "refers_to": "dep"}
    if hooks:
        assert report["leaks"] == [] and report["errors"] == []
    else:
        assert leak in report["leaks"]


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


SELF_REGISTERING = """
#define PY_SSIZE_T_CLEAN
#include <Python.h>
static struct PyModuleDef def = {PyModuleDef_HEAD_INIT, "dep._reg", NULL, -1, NULL};
PyMODINIT_FUNC PyInit__reg(void) {
    PyObject *m = PyModule_Create(&def);
    /* What Cython modules do: register under the compiled-in name when it is free. */
    if (m && !PyDict_GetItemString(PyImport_GetModuleDict(), "dep._reg"))
        PyDict_SetItemString(PyImport_GetModuleDict(), "dep._reg", m);
    return m;
}
"""


@needs_cc
def test_extension_compiled_names_stay_in_realm(env, tmp_path):
    map_path, main = env
    compile_extension(SELF_REGISTERING, "_reg", map_path.parent / "realms" / "old" / "site" / "dep")
    proc = run_python(
        """
        import sys, old_sdk
        r = __import__("_subenv.old_sdk.dep._reg", fromlist=["x"])
        print(r.__name__, "dep._reg" in sys.modules)
        """,
        map_path=map_path, main_site=main,
    )
    assert proc.stdout.strip() == "_subenv.old_sdk.dep._reg False"


PROCESS_EXT = """
#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include <signal.h>
#include <stdlib.h>
#include <errno.h>
static PyObject *touch(PyObject *self, PyObject *value) {
    /* process-wide changes a realm's native code can make */
#ifdef _WIN32
    int env = _putenv_s("SUBENV_GUARD_TEST", PyUnicode_AsUTF8(value)) ? -1 : 0;
#else
    int env = setenv("SUBENV_GUARD_TEST", PyUnicode_AsUTF8(value), 1);
#endif
    int env_errno = env ? errno : 0;
    int sig = signal(SIGTERM, SIG_IGN) == SIG_ERR;
    srand(7);
    return Py_BuildValue("(iiis)", env, env_errno, sig, getenv("SUBENV_GUARD_TEST"));
}
#ifdef _WIN32
#include <windows.h>
typedef int (*env_setter)(const char *, const char *);
#else
#include <dlfcn.h>
typedef int (*env_setter)(const char *, const char *, int);
#endif
static PyObject *touch_by_lookup(PyObject *self, PyObject *value) {
    /* the same change, through a function fetched by name at run time */
#ifdef _WIN32
    env_setter f = (env_setter)(void *)GetProcAddress(GetModuleHandleW(L"ucrtbase.dll"), "_putenv_s");
    int rc = f ? (f("SUBENV_GUARD_LOOKUP", PyUnicode_AsUTF8(value)) ? -1 : 0) : -2;
#else
    env_setter f = (env_setter)dlsym(RTLD_DEFAULT, "setenv");
    int rc = f ? f("SUBENV_GUARD_LOOKUP", PyUnicode_AsUTF8(value), 1) : -2;
#endif
    return PyLong_FromLong(rc);
}
static PyMethodDef methods[] = {{"touch", touch, METH_O, NULL}, {"touch_by_lookup", touch_by_lookup, METH_O, NULL},
                                {NULL, NULL, 0, NULL}};
static struct PyModuleDef def = {PyModuleDef_HEAD_INIT, "_proc", NULL, -1, methods};
PyMODINIT_FUNC PyInit__proc(void) { return PyModule_Create(&def); }
"""

GUARD_SCRIPT = """
    import os, signal, sys, subenv_runtime, old_sdk
    import _subenv.old_sdk.dep._proc as realm_proc
    import dep._proc as main_proc
    print(main_proc.touch("main"))
    print(realm_proc.touch("realm"))
    signal.signal(signal.SIGTERM, signal.SIG_IGN)  # main's own call
    try:
        old_sdk.process_wide()
        print("allowed")
    except PermissionError as e:
        print("refused", e)
    print(sorted((e["layer"], e["function"], e["category"]) for e in subenv_runtime.process_events()))
    print(main_proc.touch_by_lookup("main"), realm_proc.touch_by_lookup("realm"), os.environ.get("SUBENV_GUARD_LOOKUP"))
"""


@needs_cc
@needs_hooks
@pytest.mark.parametrize("mode", ["off", "log", "warn", "deny"])
def test_guard_attributes_and_refuses_process_wide_calls(env, tmp_path, mode):
    map_path, main = env
    realm_site = map_path.parent / "realms" / "old" / "site"
    compile_extension(PROCESS_EXT, "_proc", main / "dep")
    compile_extension(PROCESS_EXT, "_proc", realm_site / "dep")
    init = realm_site / "old_sdk" / "__init__.py"
    init.write_text(init.read_text() + textwrap.dedent("""
        def process_wide():
            import os, signal
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
            os.environ["SUBENV_GUARD_TEST"] = "py"
    """))
    proc = run_python(GUARD_SCRIPT, map_path=map_path, main_site=main, env={"SUBENV_GUARD": mode})
    lines = proc.stdout.splitlines()
    assert lines[0] == "(0, 0, 0, 'main')"  # main is never guarded
    events = eval(lines[3])
    setenv = "_putenv_s" if sys.platform == "win32" else "setenv"
    realm_c = sorted([("c", setenv, "environment"), ("c", "signal", "signals"), ("c", "srand", "c-random")])
    realm_py = [("python", "os.putenv", "environment"), ("python", "signal.signal", "signals")]
    if mode == "off":
        assert lines[1:3] == ["(0, 0, 0, 'realm')", "allowed"] and events == []
        return
    # dlsym / GetProcAddress hand realm code the guard's wrapper, not the C function
    assert lines[4] == ("0 -1 None" if mode == "deny" else "0 0 None")
    if mode == "deny":
        assert lines[1] == f"(-1, {errno.EPERM}, 1, 'main')"
        assert lines[2].startswith("refused subenv: realm 'old-sdk' may not call signal.signal()")
        assert events == realm_c + [("python", "signal.signal", "signals")]
    else:
        assert lines[1:3] == ["(0, 0, 0, 'realm')", "allowed"]
        assert events == realm_c + realm_py
    reported = [l for l in proc.stderr.splitlines() if l.startswith("subenv: realm")]
    if mode == "log":
        assert reported == []
    else:
        assert any("_proc" in l and f"{setenv}()" in l for l in reported)
        assert len(reported) == len(set(reported))  # once per function
