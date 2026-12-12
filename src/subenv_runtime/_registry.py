"""Import map, realm registry and the meta path finder shared by every isolation tier.

The finder is tier-agnostic: it decides *which realm* owns an import name and hands the
lookup to that realm's tier runtime. A tier is a :class:`Realm` subclass registered with
:func:`register_tier`; adding an isolation strategy means adding a subclass, nothing here.
"""

from __future__ import annotations

import json
import os
import re
import sys
from importlib.machinery import ModuleSpec, PathFinder
from types import ModuleType
from typing import TYPE_CHECKING, TypeVar, overload

if TYPE_CHECKING:
    from ._realm_names import RealmName

T = TypeVar("T")

MAP_VERSION = 1
QUALIFIED_ROOT = "_subenv"
REALM_ATTR = "__subenv_realm__"


class RealmError(ImportError):
    """A realm cannot serve an import; the message says why and what to do."""


def normalize_dist(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


class PrefixIndex:
    """Dotted import prefixes, with their strict ancestors (namespace parents)."""

    __slots__ = ("prefixes", "ancestors", "tops")

    def __init__(self, prefixes):
        self.prefixes = frozenset(prefixes)
        ancestors = set()
        for prefix in self.prefixes:
            parts = prefix.split(".")
            for i in range(1, len(parts)):
                ancestors.add(".".join(parts[:i]))
        self.ancestors = frozenset(ancestors - self.prefixes)
        self.tops = frozenset(p.partition(".")[0] for p in self.prefixes)

    def match(self, name):
        """Return the prefix ``name`` is or descends from, ``""`` for a strict ancestor, else None."""
        top, dot, _ = name.partition(".")
        if top not in self.tops:
            return None
        if top in self.prefixes:
            return top
        i = name.find(".", len(top) + 1) if dot else -1
        while i != -1:
            candidate = name[:i]
            if candidate in self.prefixes:
                return candidate
            i = name.find(".", i + 1)
        if name in self.prefixes:
            return name
        if name in self.ancestors:
            return ""
        return None


class SyntheticLoader:
    """Creates package modules that exist only to hold realm-qualified children."""

    def __init__(self, attrs=None, fallback=None):
        self._attrs = attrs or {}
        self._fallback = fallback

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        module.__dict__.update(self._attrs)
        if self._fallback is not None:
            module.__getattr__ = self._fallback

    def is_package(self, fullname):
        return True


def synthetic_package(name, locations=(), attrs=None, fallback=None):
    spec = ModuleSpec(name, SyntheticLoader(attrs, fallback), is_package=True)
    spec.submodule_search_locations = list(locations)
    return spec


class Realm:
    """One realm as described by the import map. Tier runtimes subclass this."""

    tier = None

    def __init__(self, registry, entry, base_dir):
        self.registry = registry
        self.name = entry["name"]
        self.key = entry["key"]
        self.site = os.path.normpath(os.path.join(base_dir, entry["site"]))
        self.plain = tuple(entry.get("plain", ()))
        self.qualified = tuple(entry.get("qualified", ()))
        self.plain_dists = frozenset(normalize_dist(d) for d in entry.get("plain_dists", ()))
        self.qualified_dists = frozenset(normalize_dist(d) for d in entry.get("qualified_dists", ()))
        self.qualified_prefix = f"{QUALIFIED_ROOT}.{self.key}."

    def __repr__(self):
        return f"<subenv realm {self.name!r} tier={self.tier!r}>"

    # Lookups the finder delegates. Tiers override what they support.
    def find_plain_spec(self, fullname, prefix, path, target):
        raise RealmError(
            f"subenv realm {self.name!r} cannot serve {fullname!r} with tier {self.tier!r}; "
            "run 'subenv sync' to reinstall the runtime"
        )

    def find_renamed_spec(self, fullname, rest, path, target):
        return None

    def qualify(self, name):
        """The name ``name`` resolves to when imported from inside this realm, or None if unchanged."""
        return None

    def import_module(self, name: str) -> ModuleType:
        """Import ``name`` as code in this realm sees it."""
        import importlib

        return _original_import_module(importlib)(self.qualify(name) or name)

    @overload
    def get(self, obj: type[T]) -> type[T]: ...
    @overload
    def get(self, obj: T) -> T: ...

    def get(self, obj):
        """This realm's copy of ``obj``: a module, or a class or function its module defines.

        ``obj`` may come from main or from any realm. If this realm shares the package with
        main, the result is main's object. Raises RealmError if this realm's version lacks it.
        """
        module, qualname = _origin(obj)
        try:
            found = self.import_module(module)
        except ImportError as exc:
            raise RealmError(f"subenv realm {self.name!r} cannot import {module}: {exc}") from None
        for part in qualname.split(".") if qualname else ():
            try:
                found = getattr(found, part)
            except AttributeError:
                raise RealmError(
                    f"subenv realm {self.name!r} has no {module}.{qualname}; its version of {module.partition('.')[0]} "
                    "lacks it"
                ) from None
        return found

    def distribution_dirs(self, for_caller):
        """(directory, allowed normalized distribution names) visible to importlib.metadata."""
        allowed = self.plain_dists | self.qualified_dists if for_caller else self.plain_dists
        return [(self.site, allowed)] if allowed else []

    def activate(self):
        """Called before the first module of this realm executes."""


class UnavailableRealm(Realm):
    """A realm whose tier this runtime does not implement: imports of its names fail with a clear error."""

    def find_plain_spec(self, fullname, prefix, path, target):
        raise RealmError(
            f"subenv realm {self.name!r} needs isolation tier {self.tier!r}, which this runtime "
            "does not provide; upgrade subenv and run 'subenv sync'"
        )


_TIERS: dict[str, type[Realm]] = {}


def register_tier(name: str, realm_class: type[Realm]) -> None:
    realm_class.tier = name
    _TIERS[name] = realm_class


def _load_builtin_tiers():
    from . import _inprocess  # noqa: F401  registers "in-process"


def _original_import_module(importlib):
    return getattr(importlib.import_module, "__subenv_original__", importlib.import_module)


class Registry:
    def __init__(self, data, base_dir):
        if data.get("version") != MAP_VERSION:
            raise RealmError(
                f"subenv import map version {data.get('version')!r} is not {MAP_VERSION}; run 'subenv sync'"
            )
        _load_builtin_tiers()
        self.base_dir = base_dir
        self.by_name: dict[str, Realm] = {}
        self.by_key: dict[str, Realm] = {}
        plain_realm: dict[str, Realm] = {}
        for entry in data.get("realms", ()):
            cls = _TIERS.get(entry.get("tier"))
            if cls is None:
                r = UnavailableRealm(self, entry, base_dir)
                r.tier = entry.get("tier")
            else:
                r = cls(self, entry, base_dir)
            self.by_name[r.name] = r
            self.by_key[r.key] = r
            for prefix in r.plain:
                plain_realm[prefix] = r
        self.plain_realm = plain_realm
        self.plain = PrefixIndex(plain_realm)
        self.shims_installed = False

    # --- finder entry points -------------------------------------------------
    def find_plain_spec(self, fullname, path, target):
        prefix = self.plain.match(fullname)
        if prefix is None:
            return None
        if prefix:
            return self.plain_realm[prefix].find_plain_spec(fullname, prefix, path, target)
        return self._plain_ancestor_spec(fullname, path, target)

    def _plain_ancestor_spec(self, fullname, path, target):
        # A namespace parent of a plain realm portion, e.g. "google" for "google.cloud.foo".
        # If the main environment provides it, let the normal machinery load it.
        if PathFinder.find_spec(fullname, path, target) is not None:
            return None
        parts = fullname.split(".")
        locations = []
        for prefix, r in self.plain_realm.items():
            if prefix.startswith(fullname + "."):
                d = os.path.join(r.site, *parts)
                if d not in locations and os.path.isdir(d):
                    locations.append(d)
        return synthetic_package(fullname, locations)

    def find_qualified_spec(self, fullname, path, target):
        parts = fullname.split(".", 2)
        if len(parts) == 1:
            return synthetic_package(fullname)
        r = self.by_key.get(parts[1])
        if r is None:
            return None
        if len(parts) == 2:
            return synthetic_package(fullname, attrs={REALM_ATTR: r.name})
        return r.find_renamed_spec(fullname, parts[2], path, target)

    # --- caller attribution ----------------------------------------------------
    def realm_of_globals(self, g):
        name = g.get(REALM_ATTR)
        return self.by_name.get(name) if name else None

    # Frames that look modules up on someone else's behalf: the caller is further out.
    _PASS_THROUGH = ("importlib", "subenv_runtime", "_frozen_importlib", "functools", "contextlib", "email.")

    def caller(self, depth=2, limit=40):
        """Realm of the first frame outside the import machinery, or None for main."""
        f = sys._getframe(depth)
        while f is not None and limit:
            g = f.f_globals
            r = self.realm_of_globals(g)
            if r is not None:
                return r
            if not g.get("__name__", "").startswith(self._PASS_THROUGH):
                return None
            f = f.f_back
            limit -= 1
        return None

    def install_shims(self):
        if self.shims_installed:
            return
        self.shims_installed = True
        from ._shims import install_all

        install_all(self)


class SubenvFinder:
    """First entry of ``sys.meta_path``: claims realms' plain names and ``_subenv.*`` only."""

    def __init__(self, registry):
        self.registry = registry
        self._plain_tops = registry.plain.tops | registry.plain.ancestors

    def find_spec(self, fullname, path=None, target=None):
        top = fullname.partition(".")[0]
        if top == QUALIFIED_ROOT:
            return self.registry.find_qualified_spec(fullname, path, target)
        if top not in self._plain_tops:
            return None
        return self.registry.find_plain_spec(fullname, path, target)

    def find_distributions(self, context=None):
        from importlib.metadata import DistributionFinder, MetadataPathFinder

        if context is None:
            context = DistributionFinder.Context()
        if "path" in vars(context):
            return  # the caller asked about specific directories, not the environment
        caller = self.registry.caller()
        name = getattr(context, "name", None)
        for r in self.registry.by_name.values():
            for directory, allowed in r.distribution_dirs(r is caller):
                sub = DistributionFinder.Context(name=name, path=[directory])
                for dist in MetadataPathFinder.find_distributions(sub):
                    if normalize_dist(_dist_name(dist)) in allowed:
                        yield dist

    def invalidate_caches(self):
        pass


def _dist_name(dist):
    n = getattr(dist, "_normalized_name", None)
    return n if n else dist.metadata["Name"]


_registry: Registry | None = None


def install(map_path):
    """Load the import map and put the finder first on ``sys.meta_path``. Idempotent."""
    global _registry
    map_path = os.path.abspath(map_path)
    if _registry is not None:
        if _registry.map_path != map_path:
            raise RealmError(
                f"subenv runtime is already active with {_registry.map_path}, not {map_path}; "
                "look for a stray _subenv.pth in this interpreter's site-packages"
            )
        return _registry
    with open(map_path, encoding="utf-8") as f:
        data = json.load(f)
    reg = Registry(data, os.path.dirname(map_path))
    reg.map_path = map_path
    if reg.by_name:
        sys.meta_path.insert(0, SubenvFinder(reg))
        from . import _guard

        _guard.install(reg)
    _registry = reg
    return reg


def default_map_path():
    # <venv>/subenv/runtime/subenv_runtime/_registry.py -> <venv>/subenv/importmap.json
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(os.path.dirname(os.path.dirname(here)), "importmap.json")


def get_registry() -> Registry:
    if _registry is None:
        raise RealmError("subenv runtime is not active in this interpreter; was it started with -S?")
    return _registry


# --- public API ----------------------------------------------------------------
def realm(name: RealmName) -> Realm:
    """The realm called ``name``; type checkers accept only this project's realm names."""
    reg = get_registry()
    try:
        return reg.by_name[name]
    except KeyError:
        known = ", ".join(sorted(reg.by_name)) or "none"
        raise RealmError(f"no subenv realm named {name!r} (realms: {known})") from None


@overload
def everywhere(obj: type[T]) -> tuple[type[T], ...]: ...
@overload
def everywhere(obj: T) -> tuple[T, ...]: ...


def everywhere(obj):
    """Every copy of ``obj`` in this process: ``obj``, main's, then each realm's that has one.

    For ``except everywhere(SomeError):`` and ``isinstance(x, everywhere(SomeClass))``.
    """
    import importlib

    module, qualname = _origin(obj)
    copies = [obj]
    try:
        main = _original_import_module(importlib)(module)
        for part in qualname.split(".") if qualname else ():
            main = getattr(main, part)
        copies.append(main)
    except (ImportError, AttributeError):
        pass
    for r in get_registry().by_name.values():
        try:
            copies.append(r.get(obj))
        except RealmError:
            pass
    seen: set[int] = set()
    return tuple(c for c in copies if not (id(c) in seen or seen.add(id(c))))


def _unqualified(name: str) -> str:
    """``_subenv.<key>.urllib3.exceptions`` -> ``urllib3.exceptions``; other names unchanged."""
    if name.startswith(QUALIFIED_ROOT + "."):
        parts = name.split(".", 2)
        if len(parts) == 3:
            return parts[2]
    return name


def _origin(obj) -> tuple[str, str]:
    """(plain module name, qualified name inside it) of a module, class or function."""
    if isinstance(obj, ModuleType):
        return _unqualified(obj.__name__), ""
    module, qualname = getattr(obj, "__module__", None), getattr(obj, "__qualname__", None)
    if not isinstance(module, str) or not isinstance(qualname, str) or "<" in qualname:  # <lambda>, <locals>
        raise RealmError(
            f"{obj!r} has no importable name; pass a module, or a class or function defined at module level"
        )
    module = _unqualified(module)
    if _lookup(sys.modules.get(module), qualname) is not obj:
        # __module__ set by hand (numpy's "numpy" for numpy.core.multiarray functions): find the real home.
        for name, mod in list(sys.modules.items()):
            if _lookup(mod, qualname) is obj:
                return _unqualified(name), qualname
    return module, qualname


def _lookup(module, qualname):
    found = module
    for part in qualname.split("."):
        found = getattr(found, part, None)
        if found is None:
            return None
    return found


def realms() -> list[Realm]:
    return list(get_registry().by_name.values())


def current_realm(depth: int = 1) -> str | None:
    """Name of the realm the calling module belongs to, or None for the main environment."""
    return sys._getframe(depth).f_globals.get(REALM_ATTR)


def refresh_builtins() -> None:
    """Copy names added to ``builtins`` since realm modules were loaded into every realm."""
    for r in realms():
        refresh = getattr(r, "refresh_builtins", None)
        if refresh is not None:
            refresh()
