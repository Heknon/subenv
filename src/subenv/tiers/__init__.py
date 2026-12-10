"""Isolation tiers, install side.

A tier turns a :class:`~subenv.plan.RealmPlan` into installed files plus one import-map
entry; the matching runtime class in ``subenv_runtime`` (registered under the same name)
serves it at import time. Tiers are tried cheapest first, skipping any a check rules out.

Adding a tier (a worker process, a subinterpreter) means: a class here with ``name``,
``cost`` and ``install``, a ``register_tier`` call, and a runtime ``Realm`` subclass.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from ..sync import RealmContext

# Tiers the design names but this version does not implement, for clearer errors.
PLANNED = {
    "process": "a worker process behind a proxy module",
    "subinterpreter": "a subinterpreter with its own sys.modules",
}


class Tier(Protocol):
    name: str
    cost: int  # lower is preferred

    def install(self, ctx: RealmContext) -> dict:
        """Install the realm for this tier and return its import-map entry."""
        ...


_TIERS: dict[str, Tier] = {}


def register_tier(tier: Tier) -> None:
    _TIERS[tier.name] = tier


def available() -> list[Tier]:
    from . import inprocess  # noqa: F401  registers "in-process"

    return sorted(_TIERS.values(), key=lambda t: t.cost)


def get(name: str) -> Tier | None:
    return {t.name: t for t in available()}.get(name)
