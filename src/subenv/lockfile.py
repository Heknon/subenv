"""Reading ``uv.lock``: package versions and the dependency graph."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .errors import SubenvError
from .names import normalize


@dataclass
class LockedPackage:
    name: str
    version: str | None
    source: dict
    dependencies: list[tuple[str, str | None]] = field(default_factory=list)  # (name, version or None)

    @property
    def is_registry(self) -> bool:
        return "registry" in self.source

    @property
    def is_local_root(self) -> bool:
        return any(k in self.source for k in ("virtual", "editable")) and self.source.get(
            "virtual", self.source.get("editable")
        ) == "."


@dataclass
class Lock:
    packages: list[LockedPackage]

    @classmethod
    def read(cls, path: Path) -> Lock:
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise SubenvError(f"{path} does not exist; run 'subenv sync' to create it") from None
        packages = []
        for raw in data.get("package", []):
            deps: list[tuple[str, str | None]] = []
            for d in raw.get("dependencies", []):
                deps.append((normalize(d["name"]), d.get("version")))
            for group in raw.get("optional-dependencies", {}).values():
                for d in group:
                    deps.append((normalize(d["name"]), d.get("version")))
            packages.append(LockedPackage(normalize(raw["name"]), raw.get("version"), raw.get("source", {}), deps))
        return cls(packages)

    def roots(self) -> list[LockedPackage]:
        return [p for p in self.packages if p.is_local_root]

    def pins(self) -> dict[str, str]:
        """Registry packages that have exactly one version in the lock."""
        versions: dict[str, set[str]] = {}
        for p in self.packages:
            if p.is_registry and p.version:
                versions.setdefault(p.name, set()).add(p.version)
        return {n: next(iter(v)) for n, v in versions.items() if len(v) == 1}

    def edges(self) -> dict[str, set[str]]:
        """Dependency edges by name. Forked versions are merged, which only widens closures."""
        out: dict[str, set[str]] = {}
        for p in self.packages:
            out.setdefault(p.name, set()).update(name for name, _ in p.dependencies)
        return out
