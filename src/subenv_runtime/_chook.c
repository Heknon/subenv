/* Wrappers for CPython's C import functions, installed into realm extensions' import
 * tables by subenv_runtime._native. Each wrapper finds which shared object called it
 * and passes that path to a Python resolver, so a name resolves through the caller's
 * realm, as Node resolves require() through the requesting file.
 *
 * Built against the stable ABI (Py_LIMITED_API 3.11): one binary for every CPython >= 3.11.
 */
#ifndef Py_LIMITED_API
#define Py_LIMITED_API 0x030B0000
#endif
#define PY_SSIZE_T_CLEAN
#ifndef _WIN32
#define _GNU_SOURCE
#endif
#include <Python.h>
#include <stdint.h>
#include "_guard.h"

#ifdef _WIN32
#include <windows.h>
#include <intrin.h>
#define RETURN_ADDRESS() _ReturnAddress()
#else
#include <dlfcn.h>
#define RETURN_ADDRESS() __builtin_return_address(0)
#endif

/* resolve_level(name, globals, locals, fromlist, level, caller) -> module
 * resolve_leaf(name, caller) -> module
 * resolve_get(name, caller) -> module or None
 * resolve_attr(dotted path, caller) -> object, importing modules along the path as needed
 * resolve_realm(caller) -> a key naming the caller's realm, or None for the main environment
 * resolve_name(name, caller) -> the name as the caller's realm registers it */
static PyObject *resolve_level = NULL, *resolve_leaf = NULL, *resolve_get = NULL, *resolve_attr = NULL,
                *resolve_realm = NULL, *resolve_name = NULL;

static PyObject *caller_path(void *address) {
#ifdef _WIN32
    HMODULE module;
    wchar_t buffer[32768];
    if (address && GetModuleHandleExW(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS | GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
                                      (LPCWSTR)address, &module)) {
        DWORD n = GetModuleFileNameW(module, buffer, 32768);
        if (n > 0) return PyUnicode_FromWideChar(buffer, (Py_ssize_t)n);
    }
#else
    Dl_info info;
    if (address && dladdr(address, &info) && info.dli_fname) return PyUnicode_DecodeFSDefault(info.dli_fname);
#endif
    return PyUnicode_FromString("");
}

static PyObject *not_configured(void) {
    PyErr_SetString(PyExc_ImportError, "subenv C import hooks are installed but not configured");
    return NULL;
}

static PyObject *call_level(PyObject *name, PyObject *g, PyObject *l, PyObject *fromlist, int level, void *address) {
    if (!resolve_level) return not_configured();
    PyObject *caller = caller_path(address);
    if (!caller) return NULL;
    PyObject *r = PyObject_CallFunction(resolve_level, "OOOOiO", name, g ? g : Py_None, l ? l : Py_None,
                                        fromlist ? fromlist : Py_None, level, caller);
    Py_DECREF(caller);
    return r;
}

static PyObject *call_leaf(PyObject *name, void *address) {
    if (!resolve_leaf) return not_configured();
    PyObject *caller = caller_path(address);
    if (!caller) return NULL;
    PyObject *r = PyObject_CallFunction(resolve_leaf, "OO", name, caller);
    Py_DECREF(caller);
    return r;
}

static PyObject *w_import_module_level_object(PyObject *name, PyObject *g, PyObject *l, PyObject *fromlist, int level) {
    return call_level(name, g, l, fromlist, level, RETURN_ADDRESS());
}

static PyObject *w_import_module_level(const char *name, PyObject *g, PyObject *l, PyObject *fromlist, int level) {
    void *address = RETURN_ADDRESS();
    PyObject *n = PyUnicode_FromString(name);
    if (!n) return NULL;
    PyObject *r = call_level(n, g, l, fromlist, level, address);
    Py_DECREF(n);
    return r;
}

static PyObject *w_import(PyObject *name) {
    return call_leaf(name, RETURN_ADDRESS());
}

static PyObject *w_import_module(const char *name) {
    void *address = RETURN_ADDRESS();
    PyObject *n = PyUnicode_FromString(name);
    if (!n) return NULL;
    PyObject *r = call_leaf(n, address);
    Py_DECREF(n);
    return r;
}

static PyObject *w_import_module_no_block(const char *name) {
    void *address = RETURN_ADDRESS();
    PyObject *n = PyUnicode_FromString(name);
    if (!n) return NULL;
    PyObject *r = call_leaf(n, address);
    Py_DECREF(n);
    return r;
}

static PyObject *w_get_module(PyObject *name) {
    void *address = RETURN_ADDRESS();
    if (!resolve_get) return not_configured();
    PyObject *caller = caller_path(address);
    if (!caller) return NULL;
    PyObject *r = PyObject_CallFunction(resolve_get, "OO", name, caller);
    Py_DECREF(caller);
    if (r == Py_None) {  /* not imported: NULL without an exception, as CPython does */
        Py_DECREF(r);
        return NULL;
    }
    return r;
}

static PyObject *call_attr(PyObject *path, void *address) {
    if (!resolve_attr) return not_configured();
    PyObject *caller = caller_path(address);
    if (!caller) return NULL;
    PyObject *r = PyObject_CallFunction(resolve_attr, "OO", path, caller);
    Py_DECREF(caller);
    return r;
}

/* PyCapsule_Import imports inside libpython, out of reach of the patched slots, so it is
 * wrapped whole: find the object through the caller's realm, then check the capsule's own
 * (unqualified) name exactly as CPython does. */
static void *w_capsule_import(const char *name, int no_block) {
    void *address = RETURN_ADDRESS();
    PyObject *path = PyUnicode_FromString(name);
    if (!path) return NULL;
    PyObject *object = call_attr(path, address);
    Py_DECREF(path);
    if (!object) {
        if (PyErr_ExceptionMatches(PyExc_ImportError) || PyErr_ExceptionMatches(PyExc_AttributeError)) {
            PyErr_Clear();
            PyErr_Format(PyExc_ImportError, "PyCapsule_Import could not import \"%s\"", name);
        }
        return NULL;
    }
    void *pointer = PyCapsule_IsValid(object, name) ? PyCapsule_GetPointer(object, name) : NULL;
    if (!pointer && !PyErr_Occurred())
        PyErr_Format(PyExc_AttributeError, "PyCapsule_Import \"%s\" is not valid", name);
    Py_DECREF(object);  /* the module keeps the capsule alive */
    return pointer;
}

/* 3.14's PyImport_ImportModuleAttr(String): import a module, return one of its attributes. */
static PyObject *w_import_module_attr(PyObject *modname, PyObject *attrname) {
    void *address = RETURN_ADDRESS();
    PyObject *path = PyUnicode_FromFormat("%U.%U", modname, attrname);
    if (!path) return NULL;
    PyObject *r = call_attr(path, address);
    Py_DECREF(path);
    return r;
}

static PyObject *w_import_module_attr_string(const char *modname, const char *attrname) {
    void *address = RETURN_ADDRESS();
    PyObject *path = PyUnicode_FromFormat("%s.%s", modname, attrname);
    if (!path) return NULL;
    PyObject *r = call_attr(path, address);
    Py_DECREF(path);
    return r;
}

/* Realm key per calling shared object, cached by load address: PyThreadState_GetDict is
 * called on hot paths (lxml, per parse). Entries live as long as the process. */
#define REALM_CACHE 256
static struct { void *base; PyObject *key; } realm_cache[REALM_CACHE];
static int realm_cache_used = 0;

static PyObject *realm_key(void *address) {  /* borrowed; Py_None for main; NULL on error */
    void *base = NULL;
#ifdef _WIN32
    HMODULE module;
    if (GetModuleHandleExW(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS | GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
                           (LPCWSTR)address, &module)) base = (void *)module;
#else
    Dl_info info;
    if (dladdr(address, &info)) base = info.dli_fbase;
#endif
    for (int i = 0; i < realm_cache_used; i++)
        if (realm_cache[i].base == base) return realm_cache[i].key;
    if (!resolve_realm) return Py_None;
    PyObject *caller = caller_path(address);
    if (!caller) return NULL;
    PyObject *key = PyObject_CallFunction(resolve_realm, "O", caller);
    Py_DECREF(caller);
    if (!key) return NULL;
    if (base && realm_cache_used < REALM_CACHE) {
        realm_cache[realm_cache_used].base = base;
        realm_cache[realm_cache_used].key = key;  /* keeps the reference */
        realm_cache_used++;
        return key;
    }
    Py_DECREF(key);  /* the resolver keeps one key object per realm alive */
    return key;
}

/* Real CPython functions the wrappers below call on: looked up at run time, because some
 * exist only in some versions (PyImport_AddModuleRef is 3.13+) and some are private. A
 * wrapper whose function this interpreter lacks is never installed: an extension built for
 * this interpreter cannot import a symbol it does not export. */
static void *real(const char *name) {
#ifdef _WIN32
    return NULL;
#else
    return dlsym(RTLD_DEFAULT, name);
#endif
}

typedef PyObject *(*fn_dict_of)(void *);
typedef PyObject *(*fn_dict0)(void);
typedef PyObject *(*fn_str)(const char *);
typedef PyObject *(*fn_obj)(PyObject *);
typedef PyObject *(*fn_exec_str)(const char *, PyObject *, const char *, const char *);
typedef PyObject *(*fn_exec_obj)(PyObject *, PyObject *, PyObject *, PyObject *);
typedef int (*fn_set_obj)(PyObject *, PyObject *);
typedef int (*fn_set_str)(const char *, PyObject *);

static struct {
    fn_dict_of thread_dict_of, interp_dict;
    fn_str add_module, add_module_ref;
    fn_obj add_module_object;
    fn_exec_str exec_code;  /* PyImport_ExecCodeModuleWithPathnames: the others are special cases */
    fn_exec_obj exec_code_object;
    fn_set_obj set_module;
    fn_set_str set_module_string;
} r;

static void load_real(void) {
    r.thread_dict_of = (fn_dict_of)real("_PyThreadState_GetDict");
    r.interp_dict = (fn_dict_of)real("PyInterpreterState_GetDict");
    r.add_module = (fn_str)real("PyImport_AddModule");
    r.add_module_ref = (fn_str)real("PyImport_AddModuleRef");
    r.add_module_object = (fn_obj)real("PyImport_AddModuleObject");
    r.exec_code = (fn_exec_str)real("PyImport_ExecCodeModuleWithPathnames");
    r.exec_code_object = (fn_exec_obj)real("PyImport_ExecCodeModuleObject");
    r.set_module = (fn_set_obj)real("_PyImport_SetModule");
    r.set_module_string = (fn_set_str)real("_PyImport_SetModuleString");
}

/* Extensions keep caches in the thread state dict and the interpreter dict under fixed keys
 * (lxml's "_ParserDictionaryContext"); two versions of one package would read each other's
 * objects. Each realm gets its own dict, nested in the real one. Never raises, like CPython. */
static PyObject *realm_dict(PyObject *d, void *address) {
    if (!d) return NULL;
    PyObject *key = realm_key(address);
    if (!key || key == Py_None) {
        PyErr_Clear();
        return d;
    }
    PyObject *own = PyDict_GetItemWithError(d, key);
    if (!own) {
        if (PyErr_Occurred()) {
            PyErr_Clear();
            return d;
        }
        own = PyDict_New();
        if (!own || PyDict_SetItem(d, key, own) < 0) {
            Py_XDECREF(own);
            PyErr_Clear();
            return d;
        }
        Py_DECREF(own);  /* the outer dict holds it */
    }
    return own;
}

static PyObject *w_thread_state_get_dict(void) {
    return realm_dict(PyThreadState_GetDict(), RETURN_ADDRESS());
}

static PyObject *w_thread_state_get_dict_of(void *tstate) {
    return realm_dict(r.thread_dict_of(tstate), RETURN_ADDRESS());
}

static PyObject *w_interpreter_state_get_dict(void *interp) {
    return realm_dict(r.interp_dict(interp), RETURN_ADDRESS());
}

/* Functions that create or register a module under a name: the name is mapped through the
 * caller's realm ("numpy.x" -> "_subenv.<realm>.numpy.x"), then CPython does the rest. */
static PyObject *map_name(PyObject *name, void *address) {  /* new reference */
    if (!resolve_name) return not_configured();
    PyObject *caller = caller_path(address);
    if (!caller) return NULL;
    PyObject *mapped = PyObject_CallFunction(resolve_name, "OO", name, caller);
    Py_DECREF(caller);
    return mapped;
}

static PyObject *map_cname(const char *name, void *address) {
    PyObject *n = PyUnicode_FromString(name);
    if (!n) return NULL;
    PyObject *mapped = map_name(n, address);
    Py_DECREF(n);
    return mapped;
}

static PyObject *w_add_module_object(PyObject *name) {  /* borrowed, like CPython's */
    PyObject *mapped = map_name(name, RETURN_ADDRESS());
    if (!mapped) return NULL;
    PyObject *m = r.add_module_object(mapped);  /* sys.modules keeps it alive */
    Py_DECREF(mapped);
    return m;
}

static PyObject *w_add_module(const char *name) {  /* borrowed */
    PyObject *mapped = map_cname(name, RETURN_ADDRESS());
    if (!mapped) return NULL;
    PyObject *m = r.add_module_object(mapped);
    Py_DECREF(mapped);
    return m;
}

static PyObject *w_add_module_ref(const char *name) {  /* new reference */
    PyObject *mapped = map_cname(name, RETURN_ADDRESS());
    if (!mapped) return NULL;
    PyObject *m = r.add_module_object(mapped);
    Py_DECREF(mapped);
    Py_XINCREF(m);
    return m;
}

static PyObject *exec_code(const char *name, PyObject *co, const char *pathname, const char *cpathname,
                           void *address) {
    PyObject *mapped = map_cname(name, address);
    if (!mapped) return NULL;
    const char *utf8 = PyUnicode_AsUTF8AndSize(mapped, NULL);
    PyObject *m = utf8 ? r.exec_code(utf8, co, pathname, cpathname) : NULL;
    Py_DECREF(mapped);
    return m;
}

static PyObject *w_exec_code_module(const char *name, PyObject *co) {
    return exec_code(name, co, NULL, NULL, RETURN_ADDRESS());
}

static PyObject *w_exec_code_module_ex(const char *name, PyObject *co, const char *pathname) {
    return exec_code(name, co, pathname, NULL, RETURN_ADDRESS());
}

static PyObject *w_exec_code_module_with_pathnames(const char *name, PyObject *co, const char *pathname,
                                                   const char *cpathname) {
    return exec_code(name, co, pathname, cpathname, RETURN_ADDRESS());
}

static PyObject *w_exec_code_module_object(PyObject *name, PyObject *co, PyObject *pathname, PyObject *cpathname) {
    PyObject *mapped = map_name(name, RETURN_ADDRESS());
    if (!mapped) return NULL;
    PyObject *m = r.exec_code_object(mapped, co, pathname, cpathname);
    Py_DECREF(mapped);
    return m;
}

static int w_set_module(PyObject *name, PyObject *module) {
    PyObject *mapped = map_name(name, RETURN_ADDRESS());
    if (!mapped) return -1;
    int rc = r.set_module(mapped, module);
    Py_DECREF(mapped);
    return rc;
}

static int w_set_module_string(const char *name, PyObject *module) {
    PyObject *mapped = map_cname(name, RETURN_ADDRESS());
    if (!mapped) return -1;
    int rc = r.set_module(mapped, module);
    Py_DECREF(mapped);
    return rc;
}

/* Private spellings of PyImport_ImportModuleAttr(String) (3.12, 3.13). */
static PyObject *w_private_get_module_attr(PyObject *modname, PyObject *attrname) {
    void *address = RETURN_ADDRESS();
    PyObject *path = PyUnicode_FromFormat("%U.%U", modname, attrname);
    if (!path) return NULL;
    PyObject *res = call_attr(path, address);
    Py_DECREF(path);
    return res;
}

static PyObject *w_private_get_module_attr_string(const char *modname, const char *attrname) {
    void *address = RETURN_ADDRESS();
    PyObject *path = PyUnicode_FromFormat("%s.%s", modname, attrname);
    if (!path) return NULL;
    PyObject *res = call_attr(path, address);
    Py_DECREF(path);
    return res;
}

static PyObject *configure(PyObject *self, PyObject *args) {
    PyObject *fns[6];
    if (!PyArg_ParseTuple(args, "OOOOOO", &fns[0], &fns[1], &fns[2], &fns[3], &fns[4], &fns[5])) return NULL;
    PyObject **slots[6] = {&resolve_level, &resolve_leaf, &resolve_get, &resolve_attr, &resolve_realm, &resolve_name};
    for (int i = 0; i < 6; i++) {
        PyObject *previous = *slots[i];
        Py_INCREF(fns[i]);
        *slots[i] = fns[i];
        Py_XDECREF(previous);
    }
    Py_RETURN_NONE;
}

static PyObject *wrappers(PyObject *self, PyObject *noargs) {
    struct { const char *symbol; void *wrapper; int needs; } table[] = {
        {"PyImport_ImportModuleLevelObject", (void *)w_import_module_level_object, 1},
        {"PyImport_ImportModuleLevel", (void *)w_import_module_level, 1},
        {"PyImport_Import", (void *)w_import, 1},
        {"PyImport_ImportModule", (void *)w_import_module, 1},
        {"PyImport_ImportModuleNoBlock", (void *)w_import_module_no_block, 1},
        {"PyImport_GetModule", (void *)w_get_module, 1},
        {"PyCapsule_Import", (void *)w_capsule_import, 1},
        {"PyImport_ImportModuleAttr", (void *)w_import_module_attr, 1},
        {"PyImport_ImportModuleAttrString", (void *)w_import_module_attr_string, 1},
        {"_PyImport_GetModuleAttr", (void *)w_private_get_module_attr, 1},
        {"_PyImport_GetModuleAttrString", (void *)w_private_get_module_attr_string, 1},
        {"PyThreadState_GetDict", (void *)w_thread_state_get_dict, 1},
        {"_PyThreadState_GetDict", (void *)w_thread_state_get_dict_of, r.thread_dict_of != NULL},
        {"PyInterpreterState_GetDict", (void *)w_interpreter_state_get_dict, r.interp_dict != NULL},
        {"PyImport_AddModuleObject", (void *)w_add_module_object, r.add_module_object != NULL},
        {"PyImport_AddModule", (void *)w_add_module, r.add_module_object != NULL},
        {"PyImport_AddModuleRef", (void *)w_add_module_ref, r.add_module_object != NULL},
        {"PyImport_ExecCodeModule", (void *)w_exec_code_module, r.exec_code != NULL},
        {"PyImport_ExecCodeModuleEx", (void *)w_exec_code_module_ex, r.exec_code != NULL},
        {"PyImport_ExecCodeModuleWithPathnames", (void *)w_exec_code_module_with_pathnames, r.exec_code != NULL},
        {"PyImport_ExecCodeModuleObject", (void *)w_exec_code_module_object, r.exec_code_object != NULL},
        {"_PyImport_SetModule", (void *)w_set_module, r.set_module != NULL},
        {"_PyImport_SetModuleString", (void *)w_set_module_string, r.set_module != NULL},
    };
    PyObject *out = PyDict_New();
    if (!out) return NULL;
    for (size_t i = 0; i < sizeof(table) / sizeof(table[0]); i++) {
        if (!table[i].needs) continue;
        PyObject *address = PyLong_FromUnsignedLongLong((unsigned long long)(uintptr_t)table[i].wrapper);
        if (!address || PyDict_SetItemString(out, table[i].symbol, address) < 0) {
            Py_XDECREF(address);
            Py_DECREF(out);
            return NULL;
        }
        Py_DECREF(address);
    }
    return out;
}

static PyMethodDef methods[] = {
    {"configure", configure, METH_VARARGS, "configure(level, leaf, get, attr, realm, name): set the Python resolvers"},
    {"wrappers", wrappers, METH_NOARGS, "{symbol: address of its wrapper} for the symbols this interpreter has"},
#ifdef __linux__
    {"guard_wrappers", guard_wrappers, METH_NOARGS, "{C library symbol: address of its guard wrapper}"},
    {"guard_configure", guard_configure, METH_VARARGS, "guard_configure(mode, realm names): 0 off, 1 log, 2 warn, 3 deny"},
    {"guard_register", guard_register, METH_VARARGS, "guard_register(address in object, realm index)"},
    {"guard_events", guard_events, METH_NOARGS, "[(realm, function, category, calls)] seen by the guard"},
#endif
    {NULL, NULL, 0, NULL},
};

static struct PyModuleDef module_def = {PyModuleDef_HEAD_INIT, "_chook", NULL, -1, methods};

PyMODINIT_FUNC PyInit__chook(void) {
    load_real();
    return PyModule_Create(&module_def);
}
