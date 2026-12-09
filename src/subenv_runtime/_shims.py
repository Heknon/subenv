"""Name-based lookups that bypass the ``import`` statement, made realm-aware.

Installed the first time any realm module executes, so a process that never imports a
realm owner runs unpatched. Each shim attributes the call to the realm of the nearest caller
outside the import machinery (so ``importlib.resources.files("pkg")`` from a realm module
counts as that realm); a call made through a helper in the main environment counts as
main. ``SHIMS`` is the extension point for more lookups.
"""

from __future__ import annotations

ORIGINAL = "__subenv_original__"


def _caller_realm(registry, depth=3):
    return registry.caller(depth)


def _patch(owner, attr, make):
    current = getattr(owner, attr)
    if getattr(current, ORIGINAL, None) is not None:
        return
    replacement = make(current)
    setattr(replacement, ORIGINAL, current)
    replacement.__wrapped__ = current
    setattr(owner, attr, replacement)


def _qualify_request(realm, name, package):
    """(name, package) as the realm sees them; a relative name keeps its dots, its anchor moves.

    pydantic asks for ``import_module(".", package="pydantic_core")``.
    """
    if not name.startswith("."):
        return realm.qualify(name) or name, package
    if package:
        return name, realm.qualify(package) or package
    return name, package


def import_module_shim(registry):
    import importlib

    def make(original):
        def import_module(name, package=None):
            realm = _caller_realm(registry)
            if realm is not None:
                name, package = _qualify_request(realm, name, package)
            return original(name, package)

        return import_module

    _patch(importlib, "import_module", make)


def find_spec_shim(registry):
    import importlib.util

    def make(original):
        def find_spec(name, package=None):
            realm = _caller_realm(registry)
            if realm is not None:
                name, package = _qualify_request(realm, name, package)
            return original(name, package)

        return find_spec

    _patch(importlib.util, "find_spec", make)


def logging_shim(registry):
    import logging

    def make(original):
        def getLogger(name=None):
            if name and name.startswith("_subenv."):
                parts = name.split(".", 2)
                name = parts[2] if len(parts) == 3 else None
            return original(name)

        return getLogger

    _patch(logging, "getLogger", make)


SHIMS = [import_module_shim, find_spec_shim, logging_shim]


def install_all(registry):
    for shim in SHIMS:
        shim(registry)
