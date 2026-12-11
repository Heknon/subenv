"""Snapshots of process-wide state, to see what importing a realm changed.

Reads state at the C level where Python keeps its own copy: signal handlers through
``sigaction`` (``signal.getsignal`` only knows handlers set from Python; Windows has no way
to read C handlers) and the environment through C's ``environ``, or the Win32 environment
block on Windows (``os.environ`` is a copy taken at startup).
"""

from __future__ import annotations

import os
import sys

_STDLIB = frozenset(getattr(sys, "stdlib_module_names", ()))


def _libc():
    import ctypes

    return ctypes, ctypes.CDLL(None, use_errno=True)


def _c_signal_handlers():
    import signal

    if os.name != "posix":  # the C runtime's signal() has no way to read a handler
        return {int(s): repr(signal.getsignal(s)) for s in signal.valid_signals()}
    ctypes, libc = _libc()
    out = {}
    buf = ctypes.create_string_buffer(256)  # larger than any struct sigaction
    for s in signal.valid_signals():
        if libc.sigaction(int(s), None, buf) == 0:  # the handler is the first field on Linux and macOS
            out[int(s)] = ctypes.c_void_p.from_buffer(buf).value or 0
    return out


def _c_environ():
    if sys.platform == "win32":
        return _win32_environ()
    ctypes, libc = _libc()
    if sys.platform == "darwin":  # a library cannot reach environ directly on macOS
        libc._NSGetEnviron.restype = ctypes.POINTER(ctypes.POINTER(ctypes.c_char_p))
        env = libc._NSGetEnviron().contents
    else:
        env = ctypes.POINTER(ctypes.c_char_p).in_dll(libc, "environ")
    out, i = {}, 0
    while env[i]:
        k, _, v = env[i].partition(b"=")
        out[k.decode(errors="replace")] = v.decode(errors="replace")
        i += 1
    return out


def _win32_environ():
    """The process environment as Win32 holds it: what _putenv and SetEnvironmentVariable change."""
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.GetEnvironmentStringsW.restype = ctypes.c_void_p
    kernel32.FreeEnvironmentStringsW.argtypes = [ctypes.c_void_p]
    block = kernel32.GetEnvironmentStringsW()
    if not block:
        return dict(os.environ)
    out, at = {}, block
    try:
        while True:
            entry = ctypes.wstring_at(at)
            if not entry:
                break
            at += (len(entry) + 1) * ctypes.sizeof(ctypes.c_wchar)
            if entry.startswith("="):  # "=C:=C:\\dir": each drive's working directory, not a variable
                continue
            k, _, v = entry.partition("=")
            out[k] = v
    finally:
        kernel32.FreeEnvironmentStringsW(block)
    return out


def _umask():
    old = os.umask(0o22)
    os.umask(old)
    return old


def _limits():
    try:
        import resource
    except ImportError:
        return {}
    out = {}
    for name in dir(resource):
        if name.startswith("RLIMIT_"):
            try:
                out[name] = resource.getrlimit(getattr(resource, name))
            except (OSError, ValueError):
                pass
    for name in ("getuid", "geteuid", "getgid", "getegid", "getsid", "getpgrp"):
        fn = getattr(os, name, None)
        if fn is not None:
            try:
                out[name] = fn(0) if name == "getsid" else fn()
            except OSError:
                pass
    return out


def _hooks():
    import logging
    import socket
    import threading

    root = logging.getLogger()
    return {
        "sys.excepthook": id(sys.excepthook), "sys.displayhook": id(sys.displayhook),
        "sys.unraisablehook": id(sys.unraisablehook), "sys.breakpointhook": id(sys.breakpointhook),
        "threading.excepthook": id(threading.excepthook),
        "sys.stdout": id(sys.stdout), "sys.stderr": id(sys.stderr), "sys.stdin": id(sys.stdin),
        "sys.meta_path": [id(f) for f in sys.meta_path], "sys.path_hooks": [id(h) for h in sys.path_hooks],
        "sys.gettrace": id(sys.gettrace()), "sys.getprofile": id(sys.getprofile()),
        "sys.getrecursionlimit": sys.getrecursionlimit(), "sys.getswitchinterval": sys.getswitchinterval(),
        "sys.getdlopenflags": sys.getdlopenflags() if hasattr(sys, "getdlopenflags") else None,
        "socket.getdefaulttimeout": socket.getdefaulttimeout(),
        "root logger handlers": [id(h) for h in root.handlers], "root logger level": root.level,
        "logging.getLoggerClass": id(logging.getLoggerClass()),
        "logging.getLogRecordFactory": id(logging.getLogRecordFactory()),
        "logging.disable": root.manager.disable,
    }


def _stdlib_objects():
    """id of every function, class and module at the top of loaded standard-library modules."""
    import types

    kinds = (types.FunctionType, types.BuiltinFunctionType, type, types.ModuleType)
    out = {}
    for name, module in list(sys.modules.items()):
        if name.partition(".")[0] not in _STDLIB or name == "sys" or not isinstance(module, types.ModuleType):
            continue
        for attr, value in list(vars(module).items()):
            if isinstance(value, kinds):
                out[f"{name}.{attr}"] = id(value)
    return out


def snapshot():
    import atexit
    import locale

    return {
        "signals": _c_signal_handlers(),
        "environment": _c_environ(),
        "working-directory": {"cwd": os.getcwd(), "umask": _umask()},
        "locale": locale.setlocale(locale.LC_ALL, None),
        "exit": atexit._ncallbacks(),
        "identity-limits": _limits(),
        "interpreter-hooks": _hooks(),
        "stdlib-patch": _stdlib_objects(),
    }


def diff(before, after):
    """[{category, detail}] for what changed; additions to standard-library modules are ignored."""
    out = []

    def add(category, detail):
        out.append({"category": category, "detail": detail})

    import signal

    for num, handler in after["signals"].items():
        if before["signals"].get(num) != handler:
            try:
                label = signal.Signals(num).name
            except ValueError:
                label = str(num)
            add("signals", f"handler for {label} replaced")
    b, a = before["environment"], after["environment"]
    for key in sorted(set(a) | set(b)):
        if a.get(key) != b.get(key):
            add("environment", f"{key} {'set' if key in a and key not in b else 'removed' if key not in a else 'changed'}")
    for key in ("cwd", "umask"):
        if before["working-directory"][key] != after["working-directory"][key]:
            add("working-directory", f"{key} changed")
    if before["locale"] != after["locale"]:
        add("locale", f"locale {before['locale']!r} -> {after['locale']!r}")
    if after["exit"] > before["exit"]:
        add("exit", f"{after['exit'] - before['exit']} exit callback(s) registered")
    for key, value in after["identity-limits"].items():
        if before["identity-limits"].get(key) != value:
            add("identity-limits", f"{key} changed")
    for key, value in after["interpreter-hooks"].items():
        if before["interpreter-hooks"].get(key) != value:
            add("interpreter-hooks", f"{key} changed")
    b, a = before["stdlib-patch"], after["stdlib-patch"]
    for key, value in b.items():
        if key in a and a[key] != value:
            add("stdlib-patch", f"{key} replaced")
        elif key not in a:
            add("stdlib-patch", f"{key} deleted")
    return out


def calls(before, after, realm):
    """[{category, detail}] for calls from ``realm`` the run-time guard saw between two ``_guard.events()``."""
    seen = {(e["realm"], e["layer"], e["function"]): e["calls"] for e in before}
    out = []
    for e in after:
        if e["realm"] == realm and e["calls"] > seen.get((e["realm"], e["layer"], e["function"]), 0):
            where = "C library" if e["layer"] == "c" else "Python"
            out.append({"category": e["category"], "detail": f"calls {e['function']}() ({where})"})
    return out
