"""Realms declared in ``[tool.subenv.realms.<name>]``."""

from __future__ import annotations

from . import RealmSpec, register_source
from ..errors import SubenvError

TOOL_KEYS = {"realms", "singletons", "process-state"}
REALM_KEYS = {"requires", "isolation"}


class DeclaredRealms:
    name = "declared"

    def realms(self, project) -> list[RealmSpec]:
        tool = project.tool
        unknown = set(tool) - TOOL_KEYS
        if unknown:
            raise SubenvError(f"unknown key(s) in [tool.subenv]: {', '.join(sorted(unknown))}; remove them")
        singletons = tool.get("singletons", [])
        if isinstance(singletons, str) or not all(isinstance(n, str) for n in singletons):
            raise SubenvError("[tool.subenv] singletons must be a list of package names")
        out = []
        for name, table in tool.get("realms", {}).items():
            if not isinstance(table, dict):
                raise SubenvError(f"[tool.subenv.realms.{name}] must be a table with 'requires'")
            bad = set(table) - REALM_KEYS
            if bad:
                raise SubenvError(f"unknown key(s) in [tool.subenv.realms.{name}]: {', '.join(sorted(bad))}; remove them")
            requires = table.get("requires", [])
            if isinstance(requires, str) or not all(isinstance(r, str) for r in requires):
                raise SubenvError(f"[tool.subenv.realms.{name}] requires must be a list of requirement strings")
            isolation = table.get("isolation", "auto")
            if not isinstance(isolation, str):
                raise SubenvError(f"[tool.subenv.realms.{name}] isolation must be a string")
            out.append(RealmSpec(name=name, requires=tuple(requires), isolation=isolation, source=self.name))
        return out


register_source(DeclaredRealms())
