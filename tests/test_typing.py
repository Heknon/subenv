"""What type checkers and IDEs see in a synced environment: realm packages and the runtime API."""

from __future__ import annotations

import json
import re
import os
import shutil
import subprocess
import sys
import venv
from pathlib import Path

import pytest

from helpers import write_tree

MAIN_DEP = {
    "dep/__init__.py": "from . import core\n",
    "dep/py.typed": "",
    "dep/core.py": "class DepError(Exception):\n    pass\ndef ping() -> int:\n    return 2\n",
}
REALM = {
    "old_sdk/__init__.py": "def version() -> int:\n    return 1\n",
    "old_sdk/py.typed": "",
    "dep/__init__.py": "from . import core\n",  # the realm's private copy, renamed at run time
    "dep/py.typed": "",
    "dep/core.py": "class DepError(Exception):\n    pass\nclass OnlyInRealm:\n    pass\ndef ping() -> str:\n    return '1'\n",
    "ns/part/__init__.py": "def portion() -> str:\n    return 'x'\n",
    "ns/part/py.typed": "",
}
ENTRY = {
    "name": "legacy", "key": "legacy", "tier": "in-process", "site": "realms/legacy/site",
    "plain": ["old_sdk", "ns.part"], "qualified": ["dep"], "plain_dists": [], "qualified_dists": [],
}
MAIN = """
import old_sdk
from ns.part import portion
from dep.core import DepError, ping
from subenv_realms import legacy
from subenv_runtime import everywhere, realm

reveal_type(old_sdk.version())
reveal_type(portion())
reveal_type(ping())
reveal_type(legacy.dep.core.ping())
reveal_type(legacy.dep.core.OnlyInRealm())
reveal_type(legacy.old_sdk.version())
reveal_type(legacy.get(DepError))
reveal_type(realm("legacy").get(DepError))
reveal_type(everywhere(DepError))
try:
    old_sdk.version()
except everywhere(DepError) as exc:
    reveal_type(exc)
"""
REVEALED = ["int", "str", "int", "str", "OnlyInRealm", "int", "type[DepError]", "type[DepError]",
            "tuple[type[DepError], ...]", "DepError"]

TYPO = """from subenv_realms import legacy
from subenv_realms import legsacy
from subenv_runtime import realm
realm("legacyy")
legacy.dpe
"""
TYPO_LINES = [2, 4, 5]  # each misspelling is an error, and nothing else is


def _short(type_text: str) -> str:
    """``type[_subenv.legacy.dep.core.OnlyInRealm]`` -> ``type[OnlyInRealm]``, the same for every checker."""
    return re.sub(r"\b(?:[A-Za-z_][\w]*\.)+([A-Za-z_]\w*)", r"\1", type_text.strip('"`'))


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
    layout.write_realm_modules([ENTRY])
    (root / "main.py").write_text(MAIN)
    (root / "typo.py").write_text(TYPO)
    return root, python, layout


def test_typing_folder_links_each_realm_package_once(synced):
    _, _, layout = synced
    typing = layout.typing_dir
    assert sorted(p.name for p in typing.iterdir()) == ["_subenv", "ns", "old_sdk"]
    assert (typing / "old_sdk" / "__init__.py").read_text().startswith("def version")
    assert (typing / "ns" / "part" / "__init__.py").is_file()
    assert "OnlyInRealm" in (typing / "_subenv" / "legacy" / "dep" / "core.py").read_text()
    assert not (typing / "dep").exists()  # main code's "import dep" is main's

    layout.write_typing([ENTRY])  # rewriting removes the links, never what they point at
    assert (layout.base / ENTRY["site"] / "old_sdk" / "__init__.py").is_file()
    assert (typing / "old_sdk" / "__init__.py").is_file()


def test_realm_modules_at_run_time(synced):
    _, python, _ = synced
    code = """
import os, old_sdk, dep.core, subenv_realms
from subenv_realms import legacy
from subenv_realms.legacy import dep as legacy_dep
print(os.path.basename(os.path.dirname(os.path.dirname(old_sdk.__file__))), old_sdk.version())
print(hasattr(dep.core, "OnlyInRealm"), hasattr(legacy.dep.core, "OnlyInRealm"), legacy_dep is legacy.dep)
print(legacy.dep.__name__, legacy.old_sdk is old_sdk, legacy.ns.part.portion(), legacy.get(dep.core.DepError).__module__)
print(subenv_realms.__all__, sorted(legacy.__all__))
try:
    legacy.dpe
except AttributeError as exc:
    print(exc)
"""
    out = subprocess.run([str(python), "-c", code], capture_output=True, text=True, check=True).stdout.splitlines()
    assert out == [
        "site 1",  # realms/legacy/site/old_sdk, not typing/old_sdk
        "False True True",
        "_subenv.legacy.dep True x _subenv.legacy.dep.core",
        "['legacy'] ['dep', 'get', 'ns', 'old_sdk']",
        "module 'subenv_realms.legacy' has no attribute 'dpe'; realm 'legacy' holds dep, ns, old_sdk",
    ]

    disabled = {**os.environ, "SUBENV_DISABLE": "1"}
    code = "import sys, os; print(any(os.path.basename(p) == 'typing' for p in sys.path))"
    out = subprocess.run([str(python), "-c", code], capture_output=True, text=True, check=True, env=disabled)
    assert out.stdout.split() == ["False"]


def _mypy(root: Path, python: Path, file: str) -> tuple[list[str], list[int]]:
    proc = subprocess.run([sys.executable, "-m", "mypy", "--python-executable", str(python), "--no-incremental", file],
                          capture_output=True, text=True, cwd=root)
    lines = proc.stdout.splitlines()
    revealed = [_short(line.split("Revealed type is ", 1)[1]) for line in lines if "Revealed type is" in line]
    return revealed, sorted({int(line.split(":")[1]) for line in lines if ": error:" in line})


def _pyright(root: Path, python: Path, file: str) -> tuple[list[str], list[int]]:
    exe = shutil.which("pyright")
    try:
        if exe is None:
            raise OSError
        subprocess.run([exe, "--version"], capture_output=True, check=True, timeout=300)
    except (OSError, subprocess.SubprocessError):
        pytest.skip("pyright cannot start here (it needs Node.js)")
    proc = subprocess.run([exe, "--pythonpath", str(python), "--outputjson", file], capture_output=True, text=True, cwd=root)
    diagnostics = json.loads(proc.stdout)["generalDiagnostics"]
    revealed = [_short(d["message"].rsplit(" is ", 1)[1]) for d in diagnostics if d["severity"] == "information"]
    return revealed, sorted({d["range"]["start"]["line"] + 1 for d in diagnostics if d["severity"] == "error"})


def _ty(root: Path, python: Path, file: str) -> tuple[list[str], list[int]]:
    exe = shutil.which("ty")
    if exe is None:
        pytest.skip("ty is not installed")
    proc = subprocess.run([exe, "check", "--python", str(python), "--output-format", "concise", file],
                          capture_output=True, text=True, cwd=root)
    lines = proc.stdout.splitlines()
    revealed = [_short(line.split("Revealed type: ", 1)[1]) for line in lines if "revealed-type" in line]
    return revealed, sorted({int(line.split(":")[1]) for line in lines if " error[" in line})


@pytest.mark.parametrize("checker", [_mypy, _pyright, _ty], ids=["mypy", "pyright", "ty"])
def test_type_checkers(synced, checker):
    root, python, _ = synced
    revealed, errors = checker(root, python, "main.py")
    assert (revealed, errors) == (REVEALED, [])
    assert checker(root, python, "typo.py")[1] == TYPO_LINES
