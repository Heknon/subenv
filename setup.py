"""The C import-hook helper, built against the stable ABI so one binary serves CPython 3.11+.

It is optional: without a C compiler subenv still installs, and realms run without C hooks.
SUBENV_PURE=1 builds without it, for the pure-Python wheel that platforms without a binary
wheel install.
"""

import os

import sys

from setuptools import Extension, setup

# Undeclared functions are not in the limited API: fail the build instead of the import.
STRICT = [] if sys.platform == "win32" else ["-Werror=implicit-function-declaration"]

PURE = os.environ.get("SUBENV_PURE") == "1"

setup(
    ext_modules=[] if PURE else [
        Extension(
            "subenv_runtime._chook",
            ["src/subenv_runtime/_chook.c", "src/subenv_runtime/_guard.c"],
            depends=["src/subenv_runtime/_guard.h"],
            py_limited_api=True,
            extra_compile_args=STRICT,
            optional=True,
        )
    ],
    options={"bdist_wheel": {"py_limited_api": "cp311"}},
)
