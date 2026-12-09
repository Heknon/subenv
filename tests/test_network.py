"""A real conflict from PyPI: requests 2.28 needs urllib3<1.27, the project needs urllib3>=2.2."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap

import pytest

from helpers import build_wheel
from test_sync import PY, clean_env, run, subenv

pytestmark = [pytest.mark.network, pytest.mark.skipif(os.environ.get("SUBENV_NETWORK_TESTS") != "1",
                                                      reason="set SUBENV_NETWORK_TESTS=1 to run")]


def test_requests_on_urllib3_1_next_to_urllib3_2(tmp_path):
    project = tmp_path / "app"
    project.mkdir()
    (project / ".python-version").write_text(PY + "\n")
    (project / "pyproject.toml").write_text(textwrap.dedent(f"""
        [project]
        name = "app"
        version = "0"
        requires-python = ">={PY}"
        dependencies = ["urllib3>=2.2", "requests==2.28.2"]

        [tool.uv]
        package = false
    """))
    assert subprocess.run(["uv", "lock", "--project", str(project)], capture_output=True, env=clean_env()).returncode != 0

    out = subenv(project, "add", "requests==2.28.2", "--name", "legacy").stdout
    assert "realm legacy  tier: in-process" in out
    assert "urllib3 (version differs" in out and "renamed" in out

    got = run(project, """
        import urllib3, requests
        from requests.adapters import HTTPAdapter
        realm_urllib3 = __import__("sys").modules["_subenv.legacy.urllib3"]
        print(urllib3.__version__.split(".")[0], realm_urllib3.__version__.split(".")[0], requests.__version__)
    """)
    assert got == "2 1 2.28.2"


def test_numpy_1_next_to_numpy_2(tmp_path):
    """C-level imports, Cython self-registration, static types and pickle, on real wheels.

    numpy 1.26 ships wheels up to CPython 3.12, so the project runs on 3.12.
    """
    if not sys.platform.startswith("linux"):
        pytest.skip("C import hooks are Linux-only")
    if subprocess.run(["uv", "python", "find", "3.12"], capture_output=True, env=clean_env()).returncode != 0:
        pytest.skip("needs CPython 3.12")
    project = tmp_path / "app"
    build_wheel(project / "wheels", "oldnum", "1.0", {"oldnum/__init__.py": "import numpy\nVERSION = numpy.__version__\n"},
                requires=["numpy<2"])
    (project / ".python-version").write_text("3.12\n")
    (project / "pyproject.toml").write_text(textwrap.dedent("""
        [project]
        name = "app"
        version = "0"
        requires-python = ">=3.12"
        dependencies = ["numpy>=2"]

        [tool.uv]
        package = false
        find-links = ["wheels"]

        [tool.subenv.realms.oldnum]
        requires = ["oldnum"]
    """))
    out = subenv(project, "sync").stdout
    assert "realm oldnum  tier: in-process" in out and "no leaks" in out, out

    got = run(project, """
        import pickle, sys, oldnum
        np1 = sys.modules["_subenv.oldnum.numpy"]
        a = np1.arange(9.0).reshape(3, 3) + np1.eye(3)
        back = pickle.loads(pickle.dumps(a))
        print(oldnum.VERSION, round(float(np1.linalg.det(a)), 6), type(back) is type(a), np1.random.default_rng(0).integers(0, 9))
        import numpy, numpy.random
        print(numpy.__version__.split(".")[0], numpy.random.default_rng(0).integers(0, 9), type(pickle.loads(pickle.dumps(numpy.ones(2)))) is numpy.ndarray)
        print(sorted(k for k, m in sys.modules.items() if k.startswith("numpy") and getattr(m, "__file__", "") and "realms" in m.__file__))
    """)
    lines = got.splitlines()
    assert lines[0].startswith("1.26.") and lines[0].endswith(" -5.0 True 7")
    assert lines[1] == "2 7 True"
    assert lines[2] == "[]"
