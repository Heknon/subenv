"""Write the Py* symbols an interpreter exports to tests/data/cpython-exports-<X.Y>.txt.

    uv run scripts/cpython_exports.py $(uv python find 3.11) $(uv python find 3.12) ...

The C API tests check that subenv.capi classifies every symbol in these files, so a CPython
version subenv supports must have one. Regenerate when adding a version.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from subenv.capi import is_python_symbol  # noqa: E402
from subenv.elf import exported_symbols  # noqa: E402

PROBE = (
    "import sys, sysconfig, os, json; lib = sysconfig.get_config_var('LDLIBRARY') or ''; "
    "libdir = sysconfig.get_config_var('LIBDIR') or ''; "
    "print(json.dumps({'version': '%d.%d' % sys.version_info[:2], 'files': "
    "[os.path.realpath(sys.executable)] + ([os.path.join(libdir, lib)] if '.so' in lib else [])}))"
)


def interpreter_exports(python: str) -> tuple[str, set[str]]:
    info = json.loads(subprocess.check_output([python, "-I", "-c", PROBE], text=True))
    symbols: set[str] = set()
    for f in info["files"]:
        found = exported_symbols(Path(f))
        if found:
            symbols |= {s for s in found if is_python_symbol(s)}
    return info["version"], symbols


def main(argv: list[str]) -> None:
    out_dir = Path(__file__).resolve().parent.parent / "tests" / "data"
    for python in argv:
        version, symbols = interpreter_exports(python)
        path = out_dir / f"cpython-exports-{version}.txt"
        path.write_text("\n".join(sorted(symbols)) + "\n")
        print(f"{path.name}: {len(symbols)} symbols from {python}")


if __name__ == "__main__":
    main(sys.argv[1:])
