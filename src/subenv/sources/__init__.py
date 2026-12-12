"""Ways a realm comes into existence.

A *source* turns project state into :class:`RealmSpec` objects. Today the only source is
``declared``: realms written under ``[tool.subenv.realms]``. Automatic isolation (bisecting
a failing ``uv lock``) is meant to be another source that writes declared realms.
"""

from __future__ import annotations

import keyword
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from ..errors import SubenvError

if TYPE_CHECKING:
    from ..project import Project

_REALM_NAME = re.compile(r"^[a-z_][a-z0-9_]*$")


@dataclass(frozen=True)
class RealmSpec:
    name: str
    requires: tuple[str, ...]
    isolation: str = "auto"
    source: str = "declared"

    @property
    def key(self) -> str:
        """The realm's module name: ``subenv_realms.<key>`` and ``_subenv.<key>.<name>``."""
        return self.name

    def validate(self) -> None:
        if not _REALM_NAME.match(self.name) or keyword.iskeyword(self.name):
            raise SubenvError(
                f"realm name {self.name!r} is not a lower-case Python identifier (it is imported as "
                f"subenv_realms.<name>); rename it to {suggest_realm_name(self.name)!r} in [tool.subenv.realms]"
            )
        if not self.requires:
            raise SubenvError(f"realm {self.name!r} has no requires; list the packages it should hold")


def suggest_realm_name(name: str) -> str:
    """``Legacy-SDK.v2`` -> ``legacy_sdk_v2``: the closest name ``validate`` accepts."""
    out = re.sub(r"[^a-z0-9_]", "_", name.lower()) or "realm"
    out = f"r_{out}" if out[0].isdigit() else out
    return f"{out}_" if keyword.iskeyword(out) else out


class RealmSource(Protocol):
    name: str

    def realms(self, project: Project) -> list[RealmSpec]: ...


_SOURCES: dict[str, RealmSource] = {}


def register_source(source: RealmSource) -> None:
    _SOURCES[source.name] = source


def collect(project: Project) -> list[RealmSpec]:
    from . import declared  # noqa: F401  registers "declared"

    specs: list[RealmSpec] = []
    seen: dict[str, RealmSpec] = {}
    for source in _SOURCES.values():
        for spec in source.realms(project):
            spec.validate()
            other = seen.get(spec.key)
            if other is not None:
                raise SubenvError(f"realms {other.name!r} and {spec.name!r} map to the same key {spec.key!r}; rename one")
            seen[spec.key] = spec
            specs.append(spec)
    return specs
