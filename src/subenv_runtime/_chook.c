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
 * resolve_realm(caller) -> a key naming the caller's realm, or None for the main environment */
static PyObject *resolve_level = NULL, *resolve_leaf = NULL, *resolve_get = NULL, *resolve_attr = NULL,
                *resolve_realm = NULL;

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

/* Extensions keep per-thread caches in the thread state dict under fixed keys (lxml's
 * "_ParserDictionaryContext"); two versions of one package would read each other's objects.
 * Each realm gets its own dict, nested in the real one. Never raises, like CPython's. */
static PyObject *w_thread_state_get_dict(void) {
    void *address = RETURN_ADDRESS();
    PyObject *d = PyThreadState_GetDict();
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
        Py_DECREF(own);  /* the thread dict holds it */
    }
    return own;
}

static PyObject *configure(PyObject *self, PyObject *args) {
    PyObject *level, *leaf, *get, *attr, *realm;
    if (!PyArg_ParseTuple(args, "OOOOO", &level, &leaf, &get, &attr, &realm)) return NULL;
    Py_XDECREF(resolve_realm);
    Py_INCREF(realm);
    resolve_realm = realm;
    Py_XDECREF(resolve_level);
    Py_XDECREF(resolve_leaf);
    Py_XDECREF(resolve_get);
    Py_XDECREF(resolve_attr);
    Py_INCREF(attr);
    resolve_attr = attr;
    Py_INCREF(level);
    Py_INCREF(leaf);
    Py_INCREF(get);
    resolve_level = level;
    resolve_leaf = leaf;
    resolve_get = get;
    Py_RETURN_NONE;
}

static PyObject *wrappers(PyObject *self, PyObject *noargs) {
    return Py_BuildValue(
        "{s:K,s:K,s:K,s:K,s:K,s:K,s:K,s:K,s:K,s:K}",
        "PyImport_ImportModuleLevelObject", (unsigned long long)(uintptr_t)w_import_module_level_object,
        "PyImport_ImportModuleLevel", (unsigned long long)(uintptr_t)w_import_module_level,
        "PyImport_Import", (unsigned long long)(uintptr_t)w_import,
        "PyImport_ImportModule", (unsigned long long)(uintptr_t)w_import_module,
        "PyImport_ImportModuleNoBlock", (unsigned long long)(uintptr_t)w_import_module_no_block,
        "PyImport_GetModule", (unsigned long long)(uintptr_t)w_get_module,
        "PyCapsule_Import", (unsigned long long)(uintptr_t)w_capsule_import,
        "PyImport_ImportModuleAttr", (unsigned long long)(uintptr_t)w_import_module_attr,
        "PyImport_ImportModuleAttrString", (unsigned long long)(uintptr_t)w_import_module_attr_string,
        "PyThreadState_GetDict", (unsigned long long)(uintptr_t)w_thread_state_get_dict);
}

static PyMethodDef methods[] = {
    {"configure", configure, METH_VARARGS, "configure(level, leaf, get, attr, realm): set the Python resolvers"},
    {"wrappers", wrappers, METH_NOARGS, "{symbol: address of its wrapper}"},
    {NULL, NULL, 0, NULL},
};

static struct PyModuleDef module_def = {PyModuleDef_HEAD_INIT, "_chook", NULL, -1, methods};

PyMODINIT_FUNC PyInit__chook(void) { return PyModule_Create(&module_def); }
