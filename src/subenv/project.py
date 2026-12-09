"""The uv project subenv works on: its files, its virtual environment, and that interpreter."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

from .errors import SubenvError
from .names import requirement_name

_PROBE = r"""
import json, os, platform, sys, sysconfig
from importlib.machinery import EXTENSION_SUFFIXES
paths = sysconfig.get_paths()
print(json.dumps({
    "version": list(sys.version_info[:3]),
    "purelib": paths["purelib"], "platlib": paths["platlib"],
    "ext_suffixes": EXTENSION_SUFFIXES,
    "platform": sys.platform,
}))
"""


@dataclass(frozen=True)
class Interpreter:
    executable: Path
    version: tuple[int, int, int]
    purelib: Path
    platlib: Path
    ext_suffixes: tuple[str, ...]
    platform: str

    @property
    def sites(self) -> list[Path]:
        return [self.purelib] if self.purelib == self.platlib else [self.purelib, self.platlib]


class Project:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.pyproject_path = self.root / "pyproject.toml"
        try:
            self.pyproject = tomllib.loads(self.pyproject_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise SubenvError(f"no pyproject.toml in {self.root}; run subenv inside a uv project") from None
        except tomllib.TOMLDecodeError as exc:
            raise SubenvError(f"{self.pyproject_path} is not valid TOML ({exc}); fix it and retry") from None

    @classmethod
    def discover(cls, start: Path | None = None) -> Project:
        here = (start or Path.cwd()).resolve()
        for d in (here, *here.parents):
            if (d / "pyproject.toml").is_file():
                return cls(d)
        raise SubenvError(f"no pyproject.toml in {here} or its parents; run subenv inside a uv project")

    def reload(self) -> Project:
        return Project(self.root)

    @property
    def tool(self) -> dict:
        return self.pyproject.get("tool", {}).get("subenv", {})

    @property
    def uv_settings(self) -> dict:
        return self.pyproject.get("tool", {}).get("uv", {})

    @property
    def requires_python(self) -> str | None:
        return self.pyproject.get("project", {}).get("requires-python")

    @property
    def dependency_names(self) -> set[str]:
        out = set()
        for req in self.pyproject.get("project", {}).get("dependencies", []):
            try:
                out.add(requirement_name(req))
            except ValueError:
                pass
        return out

    @property
    def lock_path(self) -> Path:
        return self.root / "uv.lock"

    @property
    def realms_dir(self) -> Path:
        """Committed realm projects (pyproject.toml and uv.lock per realm)."""
        return self.root / ".subenv" / "realms"

    @property
    def venv(self) -> Path:
        env = os.environ.get("UV_PROJECT_ENVIRONMENT")
        return (self.root / env).resolve() if env else self.root / ".venv"

    @property
    def venv_python(self) -> Path:
        if sys.platform == "win32":
            return self.venv / "Scripts" / "python.exe"
        return self.venv / "bin" / "python"

    @cached_property
    def interpreter(self) -> Interpreter:
        return probe(self.venv_python)


def probe(python: Path) -> Interpreter:
    if not python.exists():
        raise SubenvError(f"no interpreter at {python}; run 'subenv sync' to create the environment")
    # Not -S: some distributions (Debian) only recognise a venv once ``site`` has run.
    env = {**os.environ, "SUBENV_DISABLE": "1"}
    proc = subprocess.run([str(python), "-I", "-c", _PROBE], capture_output=True, text=True, env=env)
    if proc.returncode != 0:
        raise SubenvError(f"{python} failed to start ({proc.stderr.strip().splitlines()[-1:]}); recreate the venv with 'uv sync'")
    data = json.loads(proc.stdout)
    version = tuple(data["version"])
    if version < (3, 11):
        raise SubenvError(f"the environment runs Python {'.'.join(map(str, version))}; subenv needs 3.11 or newer")
    return Interpreter(
        executable=python,
        version=version,  # type: ignore[arg-type]
        purelib=Path(data["purelib"]),
        platlib=Path(data["platlib"]),
        ext_suffixes=tuple(data["ext_suffixes"]),
        platform=data["platform"],
    )
