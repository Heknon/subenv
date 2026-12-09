"""Give realm objects the module names they are really importable under.

Code in a renamed package often states its public module by hand (numpy's
``_reconstruct.__module__ = "numpy.core.multiarray"``), and a static C type takes its
module from the name compiled into it (``numpy.ndarray``). Those names point at the main
environment's package, so ``pickle`` and anything else that looks an object up by
``__module__`` would find main's object, or fail with "not the same object". After each
realm module executes, its objects that claim a name the realm renames get the qualified
name instead (``_subenv.<key>.numpy``), which the finder resolves back to the realm.
"""

from __future__ import annotations

import sys

_HEAPTYPE = 1 << 9
_keep = []  # C strings now referenced by static types' tp_name


def resolve_static(module, qualname):
    """The object at ``qualname`` in ``module``, without running module ``__getattr__`` hooks."""
    first, _, rest = qualname.partition(".")
    obj = vars(module).get(first)
    for part in rest.split(".") if rest else ():
        try:
            obj = getattr(obj, part)
        except Exception:
            return None
    return obj


def _is_mains(obj, module_name):
    main = sys.modules.get(module_name)
    if main is None:
        return False
    qualname = getattr(obj, "__qualname__", None) or getattr(obj, "__name__", None)
    return isinstance(qualname, str) and resolve_static(main, qualname) is obj


def qualify_module_objects(module, realm, renames=None):
    """``renames`` maps names compiled into an extension to the name it was imported under."""
    for obj in list(vars(module).values()):
        try:
            name = obj.__module__
        except Exception:
            continue
        if not isinstance(name, str):
            continue
        qualified = (renames.get(name) if renames else None) or realm.qualify(name)
        if qualified is None or _is_mains(obj, name):
            continue
        if isinstance(obj, type):
            _rename_type(obj, name, qualified)
        else:
            try:
                obj.__module__ = qualified
            except (AttributeError, TypeError):
                pass


def _rename_type(cls, old, new):
    try:
        cls.__module__ = new
        return
    except (AttributeError, TypeError):
        pass  # an immutable type
    import ctypes
    import gc

    if cls.__flags__ & _HEAPTYPE:
        # The module lives in the type's dict, behind a read-only proxy.
        for d in gc.get_referents(cls.__dict__):
            if isinstance(d, dict):
                d["__module__"] = new
                ctypes.pythonapi.PyType_Modified(ctypes.py_object(cls))
        return
    # A static type reads its module from tp_name ("numpy.ndarray"). Replace the pointer,
    # after checking it is where this build keeps it (after the variable-size object head).
    offset = 3 * ctypes.sizeof(ctypes.c_void_p)
    slot = ctypes.c_char_p.from_address(id(cls) + offset)
    expected = f"{old}.{cls.__name__}".encode()
    if slot.value != expected:
        return
    buf = ctypes.create_string_buffer(f"{new}.{cls.__name__}".encode())
    _keep.append(buf)
    ctypes.c_void_p.from_address(id(cls) + offset).value = ctypes.addressof(buf)
    ctypes.pythonapi.PyType_Modified(ctypes.py_object(cls))
