"""C-level import hooks for realm extensions (Linux x86_64/aarch64, macOS, Windows).

Extension modules import through CPython's C API (``PyImport_ImportModule("numpy.core")``),
which never sees a realm's scoped ``__import__``. Before a realm extension initializes, this
module loads it without running its init, then points the import slots it uses for the
``PyImport_*`` functions at wrappers in ``_chook``: GOT slots on Linux, read from the file
by ``_elf``; Mach-O symbol pointers and PE import address tables on macOS and Windows,
read from the loaded image by ``_chook.patch``. A wrapper finds which shared object
called it and resolves the name through that object's realm, as Node resolves ``require``
through the requesting file. Code outside realms keeps calling CPython directly.

The same patching installs the run-time guard's wrappers for C library functions that
change process-wide state when ``SUBENV_GUARD`` is set (see ``_guard``).

Set ``SUBENV_NO_C_HOOKS=1`` to turn this off.
"""

from __future__ import annotations

import builtins
import os
import sys

from . import _elf

_BUILTINS = builtins.__dict__
_state = None


def unavailable_reason():
    """Why C hooks cannot run in this interpreter, or None if they can."""
    if os.environ.get("SUBENV_NO_C_HOOKS"):
        return "turned off by SUBENV_NO_C_HOOKS"
    if sys.implementation.name != "cpython":
        return f"not implemented on {sys.implementation.name}"
    if sys.platform.startswith("linux"):
        if not _elf.supported_machine(sys.executable):
            return "not implemented on this CPU architecture"
    elif sys.platform not in ("darwin", "win32"):
        return f"not implemented on {sys.platform}"
    try:
        from . import _chook  # noqa: F401
    except ImportError:
        return "the _chook helper was not built (no C compiler when subenv was installed)"
    return None


class _State:
    def __init__(self, registry):
        import ctypes
        import mmap

        from . import _chook

        self.registry = registry
        self.chook = _chook
        self.targets = _chook.wrappers()
        self.guard_symbols = set()
        from . import _guard

        if _guard.mode() and hasattr(_chook, "guard_wrappers"):
            names = _guard.realm_names()
            self.guard_index = {name: i for i, name in enumerate(names)}
            _chook.guard_configure(_guard.mode(), names)
            guard = _chook.guard_wrappers()
            self.guard_symbols = set(guard)
            self.targets = {**guard, **self.targets}
        # Realm code that asks dlsym or GetProcAddress for one of these gets the wrapper too.
        _chook.set_lookups(self.targets)
        self.targets = {**self.targets, **_chook.lookup_wrappers()}
        self.ctypes = ctypes
        self.elf = sys.platform.startswith("linux")
        if self.elf:
            self.page = mmap.PAGESIZE
            libc = ctypes.CDLL(None, use_errno=True)
            libc.mprotect.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
            libc.mprotect.restype = ctypes.c_int
            self.mprotect = libc.mprotect
            self.iterate = libc.dl_iterate_phdr
        self.seen: set[str] = set()
        self.owner: dict[str, object] = {}  # object path as the loader names it -> realm
        self.sites = []
        for r in registry.by_name.values():
            for site in {r.site, os.path.realpath(r.site)}:
                self.sites.append((os.path.normcase(site) + os.sep, r))
        self.patched_slots = 0
        self.thread_keys: dict[str, str] = {}
        _chook.configure(self.resolve_level, self.resolve_leaf, self.resolve_get, self.resolve_attr, self.resolve_realm, self.resolve_name)

    # --- resolvers called from C ---------------------------------------------------
    def realm_for(self, path):
        r = self.owner.get(path)
        if r is not None:
            return r
        key = os.path.normcase(path)  # Windows paths compare without case
        for site, realm in self.sites:
            if key.startswith(site):
                self.owner[path] = realm
                return realm
        return None

    def resolve_level(self, name, globals, locals, fromlist, level, caller):
        if fromlist is None:
            fromlist = ()
        r = self.realm_for(caller)
        scoped = getattr(r, "scoped_import", None)
        if scoped is None:
            return _BUILTINS["__import__"](name, globals, locals, fromlist, level)
        return scoped(name, globals, locals, fromlist, level)

    def resolve_leaf(self, name, caller):
        r = self.realm_for(caller)
        target = (r.qualify(name) if r is not None else None) or name
        _BUILTINS["__import__"](target)
        return sys.modules[target]

    def resolve_get(self, name, caller):
        r = self.realm_for(caller)
        return sys.modules.get((r.qualify(name) if r is not None else None) or name)

    def resolve_name(self, name, caller):
        r = self.realm_for(caller)
        return (r.qualify(name) if r is not None else None) or name

    def resolve_realm(self, caller):
        r = self.realm_for(caller)
        if r is None:
            return None
        key = self.thread_keys.get(r.key)
        if key is None:
            key = self.thread_keys[r.key] = f"__subenv_realm__:{r.key}"  # one object, kept alive here
        return key

    def resolve_attr(self, path, caller):
        """The object at dotted ``path``, importing modules along it as the caller's realm sees them."""
        r = self.realm_for(caller)
        parts = path.split(".")
        obj = self._import(r, parts[0])
        done = parts[0]
        for part in parts[1:]:
            done = f"{done}.{part}"
            try:
                obj = getattr(obj, part)
            except AttributeError:
                obj = self._import(r, done)
        return obj

    @staticmethod
    def _import(realm, name):
        target = (realm.qualify(name) if realm is not None else None) or name
        _BUILTINS["__import__"](target)
        return sys.modules[target]

    # --- patching ------------------------------------------------------------------
    def loaded_objects(self):
        if not self.elf:
            return self.chook.images()
        ctypes = self.ctypes

        class Info(ctypes.Structure):
            _fields_ = [("addr", ctypes.c_size_t), ("name", ctypes.c_char_p)]

        found = []
        callback_type = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.POINTER(Info), ctypes.c_size_t, ctypes.c_void_p)

        def collect(info, size, data):
            found.append((info.contents.addr, os.fsdecode(info.contents.name or b"")))
            return 0

        self.iterate(callback_type(collect), None)
        return found

    def patch_new_objects(self):
        for base, path in self.loaded_objects():
            if not path or path in self.seen:
                continue
            self.seen.add(path)
            if self.realm_for(path) is not None:
                self.patch(base, path)

    def patch(self, base, path):
        if not self.elf:
            slots = self.chook.patch(base, self.targets)
            self.patched_slots += len(slots)
            if self.guard_symbols and slots:  # dlsym can reach a guarded function too
                self.chook.guard_register(base, self.guard_index[self.realm_for(path).name])
            return
        info = _elf.read_imports(path, self.targets)
        if info is None or not info.slots:
            return
        page = self.page
        ro_pages = set()
        if info.relro is not None:
            start, end = info.relro
            # The dynamic linker protects whole pages: start rounded down, end rounded down.
            first, last = (base + start) & ~(page - 1), (base + end) & ~(page - 1)
            ro_pages = set(range(first, last, page))
        touched = set()
        for offset, symbol in info.slots:
            slot = base + offset
            p = slot & ~(page - 1)
            if p not in touched:
                if self.mprotect(p, page, 3) != 0:  # PROT_READ | PROT_WRITE
                    err = self.ctypes.get_errno()
                    raise ImportError(
                        f"subenv could not make {path}'s import table writable (errno {err}); "
                        "set SUBENV_NO_C_HOOKS=1 to load realms without C import hooks"
                    )
                touched.add(p)
            self.ctypes.c_size_t.from_address(slot).value = self.targets[symbol]
            self.patched_slots += 1
        for p in touched & ro_pages:
            self.mprotect(p, page, 1)  # PROT_READ, as RELRO left it
        if self.guard_symbols:  # dlsym can reach a guarded function too
            self.chook.guard_register(base + info.slots[0][0], self.guard_index[self.realm_for(path).name])

    def prepare_extension(self, origin):
        """Load ``origin`` without initializing it and hook it, before CPython runs its init."""
        if sys.platform == "win32":
            self.ctypes.CDLL(origin)  # the search flags CPython's extension loader uses
        else:
            self.ctypes.CDLL(origin, mode=sys.getdlopenflags())
        self.patch_new_objects()


def state(registry):
    """The hook state for ``registry``, or None when hooks are unavailable."""
    global _state
    if _state is None:
        if unavailable_reason() is not None:
            _state = False
        else:
            _state = _State(registry)
    return _state or None
