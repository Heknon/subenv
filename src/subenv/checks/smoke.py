"""Import the whole realm next to main's copies, in a throwaway interpreter, and look for leaks."""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path

from . import Finding, register_check

IN_PROCESS = ("in-process",)
TIMEOUT = 300
SHOWN = 3


def _summary(items: list[str]) -> str:
    more = f" and {len(items) - SHOWN} more" if len(items) > SHOWN else ""
    return "; ".join(items[:SHOWN]) + more


class SmokeCheck:
    name = "smoke"
    stage = "installed"

    def run(self, ctx) -> list[Finding]:
        main_prefixes = {p for d in ctx.main_installed.values() for p in d.prefixes}
        preload = sorted(p for p in ctx.plan.qualified_prefixes if p in main_prefixes)
        with tempfile.TemporaryDirectory() as tmp:
            req = Path(tmp) / "request.json"
            req.write_text(json.dumps({"realm": ctx.plan.spec.name, "preload": preload}))
            try:
                proc = subprocess.run(
                    [str(ctx.interpreter.executable), "-m", "subenv_runtime._smoke", str(req)],
                    capture_output=True, text=True, timeout=TIMEOUT, cwd=tmp,
                )
            except subprocess.TimeoutExpired:
                return [Finding(self.name, "warning", f"smoke test did not finish in {TIMEOUT}s; the realm is unverified")]
        report = None
        lines = proc.stdout.strip().splitlines()
        if proc.returncode == 0 and lines:
            try:
                report = json.loads(lines[-1])
            except json.JSONDecodeError:
                report = None
        if report is None:
            tail = (proc.stderr.strip().splitlines() or [f"exit status {proc.returncode}"])[-1]
            return [Finding(self.name, "blocker", f"importing the realm next to main crashed the interpreter: {tail}", IN_PROCESS)]

        out: list[Finding] = []
        leaks = [f"{x['module']}.{x['attribute']} is main's {x['refers_to']}" for x in report["leaks"]]
        if leaks:
            out.append(Finding(self.name, "blocker", f"realm code bound to main's copy of a renamed package: {_summary(leaks)}", IN_PROCESS))
        plain = [x["module"] + (f" (registered as {x['registered_as']})" if "registered_as" in x else "") for x in report["plain_loaded"]]
        if plain:
            out.append(Finding(self.name, "blocker", f"realm modules loaded under main's names: {_summary(plain)}", IN_PROCESS))
        aliases = [f"{x['module']} is main's {x['refers_to']}" for x in report.get("aliases", [])]
        if aliases:
            out.append(Finding(
                self.name, "warning",
                f"sys.modules aliases under realm packages point at main's copies (imports through them get main's version): {_summary(aliases)}",
            ))
        prefix = f"_subenv.{ctx.plan.spec.key}."
        roots = ctx.plan.owner_prefixes | {prefix + p for p in ctx.plan.qualified_prefixes}
        broken = [f"{x['module']}: {x['error']}" for x in report["errors"] if x["module"] in roots]
        if broken:
            out.append(Finding(self.name, "blocker", f"realm packages fail to import next to main: {_summary(broken)}", IN_PROCESS))
        errors = [f"{x['module']}: {x['error']}" for x in report["errors"] if x["module"] not in roots]
        if errors:
            out.append(Finding(self.name, "info", f"{len(errors)} realm module(s) did not import here (often platform-specific): {_summary(errors)}"))
        if not any(f.level != "info" for f in out):
            out.insert(0, Finding(self.name, "info", f"imported {report['imported']} realm modules next to main's copies, no leaks"))
        return out


register_check(SmokeCheck())
