"""What type checkers and IDEs see in a synced environment: realm packages and the runtime API."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import venv
from pathlib import Path

import pytest

from helpers import write_tree

MAIN_DEP = {
    "dep/__init__.py": "",
    "dep/py.typed": "",
    "dep/core.py": "class DepError(Exception):\n    pass\n",
}
REALM = {
    "old_sdk/__init__.py": "def version() -> int:\n    return 1\n",
    "old_sdk/py.typed": "",
    "dep/__init__.py": "",  # the realm's private copy: renamed at run time, hidden from checkers
    "dep/py.typed": "",
    "dep/core.py": "class DepError(Exception):\n    pass\nclass OnlyInRealm:\n    pass\n",
    "ns/part/__init__.py": "def portion() -> str:\n    return 'x'\n",
    "ns/part/py.typed": "",
}
ENTRY = {
    "name": "old-sdk", "key": "old_sdk", "tier": "in-process", "site": "realms/old_sdk/site",
    "plain": ["old_sdk", "ns.part"], "qualified": ["dep"], "plain_dists": [], "qualified_dists": [],
}
MAIN = """
import old_sdk
from ns.part import portion
from dep.core import DepError
from subenv_runtime import everywhere, realm

reveal_type(old_sdk.version())
reveal_type(portion())
reveal_type(realm("old-sdk").get(DepError))
reveal_type(everywhere(DepError))
try:
    old_sdk.version()
except everywhere(DepError) as exc:
    reveal_type(exc)
"""


TYPO = """
from subenv_runtime import realm

realm("old-sdkk")
"""


@pytest.fixture(scope="module")
def synced(tmp_path_factory):
    from subenv.layout import Layout
    from subenv.project import probe

    root = tmp_path_factory.mktemp("typing")
    env = root / ".venv"
    venv.create(env, with_pip=False)
    python = env / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    interpreter = probe(python)
    write_tree(interpreter.purelib, MAIN_DEP)
    layout = Layout(env, interpreter)
    write_tree(layout.base / ENTRY["site"], REALM)
    layout.install_runtime()
    layout.write_map([ENTRY])
    layout.write_typing([ENTRY])
    layout.write_realm_names([ENTRY])
    (root / "main.py").write_text(MAIN)
    (root / "typo.py").write_text(TYPO)
    return root, python, layout


def test_typing_folder_holds_only_plain_names(synced):
    _, _, layout = synced
    typing = layout.typing_dir
    assert sorted(p.name for p in typing.iterdir()) == ["ns", "old_sdk"]
    assert (typing / "old_sdk" / "__init__.py").read_text().startswith("def version")
    assert (typing / "ns" / "part" / "__init__.py").is_file()
    assert not (typing / "dep").exists()

    layout.write_typing([ENTRY])  # rewriting removes the links, never what they point at
    assert (layout.base / ENTRY["site"] / "old_sdk" / "__init__.py").is_file()
    assert (typing / "old_sdk" / "__init__.py").is_file()


def test_run_time_imports_go_through_the_finder(synced):
    _, python, _ = synced
    code = (
        "import sys, os, old_sdk, dep.core, subenv_runtime\n"
        "print(os.path.basename(os.path.dirname(os.path.dirname(old_sdk.__file__))), old_sdk.version(),\n"
        "      hasattr(dep.core, 'OnlyInRealm'), hasattr(subenv_runtime.realm('old-sdk').get(dep.core), 'OnlyInRealm'))\n"
    )
    out = subprocess.run([str(python), "-c", code], capture_output=True, text=True, check=True).stdout.split()
    assert out == ["site", "1", "False", "True"]  # realms/old_sdk/site/old_sdk, not typing/old_sdk

    disabled = {**os.environ, "SUBENV_DISABLE": "1"}
    code = "import sys, os; print(any(os.path.basename(p) == 'typing' for p in sys.path))"
    out = subprocess.run([str(python), "-c", code], capture_output=True, text=True, check=True, env=disabled)
    assert out.stdout.split() == ["False"]


def test_mypy_sees_realm_packages_and_typed_api(synced):
    root, python, _ = synced
    proc = subprocess.run(
        [sys.executable, "-m", "mypy", "--python-executable", str(python), "--no-incremental", "main.py"],
        capture_output=True, text=True, cwd=root,
    )
    out = proc.stdout
    assert "error" not in out.replace("0 errors", ""), out
    revealed = [line.split("Revealed type is ", 1)[1] for line in out.splitlines() if "Revealed type is" in line]
    typo = subprocess.run(
        [sys.executable, "-m", "mypy", "--python-executable", str(python), "--no-incremental", "typo.py"],
        capture_output=True, text=True, cwd=root,
    )
    assert typo.returncode == 1 and 'incompatible type "Literal[\'old-sdkk\']"; expected "Literal[\'old-sdk\']"' in typo.stdout
    assert [r.replace("builtins.", "") for r in revealed] == [
        '"int"', '"str"', '"type[dep.core.DepError]"', '"tuple[type[dep.core.DepError], ...]"', '"dep.core.DepError"',
    ]


def _pyright() -> list[str] | None:
    exe = shutil.which("pyright")
    if exe is None:
        return None
    try:
        subprocess.run([exe, "--version"], capture_output=True, check=True, timeout=300)
    except (OSError, subprocess.SubprocessError):
        return None
    return [exe]


def test_pyright_sees_realm_packages_and_typed_api(synced):
    root, python, _ = synced
    pyright = _pyright()
    if pyright is None:
        pytest.skip("pyright cannot start here (it needs Node.js)")
    proc = subprocess.run([*pyright, "--pythonpath", str(python), "--outputjson", "main.py"],
                          capture_output=True, text=True, cwd=root)
    diagnostics = json.loads(proc.stdout)["generalDiagnostics"]
    errors = [d["message"] for d in diagnostics if d["severity"] == "error"]
    revealed = [d["message"] for d in diagnostics if d["severity"] == "information"]
    assert errors == []
    assert revealed == [
        'Type of "old_sdk.version()" is "int"',
        'Type of "portion()" is "str"',
        'Type of "realm("old-sdk").get(DepError)" is "type[DepError]"',
        'Type of "everywhere(DepError)" is "tuple[type[DepError], ...]"',
        'Type of "exc" is "DepError"',
    ]
    typo = subprocess.run([*pyright, "--pythonpath", str(python), "--outputjson", "typo.py"],
                          capture_output=True, text=True, cwd=root)
    errors = [d["message"] for d in json.loads(typo.stdout)["generalDiagnostics"] if d["severity"] == "error"]
    assert len(errors) == 1 and "\"Literal['old-sdkk']\" cannot be assigned" in errors[0]


def test_ty_sees_realm_packages_and_typed_api(synced):
    root, python, _ = synced
    ty = shutil.which("ty")
    if ty is None:
        pytest.skip("ty is not installed")
    proc = subprocess.run([ty, "check", "--python", str(python), "--output-format", "concise", "main.py", "typo.py"],
                          capture_output=True, text=True, cwd=root)
    lines = proc.stdout.splitlines()
    revealed = [line.split("Revealed type: ", 1)[1] for line in lines if "revealed-type" in line]
    errors = [line for line in lines if "error[" in line]
    assert revealed == ["`int`", "`str`", "`type[DepError]`", "`tuple[type[DepError], ...]`", "`DepError`"], proc.stdout
    assert len(errors) == 1 and errors[0].startswith("typo.py") and '`Literal["old-sdkk"]`' in errors[0], proc.stdout
