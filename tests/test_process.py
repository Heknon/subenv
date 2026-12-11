"""Process-wide state: the static table, the source scanner, the snapshot and the guard's tables."""

from __future__ import annotations

import os
import signal
import sys

import pytest

from subenv import process_state
from subenv.pyscan import scan
from subenv_runtime import _guard, _process


def uses(source):
    return sorted((u.category, u.what) for u in scan(source))


@pytest.mark.parametrize("source, expected", [
    ("import os\nos.chdir('/')\n", [("working-directory", "os.chdir")]),
    ("import os as o\no.environ['X'] = '1'\n", [("environment", "os.environ[...]")]),
    ("from os import environ\nenviron.update(A='1')\ndel environ['B']\n",
     [("environment", "os.environ.update"), ("environment", "os.environ[...]")]),
    ("from signal import signal, SIGINT\nsignal(SIGINT, None)\n", [("signals", "signal.signal")]),
    ("import locale\nlocale.setlocale(locale.LC_ALL)\nlocale.setlocale(locale.LC_ALL, None)\n", []),
    ("import locale\nlocale.setlocale(locale.LC_ALL, '')\n", [("locale", "locale.setlocale")]),
    ("import sys\nsys.excepthook = print\nsys.flags_x = 1\n", [("interpreter-hooks", "sys.excepthook")]),
    ("import inspect\ninspect.isgenerator = lambda o: True\n", [("stdlib-patch", "inspect.isgenerator")]),
    ("import numpy\nnumpy.thing = 1\n", []),  # not the standard library
    ("def chdir(p):\n    pass\nchdir('/')\n", []),  # a local function, not os.chdir
    ("import logging\nlogging.basicConfig()\nlogging.getLogger('x').setLevel(1)\n", [("logging", "logging.basicConfig")]),
    ("x = (", []),  # unparsable source is skipped
])
def test_scan(source, expected):
    assert uses(source) == sorted(expected)


def test_guard_tables_follow_the_static_table():
    calls = {name: c.key for c in process_state.CATEGORIES for name in c.py_calls}
    guarded = {f"{m}.{f}": cat for m, fs in _guard.PY_CALLS.items() for f, cat in fs.items()}
    guarded.update(_guard.AUDIT_EVENTS)
    # Every Python call the scanner looks for is guarded, under the same category.
    assert {k: v for k, v in guarded.items() if k in calls} == calls
    assert set(calls) <= set(guarded)
    chook = pytest.importorskip("subenv_runtime._chook")
    c_guarded = set(chook.guard_wrappers()) - {"__sysv_signal"}
    assert c_guarded == set(process_state.C_FUNCTION_CATEGORY) & PLATFORM_C_FUNCTIONS[sys.platform]


WINDOWS_C = {"SetConsoleCtrlHandler", "_putenv", "_wputenv", "_putenv_s", "_wputenv_s", "SetEnvironmentVariableA",
             "SetEnvironmentVariableW", "_chdir", "_wchdir", "SetCurrentDirectoryA", "SetCurrentDirectoryW", "_umask",
             "_wsetlocale", "SetPriorityClass", "signal", "setlocale", "srand"}
_POSIX_C = set(process_state.C_FUNCTION_CATEGORY) - WINDOWS_C | {"signal", "setlocale", "srand"}
PLATFORM_C_FUNCTIONS = {
    # sigvec is obsolete and prctl variadic; the rest each platform's C library lacks
    "linux": _POSIX_C - {"sigvec", "prctl", "srandomdev", "sranddev"},
    "darwin": _POSIX_C - {"sigvec", "prctl", "sigset", "bsd_signal", "sysv_signal", "clearenv", "on_exit", "setresuid",
                          "setresgid", "setrlimit64", "prlimit", "prlimit64", "mallopt"},
    "win32": WINDOWS_C,
}


def test_every_c_function_has_a_category():
    assert set().union(*PLATFORM_C_FUNCTIONS.values()) <= set(process_state.C_FUNCTION_CATEGORY)


def test_snapshot_diff_names_each_change(tmp_path):
    before = _process.snapshot()
    old_cwd, old_handler = os.getcwd(), signal.getsignal(signal.SIGTERM)
    old_mask = os.umask(0o077)
    try:
        os.environ["SUBENV_SNAPSHOT_TEST"] = "1"
        os.chdir(tmp_path)
        signal.signal(signal.SIGTERM, lambda *a: None)
        changes = _process.diff(before, _process.snapshot())
    finally:
        os.umask(old_mask)
        os.chdir(old_cwd)
        signal.signal(signal.SIGTERM, old_handler)
        del os.environ["SUBENV_SNAPSHOT_TEST"]
    assert {"category": "environment", "detail": "SUBENV_SNAPSHOT_TEST set"} in changes
    assert {"category": "working-directory", "detail": "cwd changed"} in changes
    if os.name == "posix":
        assert {"category": "working-directory", "detail": "umask changed"} in changes
    assert {"category": "signals", "detail": "handler for SIGTERM replaced"} in changes
    assert _process.diff(before, _process.snapshot()) == []


def test_calls_between_guard_event_lists():
    e = lambda realm, n: {"realm": realm, "function": "srand", "category": "c-random", "calls": n, "layer": "c"}
    assert _process.calls([e("a", 1)], [e("a", 1), e("b", 3)], "a") == []
    assert _process.calls([e("a", 1)], [e("a", 2)], "a") == [{"category": "c-random", "detail": "calls srand() (C library)"}]


def test_process_state_policy():
    from types import SimpleNamespace

    from subenv.checks.smoke import _process_findings, process_state_policy
    from subenv.errors import SubenvError

    assert process_state_policy(SimpleNamespace(tool={})) == "warn"
    with pytest.raises(SubenvError, match='use "warn" or "block"'):
        process_state_policy(SimpleNamespace(tool={"process-state": "refuse"}))
    report = {"process_changes": [{"category": "exit", "detail": "1 exit callback(s) registered"}],
              "process_changes_walk": [{"category": "signals", "detail": "handler for SIGINT replaced"}]}
    warn = _process_findings("smoke", report, "warn")
    assert [(f.level, f.message) for f in warn] == [
        ("warning", "importing the realm changes the list of exit callbacks, for main too: 1 exit callback(s) registered"),
        ("note", "importing the rest of its modules (tests, tools) changes the signal handler table: handler for SIGINT replaced"),
    ]
    assert [f.level for f in _process_findings("smoke", report, "block")] == ["blocker", "note"]

    # Calls with no net change are notes, unless the snapshot cannot see the state they change.
    calls = {"process_calls": [{"category": "environment", "detail": "calls os.putenv() (Python)"},
                               {"category": "c-random", "detail": "calls srand() (C library)"}]}
    assert [(f.level, f.message) for f in _process_findings("smoke", calls, "warn")] == [
        ("warning", "importing the realm changes the C library's random state, for main too: calls srand() (C library)"),
        ("note", "importing the realm calls os.putenv() (Python) and leaves the environment as it was"),
    ]
