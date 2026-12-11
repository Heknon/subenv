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
from subenv.binary import exported_symbols  # noqa: E402

PROBE = r"""
import glob, json, os, sys, sysconfig
files = [os.path.realpath(sys.executable)]
lib = sysconfig.get_config_var("LDLIBRARY") or ""
libdir = sysconfig.get_config_var("LIBDIR") or ""
if lib.endswith((".so", ".dylib")) or ".so." in lib:
    files.append(os.path.join(libdir, lib))
if sys.platform == "darwin" and sysconfig.get_config_var("PYTHONFRAMEWORK"):
    files.append(os.path.join(sysconfig.get_config_var("PYTHONFRAMEWORKPREFIX"), lib))
if sys.platform == "win32":
    files += glob.glob(os.path.join(sys.base_prefix, "python3*.dll"))
print(json.dumps({"version": "%d.%d" % sys.version_info[:2], "files": [f for f in files if os.path.isfile(f)]}))
"""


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
