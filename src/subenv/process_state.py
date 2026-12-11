"""Process-wide state outside CPython: what a realm can change that main shares.

Renaming separates everything reached by name; these are the things a process has exactly
one of: signal dispositions, the environment, the working directory, the locale, exit
callbacks, ids and limits, the C library's random state, and the parts of the standard
library both sides import (``sys`` hooks, the root logger, ``socket``'s default timeout).
Nothing here can be split per realm in one process, so subenv finds where a realm touches
them, reports it at sync, checks what importing the realm actually changed, and can log or
refuse such calls at run time (``SUBENV_GUARD``).

Each category lists the C library functions that change it (read from the realm's shared
objects: glibc's, libSystem's, and the Windows C runtime's and Win32's under their own
names) and the Python calls, assignments and mutations that do (read from its source).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Category:
    key: str
    what: str  # "<what> is process-wide"
    c_functions: tuple[str, ...] = ()
    py_calls: tuple[str, ...] = ()        # dotted names called
    py_assigns: tuple[str, ...] = ()      # dotted names assigned or deleted; "os.environ[]" for items
    py_mutators: tuple[str, ...] = ()     # "obj.method" calls that change obj


CATEGORIES: tuple[Category, ...] = (
    Category(
        "signals", "the signal handler table",
        c_functions=("signal", "sigaction", "sigset", "bsd_signal", "sysv_signal", "sigvec", "SetConsoleCtrlHandler"),
        py_calls=("signal.signal", "signal.set_wakeup_fd", "signal.siginterrupt"),
    ),
    Category(
        "environment", "the environment",
        c_functions=("setenv", "unsetenv", "putenv", "clearenv", "_putenv", "_wputenv", "_putenv_s", "_wputenv_s",
                     "SetEnvironmentVariableA", "SetEnvironmentVariableW"),
        py_calls=("os.putenv", "os.unsetenv"),
        py_assigns=("os.environ[]", "os.environ"),
        py_mutators=("os.environ.update", "os.environ.setdefault", "os.environ.pop", "os.environ.popitem",
                     "os.environ.clear"),
    ),
    Category(
        "working-directory", "the working directory, root and umask",
        c_functions=("chdir", "fchdir", "chroot", "umask", "_chdir", "_wchdir", "SetCurrentDirectoryA",
                     "SetCurrentDirectoryW", "_umask"),
        py_calls=("os.chdir", "os.fchdir", "os.chroot", "os.umask"),
    ),
    Category(
        "locale", "the C locale",
        c_functions=("setlocale", "_wsetlocale"),  # uselocale is per thread
        py_calls=("locale.setlocale", "locale.resetlocale"),
    ),
    Category(
        "exit", "the list of exit callbacks",
        c_functions=("atexit", "on_exit"),
        py_calls=("atexit.register",),
    ),
    Category(
        "identity-limits", "the process's ids, session, priority and resource limits",
        c_functions=("setuid", "setgid", "seteuid", "setegid", "setreuid", "setregid", "setresuid",
                     "setresgid", "setgroups", "setsid", "setpgid", "setrlimit", "setrlimit64", "prlimit",
                     "prlimit64", "setpriority", "nice", "prctl", "SetPriorityClass"),
        py_calls=("os.setuid", "os.setgid", "os.seteuid", "os.setegid", "os.setreuid", "os.setregid",
                  "os.setresuid", "os.setresgid", "os.setgroups", "os.setsid", "os.setpgid", "os.nice",
                  "os.setpriority", "resource.setrlimit", "resource.prlimit"),
    ),
    Category(
        "c-random", "the C library's random state",
        c_functions=("srand", "srandom", "srandomdev", "sranddev", "srand48", "seed48", "lcong48"),
    ),
    Category(
        "python-random", "the random module's shared generator",
        py_calls=("random.seed", "random.setstate"),
    ),
    Category(
        "malloc", "the allocator's tuning",
        c_functions=("mallopt",),
    ),
    Category(
        "interpreter-hooks", "the interpreter's hooks and settings",
        py_calls=("sys.setrecursionlimit", "sys.setswitchinterval", "sys.settrace", "sys.setprofile",
                  "sys.setdlopenflags", "sys.set_int_max_str_digits", "threading.settrace",
                  "threading.setprofile", "sys.addaudithook", "codecs.register", "socket.setdefaulttimeout"),
        py_assigns=("sys.excepthook", "sys.displayhook", "sys.unraisablehook", "sys.breakpointhook",
                    "threading.excepthook", "sys.stdout", "sys.stderr", "sys.stdin"),
        py_mutators=("sys.meta_path.insert", "sys.meta_path.append", "sys.meta_path.remove",
                     "sys.path_hooks.insert", "sys.path_hooks.append", "sys.path_hooks.remove"),
    ),
    Category(
        "logging", "the root logger's configuration",
        py_calls=("logging.basicConfig", "logging.setLoggerClass", "logging.setLogRecordFactory",
                  "logging.disable", "logging.captureWarnings"),
    ),
)

BY_KEY = {c.key: c for c in CATEGORIES}
C_FUNCTION_CATEGORY = {f: c.key for c in CATEGORIES for f in c.c_functions}

STDLIB_PATCH = Category("stdlib-patch", "the standard library both sides import")
BY_KEY[STDLIB_PATCH.key] = STDLIB_PATCH

# Categories the smoke test's snapshot cannot read: a call is the only evidence of a change.
UNOBSERVED = frozenset({"c-random", "python-random", "malloc"})
