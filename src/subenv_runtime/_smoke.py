"""Smoke test for one realm, run by ``subenv sync`` in a throwaway interpreter.

    python -m subenv_runtime._smoke <request.json>

It imports the main environment's copies of the realm's qualified packages first, then
every module of the realm, and reports anything in the realm bound to main's copy of a
qualified package. Such a binding means some import bypassed the scoped ``__import__``
(typically a C-level import from an extension module), so the realm is not safe in-process.
The last line of stdout is a JSON report. A crash is reported by the exit status.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import pkgutil
import sys
import types

from ._registry import QUALIFIED_ROOT, REALM_ATTR, PrefixIndex, get_registry


def _module_name(value):
    if isinstance(value, types.ModuleType):
        return getattr(value, "__name__", None)
    if isinstance(value, (type, types.FunctionType, types.BuiltinFunctionType)):
        return getattr(value, "__module__", None)
    return None


def _in_realm(module, realm, site):
    return module.__dict__.get(REALM_ATTR) == realm.name or _under(getattr(module, "__file__", None), site)


def _is_mains(value, target, realm, site):
    """Whether ``value`` is the object main's module ``target`` holds, not just named after it.

    Names alone mislead: C code creates some classes after the realm's names were qualified
    (numpy's dtype classes still say ``numpy.dtypes``) though they are the realm's objects.
    """
    main = sys.modules.get(target)
    if not isinstance(main, types.ModuleType) or _in_realm(main, realm, site):
        return False
    if isinstance(value, types.ModuleType):
        return value is main
    from ._names import resolve_static

    qualname = getattr(value, "__qualname__", None) or getattr(value, "__name__", None)
    return isinstance(qualname, str) and resolve_static(main, qualname) is value


def _under(path, root):
    if not path:
        return False
    path = os.path.normcase(os.path.abspath(path))
    return path == root or path.startswith(root + os.sep)


def run(request):
    reg = get_registry()
    realm = reg.by_name[request["realm"]]
    site = os.path.normcase(os.path.abspath(realm.site))
    max_modules = request.get("max_modules", 3000)
    report = {
        "realm": realm.name, "imported": 0, "leaks": [], "plain_loaded": [], "aliases": [],
        "errors": [], "optional_missing": [],
    }
    plain_index = PrefixIndex(realm.plain)

    def main_copy(name):
        """Whether ``name`` is main's (plain) name for a package the realm renames."""
        return bool(name) and not name.startswith(QUALIFIED_ROOT + ".") and realm.qualify(name) is not None

    for name in request.get("preload", ()):
        try:
            importlib.import_module(name)
        except Exception:
            pass

    from . import _guard, _process

    realm.activate()  # subenv's own shims are not the realm's doing
    _process.snapshot()  # imports what the snapshot reads, so the baseline below is stable
    baseline = _process.snapshot()
    calls_baseline = _guard.events()

    def resolvable(missing):
        top = missing.split(".")[0]
        if top == QUALIFIED_ROOT:
            return True
        if realm.qualify(top) is not None or reg.plain.match(top) is not None:
            return True
        try:
            return importlib.util.find_spec(top) is not None
        except Exception:
            return False

    seen = set()

    def visit(modname):
        if modname in seen or report["imported"] >= max_modules:
            return
        seen.add(modname)
        try:
            module = importlib.import_module(modname)
        except ModuleNotFoundError as exc:
            if exc.name and not resolvable(exc.name):
                report["optional_missing"].append({"module": modname, "missing": exc.name})
            else:
                report["errors"].append({"module": modname, "error": f"ModuleNotFoundError: {exc}"})
            return
        except BaseException as exc:  # noqa: BLE001 - any failure is a finding
            text = " ".join(str(exc).split())
            report["errors"].append({"module": modname, "error": f"{type(exc).__name__}: {text[:200]}"})
            return
        report["imported"] += 1
        path = getattr(module, "__path__", None)
        if path is None:
            return
        for info in pkgutil.iter_modules(list(path)):
            if info.name == "__main__":
                continue
            visit(f"{modname}.{info.name}")

    # What an application does: import the realm's packages. Then everything else.
    roots = [*realm.plain, *(realm.qualified_prefix + p for p in realm.qualified)]
    for name in roots:
        try:
            importlib.import_module(name)
        except BaseException:  # noqa: BLE001 - visit() below records it
            pass
    after_roots, calls_after_roots = _process.snapshot(), _guard.events()
    report["process_changes"] = _process.diff(baseline, after_roots)
    report["process_calls"] = _process.calls(calls_baseline, calls_after_roots, realm.name)
    for name in roots:
        visit(name)
    report["process_changes_walk"] = _process.diff(after_roots, _process.snapshot())
    report["process_calls_walk"] = _process.calls(calls_after_roots, _guard.events(), realm.name)

    for key, module in list(sys.modules.items()):
        if not isinstance(module, types.ModuleType):
            continue
        real = getattr(module, "__name__", key)
        in_realm = _in_realm(module, realm, site)
        if not in_realm:
            # e.g. requests.packages aliasing sys.modules["urllib3"] under its own name
            if plain_index.match(key) and main_copy(real):
                report["aliases"].append({"module": key, "refers_to": real})
            continue
        if main_copy(key) or (real != key and main_copy(real)):
            entry = {"module": key, "file": getattr(module, "__file__", None)}
            if real != key:
                entry["registered_as"] = real
            report["plain_loaded"].append(entry)
        for attr, value in list(vars(module).items()):
            target = _module_name(value)
            if main_copy(target) and _is_mains(value, target, realm, site):
                report["leaks"].append({"module": key, "attribute": attr, "refers_to": target})
    return report


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    with open(argv[0], encoding="utf-8") as f:
        request = json.load(f)
    report = run(request)
    sys.stdout.flush()
    print("\n" + json.dumps(report))
    sys.stdout.flush()
    os._exit(0)  # skip atexit handlers and finalizers of packages we imported


if __name__ == "__main__":
    main()
