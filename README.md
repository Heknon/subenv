# subenv

Per-package dependency realms for [uv](https://docs.astral.sh/uv/). When two dependencies
need incompatible versions of the same package, subenv installs the conflicting package
into its own *realm* with private copies of what it disagrees on, and everything else
stays in the normal environment. Application code keeps writing plain `import legacy_sdk`.

```text
$ subenv add "requests==2.28.2" --name legacy        # output abridged
moved requests out of [project.dependencies] into realm 'legacy'
realm legacy  tier: in-process
  owners   requests
  private  certifi (not in main), charset-normalizer (not in main), idna (not in main),
           urllib3 (version differs (main 2.8.0, realm 1.26.20), renamed)
  warning  urllib3: the project and the realm each use their own version; ...
main environment synced, 1 of 1 realm(s) installed
```

After that, one interpreter runs requests 2.28 on urllib3 1.26 while the project's own code
uses urllib3 2.x.

Status: alpha. Only the in-process tier exists; see [What runs in-process](#what-runs-in-process).
Wheels for Linux (x86_64, aarch64), macOS (Apple silicon, Intel) and Windows (x64, ARM64)
include the C helper for compiled realms. Elsewhere subenv installs as pure Python, and realms
whose compiled code imports from C are blocked at sync.

## Install and use

```sh
uv tool install subenv
subenv add "legacy-sdk>=3"      # new realm legacy_sdk; removes it from [project.dependencies]
subenv sync                     # uv sync, then every realm
subenv sync --locked            # CI: fail if any lockfile would change
subenv status                   # realms, tiers, and why
subenv check                    # re-run every isolation check
subenv remove legacy_sdk
```

Realms are declared in `pyproject.toml`:

```toml
[tool.subenv]
singletons = ["torch"]            # never duplicate these in one process (optional)
process-state = "warn"            # or "block": refuse realms whose import changes process-wide state

[tool.subenv.realms.legacy_sdk]
requires = ["legacy-sdk>=3"]
isolation = "auto"                # auto | in-process
```

A realm's packages are **not** in `[project.dependencies]`, so `uv lock`, `uv sync`,
`uv run` and `uv add` keep working on the main environment as before; they just don't
install the realms. Run `subenv sync` for that. With no realms declared, subenv runs
`uv sync` and leaves no hook behind.

Commit `.subenv/realms/<name>/pyproject.toml` and `uv.lock`: each realm is a small generated
uv project, locked by uv with the main lock's versions as constraints, so it differs from
main as little as possible.

## How it works

1. `uv sync` for the main project.
2. For each realm: lock its generated project with uv, then `uv sync` its whole closure into
   a staging venv (`.venv/subenv/realms/<key>/venv`). Index settings, hashes, caching and
   platform markers are all uv's.
3. Plan: a package is **private** if its version differs from main's, main lacks it, or it
   depends on a private package. Everything else is **shared** from main.
4. Naming: a private package that main (or another realm) also has is **renamed** to
   `_subenv.<realm>.<name>`. The rest keep their own names, since only one copy exists.
5. Install the private packages into `.venv/subenv/realms/<key>/site`, run the checks below,
   and write `.venv/subenv/importmap.json` plus a `_subenv.pth` hook.

At runtime the hook puts one finder at the front of `sys.meta_path`. Every module loaded
from a realm gets its own `__builtins__` dict whose `__import__` sends renamed names to the
realm's copies, so `import urllib3` inside requests gets 1.26 and everywhere else gets 2.x.
Code in the main environment never goes through it. `importlib.import_module`,
`importlib.util.find_spec`, `importlib.resources`, `importlib.metadata` and
`logging.getLogger` are made realm-aware the first time a realm module runs.

Compiled code imports through CPython's C API (`PyImport_ImportModule("numpy.core")`), which
never sees `__import__`. Before a realm extension initializes, subenv loads it without
running its init and points the slots its import table uses for the
`PyImport_*` functions, `PyCapsule_Import` (how numpy's and pandas' C APIs are fetched) and
`PyThreadState_GetDict` at wrappers in a small C helper: GOT slots on Linux, the symbol
pointers dyld binds on macOS, the import address table on Windows. A wrapper looks up which file called
it and resolves the name through that file's realm, the way Node resolves `require` relative
to the requesting file. Each realm also gets its own per-thread dict, nested in the real one,
because extensions cache objects there under fixed keys (lxml's parser context). Only realm
extensions are patched; main's code calls CPython
directly. The helper is built against the stable ABI, so one build serves CPython 3.11 and
later. Without a C compiler at install time it is skipped, and the smoke test then blocks
realms that need it. `SUBENV_NO_C_HOOKS=1` turns the hooks off.

Realm objects also get the names they are importable under. numpy sets
`_reconstruct.__module__ = "numpy.core.multiarray"` by hand, a static C type takes its module
from the name compiled into it, and Cython modules register themselves in `sys.modules` under
that name. After each realm module runs, subenv renames such objects to
`_subenv.<realm>.numpy...` and removes the stray registrations. `pickle` then finds the realm's
objects, in this process or any other with the same realm, and main's `import numpy.random`
never gets the realm's module.

## What runs in-process

Renaming isolates everything Python knows by name: `sys.modules`, classes, module state.
Two builds of one C extension loaded from different files keep separate C globals, and
libraries that wheel repair bundled with a hashed name don't collide. The C import hooks
above route imports made from C too. What renaming cannot reach is state below
Python. subenv detects these at sync time:

| Works in-process | Detected and blocked |
| --- | --- |
| Pure-Python packages, renamed or not | Main and the realm shipping different files under one shared-library name (CUDA from `nvidia-*` wheels): the loader keeps one per name (soname on Linux, install name on macOS for references not relative to the caller, DLL name on Windows) |
| Compiled packages main does not have (they keep their names) | A copy of a renamed package that loads its libraries with `RTLD_GLOBAL` while the other copy imports their symbols through the global scope (Linux, and flat-namespace imports on macOS) |
| Renamed compiled packages, including ones that import themselves by name from C (Cython, pybind11, numpy, mypyc) | The same C-level imports with the hooks off or the helper unbuilt: they reach main's copy |
| Namespace packages split between main and a realm | Packages that patch the standard library both copies share (gevent, eventlet), and anything listed in `singletons` |

### The boundary, and why it fails closed

A realm is isolated by renaming, so its only ways out are process-wide registries that
code reaches by name. For Python code those are the import system and the few lookups the
shims cover. For compiled code they are the C API, and `subenv/capi.py` classifies every
`Py*` symbol CPython 3.11 to 3.14 exports (2,267 in all) into one of five verdicts:

| Verdict | Meaning | Examples |
| --- | --- | --- |
| hooked | reaches a registry by name; the C hooks route it through the caller's realm | `PyImport_ImportModule`, `PyCapsule_Import`, `PyThreadState_GetDict` |
| isolated | works on objects or handles the caller holds | `PyLong_FromLong`, `PyState_FindModule` |
| shared | process-wide and the same for both sides by design | `PyGILState_Ensure`, `PySys_GetObject`, codec lookups |
| warn | changes process-wide state main sees too; allowed and reported | `PyOS_setsig`, `Py_AtExit`, `PyCodec_Register` |
| block | process-wide state renaming cannot separate | `PyImport_AppendInittab`, embedding functions, CPython's private import functions |

At sync the `c-api` check reads which of these symbols each realm extension imports. A
blocked symbol, a symbol the table doesn't know, or a hooked symbol without the hooks makes
the realm fail with the file and the reason. The same holds for these functions called
through `ctypes.pythonapi`, and for realm code that looks a hooked function up at run time:
`dlsym` and `dlvsym` (Linux, macOS) and `GetProcAddress` (Windows) hand realm code the
hook instead of CPython's function. A gap in subenv shows up as a refusal at sync,
not as a crash later. Families are trusted as a whole only when no member reaches a registry
by name (`PyLong_*`), so a function a later CPython adds to a risky family (`PyImport_*`,
`PySys_*`) is unknown until someone classifies it. The tests check that every exported symbol
of every supported version is classified, and that the hooked symbols are exactly the ones
the C helper has wrappers for.

Checks run in two stages. **Plan** checks look at names and versions. **Installed** checks
read the installed files and run a smoke test: a throwaway interpreter imports main's copies
of the renamed packages, then every module of the realm, and reports realm code bound to
main's copy, modules registered under main's names, and realm packages that fail to import
(blocked only if they import without main's copies loaded).
A blocked realm makes `subenv sync` fail with the reasons. `isolation = "in-process"` forces
it anyway and keeps the findings in the report.

### Process-wide state

Some state a process has exactly once, so renaming can't split it: signal handlers, the
environment, the working directory and umask, the C locale, exit callbacks, ids and limits,
the C library's and `random`'s generators, malloc's tuning, interpreter hooks (`sys.settrace`,
`sys.excepthook`, `sys.stdout`), the root logger, and the standard library both sides
import. A realm that changes these changes them for main too, exactly as the package would
if main installed it, so this is reported rather than refused. subenv finds it three ways
(the table is `subenv/process_state.py`):

1. **Where the code could.** The `process-state` check reads the C library functions each
   realm shared object imports (`setenv`, `sigaction`, `srand`...) and scans the realm's
   Python source for the calls, assignments and mutations that change this state, resolving
   imports (`from os import environ`), and for assignments into standard-library modules.
   Test code is skipped. Code being present says little (libgfortran has `chdir()` for
   Fortran's `CHDIR`), so these are notes.
2. **What importing the realm did.** The smoke test snapshots this state before and after
   importing the realm's packages, and counts the guard's calls (below) in between. A change
   is a warning; with `process-state = "block"` it blocks the realm. A call that left
   nothing changed (numpy 1.26 sets `OPENBLAS_MAIN_FREE` while it imports, then removes it)
   is a note, unless the snapshot can't read that state (the random generators, malloc),
   where the call is the evidence. What the rest of the realm's modules (tests, tools) change
   is a note.
3. **What it does at run time.** `SUBENV_GUARD` watches realm code while the app runs:

   | `SUBENV_GUARD` | Effect |
   | --- | --- |
   | `off` (default) | nothing is installed |
   | `log` | counts calls; `subenv_runtime.process_events()` lists them by realm |
   | `warn` | also reports the first call of each function from each realm on stderr |
   | `deny` | refuses them: C functions fail with `EPERM` as they would on error, Python calls raise `PermissionError` |

   C library calls are caught in realm shared objects' import tables, next to the C import
   hooks: glibc's on Linux, libSystem's on macOS, and on Windows the C runtime's and the
   Win32 calls that do the same (`SetEnvironmentVariable`, `SetCurrentDirectory`,
   `SetConsoleCtrlHandler`). Python calls are caught by wrapping the standard library functions that
   change this state, and by an audit hook for `os.chdir`, `os.putenv` and `os.unsetenv`
   (which `os.environ` uses). Each call is attributed to the calling code's realm; main's
   own calls pass straight through. Assignments (`sys.excepthook = ...`) can't be
   intercepted; the snapshot sees those. `deny` is strict: numpy 1.26's set-then-remove of
   an environment variable is refused, and so is its import.

Tried on Linux, CPython 3.12, old version in a realm next to the new one in main: each syncs
in-process with no leaks, and both versions run (compute, raise and catch their own errors,
pickle) in one interpreter. CI runs the numpy, requests, Pillow and pandas pairs on Linux, macOS and
Windows (`tests/test_network.py`).

| Realm | Main | Realm modules imported by the smoke test |
| --- | --- | --- |
| numpy 1.26 | numpy 2.5 | 240 |
| pandas 2.1 + numpy 1.26 | pandas 3.1 + numpy 2.5 | 767 |
| scipy 1.11 + numpy 1.26 | scipy 1.18 + numpy 2.5 | 909 |
| pyarrow 14 + numpy 1.26 | pyarrow 20 + numpy 2.5 | 301 |
| pydantic 1.10 (Cython) | pydantic 2.14 | 49 |
| pydantic 2.5 (pydantic-core 2.14, Rust) | pydantic 2.14 (pydantic-core 2.50) | 95 |
| cryptography 41 (Rust, cffi) | cryptography 51 | 74 |
| lxml 4.9 | lxml 6.2 | 24 |
| protobuf 3.20 | protobuf 7.37 | 44 |

Two of these change process-wide state on import, which main would see with the old version
installed too, and get a warning: pyarrow 14 registers an exit callback, and pydantic 1.10's
Cython modules replace `inspect.isgenerator`.

## Boundaries

A realm's renamed classes are different classes from main's. A realm object works in main
by duck typing, but `isinstance` and `except` against main's class don't match it, so
`except urllib3.exceptions.HTTPError` in app code does not catch the realm's urllib3
errors. subenv warns when the project uses a package a realm renames.

Each realm is a module, `subenv_realms.<realm>`, generated by `subenv sync`. Its attributes
are the realm's own packages, typed from the realm's copies:

```python
import urllib3
from subenv_realms import legacy
from subenv_runtime import everywhere

legacy.urllib3.exceptions.SNIMissingWarning     # urllib3 1.26 has it; your urllib3 2.x does not
LegacyHTTPError = legacy.get(urllib3.exceptions.HTTPError)

try:
    ...
except everywhere(urllib3.exceptions.HTTPError):  # main's copy and every realm's
    ...
```

- `legacy.<package>` is the copy realm code gets, imported on first use. Type checkers read
  the realm's version, so `legacy.urllib3.…` completes 1.26's members and a misspelled
  package or a missing realm (`from subenv_realms import legsacy`) is an error.
- `legacy.get(obj)` maps an object you hold (a module, or a class or function defined at
  module level, from main or any realm) to the realm's copy by its module and name. It returns
  main's object when the realm shares the package and raises `RealmError` when the realm's
  version lacks it. It is typed as what you pass in; reach through `legacy.<package>` for the
  realm version's own types.
- `everywhere(obj)` returns every copy in the process, for `except` and `isinstance`.
- `subenv_runtime.realm(name)` does what the module does for a name known only at run time.
  Its parameter is a `Literal` of the project's realm names, so `realm("legacy-skd")` is a
  type error; a name held in a plain `str` needs a `cast`.

Realm names are lower-case Python identifiers (`legacy_sdk`, not `legacy-sdk`), since they are
module names. `subenv add` derives one from the first requirement.

### Editors and type checkers

`subenv sync` links the realms' packages into `.venv/subenv/typing`, which `_subenv.pth` puts
on `sys.path`: the packages you moved into a realm under their own names, so `import
legacy_sdk` resolves and completes, and the realm's private copies of packages main also has
under the internal names `subenv_realms` re-exports. Your own `import urllib3` is still
checked against main's version, the one it gets. At run time the finder serves those names
first, and with `SUBENV_DISABLE=1` the path is dropped.

The tests run Pyright, mypy and ty against a synced layout. One limit: inside a realm's copy,
an absolute import of the package itself or of its dependencies is checked against main's
version; most packages, urllib3 included, import themselves relatively.

Other limits:

- Process-wide state is shared (see above): subenv reports and can refuse changes to it, not
  separate it. C library globals are shared too when both copies link one system library
  (one libxml2); the shared-library and `RTLD_GLOBAL` checks cover the common case.
- A lookup by name made through a helper in the main environment (a plugin loader, Django's
  `import_string`) is attributed to main. So is `sys.modules["name"]`; for example
  `requests.packages.urllib3` aliases main's copy, and the smoke test reports it as a warning.
- Names added to `builtins` after realm modules load reach them on the next realm import or
  after `subenv_runtime.refresh_builtins()`.
- Warning filters by module name and `mock.patch("urllib3...")` see realm names, not main's.
  So does code in the realm that compares `__module__` with a plain string.
- A pickle of a realm object loads only where the same realm is installed.
- Objects a renamed package creates after its modules have run (numpy's dtype classes)
  keep the name they were given, so they don't pickle by reference.
- `python -S` skips `.pth` files, so realms are unavailable; `SUBENV_DISABLE=1` turns the
  hook off.
- The C import hooks need CPython: on Linux a 64-bit build on x86_64 or aarch64; on macOS
  and Windows any 64-bit build. A C library a realm extension links statically (a Windows
  extension built with `/MT`) has its own copy of the guarded functions, out of the guard's
  reach.

## Extending

Each axis is a registry, so a new way to isolate or a new check is an addition, not a change:

| Extension point | Where | Today |
| --- | --- | --- |
| Isolation tier, install side | `subenv/tiers/` (`register_tier`) | `in-process` |
| Isolation tier, runtime side | `subenv_runtime/_registry.py` (`register_tier`, a `Realm` subclass) | `in-process` |
| Check | `subenv/checks/` (`register_check`, stage `plan` or `installed`) | singleton, both-versions, native-code, pth-files, shared-library, rtld-global, c-api, smoke |
| Realm source | `subenv/sources/` (`register_source`) | `declared` |
| Name-lookup shim | `subenv_runtime/_shims.py` (`SHIMS`) | import_module, find_spec, getLogger |

Tiers are tried cheapest first, skipping any a finding rules out. The staging venv already
holds each realm's full closure, which is what a worker-process tier would run. The runtime
fails with a clear error when an import map names a tier it doesn't have.

## Development

```sh
uv sync
uv run pytest                          # offline: local wheels and real uv
SUBENV_NETWORK_TESTS=1 uv run pytest   # adds real PyPI conflicts (requests/urllib3, numpy 1/2)
```

Supporting a new CPython version means adding its export list and classifying what is new:

```sh
uv run scripts/cpython_exports.py "$(uv python find 3.15)"   # writes tests/data/cpython-exports-3.15.txt
uv run pytest tests/test_capi.py                             # lists the symbols no rule covers
```

`uv sync` compiles the C helper (`src/subenv_runtime/_chook.c`) in place, so a C compiler is
needed for the hook tests.

The runtime tests run against every CPython from 3.11 to 3.14 found on the machine.

Releasing: set `__version__` in `src/subenv/__init__.py`, merge, then tag that commit
`v<version>` and push the tag (or run the Release workflow on `master` with "publish" checked). The Release workflow builds the sdist, a pure-Python wheel and
abi3 manylinux wheels (x86_64 and aarch64; musl and other platforms get the pure-Python wheel), and publishes them to PyPI
through trusted publishing.
