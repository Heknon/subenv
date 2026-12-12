"""Native-code hazards that renaming cannot fix, found by reading the installed files."""

from __future__ import annotations

import ast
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


def _key(b: binary.Binary, name: str) -> str | None:
    """How the loader recognizes a library it has already loaded under ``name``.

    ELF by soname, Windows by the file name with case ignored. dyld matches a load command
    against the install names of loaded images, whole: ``@rpath/libz.1.dylib`` reuses any image
    with that id, while ``@loader_path/...`` is expanded to a path inside the caller's own
    package first, so it never names another package's copy (delocate's references).
    """
    if b.format == "macho":
        return None if name.startswith(("@loader_path/", "@executable_path/")) else name
    name = name.rsplit("/", 1)[-1]
    return name.lower() if b.format == "pe" else name


def _provided(dists) -> dict[str, tuple[str, Path]]:
    out = {}
    for dist in dists:
        for lib in _libraries(dist):
            b = binary.read(lib)
            if b is None or (b.format == "macho" and not b.name):
                continue
            key = _key(b, b.name or lib.name)
            if key is not None:
                out.setdefault(key, (dist.name, lib))
    return out


def _needed(dists) -> set[str]:
    out: set[str] = set()
    for dist in dists:
        for lib in _libraries(dist):
            b = binary.read(lib)
            if b is not None:
                out.update(k for k in (_key(b, n) for n in b.needed) if k is not None)
    return out


class SharedLibraryCheck:
    """Main and the realm ship different files under one shared-library name.

    The loader keeps one library per name in a process (Linux by soname, Windows by DLL file
    name, macOS by install name for references not relative to the caller), so whichever copy loads second gets the first one's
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


def _uses_rtld_global(dist) -> str | None:
    """The first of a distribution's Python files whose code (not a comment or a string) names RTLD_GLOBAL."""
    site = dist.dist_info.parent
    for rel in dist.files:
        if not rel.endswith(".py") or rel.startswith(".."):
            continue
        try:
            text = (site / rel).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if "RTLD_GLOBAL" not in text:
            continue
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            return rel
        for node in ast.walk(tree):
            if (isinstance(node, ast.Name) and node.id == "RTLD_GLOBAL") or (
                isinstance(node, ast.Attribute) and node.attr == "RTLD_GLOBAL"
            ):
                return rel
    return None


def _symbols(dist, attr: str) -> set[str]:
    out: set[str] = set()
    for lib in _libraries(dist):
        b = binary.read(lib)
        if b is not None:
            out |= getattr(b, attr)
    return {s for s in out if not _PYTHON_SYMBOL.match(s)}


# Python's own symbols are in the global scope before any library, so no library can take them.
_PYTHON_SYMBOL = re.compile(r"_?_?Py|_Py")


class GlobalSymbolsCheck:
    """One copy of a package loads its libraries with RTLD_GLOBAL and the other copy would bind to them.

    An RTLD_GLOBAL library joins the scope every later object's global lookups search before
    its own dependencies: on Linux all undefined symbols, on macOS only flat-namespace ones,
    on Windows none. Two copies collide when the global copy exports a symbol the other copy's
    native code imports that way.
    """

    name = "rtld-global"
    stage = "installed"

    def run(self, ctx) -> list[Finding]:
        out = []
        main_installed = getattr(ctx, "main_installed", {}) or {}
        for name in sorted(ctx.plan.qualified):
            sides = {"the realm's": ctx.plan.staged.get(name), "main's": main_installed.get(name)}
            for side, other in (("the realm's", "main's"), ("main's", "the realm's")):
                dist, other_dist = sides[side], sides[other]
                if dist is None or other_dist is None:
                    continue
                rel = _uses_rtld_global(dist)
                if rel is None:
                    continue
                shared = _symbols(dist, "exported") & _symbols(other_dist, "global_imports")
                if not shared:
                    continue
                sample = ", ".join(sorted(shared)[:3]) + (", ..." if len(shared) > 3 else "")
                out.append(Finding(
                    self.name, "blocker",
                    f"{side} {name} loads native code with RTLD_GLOBAL ({rel}) and {other} copy imports "
                    f"{len(shared)} of its symbols through the global scope ({sample}); {other} copy "
                    "would run the other version's code",
                    IN_PROCESS,
                ))
                break
        return out


# A C API function reached from Python through ctypes (ctypes.pythonapi.PyImport_ImportModule,
# getattr(pythonapi, "PyCapsule_Import")): ctypes makes the call, so no import table sees it.
_CTYPES_ATTR = re.compile(r"\.\s*(_?Py[A-Z][A-Za-z0-9_]*)\b")
_CTYPES_GETATTR = re.compile(r"getattr\([^,()]+,\s*['\"](_?Py[A-Z][A-Za-z0-9_]*)['\"]")


def _ctypes_uses(dist) -> dict[str, set[str]]:
    """{C API symbol: {"file:line"}} that a distribution's Python code reaches through ctypes."""
    site = dist.dist_info.parent
    out: dict[str, set[str]] = {}
    for rel in dist.files:
        if not rel.endswith(".py") or rel.startswith(".."):
            continue
        try:
            text = (site / rel).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if "ctypes" not in text:
            continue
        for number, line in enumerate(text.splitlines(), 1):
            code = line.split("#", 1)[0]
            for match in (*_CTYPES_ATTR.finditer(code), *_CTYPES_GETATTR.finditer(code)):
                out.setdefault(match.group(1), set()).add(f"{rel}:{number}")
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
        out = self._through_ctypes(ctx)
        if not uses:
            return out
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
        if not any(f.level in ("blocker", "warning") for f in out):
            out.append(Finding(
                self.name, "info",
                f"{len(uses)} C API symbols used by {files} realm extension(s): "
                f"{len(hooked)} hooked, the rest isolated or shared",
            ))
        return out

    def _through_ctypes(self, ctx) -> list[Finding]:
        out = []
        for name in sorted(ctx.plan.private):
            for sym, where in sorted(_ctypes_uses(ctx.plan.staged[name]).items()):
                v = capi.classify(sym)
                places = ", ".join(sorted(where)[:2]) + (f" and {len(where) - 2} more" if len(where) > 2 else "")
                if v.kind == capi.HOOKED:
                    out.append(Finding(self.name, "blocker",
                                       f"{name} calls {sym} through ctypes ({places}): ctypes makes the call, so it "
                                       "resolves through main, out of the C import hooks' reach", IN_PROCESS))
                elif v.kind == capi.BLOCK:
                    out.append(Finding(self.name, "blocker", f"{name} calls {sym} through ctypes ({places}): {v.reason}",
                                       IN_PROCESS))
                elif v.kind == capi.WARN:
                    out.append(Finding(self.name, "warning", f"{name} calls {sym} through ctypes ({places}): {v.reason}"))
        return out


register_check(SharedLibraryCheck())
register_check(GlobalSymbolsCheck())
register_check(CApiCheck())
