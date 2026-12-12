"""Import the whole realm next to main's copies, in a throwaway interpreter, and look for leaks."""

from __future__ import annotations

import json
import os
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

    def _report(self, ctx, preload: list[str]) -> dict | Finding:
        with tempfile.TemporaryDirectory() as tmp:
            req = Path(tmp) / "request.json"
            req.write_text(json.dumps({"realm": ctx.plan.spec.name, "preload": preload}))
            try:
                proc = subprocess.run(
                    [str(ctx.interpreter.executable), "-m", "subenv_runtime._smoke", str(req)],
                    capture_output=True, text=True, timeout=TIMEOUT, cwd=tmp,
                    env={**os.environ, "SUBENV_GUARD": "log"},  # count process-wide calls, refuse none
                )
            except subprocess.TimeoutExpired:
                return Finding(self.name, "warning", f"smoke test did not finish in {TIMEOUT}s; the realm is unverified")
        lines = proc.stdout.strip().splitlines()
        if proc.returncode == 0 and lines:
            try:
                return json.loads(lines[-1])
            except json.JSONDecodeError:
                pass
        tail = (proc.stderr.strip().splitlines() or [f"exit status {proc.returncode}"])[-1]
        return Finding(self.name, "blocker", f"importing the realm next to main crashed the interpreter: {tail}", IN_PROCESS)

    def run(self, ctx) -> list[Finding]:
        main_prefixes = {p for d in ctx.main_installed.values() for p in d.prefixes}
        preload = sorted(p for p in ctx.plan.qualified_prefixes if p in main_prefixes)
        report = self._report(ctx, preload)
        if isinstance(report, Finding):
            return [report]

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
        broken = {x["module"]: x["error"] for x in report["errors"] if x["module"] in roots}
        alone: dict[str, str] = {}
        if broken and preload:  # a package that fails without main's copies too fails for its own reasons
            again = self._report(ctx, [])
            if isinstance(again, dict):
                alone = {x["module"]: x["error"] for x in again["errors"] if x["module"] in broken}
        elif broken:
            alone = dict(broken)
        caused = [f"{m}: {e}" for m, e in broken.items() if m not in alone]
        if caused:
            out.append(Finding(self.name, "blocker", f"realm packages fail to import next to main: {_summary(caused)}", IN_PROCESS))
        own = [f"{m}: {e}" for m, e in broken.items() if m in alone]
        if own:
            out.append(Finding(
                self.name, "warning",
                f"realm packages fail to import even without main's copies loaded (a missing dependency or an unsupported platform): {_summary(own)}",
            ))
        errors = [f"{x['module']}: {x['error']}" for x in report["errors"] if x["module"] not in roots]
        if errors:
            out.append(Finding(self.name, "info", f"{len(errors)} realm module(s) did not import here (often platform-specific): {_summary(errors)}"))
        out.extend(_process_findings(self.name, report, process_state_policy(ctx.project)))
        if not any(f.level not in ("info", "note") for f in out):
            out.insert(0, Finding(self.name, "info", f"imported {report['imported']} realm modules next to main's copies, no leaks"))
        return out


def process_state_policy(project) -> str:
    """[tool.subenv] process-state: "warn" (default) reports changes to process-wide state, "block" refuses them."""
    from ..errors import SubenvError

    value = project.tool.get("process-state", "warn")
    if value not in ("warn", "block"):
        raise SubenvError(f'[tool.subenv] process-state is {value!r}; use "warn" or "block"')
    return value


def _process_findings(check: str, report: dict, policy: str) -> list[Finding]:
    """Changes are the realm's effect on main, as if it were installed there; the policy decides.

    A change is what the before-and-after snapshot saw, or a call the guard saw to state the
    snapshot cannot read (the C library's and random's generators, malloc's tuning). Other
    calls that left no trace (set a variable, then restore it) are notes.
    """
    from ..process_state import BY_KEY, UNOBSERVED

    out = []
    for suffix, when, walk in (("", "importing the realm", False),
                               ("_walk", "importing the rest of its modules (tests, tools)", True)):
        changed: dict[str, list[str]] = {}
        for change in report.get("process_changes" + suffix, ()):
            changed.setdefault(change["category"], []).append(change["detail"])
        restored: dict[str, list[str]] = {}
        for call in report.get("process_calls" + suffix, ()):
            category = call["category"]
            if category in changed or category in UNOBSERVED:
                changed.setdefault(category, []).append(call["detail"])
            else:
                restored.setdefault(category, []).append(call["detail"])
        for category, details in changed.items():
            what = BY_KEY[category].what if category in BY_KEY else category
            verb = "replaces parts of" if category == "stdlib-patch" else "changes"
            if walk:
                out.append(Finding(check, "note", f"{when} {verb} {what}: {_summary(details)}"))
                continue
            message = f"{when} {verb} {what}, for main too: {_summary(details)}"
            if policy == "block":
                out.append(Finding(check, "blocker", message + " ([tool.subenv] process-state = \"block\")", IN_PROCESS))
            else:
                out.append(Finding(check, "warning", message))
        for category, details in restored.items():
            what = BY_KEY[category].what if category in BY_KEY else category
            out.append(Finding(check, "note", f"{when} {_summary(details)} and leaves {what} as it was"))
    return out


register_check(SmokeCheck())
