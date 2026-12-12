"""Where subenv puts things inside the project's virtual environment.

    .venv/
      lib/python3.x/site-packages/_subenv.pth   only while at least one realm exists
      subenv/
        importmap.json                          read by the runtime at interpreter start
        state.json                              what the last sync decided, and why
        runtime/subenv_runtime/                 copy of the runtime package
        realms/<key>/venv/                      the realm's full closure, installed by uv
        realms/<key>/site/                      in-process tier: the private packages only
        typing/                                 links to the realms' own-named packages, for type
                                                checkers and IDEs (the runtime's finder serves them first)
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

    @property
    def typing_dir(self) -> Path:
        return self.base / "typing"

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
        typing = Path(os.path.relpath(self.typing_dir, self.interpreter.purelib)).as_posix()
        # Type checkers take sys.path from the interpreter, so they see typing/. The runtime's
        # finder claims those names first, and _pth drops the path if the runtime is off.
        self.pth_path.write_text(f"{rel}\n{typing}\nimport subenv_runtime._pth\n", encoding="utf-8")

    def write_realm_names(self, entries: list[dict]) -> None:
        """Make the runtime's RealmName a Literal of these realms, so a misspelled realm() fails type checks."""
        names = sorted(e["name"] for e in entries)
        target = self.runtime_dir / "subenv_runtime" / "_realm_names.py"
        body = f"Literal[{', '.join(json.dumps(n) for n in names)}]" if names else "str"
        target.write_text(
            '"""Written by subenv sync: the realms of this project."""\n\n'
            "from typing import Literal\n\n"
            f"RealmName = {body}\n",
            encoding="utf-8",
        )

    def write_typing(self, entries: list[dict]) -> None:
        """Link each realm's own-named packages into typing/, where type checkers find them.

        Only plain names: one copy of each exists in the process, so the checker sees what runs.
        A realm's private copy of a package main also has stays hidden; main code gets main's.
        """
        if self.typing_dir.exists():
            _remove_tree(self.typing_dir)
        self.typing_dir.mkdir(parents=True)
        for entry in entries:
            site = self.base / entry["site"]
            for prefix in entry.get("plain", ()):
                *parents, leaf = prefix.split(".")
                src_dir, dest_dir = site.joinpath(*parents), self.typing_dir.joinpath(*parents)
                if not src_dir.is_dir():
                    continue
                for src in sorted(src_dir.iterdir()):
                    if src.name in (leaf, f"{leaf}-stubs") or (src.is_file() and src.name.split(".", 1)[0] == leaf):
                        dest_dir.mkdir(parents=True, exist_ok=True)
                        _link(src, dest_dir / src.name)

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


def _link(src: Path, dest: Path) -> None:
    """A symbolic link; on Windows without the privilege, a junction or a hard link, else a copy."""
    if dest.exists() or dest.is_symlink():
        return
    try:
        os.symlink(src, dest, target_is_directory=src.is_dir())
        return
    except OSError:
        pass
    if src.is_dir():
        try:
            import _winapi

            _winapi.CreateJunction(str(src), str(dest))
        except (ImportError, OSError):
            shutil.copytree(src, dest)
        return
    try:
        os.link(src, dest)
    except OSError:
        shutil.copy2(src, dest)


def _remove_tree(path: Path) -> None:
    """Remove ``path`` without following links or junctions into the realms they point at."""
    for entry in path.iterdir():
        if _is_link(entry):
            try:
                entry.unlink()
            except OSError:  # a directory link on Windows
                os.rmdir(entry)
        elif entry.is_dir():
            _remove_tree(entry)
        else:
            entry.unlink()
    path.rmdir()


def _is_link(path: Path) -> bool:
    """A symbolic link, or on Windows any reparse point (a junction)."""
    if path.is_symlink():
        return True
    attributes = getattr(os.lstat(path), "st_file_attributes", 0)
    return bool(attributes & 0x400)  # FILE_ATTRIBUTE_REPARSE_POINT
