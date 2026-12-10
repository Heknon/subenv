"""Checks that decide which isolation tiers a realm may use.

A check runs at one of two stages: ``plan`` (from names and versions only, before
anything is installed) or ``installed`` (against the installed realm, with the runtime
active). It returns findings; a finding that lists tiers in ``rules_out`` stops the realm
from using them. Register new checks with :func:`register_check`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol

if TYPE_CHECKING:
    from ..sync import RealmContext

Stage = Literal["plan", "installed"]
Level = Literal["info", "note", "warning", "blocker"]


@dataclass(frozen=True)
class Finding:
    check: str
    level: Level
    message: str
    rules_out: tuple[str, ...] = ()

    def to_json(self) -> dict:
        return {"check": self.check, "level": self.level, "message": self.message, "rules_out": list(self.rules_out)}

    @classmethod
    def from_json(cls, data: dict) -> Finding:
        return cls(data["check"], data["level"], data["message"], tuple(data.get("rules_out", ())))


class Check(Protocol):
    name: str
    stage: Stage

    def run(self, ctx: RealmContext) -> list[Finding]: ...


_CHECKS: list[Check] = []


def register_check(check: Check) -> None:
    _CHECKS[:] = [c for c in _CHECKS if c.name != check.name] + [check]


def checks(stage: Stage) -> list[Check]:
    from . import builtin, native, process, smoke  # noqa: F401  register the built-in checks

    return [c for c in _CHECKS if c.stage == stage]


def run_checks(stage: Stage, ctx: RealmContext, skip: set[str] = frozenset()) -> list[Finding]:
    out: list[Finding] = []
    for check in checks(stage):
        if check.name not in skip:
            out.extend(check.run(ctx))
    return out


def ruled_out(tier: str, findings: list[Finding]) -> list[Finding]:
    return [f for f in findings if tier in f.rules_out]
