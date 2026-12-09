"""A real conflict from PyPI: requests 2.28 needs urllib3<1.27, the project needs urllib3>=2.2."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap

import pytest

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
