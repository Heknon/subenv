"""Checks that need no subprocess."""

from __future__ import annotations

from . import Finding, register_check
from ..names import normalize

IN_PROCESS = ("in-process",)

# Packages whose clash with a second copy has a known mechanism no renaming avoids.
# Projects add their own with [tool.subenv] singletons = [...].
PROCESS_WIDE: dict[str, str] = {
    "gevent": "it patches the standard library (socket, threading), which both copies share",
    "eventlet": "it patches the standard library (socket, threading), which both copies share",
}


class SingletonCheck:
    """Packages that must exist once per process: built-in ones and [tool.subenv] singletons."""

    name = "singleton"
    stage = "plan"

    def run(self, ctx) -> list[Finding]:
        declared = {normalize(n) for n in ctx.project.tool.get("singletons", [])}
        out = []
        for name in sorted(ctx.plan.qualified):  # a package only main lacks exists once: no clash
            if name in declared:
                out.append(Finding(self.name, "blocker",
                                   f"{name} is listed in [tool.subenv] singletons, and main and the realm would each load it",
                                   IN_PROCESS))
            elif name in PROCESS_WIDE:
                out.append(Finding(self.name, "blocker", f"main and the realm each load {name}: {PROCESS_WIDE[name]}", IN_PROCESS))
        return out


class MainUsesPrivateCheck:
    """The project imports a package directly that the realm holds its own version of."""

    name = "both-versions"
    stage = "plan"

    def run(self, ctx) -> list[Finding]:
        both = sorted(set(ctx.plan.private) & ctx.main_direct)
        if not both:
            return []
        return [Finding(
            self.name, "warning",
            f"{', '.join(both)}: the project and the realm each use their own version; "
            "objects of one are not instances of the other's classes (exceptions included)",
        )]


class NativeCodeCheck:
    name = "native-code"
    stage = "installed"

    def run(self, ctx) -> list[Finding]:
        native = [n for n in sorted(ctx.plan.qualified) if ctx.plan.staged[n].extensions]
        if not native:
            return [Finding(self.name, "info", "no renamed package has compiled code: imports are scoped by construction")]
        return [Finding(self.name, "info", f"renamed packages with compiled code: {', '.join(native)}; the smoke test decides")]


class PthCheck:
    name = "pth-files"
    stage = "installed"

    def run(self, ctx) -> list[Finding]:
        out = []
        for n in ctx.plan.private:
            for pth in ctx.plan.staged[n].pth_files:
                out.append(Finding(self.name, "warning", f"{n} ships {pth}, which does not run inside a realm"))
        return out


for _check in (SingletonCheck(), MainUsesPrivateCheck(), NativeCodeCheck(), PthCheck()):
    register_check(_check)
