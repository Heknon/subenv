"""In-process tier: scoped imports and realm-qualified module names.

A realm's packages that the main environment does not have keep their plain names; the
ones main also has (in another version) are registered as ``_subenv.<key>.<name>``. Every
module loaded from a realm gets its own ``__builtins__`` dict whose ``__import__`` sends
those names to the realm's copies. Code in the main environment never runs this code path,
so it pays nothing.
"""

from __future__ import annotations

import builtins
import os
import sys
from importlib.machinery import ExtensionFileLoader, PathFinder

from ._names import qualify_module_objects
from ._registry import REALM_ATTR, PrefixIndex, Realm, register_tier, synthetic_package

_BUILTINS = builtins.__dict__


class RealmLoader:
    """Wraps the loader the path finder chose, so the module executes inside its realm."""

    def __init__(self, loader, realm):
        self._subenv_loader = loader
        self._subenv_realm = realm

    def create_module(self, spec):
        if isinstance(self._subenv_loader, ExtensionFileLoader):
            from . import _native

            hooks = _native.state(self._subenv_realm.registry)
            if hooks is not None:
                hooks.prepare_extension(spec.origin)
        create = getattr(self._subenv_loader, "create_module", None)
        return create(spec) if create is not None else None

    def exec_module(self, module):
        realm = self._subenv_realm
        realm.activate()
        d = module.__dict__
        d["__builtins__"] = realm.refresh_builtins()
        d[REALM_ATTR] = realm.name
        try:
            self._subenv_loader.exec_module(module)
        except BaseException:
            if realm.qualified:
                self._compiled_names(module, realm)  # a failed import must not leave aliases behind
            raise
        if realm.qualified:
            qualify_module_objects(module, realm, self._compiled_names(module, realm))

    def _compiled_names(self, module, realm):
        """Remove the names an extension gave itself; return {compiled name: real name}.

        Extensions carry the name they were compiled as, which can differ from where the
        file sits ("scipy.optimize._highs.cython.src._highs_wrapper" for
        scipy/optimize/_highs/_highs_wrapper.so). Single-phase ones keep it as ``__name__``,
        and Cython modules register under it in ``sys.modules`` when it is free, where main
        would import the realm's copy.
        """
        name = module.__spec__.name if module.__spec__ is not None else module.__name__
        d = module.__dict__
        renames = {}
        own = d.get("__name__")
        if isinstance(own, str) and own != name and realm.qualify(own) is not None:
            d["__name__"] = name
            renames[own] = name
        if isinstance(self._subenv_loader, ExtensionFileLoader):
            for key in [k for k, v in list(sys.modules.items()) if v is module and k != name]:
                if realm.qualify(key) is not None:
                    del sys.modules[key]
                    renames[key] = name
        return renames

    def __getattr__(self, name):
        # get_source, get_data, get_resource_reader, is_package, ... come from the real loader.
        return getattr(self._subenv_loader, name)

    def __repr__(self):
        return f"<RealmLoader {self._subenv_realm.name!r} {self._subenv_loader!r}>"


def _make_import(realm):
    index = realm.qualified_index
    prefix = realm.qualified_prefix
    modules = sys.modules
    # Top-level namespace packages split between the realm and main ("ns" when only
    # "ns.api" is qualified): ``import ns.shared`` must still bind the realm's view of "ns".
    split_tops = frozenset(a.partition(".")[0] for a in index.ancestors)

    def __import__(name, globals=None, locals=None, fromlist=(), level=0):
        imp = _BUILTINS["__import__"]
        if level == 0:
            if index.match(name) is not None:
                module = imp(prefix + name, globals, locals, fromlist, 0)
                if fromlist:
                    return module
                return modules[prefix + name.partition(".")[0]]
            if not fromlist:
                top = name.partition(".")[0]
                if top in split_tops:
                    imp(name, globals, locals, fromlist, 0)
                    imp(prefix + top, globals, locals, (), 0)
                    return modules[prefix + top]
        return imp(name, globals, locals, fromlist, level)

    __import__.__subenv_realm__ = realm.name
    return __import__


class InProcessRealm(Realm):
    def __init__(self, registry, entry, base_dir):
        super().__init__(registry, entry, base_dir)
        self.qualified_index = PrefixIndex(self.qualified)
        self.scoped_import = _make_import(self)
        self._builtins = None

    def activate(self):
        if self._builtins is None:
            self._builtins = {}
            self.registry.install_shims()

    def refresh_builtins(self):
        b = self._builtins
        if b is None:
            self.activate()
            b = self._builtins
        scoped = self.scoped_import
        for k, v in _BUILTINS.items():
            if b.get(k) is not v and k != "__import__":
                b[k] = v
        b["__import__"] = scoped
        return b

    def qualify(self, name):
        if self.qualified_index.match(name) is None:
            return None
        return self.qualified_prefix + name

    def _search_path(self, name, prefix, path):
        if name == prefix:
            return [os.path.join(self.site, *prefix.split(".")[:-1])]
        return path

    def _wrap(self, spec):
        if spec is not None and spec.loader is not None:
            spec.loader = RealmLoader(spec.loader, self)
        return spec

    def find_plain_spec(self, fullname, prefix, path, target):
        return self._wrap(PathFinder.find_spec(fullname, self._search_path(fullname, prefix, path), target))

    def find_renamed_spec(self, fullname, rest, path, target):
        prefix = self.qualified_index.match(rest)
        if prefix is None:
            return None
        if prefix == "":
            return self._namespace_parent(fullname, rest)
        return self._wrap(PathFinder.find_spec(fullname, self._search_path(rest, prefix, path), target))

    def _namespace_parent(self, fullname, rest):
        # The realm owns only some portions of namespace package ``rest``; attributes it
        # does not have come from the main environment's portions.
        location = os.path.join(self.site, *rest.split("."))

        def __getattr__(attr, _main=rest):
            import importlib

            try:
                return importlib.import_module(f"{_main}.{attr}")
            except ModuleNotFoundError:
                raise AttributeError(f"module {fullname!r} has no attribute {attr!r}") from None

        locations = [location] if os.path.isdir(location) else []
        return synthetic_package(fullname, locations, {REALM_ATTR: self.name}, __getattr__)


register_tier("in-process", InProcessRealm)
