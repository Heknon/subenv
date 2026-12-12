"""Native-code hazards that renaming cannot fix, found by reading the installed files."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from . import Finding, register_check
from .. import capi
from .. import binary

IN_PROCESS = ("in-process",)


def _libraries(dist):
    site = dist.dist_info.parent
    for rel in dist.files:
        name = rel.rsplit("/", 1)[-1]
        if rel.startswith("..") or not binary.is_library_name(name):
            continue
        yield site / rel


# auditwheel (8 hex digits) and delvewheel (32) name a bundled library after the hash of the
# original file: one name, one upstream library, even after each wheel's copy was patched.
_HASHED = re.compile(r"-[0-9a-f]{8}(?:[0-9a-f]{24})?(?=\.(?:so|dylib|dll)\b)", re.IGNORECASE)


def _same_library(name: str, a: Path, b: Path) -> bool:
    return bool(_HASHED.search(name)) or _fingerprint(a) == _fingerprint(b)


def _fingerprint(path: Path) -> tuple[int, str]:
    with path.open("rb") as f:
        head = f.read(1 << 16)
    return path.stat().st_size, hashlib.sha256(head).hexdigest()


def _key(b: binary.Binary, name: str) -> str:
    """How the loader recognizes a library it has already loaded under ``name``.

    ELF by soname, Mach-O by the last part of the install name, Windows by the file name
    with case ignored.
    """
    name = name.rsplit("/", 1)[-1]
    return name.lower() if b.format == "pe" else name


def _provided(dists) -> dict[str, tuple[str, Path]]:
    out = {}
    for dist in dists:
        for lib in _libraries(dist):
            b = binary.read(lib)
            if b is not None:
                out.setdefault(_key(b, b.name or lib.name), (dist.name, lib))
    return out


def _needed(dists) -> set[str]:
    out: set[str] = set()
    for dist in dists:
        for lib in _libraries(dist):
            b = binary.read(lib)
            if b is not None:
                out.update(_key(b, n) for n in b.needed)
    return out


class SharedLibraryCheck:
    """Main and the realm ship different files under one shared-library name.

    The loader keeps one library per name in a process (Linux by soname, Windows by DLL file
    name, macOS by install name), so whichever copy loads second gets the first one's
    library: e.g. two torch versions with CUDA libraries from different nvidia-* wheels.
    Libraries that wheel repair (auditwheel, delvewheel) renamed with a hash never clash:
    different hashes are different names, and one hashed name is one original file.
    """

    name = "shared-library"
    stage = "installed"

    def run(self, ctx) -> list[Finding]:
        realm = [ctx.plan.staged[n] for n in ctx.plan.private]
        needed = _needed(realm)
        if not needed:
            return []
        realm_libs = _provided(realm)
        main_libs = _provided(ctx.main_installed.values())
        out = []
        for soname in sorted(needed & realm_libs.keys() & main_libs.keys()):
            (rdist, rpath), (mdist, mpath) = realm_libs[soname], main_libs[soname]
            if not _same_library(soname, rpath, mpath):
                out.append(Finding(
                    self.name, "blocker",
                    f"the realm's {rdist} and main's {mdist} ship different {soname}; the loader "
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


class CApiCheck:
    """Which CPython C API symbols realm extensions import, against the classification in capi.

    This is what makes the in-process tier fail closed: every way an extension can reach a
    process-wide registry by name is either hooked, judged harmless, reported, or refused,
    and a symbol subenv does not know is refused.
    """

    name = "c-api"
    stage = "installed"

    def run(self, ctx) -> list[Finding]:
        from subenv_runtime import _native

        hooks_off = _native.unavailable_reason()
        uses: dict[str, set[str]] = {}  # symbol -> "dist (file)"
        files = 0
        for name in sorted(ctx.plan.private):
            dist = ctx.plan.staged[name]
            site = dist.dist_info.parent
            for rel in dist.extensions:
                symbols = binary.imported_symbols(site / rel)
                if symbols is None:
                    continue
                files += 1
                for sym in symbols:
                    if capi.is_python_symbol(sym):
                        uses.setdefault(sym, set()).add(f"{name} ({rel.rsplit('/', 1)[-1]})")
        if not uses:
            return []
        out = []
        by_kind: dict[str, list[capi.Verdict]] = {}
        for sym in sorted(uses):
            v = capi.classify(sym)
            by_kind.setdefault(v.kind, []).append(v)

        def where(sym):
            users = sorted(uses[sym])
            return ", ".join(users[:2]) + (f" and {len(users) - 2} more" if len(users) > 2 else "")

        for v in by_kind.get(capi.BLOCK, []) + by_kind.get(capi.UNKNOWN, []):
            out.append(Finding(self.name, "blocker", f"{where(v.symbol)} uses {v.symbol}: {v.reason}", IN_PROCESS))
        hooked = by_kind.get(capi.HOOKED, [])
        if hooked and hooks_off:
            names = ", ".join(v.symbol for v in hooked)
            out.append(Finding(
                self.name, "blocker",
                f"realm extensions use {names}, which need the C import hooks; they are unavailable: {hooks_off}",
                IN_PROCESS,
            ))
        for v in by_kind.get(capi.WARN, []):
            out.append(Finding(self.name, "warning", f"{where(v.symbol)} uses {v.symbol}: {v.reason}"))
        if not out:
            out.append(Finding(
                self.name, "info",
                f"{len(uses)} C API symbols used by {files} realm extension(s): "
                f"{len(hooked)} hooked, the rest isolated or shared",
            ))
        return out


register_check(SharedLibraryCheck())
register_check(GlobalSymbolsCheck())
register_check(CApiCheck())
