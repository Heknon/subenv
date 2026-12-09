"""Which packages a realm keeps to itself and which it shares with the main environment."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

from .errors import SubenvError
from .lockfile import Lock
from .names import InstalledDist, overlaps
from .resolve import root_name
from .sources import RealmSpec


@dataclass
class RealmPlan:
    """What a realm holds.

    ``private`` packages are installed in the realm; ``shared`` ones come from main. Of the
    private ones, ``qualified`` are renamed to ``_subenv.<key>.<name>`` because main (or
    another realm) has a package by that import name; the rest keep their plain names,
    since only one copy exists in the process.
    """

    spec: RealmSpec
    lock: Lock
    staged: dict[str, InstalledDist]  # the realm's whole closure, as uv installed it
    owners: list[str]
    private: list[str]  # includes owners
    shared: list[str]
    reasons: dict[str, str] = field(default_factory=dict)
    qualified: set[str] = field(default_factory=set)

    @property
    def plain(self) -> list[str]:
        return [n for n in self.private if n not in self.qualified]

    @property
    def owner_prefixes(self) -> set[str]:
        return {p for n in self.owners for p in self.staged[n].prefixes}

    @property
    def plain_prefixes(self) -> set[str]:
        return {p for n in self.plain for p in self.staged[n].prefixes}

    @property
    def qualified_prefixes(self) -> set[str]:
        return {p for n in self.qualified for p in self.staged[n].prefixes}


def make_plan(spec: RealmSpec, lock: Lock, staged: dict[str, InstalledDist], main: dict[str, InstalledDist]) -> RealmPlan:
    """A package is private if its version differs from main's (or main lacks it), or if
    anything it depends on is private: a shared copy would be bound to main's version."""
    root = root_name(spec)
    edges = {n: {d for d in deps if d in staged} for n, deps in lock.edges().items() if n in staged}
    owners = sorted(n for n in lock.edges().get(root, ()) if n in staged)

    reasons: dict[str, str] = {}
    for name in sorted(staged):
        dist = staged[name]
        other = main.get(name)
        if other is None:
            reasons[name] = "not in main" if name not in owners else "owner"
        elif other.version != dist.version:
            reasons[name] = f"version differs (main {other.version}, realm {dist.version})"

    dependents: dict[str, set[str]] = {}
    for n, deps in edges.items():
        for d in deps:
            dependents.setdefault(d, set()).add(n)
    queue = deque(sorted(reasons))
    while queue:
        n = queue.popleft()
        for parent in sorted(dependents.get(n, ())):
            if parent not in reasons:
                reasons[parent] = f"depends on private {n}"
                queue.append(parent)

    for owner in owners:
        if owner in main:
            raise SubenvError(
                f"{owner} is installed in the main environment and owns realm {spec.name!r}; "
                f"remove it from [project.dependencies] (or the package that pulls it in) so only the realm has it"
            )
    private = sorted(reasons)
    shared = sorted(n for n in staged if n not in reasons)
    return RealmPlan(spec, lock, staged, owners, private, shared, reasons)


def assign_names(plans: list[RealmPlan], main: dict[str, InstalledDist]) -> None:
    """Rename a realm's package only when its import names are taken elsewhere: by main, or
    by another realm. Owners always keep their names; :func:`check_collisions` enforces it."""
    main_prefixes = {p for d in main.values() for p in d.prefixes}
    claims: dict[str, set[str]] = {}
    for plan in plans:
        for n in plan.private:
            for p in plan.staged[n].prefixes:
                claims.setdefault(p, set()).add(plan.spec.name)

    def taken(prefix: str, realm: str) -> bool:
        if any(overlaps(prefix, q) for q in main_prefixes):
            return True
        return any(overlaps(prefix, q) and others - {realm} for q, others in claims.items())

    for plan in plans:
        plan.qualified = {
            n for n in plan.private
            if n not in plan.owners and (n in main or any(taken(p, plan.spec.name) for p in plan.staged[n].prefixes))
        }


def check_collisions(plans: list[RealmPlan], main: dict[str, InstalledDist]) -> None:
    """Owner import names must be unique across main and every realm."""
    claimed: list[tuple[str, str]] = [(p, f"main package {d.name}") for d in main.values() for p in d.prefixes]
    for plan in plans:
        for other in plans:
            if other is not plan:
                claimed.extend((p, f"realm {other.spec.name!r}") for p in other.plain_prefixes)
        for owner in plan.owners:
            for prefix in plan.staged[owner].prefixes:
                for q in plan.qualified_prefixes:
                    if overlaps(prefix, q):
                        raise SubenvError(
                            f"realm {plan.spec.name!r}: owner {owner} provides {prefix!r}, which overlaps {q!r} "
                            "from another of its packages; isolate the package that provides it instead"
                        )
                for q, who in claimed:
                    if overlaps(prefix, q):
                        raise SubenvError(
                            f"realm {plan.spec.name!r}: owner {owner} provides import name {prefix!r}, "
                            f"which {who} also provides; only one can own that name"
                        )
        claimed = [c for c in claimed if c[1].startswith("main")]
