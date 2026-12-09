"""Native-code hazards that renaming cannot fix, found by reading the installed files."""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

from . import Finding, register_check
from ..elf import read_elf

IN_PROCESS = ("in-process",)


def _libraries(dist):
    site = dist.dist_info.parent
    for rel in dist.files:
        name = rel.rsplit("/", 1)[-1]
        if rel.startswith("..") or not (name.endswith(".so") or ".so." in name):
            continue
        yield site / rel


def _fingerprint(path: Path) -> tuple[int, str]:
    with path.open("rb") as f:
        head = f.read(1 << 16)
    return path.stat().st_size, hashlib.sha256(head).hexdigest()


def _provided(dists) -> dict[str, tuple[str, Path]]:
    out = {}
    for dist in dists:
        for lib in _libraries(dist):
            info = read_elf(lib)
            if info is not None:
                out.setdefault(info.soname or lib.name, (dist.name, lib))
    return out


def _needed(dists) -> set[str]:
    out: set[str] = set()
    for dist in dists:
        for lib in _libraries(dist):
            info = read_elf(lib)
            if info is not None:
                out.update(info.needed)
    return out


class SharedLibraryCheck:
    """Main and the realm ship different files under one shared-library name.

    The dynamic linker keeps one library per name in a process, so whichever copy loads
    second gets the first one's library: e.g. two torch versions with CUDA libraries from
    different nvidia-* wheels. Libraries that wheel repair renamed with a hash never clash.
    """

    name = "shared-library"
    stage = "installed"

    def run(self, ctx) -> list[Finding]:
        if not sys.platform.startswith("linux"):
            return []
        realm = [ctx.plan.staged[n] for n in ctx.plan.private]
        needed = _needed(realm)
        if not needed:
            return []
        realm_libs = _provided(realm)
        main_libs = _provided(ctx.main_installed.values())
        out = []
        for soname in sorted(needed & realm_libs.keys() & main_libs.keys()):
            (rdist, rpath), (mdist, mpath) = realm_libs[soname], main_libs[soname]
            if _fingerprint(rpath) != _fingerprint(mpath):
                out.append(Finding(
                    self.name, "blocker",
                    f"the realm's {rdist} and main's {mdist} ship different {soname}; the dynamic linker "
                    "loads one per process, so one side would run against the other's library",
                    IN_PROCESS,
                ))
        return out


class GlobalSymbolsCheck:
    """A renamed package loads native code with RTLD_GLOBAL: its symbols can bind the other copy's."""

    name = "rtld-global"
    stage = "installed"

    def run(self, ctx) -> list[Finding]:
        out = []
        for name in sorted(ctx.plan.qualified):
            dist = ctx.plan.staged[name]
            site = dist.dist_info.parent
            for rel in dist.files:
                if not rel.endswith(".py") or rel.startswith(".."):
                    continue
                try:
                    text = (site / rel).read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                if "RTLD_GLOBAL" in text:
                    out.append(Finding(
                        self.name, "blocker",
                        f"{name} loads native code with RTLD_GLOBAL ({rel}); main's copy and the realm's "
                        "would resolve each other's symbols",
                        IN_PROCESS,
                    ))
                    break
        return out


register_check(SharedLibraryCheck())
register_check(GlobalSymbolsCheck())
