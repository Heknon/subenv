"""Where subenv puts things inside the project's virtual environment.

    .venv/
      lib/python3.x/site-packages/_subenv.pth   only while at least one realm exists
      subenv/
        importmap.json                          read by the runtime at interpreter start
        state.json                              what the last sync decided, and why
        runtime/subenv_runtime/                 copy of the runtime package
        realms/<key>/venv/                      the realm's full closure, installed by uv
        realms/<key>/site/                      in-process tier: the private packages only
        typing/                                 links to the realms' packages, for type checkers
                                                and IDEs (the runtime's finder serves them first)
        runtime/subenv_realms/<realm>.py         generated: the realm's packages as attributes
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

    def write_realm_modules(self, entries: list[dict]) -> None:
        """Write ``subenv_realms.<realm>`` and the runtime's RealmName next to the runtime copy.

        Each module re-exports the realm's own packages for type checkers (``legacy.urllib3`` is
        the realm's urllib3, typed from its source through typing/) and imports them on first
        use at run time. RealmName becomes a Literal, so a misspelled realm() fails type checks.
        """
        names = sorted(e["name"] for e in entries)
        literal = f"Literal[{', '.join(json.dumps(n) for n in names)}]" if names else "str"
        (self.runtime_dir / "subenv_runtime" / "_realm_names.py").write_text(
            '"""Written by subenv sync: the realms of this project."""\n\n'
            f"from typing import Literal\n\nRealmName = {literal}\n",
            encoding="utf-8",
        )
        package = self.runtime_dir / "subenv_realms"
        if package.exists():
            shutil.rmtree(package)
        package.mkdir(parents=True)
        (package / "py.typed").write_text("", encoding="utf-8")
        (package / "__init__.py").write_text(
            '"""This project\'s realms, written by subenv sync: ``from subenv_realms import <realm>``."""\n\n'
            f"__all__ = {names!r}\n",
            encoding="utf-8",
        )
        for entry in entries:
            (package / f"{entry['name']}.py").write_text(_realm_module(entry), encoding="utf-8")

    def write_typing(self, entries: list[dict]) -> None:
        """Link the realms' packages into typing/, where type checkers find them.

        Own-named packages go in at their names: one copy of each exists in the process, so the
        checker sees what runs. Private copies of packages main also has go in under
        ``_subenv/<key>/``, the name ``subenv_realms.<realm>`` re-exports; main code importing
        the plain name is still checked against main's version, the one it gets.
        """
        if self.typing_dir.exists():
            _remove_tree(self.typing_dir)
        self.typing_dir.mkdir(parents=True)
        for entry in entries:
            site = self.base / entry["site"]
            places = [(p, self.typing_dir) for p in entry.get("plain", ())]
            places += [(p, self.typing_dir / "_subenv" / entry["key"]) for p in entry.get("qualified", ())]
            for prefix, root in places:
                *parents, leaf = prefix.split(".")
                src_dir, dest_dir = site.joinpath(*parents), root.joinpath(*parents)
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


def _realm_module(entry: dict) -> str:
    name, key = entry["name"], entry["key"]
    exports: dict[str, list[str]] = {}
    for prefix in (*entry.get("plain", ()), *entry.get("qualified", ())):
        exports.setdefault(prefix.split(".", 1)[0], []).append(prefix)
    reserved = {"get", "TYPE_CHECKING", "TypeVar", "overload", "annotations"}
    exports = {top: prefixes for top, prefixes in sorted(exports.items()) if top not in reserved}
    qualified = {p.split(".", 1)[0] for p in entry.get("qualified", ())}
    static = []
    for top, prefixes in exports.items():
        source = f"_subenv.{key}." if top in qualified else ""
        static += [f"    import {source}{p}" for p in prefixes if "." in p]
        static.append(f"    from _subenv.{key} import {top} as {top}" if source else f"    import {top} as {top}")
    table = {top: tuple(prefixes) for top, prefixes in exports.items()}
    return "\n".join([
        f'"""Realm {name!r}, written by subenv sync.',
        "",
        f"Its own packages are attributes, typed from this realm's copies: {name}.{next(iter(exports), 'pkg')}.",
        '"""',
        "",
        "from __future__ import annotations",
        "",
        "from typing import TYPE_CHECKING, TypeVar, overload",
        "",
        "if TYPE_CHECKING:",
        *(static or ["    pass"]),
        "",
        '_T = TypeVar("_T")',
        f"_EXPORTS = {table!r}",
        f"__all__ = {sorted({'get', *exports})!r}",
        "",
        "",
        "@overload",
        "def get(obj: type[_T]) -> type[_T]: ...",
        "@overload",
        "def get(obj: _T) -> _T: ...",
        "def get(obj):",
        f'    """This realm\'s copy of obj, a module, class or function from main or any realm."""',
        "    from subenv_runtime import realm",
        "",
        f"    return realm({name!r}).get(obj)",
        "",
        "",
        "if not TYPE_CHECKING:  # hidden from type checkers, so a misspelled attribute is an error",
        "    def __getattr__(attr):",
        "        from subenv_runtime._realm_module import attribute",
        "",
        f"        return attribute({name!r}, _EXPORTS, attr, globals())",
        "",
        "    def __dir__():",
        "        return sorted({*globals(), *_EXPORTS})",
        "",
    ])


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
