"""Where subenv puts things inside the project's virtual environment.

    .venv/
      lib/python3.x/site-packages/_subenv.pth   only while at least one realm exists
      subenv/
        importmap.json                          read by the runtime at interpreter start
        state.json                              what the last sync decided, and why
        runtime/subenv_runtime/                 copy of the runtime package
        realms/<key>/venv/                      the realm's full closure, installed by uv
        realms/<key>/site/                      in-process tier: the private packages only
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import subenv_runtime

from .errors import SubenvError
from .project import Interpreter

PTH_NAME = "_subenv.pth"
MAP_VERSION = 1
STATE_VERSION = 1


class Layout:
    def __init__(self, venv: Path, interpreter: Interpreter):
        self.venv = venv
        self.interpreter = interpreter
        self.base = venv / "subenv"
        if not interpreter.purelib.resolve().is_relative_to(venv.resolve()):
            raise SubenvError(
                f"{interpreter.executable} reports site-packages {interpreter.purelib}, outside {venv}; "
                "recreate the environment with 'uv venv' and retry"
            )

    @property
    def map_path(self) -> Path:
        return self.base / "importmap.json"

    @property
    def state_path(self) -> Path:
        return self.base / "state.json"

    @property
    def runtime_dir(self) -> Path:
        return self.base / "runtime"

    @property
    def pth_path(self) -> Path:
        return self.interpreter.purelib / PTH_NAME

    def realm_root(self, key: str) -> Path:
        return self.base / "realms" / key

    def staging_venv(self, key: str) -> Path:
        return self.realm_root(key) / "venv"

    def site(self, key: str) -> Path:
        return self.realm_root(key) / "site"

    def relative(self, path: Path) -> str:
        return Path(os.path.relpath(path, self.base)).as_posix()

    # --- runtime -------------------------------------------------------------------
    def install_runtime(self) -> None:
        src = Path(subenv_runtime.__file__).parent
        dest = self.runtime_dir / "subenv_runtime"
        if dest.exists():
            shutil.rmtree(dest)
        shutil.copytree(src, dest, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        rel = Path(os.path.relpath(self.runtime_dir, self.interpreter.purelib)).as_posix()
        self.pth_path.write_text(f"{rel}\nimport subenv_runtime._pth\n", encoding="utf-8")

    def write_map(self, entries: list[dict]) -> None:
        self.base.mkdir(parents=True, exist_ok=True)
        tmp = self.map_path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"version": MAP_VERSION, "realms": entries}, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.map_path)

    def remove_runtime(self) -> None:
        """Back to a plain uv environment: no hook, no realms."""
        self.pth_path.unlink(missing_ok=True)
        if self.base.exists():
            shutil.rmtree(self.base)

    def prune_realms(self, keep: set[str]) -> None:
        realms = self.base / "realms"
        if realms.is_dir():
            for d in realms.iterdir():
                if d.name not in keep:
                    shutil.rmtree(d)

    # --- state ---------------------------------------------------------------------
    def read_state(self) -> dict:
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return {"version": STATE_VERSION, "realms": {}}
        if data.get("version") != STATE_VERSION:
            return {"version": STATE_VERSION, "realms": {}}
        return data

    def write_state(self, state: dict) -> None:
        self.base.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def link_or_copy(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(src, dest)
    except OSError:
        shutil.copy2(src, dest)
