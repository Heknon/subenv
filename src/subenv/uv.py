"""Runs the real ``uv`` binary. subenv never resolves or downloads anything itself."""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .errors import SubenvError


@dataclass
class UvResult:
    returncode: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    def reason(self) -> str:
        lines = [ln.strip() for ln in self.stderr.splitlines() if ln.strip() and not ln.startswith("warning:")]
        return " ".join(lines[-3:]) if lines else f"exit status {self.returncode}"


class Uv:
    def __init__(self, binary: str | None = None, verbose: bool = False):
        found = binary or os.environ.get("SUBENV_UV") or shutil.which("uv")
        if not found:
            raise SubenvError("uv is not on PATH; install it (https://docs.astral.sh/uv/) or set SUBENV_UV")
        self.binary = found
        self.verbose = verbose

    def run(self, args: list[str], *, cwd: Path, env: dict[str, str] | None = None, capture: bool = True) -> UvResult:
        full_env = dict(os.environ)
        full_env.pop("VIRTUAL_ENV", None)
        full_env.update(env or {})
        if self.verbose:
            print(f"  $ uv {' '.join(args)}")
        proc = subprocess.run(
            [self.binary, *args], cwd=cwd, env=full_env, text=True,
            capture_output=capture,
        )
        return UvResult(proc.returncode, proc.stdout or "", proc.stderr or "")

    def check(self, args: list[str], *, cwd: Path, env: dict[str, str] | None = None, what: str) -> UvResult:
        result = self.run(args, cwd=cwd, env=env)
        if not result.ok:
            raise SubenvError(f"{what} failed: {result.reason()}")
        return result
