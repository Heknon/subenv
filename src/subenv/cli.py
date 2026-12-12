"""Command line: ``subenv sync | lock | add | remove | status | check``."""

from __future__ import annotations

import argparse
import re
import shutil
import sys
from pathlib import Path

from . import __version__
from .errors import SubenvError
from .layout import Layout
from .names import requirement_name
from .sources import RealmSpec, suggest_realm_name
from .project import Project, probe
from .sync import SyncOptions, SyncResult, sync
from .tomlw import _key, _value
from .uv import Uv

LEVEL_LABEL = {"info": "ok", "note": "note", "warning": "warning", "blocker": "blocked"}


def _print_realm(name: str, tier: str | None, owners, private: dict[str, str], shared, findings,
                 qualified=(), reused=False) -> None:
    suffix = " (unchanged)" if reused else ""
    print(f"realm {name}  tier: {tier or 'none'}{suffix}")
    print(f"  owners   {', '.join(owners) or '-'}")
    priv = [f"{n} ({why}{', renamed' if n in qualified else ''})" for n, why in private.items() if n not in owners]
    print(f"  private  {', '.join(priv) or '-'}")
    print(f"  shared   {', '.join(shared) or '-'}")
    for f in findings:
        print(f"  {LEVEL_LABEL.get(f['level'], f['level']):<8} {f['message']}")


def report(result: SyncResult) -> int:
    if result.removed_runtime:
        print("no realms declared: removed subenv's hook, the environment is plain uv")
    for ctx in result.realms:
        _print_realm(
            ctx.spec.name, ctx.tier, ctx.plan.owners,
            {n: ctx.plan.reasons[n] for n in ctx.plan.private}, ctx.plan.shared,
            [f.to_json() for f in ctx.findings], ctx.plan.qualified, ctx.reused,
        )
        if ctx.error:
            print(f"  error    {ctx.error}")
    ok = [c for c in result.realms if not c.error]
    if result.realms:
        print(f"main environment synced, {len(ok)} of {len(result.realms)} realm(s) installed")
    return 1 if result.failed else 0


def _options(args, **overrides) -> SyncOptions:
    mode = "locked" if getattr(args, "locked", False) else "frozen" if getattr(args, "frozen", False) else "lock"
    values = dict(mode=mode, smoke=not getattr(args, "no_smoke", False), uv_args=tuple(getattr(args, "uv_args", ()) or ()))
    values.update(overrides)
    return SyncOptions(**values)


def cmd_sync(args) -> int:
    project = Project.discover(args.project)
    return report(sync(project, _options(args), Uv(verbose=args.verbose)))


def cmd_lock(args) -> int:
    project = Project.discover(args.project)
    mode = "locked" if args.check else "lock"
    sync(project, SyncOptions(mode=mode, install=False), Uv(verbose=args.verbose))
    print("main and realm lockfiles are up to date" if args.check else "locked main and realms")
    return 0


def cmd_check(args) -> int:
    project = Project.discover(args.project)
    return report(sync(project, _options(args, force_checks=True, smoke=True), Uv(verbose=args.verbose)))


def _realm_header(name: str) -> str:
    return f"[tool.subenv.realms.{_key(name)}]"


def cmd_add(args) -> int:
    project = Project.discover(args.project)
    names = [requirement_name(r) for r in args.requirements]
    name = args.name or suggest_realm_name(names[0])
    RealmSpec(name=name, requires=tuple(args.requirements)).validate()
    if name in project.tool.get("realms", {}):
        raise SubenvError(f"realm {name!r} already exists; edit [tool.subenv.realms.{name}] in pyproject.toml")
    uv = Uv(verbose=args.verbose)
    in_deps = [n for n in names if n in project.dependency_names]
    if in_deps:
        uv.check(["remove", "--no-sync", *in_deps], cwd=project.root, what=f"removing {', '.join(in_deps)} from [project.dependencies]")
        print(f"moved {', '.join(in_deps)} out of [project.dependencies] into realm {name!r}")
    lines = ["", _realm_header(name), f"requires = {_value(list(args.requirements))}"]
    if args.isolation != "auto":
        lines.append(f"isolation = {_value(args.isolation)}")
    text = project.pyproject_path.read_text(encoding="utf-8")
    project.pyproject_path.write_text(text.rstrip("\n") + "\n" + "\n".join(lines) + "\n", encoding="utf-8")
    print(f"added realm {name!r} to {project.pyproject_path.name}")
    if args.no_sync:
        return 0
    return report(sync(project.reload(), _options(args), uv))


def cmd_remove(args) -> int:
    project = Project.discover(args.project)
    if args.name not in project.tool.get("realms", {}):
        raise SubenvError(f"no realm named {args.name!r} in pyproject.toml")
    lines = project.pyproject_path.read_text(encoding="utf-8").splitlines(keepends=True)
    header = re.compile(r"^\s*\[\s*tool\s*\.\s*subenv\s*\.\s*realms\s*\.\s*(\"[^\"]*\"|'[^']*'|[A-Za-z0-9_-]+)\s*\]")
    out, skipping = [], False
    for line in lines:
        m = header.match(line)
        if m:
            skipping = m.group(1).strip("\"'") == args.name
        elif line.lstrip().startswith("["):
            skipping = False
        if not skipping:
            out.append(line)
    text = "".join(out).rstrip("\n") + "\n"
    project.pyproject_path.write_text(text, encoding="utf-8")
    realm_dir = project.realms_dir / args.name
    if realm_dir.exists():
        shutil.rmtree(realm_dir)
    print(f"removed realm {args.name!r}; add its packages back with 'uv add' if the main environment needs them")
    if args.no_sync:
        return 0
    return report(sync(project.reload(), _options(args), Uv(verbose=args.verbose)))


def cmd_status(args) -> int:
    project = Project.discover(args.project)
    try:
        layout = Layout(project.venv, probe(project.venv_python))
    except SubenvError:
        print("no environment yet; run 'subenv sync'")
        return 0
    state = layout.read_state()
    declared = set(project.tool.get("realms", {}))
    if not state["realms"] and not declared:
        print("no realms: this is a plain uv environment")
        return 0
    for name, r in state["realms"].items():
        _print_realm(name, r["tier"], r["owners"], r["private"], r["shared"], r["findings"], r.get("qualified", ()))
    missing = sorted(declared - set(state["realms"]))
    if missing:
        print(f"not installed: {', '.join(missing)}; run 'subenv sync'")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="subenv", description="Per-package dependency realms for uv.")
    p.add_argument("--version", action="version", version=f"subenv {__version__}")
    p.add_argument("--project", type=Path, default=None, help="project directory (default: search upward from cwd)")
    p.add_argument("-v", "--verbose", action="store_true", help="print the uv commands subenv runs")
    sub = p.add_subparsers(dest="command", required=True)

    def lock_flags(sp):
        g = sp.add_mutually_exclusive_group()
        g.add_argument("--locked", action="store_true", help="fail if any lockfile would change")
        g.add_argument("--frozen", action="store_true", help="use the lockfiles as they are")

    s = sub.add_parser("sync", help="sync the main environment with uv, then install every realm")
    lock_flags(s)
    s.add_argument("--no-smoke", action="store_true", help="skip the import smoke test")
    s.add_argument("uv_args", nargs=argparse.REMAINDER, help="after '--': extra arguments for 'uv sync'")
    s.set_defaults(func=cmd_sync)

    s = sub.add_parser("lock", help="lock the main project and every realm without installing")
    s.add_argument("--check", action="store_true", help="fail if any lockfile is out of date")
    s.set_defaults(func=cmd_lock)

    s = sub.add_parser("add", help="put packages in a new realm (and out of [project.dependencies])")
    s.add_argument("requirements", nargs="+", help="requirements the realm holds, e.g. 'legacy-sdk>=3'")
    s.add_argument("--name", help="realm name, a lower-case identifier (default: the first requirement's name, e.g. legacy_sdk)")
    s.add_argument("--isolation", default="auto", help="auto (default) or in-process")
    s.add_argument("--no-sync", action="store_true", help="only edit pyproject.toml")
    s.set_defaults(func=cmd_add)

    s = sub.add_parser("remove", help="delete a realm from pyproject.toml")
    s.add_argument("name")
    s.add_argument("--no-sync", action="store_true", help="only edit pyproject.toml")
    s.set_defaults(func=cmd_remove)

    s = sub.add_parser("status", help="show realms, their tiers and why")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("check", help="re-run every isolation check, including the smoke test")
    s.set_defaults(func=cmd_check)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if getattr(args, "uv_args", None) and args.uv_args[0] == "--":
        args.uv_args = args.uv_args[1:]
    try:
        return args.func(args)
    except SubenvError as exc:
        print(f"subenv: error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
