"""Imported by ``_subenv.pth`` at interpreter start. Never lets a failure stop the interpreter.

``_subenv.pth`` also lists ``<venv>/subenv/typing``, links to the realms' own-named packages,
so type checkers (which read ``sys.path``) see them. While the runtime is active its finder
claims those names before the path is searched; without it the path is removed, so realm
packages never load against main's dependencies.
"""

import os
import sys

active = False
if not os.environ.get("SUBENV_DISABLE"):
    try:
        from ._registry import default_map_path, install

        active = bool(install(default_map_path()).by_name)
    except Exception as exc:  # pragma: no cover - reported, never fatal
        print(f"subenv: realms disabled, {exc}; run 'subenv sync' to repair", file=sys.stderr)

if not active:
    _typing = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "typing")
    _typing = os.path.normcase(_typing)
    sys.path[:] = [p for p in sys.path if os.path.normcase(os.path.abspath(p)) != _typing]
