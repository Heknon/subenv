"""subenv's runtime, loaded into the project's interpreter by ``_subenv.pth``.

It uses only the standard library and never imports the ``subenv`` command-line package.

Public API::

    import subenv_runtime
    subenv_runtime.realm("legacy-sdk").import_module("urllib3")  # the realm's copy
    subenv_runtime.current_realm()                                # realm of the caller, or None
"""

from __future__ import annotations

from ._registry import (
    Realm,
    RealmError,
    current_realm,
    realm,
    realms,
    refresh_builtins,
)

__all__ = ["Realm", "RealmError", "current_realm", "realm", "realms", "refresh_builtins"]
