"""Run-time side of the ``subenv_realms.<realm>`` modules that ``subenv sync`` writes."""

from __future__ import annotations

import sys
from types import ModuleType

from ._registry import realm


def attribute(name: str, exports: dict[str, tuple[str, ...]], attr: str, namespace: dict) -> ModuleType:
    """The realm's copy of top-level package ``attr``, imported on first use and kept in ``namespace``."""
    prefixes = exports.get(attr)
    if prefixes is None:
        raise AttributeError(
            f"module 'subenv_realms.{name}' has no attribute {attr!r}; realm {name!r} holds "
            f"{', '.join(sorted(exports)) or 'no packages of its own'}"
        )
    r = realm(name)
    top = None
    for prefix in prefixes:
        module = r.import_module(prefix)
        depth = prefix.count(".")
        top = sys.modules[module.__name__.rsplit(".", depth)[0]] if depth else module
    namespace[attr] = top
    return top
