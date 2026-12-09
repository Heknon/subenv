"""Checks that need no subprocess."""

from __future__ import annotations

from . import Finding, register_check
from ..names import normalize

IN_PROCESS = ("in-process",)

# Packages whose native code keeps state that exists once per process, so two versions
# cannot share one. Extend with KNOWN_GLOBAL_STATE.update(...) or a contributed check.
KNOWN_GLOBAL_STATE: dict[str, str] = {
    "numpy": "numpy's C core refuses to load twice in one process",
    "protobuf": "protobuf keeps one global descriptor pool per process",
    "grpcio": "gRPC runs one core runtime per process",
    "torch": "PyTorch keeps a global operator registry and CUDA context",
    "tensorflow": "TensorFlow keeps a process-wide runtime",
    "tensorflow-cpu": "TensorFlow keeps a process-wide runtime",
    "jaxlib": "jaxlib keeps a process-wide XLA runtime",
    "cupy": "CuPy shares the process's CUDA context",
    "pyarrow": "pyarrow registers extension types and memory pools process-wide",
    "pyqt5": "Qt allows one application object per process",
    "pyqt6": "Qt allows one application object per process",
    "pyside2": "Qt allows one application object per process",
    "pyside6": "Qt allows one application object per process",
    "gevent": "gevent patches the standard library for the whole process",
    "greenlet": "greenlet switches C stacks process-wide",
}


class GlobalStateCheck:
    name = "global-state"
    stage = "plan"

    def run(self, ctx) -> list[Finding]:
        out = []
        for name in sorted(ctx.plan.qualified):  # a package only main lacks exists once: no clash
            reason = KNOWN_GLOBAL_STATE.get(normalize(name))
            if reason:
                out.append(Finding(self.name, "blocker", f"main and the realm each load {name}: {reason}", IN_PROCESS))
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


for _check in (GlobalStateCheck(), MainUsesPrivateCheck(), NativeCodeCheck(), PthCheck()):
    register_check(_check)
