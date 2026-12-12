"""``subenv sync``: the main environment with uv, then every realm."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field

from . import __version__, checks, tiers
from .checks import Finding
from .errors import SubenvError
from .layout import Layout
from .lockfile import Lock
from .names import InstalledDist, requirement_name, scan_site
from .plan import RealmPlan, assign_names, check_collisions, make_plan
from .project import Interpreter, Project, probe
from .resolve import RealmResolver
from .sources import RealmSpec, collect
from .uv import Uv


@dataclass
class RealmContext:
    """Everything a tier or a check may look at for one realm."""

    spec: RealmSpec
    plan: RealmPlan
    project: Project
    layout: Layout
    interpreter: Interpreter
    main_installed: dict[str, InstalledDist]
    main_direct: set[str]
    tier: str | None = None
    entry: dict | None = None
    findings: list[Finding] = field(default_factory=list)
    reused: bool = False
    error: str | None = None


@dataclass
class SyncOptions:
    mode: str = "lock"  # lock | locked | frozen
    smoke: bool = True
    install: bool = True
    uv_args: tuple[str, ...] = ()
    force_checks: bool = False


@dataclass
class SyncResult:
    realms: list[RealmContext]
    removed_runtime: bool = False

    @property
    def failed(self) -> list[RealmContext]:
        return [r for r in self.realms if r.error]


def owners_in_main_dependencies(project: Project, specs: list[RealmSpec]) -> None:
    deps = project.dependency_names
    for spec in specs:
        for req in spec.requires:
            name = requirement_name(req)
            if name in deps:
                raise SubenvError(
                    f"{name} is in [project.dependencies] and in realm {spec.name!r}; "
                    f"remove it from [project.dependencies] ('uv remove {name}'), the realm installs it"
                )


def _uv_mode_flags(mode: str) -> list[str]:
    return {"lock": [], "locked": ["--locked"], "frozen": ["--frozen"]}[mode]


def sync_main(project: Project, uv: Uv, options: SyncOptions) -> None:
    if options.install:
        args = ["sync", *_uv_mode_flags(options.mode), *options.uv_args]
    elif options.mode == "frozen":
        return
    else:
        args = ["lock", "--check"] if options.mode == "locked" else ["lock"]
    result = uv.run(args, cwd=project.root, capture=False)
    if not result.ok:
        raise SubenvError(f"'uv {' '.join(args)}' failed for the main environment (see uv's output above)")


def fingerprint(ctx: RealmContext, lock_bytes: bytes) -> str:
    relevant = {n: d.version for n, d in ctx.main_installed.items() if n in ctx.plan.staged}
    data = {
        "subenv": __version__,
        "spec": [ctx.spec.name, list(ctx.spec.requires), ctx.spec.isolation],
        "lock": hashlib.sha256(lock_bytes).hexdigest(),
        "main": relevant,
        "python": list(ctx.interpreter.version),
        "staged": {n: d.version for n, d in ctx.plan.staged.items()},
        "settings": {k: v for k, v in ctx.project.tool.items() if k != "realms"},  # checks read them
    }
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def candidate_tiers(spec: RealmSpec) -> tuple[list, bool]:
    available = tiers.available()
    if spec.isolation == "auto":
        return available, False
    tier = tiers.get(spec.isolation)
    if tier is not None:
        return [tier], True
    if spec.isolation in tiers.PLANNED:
        raise SubenvError(
            f"realm {spec.name!r}: isolation {spec.isolation!r} ({tiers.PLANNED[spec.isolation]}) is not "
            f"available in subenv {__version__}; use \"auto\" or \"in-process\""
        )
    names = ", ".join(["auto", *(t.name for t in available)])
    raise SubenvError(f"realm {spec.name!r}: unknown isolation {spec.isolation!r}; use one of {names}")


def sync(project: Project, options: SyncOptions | None = None, uv: Uv | None = None) -> SyncResult:
    options = options or SyncOptions()
    uv = uv or Uv()
    specs = collect(project)
    owners_in_main_dependencies(project, specs)
    for spec in specs:
        candidate_tiers(spec)  # fail on a bad isolation value before any work

    sync_main(project, uv, options)
    if not options.install:
        resolver = RealmResolver(project, uv)
        main_lock = Lock.read(project.lock_path)
        for spec in specs:
            resolver.lock(spec, main_lock, options.mode)
        return SyncResult([])

    interpreter = probe(project.venv_python)
    layout = Layout(project.venv, interpreter)
    if not specs:
        existed = layout.pth_path.exists() or layout.base.exists()
        layout.remove_runtime()
        return SyncResult([], removed_runtime=existed)

    main_lock = Lock.read(project.lock_path)
    main_installed = scan_site(*interpreter.sites)
    main_direct = {n for root in main_lock.roots() for n, _ in root.dependencies}
    resolver = RealmResolver(project, uv)

    contexts: list[RealmContext] = []
    for spec in specs:
        lock = resolver.lock(spec, main_lock, options.mode)
        venv = layout.staging_venv(spec.key)
        resolver.stage(spec, venv, interpreter.executable)
        staged = scan_site(*probe(_venv_python(venv, interpreter)).sites)
        plan = make_plan(spec, lock, staged, main_installed)
        contexts.append(RealmContext(spec, plan, project, layout, interpreter, main_installed, main_direct))
    assign_names([c.plan for c in contexts], main_installed)
    check_collisions([c.plan for c in contexts], main_installed)

    layout.prune_realms({c.spec.key for c in contexts})
    state = layout.read_state()
    new_state: dict = {"version": state.get("version", 1), "subenv": __version__, "realms": {}}

    fingerprints = {}
    for ctx in contexts:
        lock_bytes = (resolver.realm_dir(ctx.spec) / "uv.lock").read_bytes()
        fp = fingerprints[ctx.spec.name] = fingerprint(ctx, lock_bytes)
        previous = state["realms"].get(ctx.spec.name)
        if (
            previous and previous.get("fingerprint") == fp and not options.force_checks
            and previous.get("entry") and (layout.base / previous["entry"]["site"]).is_dir()
        ):
            ctx.entry, ctx.tier, ctx.reused = previous["entry"], previous["tier"], True
            ctx.findings = [Finding.from_json(f) for f in previous.get("findings", [])]
            continue
        _install_first_viable(ctx, options)

    layout.install_runtime()
    for ctx in contexts:
        if not ctx.reused and ctx.entry is not None:
            _run_installed_checks(ctx, options, contexts, layout)

    entries = [c.entry for c in contexts if c.entry and not c.error]
    layout.write_map(entries)
    layout.write_typing(entries)
    layout.write_realm_modules(entries)
    for ctx in contexts:
        if ctx.error:
            continue
        new_state["realms"][ctx.spec.name] = {
            "fingerprint": fingerprints[ctx.spec.name],
            "tier": ctx.tier,
            "entry": ctx.entry,
            "findings": [f.to_json() for f in ctx.findings],
            "owners": ctx.plan.owners,
            "private": {n: ctx.plan.reasons[n] for n in ctx.plan.private},
            "qualified": sorted(ctx.plan.qualified),
            "shared": ctx.plan.shared,
            "versions": {n: d.version for n, d in ctx.plan.staged.items()},
        }
    layout.write_state(new_state)
    return SyncResult(contexts)


def _venv_python(venv, interpreter):
    return venv / ("Scripts/python.exe" if interpreter.platform == "win32" else "bin/python")


def _install_first_viable(ctx: RealmContext, options: SyncOptions, after: str | None = None) -> None:
    """Install with the cheapest tier no finding rules out; ``after`` skips tiers up to it."""
    candidates, forced = candidate_tiers(ctx.spec)
    if after is None:
        ctx.findings = checks.run_checks("plan", ctx)
    else:
        names = [t.name for t in candidates]
        candidates = candidates[names.index(after) + 1:] if after in names else []
    for tier in candidates:
        if checks.ruled_out(tier.name, ctx.findings) and not forced:
            continue
        ctx.tier = tier.name
        ctx.entry = tier.install(ctx)
        return
    ctx.tier = None
    ctx.error = _no_tier_message(ctx, [f for f in ctx.findings if f.rules_out])


def _run_installed_checks(ctx: RealmContext, options: SyncOptions, contexts, layout: Layout) -> None:
    candidates, forced = candidate_tiers(ctx.spec)
    while ctx.entry is not None:
        layout.write_map([c.entry for c in contexts if c.entry and not c.error])
        skip = set() if options.smoke else {"smoke"}
        found = checks.run_checks("installed", ctx, skip)
        ctx.findings = ctx.findings + found
        blocked = checks.ruled_out(ctx.tier, found)
        if not blocked or forced:
            return
        previous_tier = ctx.tier
        ctx.entry = None
        _install_first_viable(ctx, options, after=previous_tier)
        if ctx.error:
            return


def _no_tier_message(ctx: RealmContext, blockers: list[Finding]) -> str:
    reasons = "; ".join(f.message for f in blockers) or "no tier accepted it"
    planned = ", ".join(sorted(tiers.PLANNED))
    return (
        f"realm {ctx.spec.name!r} cannot run in-process: {reasons}. "
        f"Tiers that would isolate it ({planned}) are not available yet; set "
        f"isolation = \"in-process\" in [tool.subenv.realms.{ctx.spec.name}] to accept the risk"
    )
