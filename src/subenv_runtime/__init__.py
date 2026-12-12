"""subenv's runtime, loaded into the project's interpreter by ``_subenv.pth``.

It uses only the standard library and never imports the ``subenv`` command-line package.

Public API::

    import subenv_runtime
    subenv_runtime.realm("legacy-sdk").import_module("urllib3")  # the realm's copy
    subenv_runtime.realm("legacy-sdk").get(HTTPError)             # the realm's copy of main's HTTPError
    subenv_runtime.everywhere(HTTPError)                          # every copy, for except and isinstance
    subenv_runtime.current_realm()                                # realm of the caller, or None
    subenv_runtime.process_events()   # process-wide calls realms made (SUBENV_GUARD=log|warn|deny)
"""

from __future__ import annotations

from ._registry import (
    Realm,
    RealmError,
    current_realm,
    everywhere,
    realm,
    realms,
    refresh_builtins,
)

from ._guard import events as process_events

__all__ = ["Realm", "RealmError", "current_realm", "everywhere", "process_events", "realm", "realms", "refresh_builtins"]
