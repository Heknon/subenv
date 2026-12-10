"""Imported by ``_subenv.pth`` at interpreter start. Never lets a failure stop the interpreter."""

import os
import sys

if not os.environ.get("SUBENV_DISABLE"):
    try:
        from ._registry import default_map_path, install

        install(default_map_path())
    except Exception as exc:  # pragma: no cover - reported, never fatal
        print(f"subenv: realms disabled, {exc}; run 'subenv sync' to repair", file=sys.stderr)
