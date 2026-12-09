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

## Install and use

```sh
uv tool install git+https://github.com/Heknon/subenv   # not on PyPI yet
subenv add "legacy-sdk>=3"      # new realm; removes it from [project.dependencies]
subenv sync                     # uv sync, then every realm
subenv sync --locked            # CI: fail if any lockfile would change
subenv status                   # realms, tiers, and why
subenv check                    # re-run every isolation check
subenv remove legacy-sdk
```

Realms are declared in `pyproject.toml`:

```toml
[tool.subenv]
singletons = ["torch"]            # never duplicate these in one process (optional)

[tool.subenv.realms.legacy-sdk]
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

## What runs in-process

Renaming isolates everything Python knows by name: `sys.modules`, classes, module state.
Two builds of one C extension loaded from different files keep separate C globals, and
libraries that wheel repair bundled with a hashed name don't collide. What renaming cannot
reach is state below Python, and imports made from C, which name a module bare and so
always get main's copy. subenv detects these at sync time:

| Works in-process | Detected and blocked |
| --- | --- |
| Pure-Python packages, renamed or not | Compiled code that imports a renamed package by name from C (Cython, pybind11, numpy's core, mypyc) |
| Compiled packages main does not have (they keep their names) | Main and the realm shipping different files under one shared-library name (CUDA from `nvidia-*` wheels): the linker loads one per process |
| Renamed compiled packages that only import themselves relatively | Renamed packages that load native code with `RTLD_GLOBAL` |
| Namespace packages split between main and a realm | Packages that patch the standard library both copies share (gevent, eventlet), and anything listed in `singletons` |

Checks run in two stages. **Plan** checks look at names and versions. **Installed** checks
read the installed files and run a smoke test: a throwaway interpreter imports main's copies
of the renamed packages, then every module of the realm, and reports realm code bound to
main's copy, modules registered under main's names, and realm packages that fail to import.
A blocked realm makes `subenv sync` fail with the reasons. `isolation = "in-process"` forces
it anyway and keeps the findings in the report.

Example: a realm with numpy 1.26 next to main's numpy 2.x is blocked, because numpy's core
imports `numpy.core._exceptions` by name from C and reaches main's numpy 2.x.

## Boundaries

A realm's renamed classes are different classes from main's. A realm object works in main
by duck typing, but `isinstance` and `except` against main's class don't match it, so
`except urllib3.exceptions.HTTPError` in app code does not catch the realm's urllib3
errors. subenv warns when the project uses a package a realm renames. To name a realm's
copy explicitly:

```python
import subenv_runtime
realm_urllib3 = subenv_runtime.realm("legacy").import_module("urllib3")
```

Other limits:

- A lookup by name made through a helper in the main environment (a plugin loader, Django's
  `import_string`) is attributed to main. So is `sys.modules["name"]`; for example
  `requests.packages.urllib3` aliases main's copy, and the smoke test reports it as a warning.
- Names added to `builtins` after realm modules load reach them on the next realm import or
  after `subenv_runtime.refresh_builtins()`.
- Warning filters by module name, `mock.patch("urllib3...")`, and pickles of renamed classes
  see realm names, not main's.
- `python -S` skips `.pth` files, so realms are unavailable; `SUBENV_DISABLE=1` turns the
  hook off.
- The shared-library check reads ELF files, so it runs on Linux only.

## Extending

Each axis is a registry, so a new way to isolate or a new check is an addition, not a change:

| Extension point | Where | Today |
| --- | --- | --- |
| Isolation tier, install side | `subenv/tiers/` (`register_tier`) | `in-process` |
| Isolation tier, runtime side | `subenv_runtime/_registry.py` (`register_tier`, a `Realm` subclass) | `in-process` |
| Check | `subenv/checks/` (`register_check`, stage `plan` or `installed`) | singleton, both-versions, native-code, pth-files, shared-library, rtld-global, smoke |
| Realm source | `subenv/sources/` (`register_source`) | `declared` |
| Name-lookup shim | `subenv_runtime/_shims.py` (`SHIMS`) | import_module, find_spec, getLogger |

Tiers are tried cheapest first, skipping any a finding rules out. The staging venv already
holds each realm's full closure, which is what a worker-process tier would run. The runtime
fails with a clear error when an import map names a tier it doesn't have.

## Development

```sh
uv sync
uv run pytest                          # offline: local wheels and real uv
SUBENV_NETWORK_TESTS=1 uv run pytest   # adds a real PyPI conflict (requests/urllib3)
```

The runtime tests run against every CPython from 3.11 to 3.14 found on the machine.
