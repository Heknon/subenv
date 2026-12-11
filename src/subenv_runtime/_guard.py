"""Run-time guard for process-wide state: ``SUBENV_GUARD=log|warn|deny``.

A realm shares the process's signal handlers, environment, working directory, locale, exit
callbacks, ids and limits, random state and interpreter hooks with main (see
``subenv.process_state``). The sync check reports where a realm's code can change them; this
guard watches what it actually does:

- ``log`` counts calls; ``subenv_runtime.process_events()`` lists them.
- ``warn`` also reports the first call of each function from each realm on stderr.
- ``deny`` refuses them: C functions fail with ``EPERM`` (as the function would on error),
  Python calls raise ``PermissionError``.

C library calls are caught in realm shared objects' import tables, next to the C import
hooks (glibc's functions on Linux, libSystem's on macOS, the C runtime's and Win32's on
Windows). Python calls are caught by wrapping the functions in the standard library
modules that change this state and, for ``os.chdir``, ``os.putenv`` and ``os.unsetenv``
(which ``os.environ`` uses), by an audit hook. Calls are attributed to the realm of the
calling code; main's own calls pass straight through.
"""

from __future__ import annotations

import os
import sys

MODES = {"off": 0, "log": 1, "warn": 2, "deny": 3}

# Python functions wrapped, by module: {module: {function: category}}. Kept to the
# ``py_calls`` of subenv.process_state (a test holds them together).
PY_CALLS = {
    "signal": {"signal": "signals", "set_wakeup_fd": "signals", "siginterrupt": "signals"},
    "os": {
        "fchdir": "working-directory", "chroot": "working-directory", "umask": "working-directory",
        "setuid": "identity-limits", "setgid": "identity-limits", "seteuid": "identity-limits",
        "setegid": "identity-limits", "setreuid": "identity-limits", "setregid": "identity-limits",
        "setresuid": "identity-limits", "setresgid": "identity-limits", "setgroups": "identity-limits",
        "setsid": "identity-limits", "setpgid": "identity-limits", "nice": "identity-limits",
        "setpriority": "identity-limits",
    },
    "locale": {"setlocale": "locale", "resetlocale": "locale"},
    "atexit": {"register": "exit"},
    "resource": {"setrlimit": "identity-limits", "prlimit": "identity-limits"},
    "random": {"seed": "python-random", "setstate": "python-random"},
    "sys": {
        "setrecursionlimit": "interpreter-hooks", "setswitchinterval": "interpreter-hooks",
        "settrace": "interpreter-hooks", "setprofile": "interpreter-hooks",
        "setdlopenflags": "interpreter-hooks", "set_int_max_str_digits": "interpreter-hooks",
        "addaudithook": "interpreter-hooks",
    },
    "threading": {"settrace": "interpreter-hooks", "setprofile": "interpreter-hooks"},
    "codecs": {"register": "interpreter-hooks"},
    "socket": {"setdefaulttimeout": "interpreter-hooks"},
    "logging": {
        "basicConfig": "logging", "setLoggerClass": "logging", "setLogRecordFactory": "logging",
        "disable": "logging", "captureWarnings": "logging",
    },
}
# Audit events for calls that have no module function to wrap (os.environ calls posix.putenv).
AUDIT_EVENTS = {"os.chdir": "working-directory", "os.putenv": "environment", "os.unsetenv": "environment"}

# Calls that only read: locale.setlocale(category) and locale.setlocale(category, None).
_QUERIES = {("locale", "setlocale"): lambda args, kwargs: len(args) < 2 and kwargs.get("locale") is None}

_PASS_THROUGH = ("importlib", "_frozen_importlib", "subenv_runtime", "functools", "contextlib")

_mode = 0
_registry = None
_names: list[str] = []
_counts: dict[tuple[str, str, str], int] = {}
_warned: set[tuple[str, str]] = set()
_wrapped: set[str] = set()


def mode_from_env() -> int:
    value = os.environ.get("SUBENV_GUARD", "off").strip().lower() or "off"
    if value not in MODES:
        sys.stderr.write(f"subenv: SUBENV_GUARD={value!r} is not one of off, log, warn, deny; using off\n")
        return 0
    return MODES[value]


def mode() -> int:
    return _mode


def realm_names() -> list[str]:
    """Realms in the order the C guard indexes them."""
    return _names


def install(registry) -> None:
    """Start the guard for ``registry`` if ``SUBENV_GUARD`` asks for it. Idempotent."""
    global _mode, _registry, _names
    if _registry is not None:
        return
    _mode = mode_from_env()
    if not _mode:
        return
    _registry = registry
    _names = list(registry.by_name)
    for module in list(PY_CALLS):
        if module in sys.modules:
            _wrap_module(sys.modules[module])
    sys.meta_path.insert(0, _WrapOnImport())
    sys.addaudithook(_audit)


def _realm_of_caller(depth):
    f = sys._getframe(depth)
    limit = 40
    while f is not None and limit:
        g = f.f_globals
        r = _registry.realm_of_globals(g)
        if r is not None:
            return r.name
        name = g.get("__name__", "")
        if name not in PY_CALLS and not name.startswith(_PASS_THROUGH):
            return None
        f = f.f_back
        limit -= 1
    return None


def _record(realm, function, category):
    """Count a call; raise if the mode refuses it."""
    key = (realm, function, category)
    _counts[key] = _counts.get(key, 0) + 1
    if _mode >= MODES["warn"] and (realm, function) not in _warned:
        _warned.add((realm, function))
        verb = "was refused" if _mode == MODES["deny"] else "called"
        sys.stderr.write(f"subenv: realm '{realm}' {verb} {function}(): {category} is process-wide\n")
    if _mode == MODES["deny"]:
        raise PermissionError(
            f"subenv: realm '{realm}' may not call {function}(): {category} is process-wide "
            "(SUBENV_GUARD=deny; unset it to allow)"
        )


def _wrapper(module_name, function_name, original, category):
    qualified = f"{module_name}.{function_name}"
    is_query = _QUERIES.get((module_name, function_name))

    def guarded(*args, **kwargs):
        if not (is_query and is_query(args, kwargs)):
            realm = _realm_of_caller(2)
            if realm is not None:
                _record(realm, qualified, category)
        return original(*args, **kwargs)

    guarded.__name__ = getattr(original, "__name__", function_name)
    guarded.__qualname__ = getattr(original, "__qualname__", function_name)
    guarded.__doc__ = getattr(original, "__doc__", None)
    guarded.__wrapped__ = original
    guarded._subenv_guard = True
    return guarded


def _wrap_module(module):
    name = module.__name__
    if name in _wrapped:
        return
    _wrapped.add(name)
    for function_name, category in PY_CALLS.get(name, {}).items():
        original = module.__dict__.get(function_name)
        if original is None or getattr(original, "_subenv_guard", False):
            continue
        setattr(module, function_name, _wrapper(name, function_name, original, category))


def _audit(event, args):
    category = AUDIT_EVENTS.get(event)
    if category is None or _registry is None:
        return
    realm = _realm_of_caller(2)
    if realm is not None:
        _record(realm, event, category)


class _WrapOnImport:
    """Wraps a guarded standard library module's functions right after it first loads."""

    def find_spec(self, fullname, path=None, target=None):
        if fullname not in PY_CALLS or fullname in _wrapped:
            return None
        for finder in sys.meta_path:
            if finder is self:
                continue
            find = getattr(finder, "find_spec", None)
            spec = find(fullname, path, target) if find is not None else None
            if spec is not None:
                break
        else:
            return None
        loader = spec.loader
        if loader is None or not hasattr(loader, "exec_module"):
            return spec
        spec.loader = _WrappingLoader(loader)
        return spec


class _WrappingLoader:
    def __init__(self, loader):
        self._loader = loader

    def create_module(self, spec):
        create = getattr(self._loader, "create_module", None)
        return create(spec) if create is not None else None

    def exec_module(self, module):
        self._loader.exec_module(module)
        _wrap_module(module)

    def __getattr__(self, name):
        return getattr(self._loader, name)


def events() -> list[dict]:
    """Calls the guard saw, Python and C: [{realm, function, category, calls, layer}]."""
    out = [
        {"realm": r, "function": f, "category": c, "calls": n, "layer": "python"}
        for (r, f, c), n in sorted(_counts.items())
    ]
    try:
        from . import _chook
    except ImportError:
        return out
    get = getattr(_chook, "guard_events", None)
    if get is not None:
        out += [
            {"realm": r, "function": f, "category": c, "calls": n, "layer": "c"} for r, f, c, n in get()
        ]
    return out
