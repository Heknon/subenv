"""A real conflict from PyPI: requests 2.28 needs urllib3<1.27, the project needs urllib3>=2.2."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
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
        from subenv_realms import legacy
        print(urllib3.__version__.split(".")[0], legacy.urllib3.__version__.split(".")[0], requests.__version__)
    """)
    assert got == "2 1 2.28.2"

    # An editor sees each version where code gets it: SNIMissingWarning is in urllib3 1.26, not 2.x.
    pyright = shutil.which("pyright")
    if pyright is not None and subprocess.run([pyright, "--version"], capture_output=True).returncode == 0:
        (project / "check.py").write_text(
            "import urllib3\nfrom subenv_realms import legacy\n"
            "legacy.urllib3.exceptions.SNIMissingWarning\nurllib3.exceptions.SNIMissingWarning\n"
        )
        python = project / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        proc = subprocess.run([pyright, "--pythonpath", str(python), "--outputjson", "check.py"],
                              capture_output=True, text=True, cwd=project)
        diagnostics = json.loads(proc.stdout)["generalDiagnostics"]
        assert [d["range"]["start"]["line"] + 1 for d in diagnostics if d["severity"] == "error"] == [4], diagnostics


def test_numpy_1_next_to_numpy_2(tmp_path):
    """C-level imports, Cython self-registration, static types and pickle, on real wheels.

    numpy 1.26 ships wheels up to CPython 3.12, so the project runs on 3.12.
    """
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


def test_pillow_10_next_to_pillow_12(tmp_path):
    """C extensions that import each other (_imaging, _imagingft, _webp), image files and pickle."""
    if subprocess.run(["uv", "python", "find", "3.12"], capture_output=True, env=clean_env()).returncode != 0:
        pytest.skip("needs CPython 3.12")
    project = tmp_path / "app"
    build_wheel(project / "wheels", "oldpil", "1.0", {"oldpil/__init__.py": "import PIL\nVERSION = PIL.__version__\n"},
                requires=["pillow==10.1.0"])
    (project / ".python-version").write_text("3.12\n")
    (project / "pyproject.toml").write_text(textwrap.dedent("""
        [project]
        name = "app"
        version = "0"
        requires-python = ">=3.12"
        dependencies = ["pillow>=12"]

        [tool.uv]
        package = false
        find-links = ["wheels"]

        [tool.subenv.realms.oldpil]
        requires = ["oldpil"]
    """))
    out = subenv(project, "sync").stdout
    assert "realm oldpil  tier: in-process" in out and "no leaks" in out, out

    got = run(project, """
        import io, pickle, sys, oldpil
        old = __import__("_subenv.oldpil.PIL.Image", fromlist=["x"])
        old_filter = __import__("_subenv.oldpil.PIL.ImageFilter", fromlist=["x"])
        old_font = __import__("_subenv.oldpil.PIL.ImageFont", fromlist=["x"])
        from PIL import Image, ImageFilter, ImageFont

        def roundtrip(mod, flt, font, fmt):
            im = mod.new("RGB", (32, 32), (200, 10, 10)).filter(flt.GaussianBlur(2)).rotate(30)
            font.load_default().getbbox("subenv")
            buf = io.BytesIO()
            im.save(buf, fmt)
            back = mod.open(io.BytesIO(buf.getvalue()))
            back.load()
            return back.size, type(pickle.loads(pickle.dumps(back))) is type(back), back.getpixel((16, 16))[0] > 100

        print(oldpil.VERSION, old.core.PILLOW_VERSION if hasattr(old.core, "PILLOW_VERSION") else old.__version__,
              roundtrip(old, old_filter, old_font, "PNG"), roundtrip(old, old_filter, old_font, "WEBP"))
        import PIL
        print(PIL.__version__.split(".")[0], roundtrip(Image, ImageFilter, ImageFont, "PNG"),
              roundtrip(Image, ImageFilter, ImageFont, "WEBP"))
        print(old.Image is Image.Image, old.core is Image.core)
    """)
    lines = got.splitlines()
    assert lines[0] == "10.1.0 10.1.0 ((32, 32), True, True) ((32, 32), True, True)", got
    major, rest = lines[1].split(" ", 1)
    assert int(major) >= 12 and rest == "((32, 32), True, True) ((32, 32), True, True)", got
    assert lines[2] == "False False", got


def test_pandas_2_next_to_pandas_3(tmp_path):
    """pandas' Cython extensions on numpy 1, next to pandas 3 on numpy 2."""
    if subprocess.run(["uv", "python", "find", "3.12"], capture_output=True, env=clean_env()).returncode != 0:
        pytest.skip("needs CPython 3.12")
    project = tmp_path / "app"
    build_wheel(project / "wheels", "oldpd", "1.0", {"oldpd/__init__.py": "import pandas\nVERSION = pandas.__version__\n"},
                requires=["pandas==2.1.4", "numpy<2"])
    (project / ".python-version").write_text("3.12\n")
    (project / "pyproject.toml").write_text(textwrap.dedent("""
        [project]
        name = "app"
        version = "0"
        requires-python = ">=3.12"
        dependencies = ["pandas>=3"]

        [tool.uv]
        package = false
        find-links = ["wheels"]

        [tool.subenv.realms.oldpd]
        requires = ["oldpd"]
    """))
    out = subenv(project, "sync").stdout
    assert "realm oldpd  tier: in-process" in out and "no leaks" in out, out

    got = run(project, """
        import pickle, sys, oldpd
        pd2 = sys.modules["_subenv.oldpd.pandas"]
        import pandas as pd

        def work(pd):
            df = pd.DataFrame({"k": ["a", "b", "a"], "v": [1.0, 2.0, 3.0], "t": pd.date_range("2024-01-01", periods=3)})
            g = df.groupby("k")["v"].sum().to_dict()
            back = pickle.loads(pickle.dumps(df))
            return g, back.equals(df), str(df["t"].dt.day.tolist())

        print(oldpd.VERSION, pd2.__version__, sys.modules["_subenv.oldpd.numpy"].__version__.split(".")[0], work(pd2))
        print(pd.__version__.split(".")[0], sys.modules["numpy"].__version__.split(".")[0], work(pd))
    """)
    lines = got.splitlines()
    assert lines[0] == "2.1.4 2.1.4 1 ({'a': 4.0, 'b': 2.0}, True, '[1, 2, 3]')", got
    assert lines[1] == "3 2 ({'a': 4.0, 'b': 2.0}, True, '[1, 2, 3]')", got
