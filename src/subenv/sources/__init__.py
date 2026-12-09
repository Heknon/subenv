"""Ways a realm comes into existence.

A *source* turns project state into :class:`RealmSpec` objects. Today the only source is
``declared``: realms written under ``[tool.subenv.realms]``. Automatic isolation (bisecting
a failing ``uv lock``) is meant to be another source that writes declared realms.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from ..errors import SubenvError

if TYPE_CHECKING:
    from ..project import Project

_REALM_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


@dataclass(frozen=True)
class RealmSpec:
    name: str
    requires: tuple[str, ...]
    isolation: str = "auto"
    source: str = "declared"

    @property
    def key(self) -> str:
        """Module-safe realm identifier, used in ``_subenv.<key>.<name>``."""
        key = re.sub(r"\W", "_", self.name.lower())
        return key if not key[0].isdigit() else f"r_{key}"

    def validate(self) -> None:
        if not _REALM_NAME.match(self.name):
            raise SubenvError(f"realm name {self.name!r} must be letters, digits, '.', '_' or '-'; rename it")
        if not self.requires:
            raise SubenvError(f"realm {self.name!r} has no requires; list the packages it should hold")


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
